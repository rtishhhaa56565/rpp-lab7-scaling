-- Инициализация БД. Выполняется контейнером postgres один раз при первом запуске
-- (файлы из /docker-entrypoint-initdb.d/ запускаются только для пустого тома данных).

-- Раздел IV: общий счётчик посещений. Состояние хранится здесь, а не в памяти сервиса,
-- поэтому все экземпляры видят одно значение.
CREATE TABLE IF NOT EXISTS counters (
    name  TEXT PRIMARY KEY,
    value INTEGER NOT NULL DEFAULT 0
);
INSERT INTO counters (name, value) VALUES ('visits', 0)
    ON CONFLICT (name) DO NOTHING;

-- Раздел V: журнал запусков периодической задачи.
-- slot – начало 10-секундного интервала (int(time.time()) // 10 * 10).
-- PRIMARY KEY по slot гарантирует на уровне БД: не больше одной записи на интервал.
CREATE TABLE IF NOT EXISTS job_runs (
    slot        BIGINT PRIMARY KEY,
    instance_id TEXT NOT NULL,
    started_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
