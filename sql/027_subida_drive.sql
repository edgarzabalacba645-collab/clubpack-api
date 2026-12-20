-- 027: subida automática desde Google Drive + control de duplicados (20/12/2026, pedido de Edgar)
--
-- Cómo funciona:
--  - Edgar tiene en su Drive una carpeta con una subcarpeta por género
--    (el nombre de la subcarpeta = el género de PLAYLIST). Adentro pone los
--    temas con nombre "Remixer - Artista Original - Tema - Versión".
--  - El backend entra a esa carpeta con una cuenta de servicio de Google
--    (la credencial la carga Edgar desde Admin, se guarda en Vault).
--  - El job de pg_cron 'drive_subida' le avisa al backend como mucho una
--    vez por hora (o apenas Edgar toca "Revisar ahora"). El backend revisa
--    TODO antes de bajar nada: repetidos a "Duplicados", fuera de formato o
--    género que no existe a "Por revisar". Lo que pasa se baja de a uno,
--    se nivela a -12 LUFS, se analiza y se publica; el archivo se mueve a
--    "Subidos".
--  - Duplicado = mismo Remixer + Artista + Tema + Versión (normalizado en
--    app/claves.py) o mismo archivo (md5, columna tracks.archivo_md5, que
--    se guarda desde ahora también en la subida clásica).
--  - Todo lo que pasa queda en drive_subida_log (Admin lo muestra).

alter table public.tracks add column if not exists archivo_md5 text;
create index if not exists tracks_archivo_md5_idx on public.tracks (archivo_md5) where archivo_md5 is not null;

do $$
declare
    v_id uuid;
begin
    select id into v_id from vault.secrets where name = 'drive_subida_secret';
    if v_id is null then
        perform vault.create_secret(
            encode(extensions.gen_random_bytes(32), 'hex'),
            'drive_subida_secret',
            'Secreto compartido con /webhooks/drive-revisar (subida automática desde Drive)'
        );
    end if;
end $$;

create table if not exists public.drive_subida_config (
    id int primary key default 1 check (id = 1),
    carpeta_id text,
    activo boolean not null default false,
    admin_id uuid references auth.users(id),
    cuenta_servicio text,
    ultima_revision timestamptz,
    pedido_revision timestamptz,
    corriendo_desde timestamptz,
    ultimo_resumen text,
    actualizado timestamptz
);
alter table public.drive_subida_config enable row level security;
insert into public.drive_subida_config (id) values (1) on conflict do nothing;

create table if not exists public.drive_subida_log (
    id bigserial primary key,
    fecha timestamptz not null default now(),
    archivo text,
    drive_id text,
    genero text,
    resultado text not null check (resultado in ('subido', 'duplicado', 'revisar', 'error')),
    motivo text,
    track_id uuid references public.tracks(id) on delete set null
);
alter table public.drive_subida_log enable row level security;
create index if not exists drive_subida_log_fecha_idx on public.drive_subida_log (fecha desc);

create or replace function public._drive_secreto_ok(p_secret text)
returns boolean
language plpgsql
stable
security definer set search_path = public, extensions
as $$
declare
    v_secreto text;
begin
    select decrypted_secret into v_secreto
        from vault.decrypted_secrets where name = 'drive_subida_secret';
    return v_secreto is not null and p_secret is not null and p_secret = v_secreto;
end;
$$;
revoke all on function public._drive_secreto_ok(text) from public, anon, authenticated;

-- ---------- Lo que llama el backend (con el secreto) ----------

create or replace function public.drive_subida_verificar(p_secret text)
returns boolean
language sql
stable
security definer set search_path = public
as $$ select public._drive_secreto_ok(p_secret) $$;
revoke all on function public.drive_subida_verificar(text) from public;
grant execute on function public.drive_subida_verificar(text) to anon;

-- Arranque de una revisión: config, credencial y géneros. Marca la hora
-- de revisión (así el cron no vuelve a llamar hasta dentro de 1 hora).
create or replace function public.drive_subida_iniciar(p_secret text)
returns jsonb
language plpgsql
security definer set search_path = public
as $$
declare
    c public.drive_subida_config;
    v_cred text;
begin
    if not public._drive_secreto_ok(p_secret) then
        raise exception 'Secreto inválido';
    end if;
    select * into c from public.drive_subida_config where id = 1;
    select decrypted_secret into v_cred from vault.decrypted_secrets where name = 'drive_cuenta_servicio';
    if not c.activo or c.carpeta_id is null or v_cred is null or c.admin_id is null then
        return jsonb_build_object('activo', false);
    end if;
    update public.drive_subida_config
        set ultima_revision = now(), pedido_revision = null, corriendo_desde = now(), actualizado = now()
        where id = 1;
    return jsonb_build_object(
        'activo', true,
        'carpeta_id', c.carpeta_id,
        'credencial', v_cred,
        'generos', (select coalesce(jsonb_agg(jsonb_build_object('id', g.id, 'nombre', g.nombre)), '[]'::jsonb)
                    from public.generos g)
    );
