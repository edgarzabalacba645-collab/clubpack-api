-- 026: nivelado automático del catálogo (18/12/2026, pedido de Edgar)
--
-- Edgar pidió que el nivelado a -12 LUFS de todo lo pendiente corra solo,
-- sin que él tenga que dejar abierto Admin > Nivelado, en una ventana de
-- tiempo en la que no usa la app. Cómo funciona:
--
--  - nivelado_auto_estado.hasta marca hasta cuándo puede correr. Fuera de
--    esa ventana no se nivela nada.
--  - El job de pg_cron 'nivelado_automatico' le pega cada minuto a
--    /webhooks/nivelar-siguiente del backend. El backend arranca (si no
--    está ya corriendo) UN solo hilo que nivela de a un tema por vez, igual
--    que el botón de Admin, hasta que no quedan pendientes o se termina la
--    ventana. Nunca dos a la vez: misma memoria que las tandas a mano.
--  - Los temas de más de 20 minutos (mezclas, enganchados) no se tocan.
--  - Los temas que fallan (por ejemplo mezclas de más de 25 min) se
--    anotan en nivelado_auto_fallos y no se reintentan solos.
--  - El secreto vive en Vault, igual que el de menciones (sql/024): el
--    backend no lo guarda, se lo pregunta a la base en cada llamada.
--
-- Desde Admin > Nivelado: botones "Nivelar solo" y "Frenar"
-- (nivelado_auto_iniciar / nivelado_auto_frenar, solo admins).
-- Desde SQL, para frenarlo ya: update public.nivelado_auto_estado set hasta = now();

do $$
declare
    v_id uuid;
begin
    select id into v_id from vault.secrets where name = 'nivelado_auto_secret';
    if v_id is null then
        perform vault.create_secret(
            encode(extensions.gen_random_bytes(32), 'hex'),
            'nivelado_auto_secret',
            'Secreto compartido con /webhooks/nivelar-siguiente (nivelado automático)'
        );
    end if;
end $$;

create table if not exists public.nivelado_auto_estado (
    id int primary key default 1 check (id = 1),
    desde timestamptz,
    hasta timestamptz,
    nivelados int not null default 0,
    fallados int not null default 0,
    actualizado timestamptz
);
alter table public.nivelado_auto_estado enable row level security;
insert into public.nivelado_auto_estado (id) values (1) on conflict do nothing;

create table if not exists public.nivelado_auto_fallos (
    track_id uuid primary key references public.tracks(id) on delete cascade,
    motivo text,
    fecha timestamptz not null default now()
);
alter table public.nivelado_auto_fallos enable row level security;

create or replace function public._nivelado_auto_secreto_ok(p_secret text)
returns boolean
language plpgsql
stable
security definer set search_path = public, extensions
as $$
declare
    v_secreto text;
begin
    select decrypted_secret into v_secreto
        from vault.decrypted_secrets where name = 'nivelado_auto_secret';
    return v_secreto is not null and p_secret is not null and p_secret = v_secreto;
end;
$$;
revoke all on function public._nivelado_auto_secreto_ok(text) from public, anon, authenticated;

-- Próximo tema a nivelar, o nada si la ventana terminó o no quedan.
create or replace function public.nivelado_auto_siguiente(p_secret text, p_objetivo numeric)
returns table (id uuid, storage_path text)
language plpgsql
security definer set search_path = public
as $$
begin
    if not public._nivelado_auto_secreto_ok(p_secret) then
        raise exception 'Secreto inválido';
    end if;
    if not exists (select 1 from public.nivelado_auto_estado e where e.hasta is not null and now() < e.hasta) then
        return;
    end if;
    return query
        select t.id, t.storage_path
        from public.tracks t
        where t.estado = 'activo'
          and t.loudness_lufs is distinct from p_objetivo
          and coalesce(t.duracion_seg, 0) <= 1200  -- más de 20 min: afuera (pedido de Edgar)
          and not exists (select 1 from public.nivelado_auto_fallos f where f.track_id = t.id)
        order by t.fecha_subida, t.id
        limit 1;
end;
$$;
revoke all on function public.nivelado_auto_siguiente(text, numeric) from public;
grant execute on function public.nivelado_auto_siguiente(text, numeric) to anon;

