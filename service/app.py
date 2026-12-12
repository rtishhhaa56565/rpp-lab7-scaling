"""
Сервис ЛР7 «Масштабирование ПО» – простое Flask-приложение, которое запускается
в нескольких одинаковых экземплярах за балансировщиком нагрузки.

Что умеет:
  GET  /health   – «я жив» для балансировщика (health check);
  GET  /process  – показывает, какой экземпляр обработал запрос;
  POST /visits   – увеличивает счётчик посещений на 1;
  GET  /visits   – возвращает текущее значение счётчика.

Все настройки берутся из переменных окружения, а не из кода. Поэтому один и тот же
код (и один Docker-образ) запускается как service-1, service-2, service-3 –
отличаются только переменные INSTANCE_ID и PORT.
"""
import logging
import os
import threading
import time

from flask import Flask, jsonify

# ---------------------------------------------------------------------------
# 1. Настройки из переменных окружения
# ---------------------------------------------------------------------------
INSTANCE_ID = os.getenv("INSTANCE_ID", "service-1")     # имя экземпляра в ответах и логах
PORT = int(os.getenv("PORT", "5000"))                    # порт, на котором слушает экземпляр
# memory   – счётчик в переменной процесса (этап II–IV.1, демонстрация проблемы stateful);
# postgres – счётчик в общей БД (этап IV.2–VI, сервис становится stateless).
STORAGE_MODE = os.getenv("STORAGE_MODE", "postgres")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://lab7:lab7@localhost:5432/lab7")
ENABLE_JOB = os.getenv("ENABLE_JOB", "1") == "1"         # включить фоновую задачу (раздел V)
JOB_LOCK_KEY = int(os.getenv("JOB_LOCK_KEY", "7001"))    # номер advisory-блокировки задачи
JOB_INTERVAL_SEC = int(os.getenv("JOB_INTERVAL_SEC", "10"))
JOB_WORK_SEC = float(os.getenv("JOB_WORK_SEC", "1"))     # сколько «работает» задача (имитация)

