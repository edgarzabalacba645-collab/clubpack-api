-- 031: volver a medir los cuartetos que quedaron con BPM fuera de su rango
-- (23/12/2026, Edgar: "Hay algunos cuartetos que van de 130 a 160 bpm y
-- se calculó 109").
--
-- El medidor lee 2/3 del tempo real en el cuarteto por el acento 3+3+2
-- (150 → 100), o la mitad (158 → 79). app/audio.py ahora busca el tempo
-- del cuarteto solo entre 120 y 180 (como el "BPM Range" de Serato).
--
-- Reusa el recalculado de sql/030 con una "vuelta" nueva:
--  - bpm_recalculo_estado.desde marca el inicio de la vuelta; un tema ya
--    medido antes de esa hora vuelve a entrar.
--  - genero_like / bpm_min / bpm_max limitan qué temas entran.
--  - bpm_recalculo.bpm_anterior NO se pisa: sigue siendo el BPM de antes
--    del 23/12/2026 (el de la primera vuelta). Los temas que no estaban
--    (subidos después) se anotan con su BPM actual.
--  - siguiente devuelve también el nombre del género, que el backend usa
--    para el rango.
--
-- Empezar la vuelta de cuartetos fuera de rango (2 horas de ventana):
--   update public.bpm_recalculo_estado set desde = now(), hasta = now() + interval '2 hours',
--     genero_like = 'cuarteto', bpm_min = 120, bpm_max = 180,
--     hechos = 0, cambiados = 0, fallados = 0 where id = 1;
-- Frenar: update public.bpm_recalculo_estado set hasta = now() where id = 1;

alter table public.bpm_recalculo_estado
    add column if not exists desde timestamptz,
    add column if not exists genero_like text,
    add column if not exists bpm_min numeric,
    add column if not exists bpm_max numeric;

drop function if exists public.bpm_recalculo_siguiente(text);
create or replace function public.bpm_recalculo_siguiente(p_secret text)
returns table (id uuid, storage_path text, genero text)
language plpgsql
security definer set search_path = public
as $$
declare
    e public.bpm_recalculo_estado;
begin
    if not public._nivelado_auto_secreto_ok(p_secret) then
        raise exception 'Secreto inválido';
    end if;
    select * into e from public.bpm_recalculo_estado where bpm_recalculo_estado.id = 1;
    if e.hasta is null or now() >= e.hasta then
        return;
    end if;
    return query
        select t.id, t.storage_path, g.nombre::text
        from public.tracks t
        left join public.generos g on g.id = t.genero_id
        where t.estado = 'activo'
          and coalesce(t.duracion_seg, 0) <= 1200
          and (e.genero_like is null or g.nombre ilike '%' || e.genero_like || '%')
          and (e.bpm_min is null or e.bpm_max is null or t.bpm is null
               or t.bpm < e.bpm_min or t.bpm > e.bpm_max)
          and not exists (
              select 1 from public.bpm_recalculo r
              where r.track_id = t.id and (e.desde is null or r.fecha >= e.desde)
          )
        order by t.fecha_subida, t.id
        limit 1;
end;
$$;
revoke all on function public.bpm_recalculo_siguiente(text) from public;
grant execute on function public.bpm_recalculo_siguiente(text) to anon;
