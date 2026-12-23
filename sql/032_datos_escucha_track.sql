-- 032: escuchar un tema con UNA sola consulta a la base (23/12/2026, Edgar:
-- "cuando paso de un tema a otro, osea elijo yo, tarda unos 2 segundos
-- para arrancar el tema").
--
-- /tracks/{id}/download-url?registrar=false (lo que pide el reproductor)
-- hacía 3 viajes seguidos de Render a Supabase (São Paulo): validar el
-- token (auth/v1/user), leer la fila del tema y puede_escuchar_track. En
-- los logs eran ~0,6-0,9 s solo de esos viajes. Esta función junta la
-- lectura y el permiso en uno, y el token lo valida PostgREST mismo al
-- recibir la llamada (firma y vencimiento), así que el backend se ahorra
-- también auth/v1/user.
--
-- security invoker: la fila se lee con RLS como el usuario, igual que
-- antes. Devuelve {existe:false}, {existe:true, puede:false} o
-- {existe:true, puede:true, track:{...}}.

create or replace function public.datos_escucha_track(p_track_id uuid)
returns jsonb
language plpgsql
stable
security invoker
set search_path = public
as $$
declare
    t record;
begin
    select id, titulo, artista_original, remixer, bpm, storage_path, duracion_seg, peaks
      into t
      from public.tracks
     where id = p_track_id;
    if not found then
        return jsonb_build_object('existe', false);
    end if;
    if not public.puede_escuchar_track(p_track_id) then
        return jsonb_build_object('existe', true, 'puede', false);
    end if;
    return jsonb_build_object('existe', true, 'puede', true, 'track', to_jsonb(t));
end;
$$;

comment on function public.datos_escucha_track is
    'Para el reproductor: fila del tema (con RLS) + si este usuario lo puede escuchar, en una sola llamada.';

revoke execute on function public.datos_escucha_track(uuid) from public, anon;
grant execute on function public.datos_escucha_track(uuid) to authenticated;