logging.basicConfig(level=logging.INFO,
                    format=f"%(asctime)s [{INSTANCE_ID}] %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("service")
# Встроенный лог Flask о каждом запросе отключаем, чтобы в логе были видны сообщения задачи.
logging.getLogger("werkzeug").setLevel(logging.WARNING)

app = Flask(__name__)


# ---------------------------------------------------------------------------
# 2. Хранилище счётчика: два варианта с одинаковым интерфейсом
# ---------------------------------------------------------------------------
class MemoryCounter:
    """Счётчик в памяти процесса (stateful-вариант).

    У каждого экземпляра своя копия переменной, поэтому при 3 экземплярах
    за балансировщиком каждый видит только «свою» треть запросов.
    Lock нужен, потому что Flask обрабатывает запросы в нескольких потоках,
    а операция value += 1 не атомарна (чтение + сложение + запись).
    """

    def __init__(self):
        self._value = 0
        self._lock = threading.Lock()

    def increment(self) -> int:
        with self._lock:
            self._value += 1
            return self._value

    def get(self) -> int:
        with self._lock:
            return self._value


class PostgresCounter:
    """Счётчик в PostgreSQL (stateless-вариант).

    Состояние хранится вне процесса – в общей базе, поэтому все экземпляры
    видят одно значение, и оно переживает перезапуск сервиса.
    """

    def __init__(self, pool):
        self._pool = pool

    def increment(self) -> int:
        # Увеличение ОДНИМ SQL-запросом: база сама блокирует строку на время UPDATE,
        # поэтому два параллельных запроса с разных экземпляров не «потеряют» прибавку.
        # Вариант «SELECT value → +1 в Python → UPDATE» дал бы гонку данных.
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute("UPDATE counters SET value = value + 1 "
                        "WHERE name = 'visits' RETURNING value")
            return cur.fetchone()[0]

    def get(self) -> int:
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT value FROM counters WHERE name = 'visits'")
            row = cur.fetchone()
            return row[0] if row else 0


class Pool:
    """Небольшой пул соединений с PostgreSQL.

    Открывать новое соединение на каждый запрос дорого, поэтому соединения
    переиспользуются. connection() – контекстный менеджер: при успехе делает
    COMMIT, при ошибке ROLLBACK и всегда возвращает соединение в пул.
    """

    def __init__(self, dsn):
        from psycopg2.pool import ThreadedConnectionPool  # импорт только для режима postgres
        self._pool = ThreadedConnectionPool(1, 10, dsn)

    class _Conn:
        def __init__(self, pool):
            self.pool = pool

        def __enter__(self):
            self.conn = self.pool._pool.getconn()
            return self.conn

        def __exit__(self, exc_type, exc, tb):
            if exc_type is None:
                self.conn.commit()
            else:
                self.conn.rollback()
            # Если соединение сломалось (например, БД перезапускалась) – выбрасываем его.
            self.pool._pool.putconn(self.conn, close=bool(self.conn.closed))
            return False

    def connection(self):
        return Pool._Conn(self)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS counters (
    name  TEXT PRIMARY KEY,
    value INTEGER NOT NULL DEFAULT 0
);
INSERT INTO counters (name, value) VALUES ('visits', 0) ON CONFLICT (name) DO NOTHING;
CREATE TABLE IF NOT EXISTS job_runs (
    slot        BIGINT PRIMARY KEY,
    instance_id TEXT NOT NULL,
    started_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


def connect_with_retry(dsn, attempts=30):
    """Подключиться к БД, подождав, пока она поднимется (важно при старте в Docker)."""
    for i in range(attempts):
        try:
            pool = Pool(dsn)
            with pool.connection() as conn, conn.cursor() as cur:
                cur.execute(SCHEMA_SQL)  # страховка: таблицы есть, даже если init.sql не выполнялся
            return pool
        except Exception as exc:  # noqa: BLE001 – при старте ждём любую ошибку подключения
            log.info("БД недоступна (%s), повтор через 1 с", exc.__class__.__name__)
            time.sleep(1)
    raise RuntimeError("Не удалось подключиться к PostgreSQL")


pool = None
if STORAGE_MODE == "postgres":
    pool = connect_with_retry(DATABASE_URL)
    counter = PostgresCounter(pool)
else:
    counter = MemoryCounter()


# ---------------------------------------------------------------------------
# 3. HTTP-эндпоинты
# ---------------------------------------------------------------------------
@app.get("/health")
def health():
    # Балансировщик раз в 5 секунд вызывает этот адрес: ответ 200 = экземпляр жив.
    return jsonify(status="ok", instance_id=INSTANCE_ID), 200


@app.get("/process")
def process():
    # Возвращаем имя экземпляра, чтобы было видно, как балансировщик чередует экземпляры.
    return jsonify(instance_id=INSTANCE_ID)


@app.post("/visits")
def add_visit():
    return jsonify(visits=counter.increment(), instance_id=INSTANCE_ID)


@app.get("/visits")
def get_visits():
    return jsonify(visits=counter.get(), instance_id=INSTANCE_ID, storage=STORAGE_MODE)


# ---------------------------------------------------------------------------
# 4. Периодическая задача, которую выполняет ровно один экземпляр (раздел V)
# ---------------------------------------------------------------------------
def run_job_once():
    """Одна попытка запуска задачи для текущего 10-секундного интервала.

    Все шаги идут в ОДНОЙ транзакции:
      1) pg_try_advisory_xact_lock(7001) – пробуем взять блокировку без ожидания.
         Её держит только одна транзакция во всём кластере, поэтому одновременно
         задачу выполняет только один экземпляр. «xact» – блокировка снимается
         автоматически в конце транзакции (даже если процесс упал), её не нужно
         освобождать вручную.
      2) Проверяем job_runs: вдруг задачу этого интервала уже выполнил другой
         экземпляр чуть раньше (таймеры экземпляров сдвинуты друг относительно друга).
      3) Выполняем задачу и записываем (slot, instance_id).
    """
    slot = int(time.time()) // JOB_INTERVAL_SEC * JOB_INTERVAL_SEC  # начало интервала, напр. ...120, ...130
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_xact_lock(%s)", (JOB_LOCK_KEY,))
        if not cur.fetchone()[0]:
            log.info("slot %s: блокировка занята другим экземпляром – пропуск", slot)
            return  # выход из with = COMMIT пустой транзакции
        cur.execute("SELECT instance_id FROM job_runs WHERE slot = %s", (slot,))
        done = cur.fetchone()
        if done:
            log.info("slot %s: уже выполнено экземпляром %s – пропуск", slot, done[0])
            return
        log.info("slot %s: выполняю задачу", slot)
        time.sleep(JOB_WORK_SEC)  # имитация полезной работы (отчёт, рассылка и т.п.)
        cur.execute("INSERT INTO job_runs (slot, instance_id, started_at) VALUES (%s, %s, NOW())",
                    (slot, INSTANCE_ID))
        log.info("slot %s: задача выполнена и записана в job_runs", slot)


def job_loop():
    """Бесконечный цикл в фоновом потоке: попытка запуска каждые JOB_INTERVAL_SEC секунд."""
    while True:
        try:
            run_job_once()
        except Exception as exc:  # noqa: BLE001 – ошибка БД не должна убить поток навсегда
            log.warning("ошибка фоновой задачи: %s", exc)
        time.sleep(JOB_INTERVAL_SEC)


if __name__ == "__main__":
    if ENABLE_JOB and STORAGE_MODE == "postgres":
        # daemon=True – поток не мешает процессу завершиться при остановке сервиса.
        threading.Thread(target=job_loop, name="job", daemon=True).start()
    log.info("старт: порт %s, хранилище %s, задача %s", PORT, STORAGE_MODE,
             "вкл" if ENABLE_JOB and STORAGE_MODE == "postgres" else "выкл")
    # host 0.0.0.0 – чтобы экземпляр был доступен из других контейнеров Docker;
    # threaded=True – несколько запросов обрабатываются параллельно.
    app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False, threaded=True)
