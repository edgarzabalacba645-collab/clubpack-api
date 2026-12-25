-- 036: lista privada que se abre con el enlace de Compartir, como en
-- Spotify (pedido de Edgar, 25/12/2026).
--
-- Una lista privada no aparece en Listas para los demás, pero quien
-- recibe el enlace de Compartir (con su cuenta de PLAYLIST) sí la puede
-- abrir. Lo sigue controlando la base:
--   - playlists.codigo_compartir: código propio de cada lista, va en el
--     enlace (?lista=<id>&c=<código>). Sin el código no se entra.
--   - abrir_lista_compartida(id, código): si el código es el de esa
--     lista, anota a quien abrió el enlace en playlists_compartidas.
--   - La policy de select de playlists suma "o la abrió con el enlace".
--     Los temas (playlist_tracks) siguen la lista (ver 035).
-- Quien la abrió por enlace la ve en sus Listas (puede quitarla de ahí
-- con el tacho: borra solo su fila de playlists_compartidas). No puede
-- editarla: renombrar, borrar, cambiar temas sigue siendo del dueño.

alter table public.playlists
  add column if not exists codigo_compartir uuid not null default gen_random_uuid();

create table if not exists public.playlists_compartidas (
  playlist_id uuid not null references public.playlists(id) on delete cascade,
  usuario_id uuid not null references auth.users(id) on delete cascade,
  fecha timestamptz not null default now(),
  primary key (playlist_id, usuario_id)
);
create index if not exists playlists_compartidas_usuario_idx on public.playlists_compartidas(usuario_id);

alter table public.playlists_compartidas enable row level security;

drop policy if exists ver_mis_listas_compartidas on public.playlists_compartidas;
create policy ver_mis_listas_compartidas on public.playlists_compartidas
  for select using (usuario_id = auth.uid() or es_admin());

drop policy if exists quitar_mis_listas_compartidas on public.playlists_compartidas;
create policy quitar_mis_listas_compartidas on public.playlists_compartidas
  for delete using (usuario_id = auth.uid());
-- Sin policy de insert: solo se entra por abrir_lista_compartida().

create or replace function public.abrir_lista_compartida(p_playlist_id uuid, p_codigo uuid)
returns boolean
language plpgsql
security definer
set search_path = public
as $$
begin
  if auth.uid() is null then
    return false;
  end if;
  if not exists (
    select 1 from public.playlists where id = p_playlist_id and codigo_compartir = p_codigo
  ) then
    return false;
  end if;
  insert into public.playlists_compartidas (playlist_id, usuario_id)
  values (p_playlist_id, auth.uid())
  on conflict do nothing;
  return true;
end;
$$;

revoke all on function public.abrir_lista_compartida(uuid, uuid) from public, anon;
grant execute on function public.abrir_lista_compartida(uuid, uuid) to authenticated;

drop policy if exists ver_playlists_con_acceso on public.playlists;
create policy ver_playlists_con_acceso on public.playlists
  for select using (
    tiene_acceso_activo()
    and (
      es_publica
      or creado_por = auth.uid()
      or es_admin()
      or exists (
        select 1 from public.playlists_compartidas c
        where c.playlist_id = playlists.id and c.usuario_id = auth.uid()
      )
    )
  );
