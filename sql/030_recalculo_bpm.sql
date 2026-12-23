-- 030: recalcular el BPM del catálogo (23/12/2026, pedido de Edgar)
--
-- Edgar pidió que PLAYLIST muestre el mismo BPM que Serato y Virtual DJ
-- (un tema de 100 BPM se veía 99,4). El cálculo nuevo está en
-- app/audio.py (detectar_bpm afina con los golpes y redondea a entero).
-- Esto vuelve a medir los temas que ya estaban guardados.
--
--  - Igual que el nivelado automático (sql/026): una ventana
--    (bpm_recalculo_estado.hasta), un job de pg_cron que cada minuto le
--    avisa al backend (/webhooks/recalcular-bpm-siguiente), y el backend
--    mide de a un tema por vez. Usa el mismo secreto de Vault que el
--    nivelado ('nivelado_auto_secret') y el mismo candado: nunca corre a
--    la vez que el nivelado ni que una tanda de Drive.
--  - No vuelve a subir ni a tocar el audio: solo baja el MP3, mide y
--    guarda el número.
--  - Cuáles: temas activos de hasta 20 min cuyo BPM vino del medidor
--    viejo (con decimales, o un valor de su grilla fija como 152,0). Un
--    BPM entero que no sale de esa grilla (80, 160...) lo escribió
--    alguien a mano y no se toca.
--  - bpm_recalculo guarda el BPM anterior de cada tema: se puede volver
--    atrás con
--      update tracks t set bpm = r.bpm_anterior from bpm_recalculo r
--      where r.track_id = t.id and r.bpm_nuevo is not null;
--  - Empezar (6 horas):  update public.bpm_recalculo_estado set hasta = now() + interval '6 hours' where id = 1;
--    Frenar:             update public.bpm_recalculo_estado set hasta = now() where id = 1;

create table if not exists public.bpm_recalculo_estado (
    id int primary key default 1 check (id = 1),
    hasta timestamptz,
    hechos int not null default 0,
    cambiados int not null default 0,
    fallados int not null default 0,
    actualizado timestamptz
);
alter table public.bpm_recalculo_estado enable row level security;
insert into public.bpm_recalculo_estado (id) values (1) on conflict do nothing;

create table if not exists public.bpm_recalculo (
    track_id uuid primary key references public.tracks(id) on delete cascade,
    bpm_anterior numeric,
    bpm_nuevo numeric,
    motivo text,
    fecha timestamptz not null default now()
);
alter table public.bpm_recalculo enable row level security;

-- ¿Este BPM salió del medidor viejo? (grilla de librosa: 60*22050/512/n)
create or replace function public._bpm_es_del_medidor_viejo(p_bpm numeric)
returns boolean
language sql
immutable
as $$
    select p_bpm is null or p_bpm <= 0
        or p_bpm <> round(p_bpm)
        or abs(p_bpm - round(60 * 22050 / 512.0 / round(60 * 22050 / 512.0 / p_bpm), 1)) < 0.06;
$$;

create or replace function public.bpm_recalculo_siguiente(p_secret text)
returns table (id uuid, storage_path text)
language plpgsql
security definer set search_path = public
as $$
begin
    if not public._nivelado_auto_secreto_ok(p_secret) then
        raise exception 'Secreto inválido';
    end if;
    if not exists (select 1 from public.bpm_recalculo_estado e where e.hasta is not null and now() < e.hasta) then
        return;
    end if;
    return query
        select t.id, t.storage_path
        from public.tracks t
        where t.estado = 'activo'
          and coalesce(t.duracion_seg, 0) <= 1200
          and public._bpm_es_del_medidor_viejo(t.bpm)
          and not exists (select 1 from public.bpm_recalculo r where r.track_id = t.id)
        order by t.fecha_subida, t.id
        limit 1;
end;
$$;
revoke all on function public.bpm_recalculo_siguiente(text) from public;
grant execute on function public.bpm_recalculo_siguiente(text) to anon;

create or replace function public.bpm_recalculo_resultado(
    p_secret text, p_track_id uuid, p_bpm numeric, p_motivo text
)
returns void
language plpgsql
security definer set search_path = public
as $$
declare
    v_anterior numeric;
begin
    if not public._nivelado_auto_secreto_ok(p_secret) then
        raise exception 'Secreto inválido';
    end if;
    select bpm into v_anterior from public.tracks where id = p_track_id;
    insert into public.bpm_recalculo (track_id, bpm_anterior, bpm_nuevo, motivo)
        values (p_track_id, v_anterior, p_bpm, left(p_motivo, 500))
        on conflict (track_id) do update
            set bpm_nuevo = excluded.bpm_nuevo, motivo = excluded.motivo, fecha = now();
    if p_bpm is not null and p_bpm > 0 then
        update public.tracks set bpm = p_bpm where id = p_track_id;
        update public.bpm_recalculo_estado
            set hechos = hechos + 1,
                cambiados = cambiados + (case when v_anterior is distinct from p_bpm then 1 else 0 end),
                actualizado = now()
            where id = 1;
    else
        update public.bpm_recalculo_estado set fallados = fallados + 1, actualizado = now() where id = 1;
    end if;
end;
$$;
revoke all on function public.bpm_recalculo_resultado(text, uuid, numeric, text) from public;
grant execute on function public.bpm_recalculo_resultado(text, uuid, numeric, text) to anon;

select cron.unschedule(jobid) from cron.job where jobname = 'recalculo_bpm';
select cron.schedule(
    'recalculo_bpm',
    '* * * * *',
    $job$
    select net.http_post(
        url := 'https://clubpack-api.onrender.com/webhooks/recalcular-bpm-siguiente',
        headers := jsonb_build_object(
            'Content-Type', 'application/json',
            'x-webhook-secret', (select decrypted_secret from vault.decrypted_secrets where name = 'nivelado_auto_secret')
        ),
        body := '{}'::jsonb,
        timeout_milliseconds := 60000
    )
    where exists (select 1 from public.bpm_recalculo_estado where hasta is not null and now() < hasta);
    $job$
);