end;
$$;
revoke all on function public.drive_subida_iniciar(text) from public;
grant execute on function public.drive_subida_iniciar(text) to anon;

-- Catálogo activo para el control de duplicados (sin bajar nada). Va
-- como un solo jsonb: una función que devuelve filas queda cortada en
-- 1000 por la API, y el catálogo ya tiene más.
create or replace function public.drive_subida_catalogo(p_secret text)
returns jsonb
language plpgsql
stable
security definer set search_path = public
as $$
begin
    if not public._drive_secreto_ok(p_secret) then
        raise exception 'Secreto inválido';
    end if;
    return (select coalesce(jsonb_agg(jsonb_build_object(
                'id', t.id, 'titulo', t.titulo, 'artista_original', t.artista_original,
                'remixer', t.remixer, 'archivo_md5', t.archivo_md5)), '[]'::jsonb)
            from public.tracks t where t.estado = 'activo');
end;
$$;
revoke all on function public.drive_subida_catalogo(text) from public;
grant execute on function public.drive_subida_catalogo(text) to anon;

-- Publica un tema ya nivelado y subido a R2. Siempre a nombre del admin
-- que configuró la subida automática.
create or replace function public.drive_subida_insertar_track(p_secret text, p_fila jsonb)
returns uuid
language plpgsql
security definer set search_path = public
as $$
declare
    v_admin uuid;
    v_id uuid;
begin
    if not public._drive_secreto_ok(p_secret) then
        raise exception 'Secreto inválido';
    end if;
    select admin_id into v_admin from public.drive_subida_config where id = 1;
    if v_admin is null then
        raise exception 'Subida automática sin configurar';
    end if;
    if (p_fila->>'storage_path') !~ '^tracks/[0-9a-f-]{36}\.mp3$' then
        raise exception 'Ruta de archivo inválida';
    end if;
    insert into public.tracks (
        titulo, artista_original, remixer, genero_id, bpm, key_armonica, tags,
        storage_path, duracion_seg, tamano_mb, subido_por, audio_fingerprint, peaks,
        loudness_lufs, archivo_md5
    ) values (
        p_fila->>'titulo',
        nullif(p_fila->>'artista_original', ''),
        nullif(p_fila->>'remixer', ''),
        (p_fila->>'genero_id')::uuid,
        (p_fila->>'bpm')::numeric,
        p_fila->>'key_armonica',
        '{}',
        p_fila->>'storage_path',
        (p_fila->>'duracion_seg')::int,
        (p_fila->>'tamano_mb')::numeric,
        v_admin,
        p_fila->>'audio_fingerprint',
        case when jsonb_typeof(p_fila->'peaks') = 'array'
             then array(select x.e::real from jsonb_array_elements_text(p_fila->'peaks') with ordinality x(e, n) order by x.n) end,
        (p_fila->>'loudness_lufs')::numeric,
        p_fila->>'archivo_md5'
    ) returning id into v_id;
    return v_id;
end;
$$;
revoke all on function public.drive_subida_insertar_track(text, jsonb) from public;
grant execute on function public.drive_subida_insertar_track(text, jsonb) to anon;

create or replace function public.drive_subida_portada(p_secret text, p_track_id uuid, p_key text)
returns void
language plpgsql
security definer set search_path = public
as $$
begin
    if not public._drive_secreto_ok(p_secret) then
        raise exception 'Secreto inválido';
    end if;
    update public.tracks set portada_url = p_key where id = p_track_id;
end;
$$;
revoke all on function public.drive_subida_portada(text, uuid, text) from public;
grant execute on function public.drive_subida_portada(text, uuid, text) to anon;

create or replace function public.drive_subida_registrar(
    p_secret text, p_archivo text, p_drive_id text, p_genero text, p_resultado text, p_motivo text, p_track_id uuid
)
returns void
language plpgsql
security definer set search_path = public
as $$
begin
    if not public._drive_secreto_ok(p_secret) then
        raise exception 'Secreto inválido';
    end if;
    insert into public.drive_subida_log (archivo, drive_id, genero, resultado, motivo, track_id)
        values (left(p_archivo, 300), p_drive_id, left(p_genero, 100), p_resultado, left(p_motivo, 500), p_track_id);
    -- Se guardan los últimos 1000 movimientos, nada más.
    delete from public.drive_subida_log
        where id < (select min(id) from (select id from public.drive_subida_log order by id desc limit 1000) x);
end;
$$;
revoke all on function public.drive_subida_registrar(text, text, text, text, text, text, uuid) from public;
grant execute on function public.drive_subida_registrar(text, text, text, text, text, text, uuid) to anon;

create or replace function public.drive_subida_terminar(p_secret text, p_resumen text, p_cuenta text)
returns void
language plpgsql
security definer set search_path = public
as $$
begin
    if not public._drive_secreto_ok(p_secret) then
        raise exception 'Secreto inválido';
    end if;
    update public.drive_subida_config
        set corriendo_desde = null, ultimo_resumen = left(p_resumen, 1000), actualizado = now()
        where id = 1;
