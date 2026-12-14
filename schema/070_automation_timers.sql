-- Несколько таймеров запуска планировщика в определённое время суток.
--
-- Раньше в automation_settings было одно daily_time. Теперь каждое время
-- запуска — строка automation_timers; is_due в режиме daily срабатывает,
-- когда момент любого включённого таймера сегодня прошёл, а тика после
-- него ещё не было (last_tick в automation_settings).
--
-- Откат: DROP TABLE public.automation_timers; (daily_time остаётся).

CREATE TABLE IF NOT EXISTS public.automation_timers (
    timer_id   SERIAL PRIMARY KEY,
    run_at     TIME NOT NULL,
    enabled    BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (run_at)
);

-- Прежнее единственное время запуска становится первым таймером.
INSERT INTO public.automation_timers (run_at)
SELECT daily_time FROM public.automation_settings
WHERE id = 1 AND daily_time IS NOT NULL
ON CONFLICT (run_at) DO NOTHING;
