-- 25/12/2026: el servidor se reinició por memoria a mitad de una tanda de
-- Drive y no había forma de saber con qué tema ni en qué paso (sin logs de
-- Render). Ahora la tanda anota en qué tema y paso va (tanda_tema_actual);
-- si el servidor se reinicia a mitad, la próxima tanda deja en el resumen
-- dónde se cortó la anterior.

alter table public.drive_subida_config
    add column if not exists tanda_tema_actual text;

create or replace function public.drive_subida_tema_actual(p_secret text, p_texto text)
returns void
language plpgsql
security definer set search_path = public
as $$
begin
    if not public._drive_secreto_ok(p_secret) then
        raise exception 'Secreto inválido';
    end if;
    update public.drive_subida_config
        set tanda_tema_actual = left(p_texto, 500), actualizado = now()
        where id = 1;
end;
$$;
revoke all on function public.drive_subida_tema_actual(text, text) from public;
grant execute on function public.drive_subida_tema_actual(text, text) to anon;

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
            tanda_procesados = 0,
            -- La tanda anterior no terminó (el servidor se reinició a mitad):
            -- queda anotado dónde se cortó.
            ultimo_resumen = case
                when c.corriendo_desde is not null and c.tanda_tema_actual is not null then
                    left('La tanda de las ' || to_char(c.corriendo_desde at time zone 'America/Argentina/Buenos_Aires', 'DD/MM/YYYY HH24:MI')
                         || ' se cortó (el servidor se reinició) en: ' || c.tanda_tema_actual, 1000)
                else ultimo_resumen end,
            tanda_tema_actual = null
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
            tanda_fin = now(), tanda_tema_actual = null
        where id = 1;
end;
$$;
