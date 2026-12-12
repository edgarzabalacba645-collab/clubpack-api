-- 025: mantener despierto el backend de Render (plan gratis)
--
-- Render (plan gratis) duerme el backend tras 15 minutos sin tráfico y
-- tarda unos 30-50 segundos en volver a arrancar; mientras tanto no se
-- puede dar play (la URL firmada del tema la genera el backend). Este job
-- le pega a /health cada 10 minutos, así no llega a dormirse.
--
-- Activo TODO EL DÍA (12/12/2026, pedido de Edgar). Un servicio despierto
-- 24 h usa unas 720-744 h por mes, apenas por debajo de las 750 h gratis
-- de Render. Esas 750 h las comparten TODOS los servicios gratis de la
-- cuenta: si hay otro servicio gratis en Render, pasar al horario de
-- 07:00 a 02:59 de Buenos Aires con este schedule (pg_cron usa UTC):
--   select cron.alter_job((select jobid from cron.job where jobname = 'mantener_backend_despierto'),
--                         schedule := '*/10 0-5,10-23 * * *');

-- Para sacarlo: select cron.unschedule('mantener_backend_despierto');

create extension if not exists pg_cron;

select cron.unschedule(jobid)
from cron.job
where jobname = 'mantener_backend_despierto';

select cron.schedule(
    'mantener_backend_despierto',
    '*/10 * * * *',
    $$ select net.http_get(url := 'https://clubpack-api.onrender.com/health', timeout_milliseconds := 60000) $$
);
