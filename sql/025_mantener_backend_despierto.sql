-- 025: mantener despierto el backend de Render (plan gratis)
--
-- Render (plan gratis) duerme el backend tras 15 minutos sin tráfico y
-- tarda unos 30-50 segundos en volver a arrancar; mientras tanto no se
-- puede dar play (la URL firmada del tema la genera el backend). Este job
-- le pega a /health cada 10 minutos, así no llega a dormirse.
--
-- Solo de 07:00 a 02:59 hora de Buenos Aires (las horas con escuchas):
-- 20 h por día, unas 620 h por mes, dentro de las 750 h gratis por mes de
-- Render (las comparten TODOS los servicios gratis de la cuenta; si se
-- pasan, Render suspende los servicios gratis hasta fin de mes). Fuera de
-- esa franja sigue el despertar al abrir la app (usarDespertarBackend).
--
-- pg_cron corre en UTC: 10-23 y 0-5 UTC = 07:00-02:59 en Buenos Aires.
--
-- Para sacarlo: select cron.unschedule('mantener_backend_despierto');

create extension if not exists pg_cron;

select cron.unschedule(jobid)
from cron.job
where jobname = 'mantener_backend_despierto';

select cron.schedule(
    'mantener_backend_despierto',
    '*/10 0-5,10-23 * * *',
    $$ select net.http_get(url := 'https://clubpack-api.onrender.com/health', timeout_milliseconds := 60000) $$
);
