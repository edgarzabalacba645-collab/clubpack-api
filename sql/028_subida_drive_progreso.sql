-- 028: progreso por tanda en Admin > Subida Drive (20/12/2026, pedido de Edgar)
--
-- Por cada revisión (tanda): cuándo empezó y terminó, cuántos archivos
-- encontró, cuántos pasaron el control y van a subirse, y cuántos de esos
-- ya se procesaron (así se ve cuántos faltan). Lo escribe el backend con
-- drive_subida_progreso; Admin lo lee con drive_subida_ver, que además
-- devuelve los últimos 50 subidos.

alter table public.drive_subida_config
    add column if not exists tanda_inicio timestamptz,
    add column if not exists tanda_fin timestamptz,
    add column if not exists tanda_detectados int,
    add column if not exists tanda_a_subir int,
    add column if not exists tanda_procesados int;

create or replace function public.drive_subida_progreso(
    p_secret text, p_detectados int, p_a_subir int, p_procesados int
)
returns void
language plpgsql
security definer set search_path = public
as $$
begin
    if not public._drive_secreto_ok(p_secret) then
        raise exception 'Secreto inválido';
    end if;
    update public.drive_subida_config
        set tanda_detectados = coalesce(p_detectados, tanda_detectados),
            tanda_a_subir = coalesce(p_a_subir, tanda_a_subir),
            tanda_procesados = coalesce(p_procesados, tanda_procesados),
            actualizado = now()
        where id = 1;
end;
$$;
revoke all on function public.drive_subida_progreso(text, int, int, int) from public;
grant execute on function public.drive_subida_progreso(text, int, int, int) to anon;

-- Al empezar una revisión: tanda nueva, contadores en cero.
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
        set ultima_revision = now(), pedido_revision = null, corriendo_desde = now(), actualizado = now(),
            tanda_inicio = now(), tanda_fin = null, tanda_detectados = null, tanda_a_subir = null,
            tanda_procesados = 0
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
        set corriendo_desde = null, ultimo_resumen = left(p_resumen, 1000), actualizado = now(),
            tanda_fin = now()
        where id = 1;
end;
$$;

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
        'tanda', jsonb_build_object(
            'inicio', c.tanda_inicio,
            'fin', c.tanda_fin,
            'detectados', c.tanda_detectados,
            'a_subir', c.tanda_a_subir,
            'procesados', c.tanda_procesados,
            'conteo', (select coalesce(jsonb_object_agg(r.resultado, r.n), '{}'::jsonb)
                       from (select l.resultado, count(*) n from public.drive_subida_log l
                             where c.tanda_inicio is not null and l.fecha >= c.tanda_inicio
                             group by l.resultado) r)
        ),
        'subidos', (select coalesce(jsonb_agg(to_jsonb(s) order by s.id desc), '[]'::jsonb)
                    from (select id, fecha, archivo, genero, motivo, track_id,
                                 (c.tanda_inicio is not null and fecha >= c.tanda_inicio) as en_tanda
                          from public.drive_subida_log where resultado = 'subido'
                          order by id desc limit 50) s),
        'log', (select coalesce(jsonb_agg(to_jsonb(l) order by l.id desc), '[]'::jsonb)
                from (select id, fecha, archivo, genero, resultado, motivo, track_id
                      from public.drive_subida_log where resultado <> 'subido'
                      order by id desc limit 200) l)
    );
end;
$$;
