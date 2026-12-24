-- 033: URLs para escuchar de varios temas en un solo pedido (24/12/2026,
-- Edgar: tras sql/032 "casi no se nota la mejoría").
--
-- En los logs, entre que el celu pide la URL de un tema y el reproductor
-- arranca pasan ~0,7-1,1 s solo de ida y vuelta al servidor (Render, en
-- EE.UU., con CPU mínima). La web ahora pide de antemano, en UN pedido, las
-- URLs de los temas que hay en pantalla (POST /tracks/urls-escucha); al
-- tocar uno ya la tiene y solo trae la onda (peaks) directo de la base.
--
-- Mismo permiso que puede_escuchar_track: acceso activo, o el tema está en
-- la muestra gratuita de Cachengue. Los que no se pueden escuchar (o no
-- existen / RLS no los deja ver) simplemente no vuelven. security invoker:
-- la fila se lee con RLS como el usuario.

create or replace function public.datos_escucha_tracks(p_ids uuid[])
returns jsonb
language sql
stable
security invoker
set search_path = public
as $$
    with acceso as (select public.tiene_acceso_activo() as activo)
    select coalesce(jsonb_agg(jsonb_build_object(
               'id', t.id,
               'titulo', t.titulo,
               'artista_original', t.artista_original,
               'remixer', t.remixer,
               'storage_path', t.storage_path,
               'duracion_seg', t.duracion_seg
           )), '[]'::jsonb)
      from public.tracks t, acceso
     where t.id = any(p_ids[1:60])
       and (acceso.activo
            or t.id in (select m.track_id from public.obtener_muestra_gratis_cachengue() m));
$$;

comment on function public.datos_escucha_tracks is
    'Para precargar URLs de escucha: datos mínimos (sin peaks) de los temas pedidos que este usuario puede escuchar.';

revoke execute on function public.datos_escucha_tracks(uuid[]) from public, anon;
grant execute on function public.datos_escucha_tracks(uuid[]) to authenticated;
