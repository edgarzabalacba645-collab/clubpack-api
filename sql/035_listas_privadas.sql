-- 035: listas privadas (pedido de Edgar, 25/12/2026).
--
-- Hasta acá cualquier cuenta con acceso activo veía TODAS las listas
-- (policy ver_playlists_con_acceso = tiene_acceso_activo()). Ahora cada
-- lista tiene playlists.es_publica:
--   - true  -> la ven todos los que tienen acceso activo (como siempre).
--   - false -> la ve solo quien la creó (y el Admin, ver abajo).
-- Las listas que ya existían quedan públicas (default true al agregar la
-- columna), así nadie pierde nada de lo que ya veía.
--
-- La privacidad la hace cumplir la base (RLS), no la pantalla: una lista
-- privada no sale en ningún select de otra cuenta, ni sus temas
-- (playlist_tracks), ni por un enlace compartido, ni por el ZIP del
-- backend (que consulta con el token del usuario).

alter table public.playlists
  add column if not exists es_publica boolean not null default true;

-- Listas nuevas: arrancan con el valor que elija Edgar (ver mensaje).
alter table public.playlists alter column es_publica set default true;

drop policy if exists ver_playlists_con_acceso on public.playlists;
create policy ver_playlists_con_acceso on public.playlists
  for select using (
    tiene_acceso_activo()
    and (es_publica or creado_por = auth.uid() or es_admin())
  );

-- Los temas de una lista se ven solo si la lista misma se ve (el
-- subselect sobre playlists ya pasa por la policy de arriba).
drop policy if exists ver_playlist_tracks_con_acceso on public.playlist_tracks;
create policy ver_playlist_tracks_con_acceso on public.playlist_tracks
  for select using (
    tiene_acceso_activo()
    and exists (select 1 from public.playlists p where p.id = playlist_tracks.playlist_id)
  );