create or replace function public.nivelado_auto_resultado(
    p_secret text, p_track_id uuid, p_ok boolean, p_objetivo numeric, p_motivo text
)
returns void
language plpgsql
security definer set search_path = public
as $$
begin
    if not public._nivelado_auto_secreto_ok(p_secret) then
        raise exception 'Secreto inválido';
    end if;
    if p_ok then
        update public.tracks set loudness_lufs = p_objetivo where id = p_track_id;
        update public.nivelado_auto_estado set nivelados = nivelados + 1, actualizado = now() where id = 1;
    else
        insert into public.nivelado_auto_fallos (track_id, motivo) values (p_track_id, left(p_motivo, 500))
            on conflict (track_id) do update set motivo = excluded.motivo, fecha = now();
        update public.nivelado_auto_estado set fallados = fallados + 1, actualizado = now() where id = 1;
    end if;
end;
$$;
revoke all on function public.nivelado_auto_resultado(text, uuid, boolean, numeric, text) from public;
grant execute on function public.nivelado_auto_resultado(text, uuid, boolean, numeric, text) to anon;

-- Job: cada minuto, mientras dure la ventana, le avisa al backend que
-- siga. Fuera de la ventana no hace nada (queda programado, es una
-- consulta mínima por minuto).
select cron.unschedule(jobid) from cron.job where jobname = 'nivelado_automatico';
select cron.schedule(
    'nivelado_automatico',
    '* * * * *',
    $job$
    select net.http_post(
        url := 'https://clubpack-api.onrender.com/webhooks/nivelar-siguiente',
        headers := jsonb_build_object(
            'Content-Type', 'application/json',
            'x-webhook-secret', (select decrypted_secret from vault.decrypted_secrets where name = 'nivelado_auto_secret')
        ),
        body := '{}'::jsonb,
        timeout_milliseconds := 60000
    )
    where exists (select 1 from public.nivelado_auto_estado where hasta is not null and now() < hasta);
    $job$
);

-- Botones de Admin > Nivelado (solo admins).
create or replace function public.nivelado_auto_iniciar(p_horas numeric)
returns void
language plpgsql
security definer set search_path = public
as $$
begin
    if not public.es_admin() then
        raise exception 'Solo un admin puede iniciar el nivelado automático.';
    end if;
    if p_horas is null or p_horas <= 0 or p_horas > 24 then
        raise exception 'Elegí entre 1 y 24 horas.';
    end if;
    update public.nivelado_auto_estado
        set desde = now(), hasta = now() + make_interval(mins => (p_horas * 60)::int),
            nivelados = 0, fallados = 0, actualizado = now()
        where id = 1;
end;
$$;
revoke all on function public.nivelado_auto_iniciar(numeric) from public, anon;
grant execute on function public.nivelado_auto_iniciar(numeric) to authenticated;

create or replace function public.nivelado_auto_frenar()
returns void
language plpgsql
security definer set search_path = public
as $$
begin
    if not public.es_admin() then
        raise exception 'Solo un admin puede frenar el nivelado automático.';
    end if;
    update public.nivelado_auto_estado set hasta = now(), actualizado = now() where id = 1;
end;
$$;
revoke all on function public.nivelado_auto_frenar() from public, anon;
grant execute on function public.nivelado_auto_frenar() to authenticated;

create or replace function public.nivelado_auto_ver(p_objetivo numeric)
returns table (desde timestamptz, hasta timestamptz, corriendo boolean, nivelados int, fallados int,
               pendientes bigint, largos bigint, actualizado timestamptz)
language plpgsql
stable
security definer set search_path = public
as $$
begin
    if not public.es_admin() then
        raise exception 'Solo para admins.';
    end if;
    return query
        select e.desde, e.hasta, (e.hasta is not null and now() < e.hasta), e.nivelados, e.fallados,
            (select count(*) from public.tracks t where t.estado = 'activo'
                and t.loudness_lufs is distinct from p_objetivo and coalesce(t.duracion_seg, 0) <= 1200
                and not exists (select 1 from public.nivelado_auto_fallos f where f.track_id = t.id)),
            (select count(*) from public.tracks t where t.estado = 'activo'
                and t.loudness_lufs is distinct from p_objetivo and coalesce(t.duracion_seg, 0) > 1200),
            e.actualizado
        from public.nivelado_auto_estado e where e.id = 1;
end;
$$;
revoke all on function public.nivelado_auto_ver(numeric) from public, anon;
grant execute on function public.nivelado_auto_ver(numeric) to authenticated;