end;
$$;
revoke all on function public.drive_subida_terminar(text, text, text) from public;
grant execute on function public.drive_subida_terminar(text, text, text) to anon;

-- ---------- Admin ----------

create or replace function public.drive_subida_ver()
returns jsonb
language plpgsql
stable
security definer set search_path = public
as $$
declare
    c public.drive_subida_config;
begin
    if not public.es_admin() then
        raise exception 'Solo para admins.';
    end if;
    select * into c from public.drive_subida_config where id = 1;
    return jsonb_build_object(
        'carpeta_id', c.carpeta_id,
        'activo', c.activo,
        'cuenta_servicio', c.cuenta_servicio,
        'tiene_credencial', exists (select 1 from vault.secrets where name = 'drive_cuenta_servicio'),
        'ultima_revision', c.ultima_revision,
        'pedido_revision', c.pedido_revision,
        'corriendo_desde', c.corriendo_desde,
        'ultimo_resumen', c.ultimo_resumen,
        'log', (select coalesce(jsonb_agg(to_jsonb(l) order by l.id desc), '[]'::jsonb)
                from (select id, fecha, archivo, genero, resultado, motivo, track_id
                      from public.drive_subida_log order by id desc limit 200) l)
    );
end;
$$;
revoke all on function public.drive_subida_ver() from public, anon;
grant execute on function public.drive_subida_ver() to authenticated;

-- Guarda el archivo JSON de la cuenta de servicio de Google en Vault.
create or replace function public.drive_subida_guardar_credencial(p_json text)
returns text
language plpgsql
security definer set search_path = public
as $$
declare
    v jsonb;
    v_id uuid;
begin
    if not public.es_admin() then
        raise exception 'Solo un admin puede cargar la credencial.';
    end if;
    begin
        v := p_json::jsonb;
    exception when others then
        raise exception 'El archivo no es un JSON válido.';
    end;
    if v->>'type' is distinct from 'service_account' or v->>'client_email' is null or v->>'private_key' is null then
        raise exception 'Ese archivo no es la clave JSON de una cuenta de servicio de Google.';
    end if;
    select id into v_id from vault.secrets where name = 'drive_cuenta_servicio';
    if v_id is null then
        perform vault.create_secret(p_json, 'drive_cuenta_servicio', 'Clave JSON de la cuenta de servicio de Google (subida desde Drive)');
    else
        perform vault.update_secret(v_id, p_json);
    end if;
    update public.drive_subida_config
        set cuenta_servicio = v->>'client_email', admin_id = coalesce(admin_id, auth.uid()), actualizado = now()
        where id = 1;
    return v->>'client_email';
end;
$$;
revoke all on function public.drive_subida_guardar_credencial(text) from public, anon;
grant execute on function public.drive_subida_guardar_credencial(text) to authenticated;

create or replace function public.drive_subida_configurar(p_carpeta_id text, p_activo boolean)
returns void
language plpgsql
security definer set search_path = public
as $$
begin
    if not public.es_admin() then
        raise exception 'Solo un admin puede configurar la subida automática.';
    end if;
    update public.drive_subida_config
        set carpeta_id = coalesce(nullif(trim(p_carpeta_id), ''), carpeta_id),
            activo = p_activo, admin_id = auth.uid(), actualizado = now()
        where id = 1;
end;
$$;
revoke all on function public.drive_subida_configurar(text, boolean) from public, anon;
grant execute on function public.drive_subida_configurar(text, boolean) to authenticated;

create or replace function public.drive_subida_revisar_ahora()
returns void
language plpgsql
security definer set search_path = public
as $$
begin
    if not public.es_admin() then
        raise exception 'Solo para admins.';
    end if;
    update public.drive_subida_config set pedido_revision = now(), actualizado = now() where id = 1;
end;
$$;
revoke all on function public.drive_subida_revisar_ahora() from public, anon;
grant execute on function public.drive_subida_revisar_ahora() to authenticated;

-- ---------- Job ----------
-- Cada minuto mira si toca revisar (pasó 1 hora o Edgar tocó "Revisar
-- ahora"); si no toca, no hace nada. Si el backend ya está revisando,
-- responde "ya_corriendo" y no arranca otra.
select cron.unschedule(jobid) from cron.job where jobname = 'drive_subida';
select cron.schedule(
    'drive_subida',
    '* * * * *',
    $job$
    select net.http_post(
        url := 'https://clubpack-api.onrender.com/webhooks/drive-revisar',
        headers := jsonb_build_object(
            'Content-Type', 'application/json',
            'x-webhook-secret', (select decrypted_secret from vault.decrypted_secrets where name = 'drive_subida_secret')
        ),
        body := '{}'::jsonb,
        timeout_milliseconds := 60000
    )
    where exists (
        select 1 from public.drive_subida_config c
        where c.activo and c.carpeta_id is not null and c.admin_id is not null
          and exists (select 1 from vault.secrets where name = 'drive_cuenta_servicio')
          and (c.pedido_revision is not null or c.ultima_revision is null or c.ultima_revision < now() - interval '1 hour')
    );
    $job$
);
