-- ============================================================
-- 024 — Seguridad: secreto de menciones nuevo + rutas de archivos
-- (12/12/2026)
--
-- Correr ENTERO, una sola vez, en Supabase > SQL Editor.
--
-- 1. Cambia el secreto "mencion_webhook_secret" de Vault por uno nuevo
--    al azar (el anterior quedó publicado en el repo). El valor nuevo
--    se genera ACÁ adentro y nunca sale de la base: el backend ya no lo
--    tiene en Render, lo valida llamando a verificar_secreto_mencion().
-- 2. El chat solo acepta audios propios del chat (chat-audios/...),
--    nunca la ruta de un tema del catálogo.
-- 3. Un usuario que no es admin no puede cambiar el archivo de un tema
--    (storage_path) ni apuntar la portada a otra cosa que la suya, ni
--    crear un tema nuevo que reuse el archivo de otro.
-- ============================================================

-- 1. SECRETO NUEVO + validación desde el backend -------------------------
do $$
declare
    v_id uuid;
begin
    select id into v_id from vault.secrets where name = 'mencion_webhook_secret';
    if v_id is null then
        perform vault.create_secret(
            encode(extensions.gen_random_bytes(32), 'hex'),
            'mencion_webhook_secret',
            'Secreto compartido con /webhooks/mencion-chat (se valida con verificar_secreto_mencion)'
        );
    else
        perform vault.update_secret(v_id, encode(extensions.gen_random_bytes(32), 'hex'));
    end if;
end $$;

create or replace function public.verificar_secreto_mencion(p_secret text)
returns boolean
language plpgsql
stable
security definer set search_path = public, extensions
as $$
declare
    v_secreto text;
begin
    select decrypted_secret into v_secreto
        from vault.decrypted_secrets where name = 'mencion_webhook_secret';
    return v_secreto is not null and p_secret is not null and p_secret = v_secreto;
end;
$$;

revoke all on function public.verificar_secreto_mencion(text) from public;
grant execute on function public.verificar_secreto_mencion(text) to anon;


-- 2. CHAT: solo audios del propio chat ------------------------------------
-- NOT VALID: no revisa los mensajes viejos, solo los nuevos y los que se editen.
alter table public.mensajes_chat drop constraint if exists mensajes_chat_audio_solo_chat;
alter table public.mensajes_chat
    add constraint mensajes_chat_audio_solo_chat
    check (
        audio_storage_path is null
        or audio_storage_path ~ '^chat-audios/[0-9a-f-]{36}\.(mp3|wav|flac)$'
    ) not valid;


-- 3. TRACKS: archivo y portada protegidos para quien no es admin ----------
create or replace function public.proteger_archivos_track()
returns trigger
language plpgsql
security definer set search_path = public
as $$
begin
    if public.es_admin() then
        return new;
    end if;

    if tg_op = 'UPDATE' then
        if new.storage_path is distinct from old.storage_path then
            raise exception 'Solo un admin puede cambiar el archivo de un tema.';
        end if;
    else
        if exists (select 1 from public.tracks t where t.storage_path = new.storage_path) then
            raise exception 'Ese archivo ya pertenece a otro tema.';
        end if;
    end if;

    if new.portada_url is not null
       and new.portada_url is distinct from (case when tg_op = 'UPDATE' then old.portada_url end)
       and new.portada_url !~ ('^portadas/' || new.id::text || '\.[a-z0-9]{2,5}$') then
        raise exception 'Ruta de portada inválida.';
    end if;

    return new;
end;
$$;

drop trigger if exists proteger_archivos_track on public.tracks;
create trigger proteger_archivos_track
    before insert or update on public.tracks
    for each row execute function public.proteger_archivos_track();

-- Listo. Para comprobar que quedó todo:
-- select public.verificar_secreto_mencion('cualquier-cosa');  -- tiene que dar false
