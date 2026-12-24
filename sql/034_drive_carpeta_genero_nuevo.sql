-- 24/12/2026: cuando se agrega un género o se le cambia el nombre en
-- PLAYLIST, se pide una revisión de la subida desde Drive (corre al
-- minuto, por el cron 'drive_subida'), y esa revisión crea o renombra la
-- carpeta "PLAYLIST - <Género>" (ver app/drive_subida.py,
-- _ordenar_carpetas_de_generos). Si la subida desde Drive está pausada no
-- hace nada: la carpeta se crea en la primera revisión cuando se active.

create or replace function public._drive_pedir_revision_por_genero()
returns trigger
language plpgsql
security definer set search_path = public
as $$
begin
    if tg_op = 'INSERT' or new.nombre is distinct from old.nombre then
        update public.drive_subida_config
            set pedido_revision = coalesce(pedido_revision, now()), actualizado = now()
            where id = 1 and activo;
    end if;
    return new;
end;
$$;

revoke all on function public._drive_pedir_revision_por_genero() from public, anon, authenticated;

drop trigger if exists drive_carpeta_genero on public.generos;
create trigger drive_carpeta_genero
    after insert or update of nombre on public.generos
    for each row execute function public._drive_pedir_revision_por_genero();
