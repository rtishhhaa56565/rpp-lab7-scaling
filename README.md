# ЛР7 «Масштабирование ПО» – сервис, балансировщик нагрузки, PostgreSQL, Docker

НГТУ, ФБ, ФБИ-32, Арышева А.Ю. Дисциплина «Разработка программных приложений».

## Структура

| Путь | Что это |
|---|---|
| service/app.py | Flask-сервис: /health, /process, POST и GET /visits, фоновая задача с pg_try_advisory_xact_lock |
| service/Dockerfile, requirements.txt | образ сервиса (python:3.12-slim) |
| balancer/app.py | балансировщик: Round Robin, health check каждые 5 с, /instances, проксирование |
| balancer/Dockerfile, requirements.txt | образ балансировщика |
| db/init.sql | таблицы counters и job_runs |
| docker-compose.base.yml | раздел I: только PostgreSQL 16 (для локального запуска сервисов) |
| docker-compose.yml | раздел VI: postgres + service-1..3 + balancer, наружу только порт 8000 |
| scripts/verify_all.py | автоматическая проверка разделов III–V |

## Переменные окружения сервиса

INSTANCE_ID, PORT, STORAGE_MODE (memory | postgres), DATABASE_URL, ENABLE_JOB (1/0),
JOB_LOCK_KEY (7001), JOB_INTERVAL_SEC (10). Балансировщик: PORT, INSTANCES (host:port,...),
HEALTH_INTERVAL_SEC (5), HEALTH_TIMEOUT_SEC (1).

## Локальный запуск (разделы II–V)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r service/requirements.txt -r balancer/requirements.txt

# Раздел I: PostgreSQL в Docker
docker compose -f docker-compose.base.yml up -d --wait

# Раздел II: три экземпляра (в отдельных терминалах)
INSTANCE_ID=service-1 PORT=5001 STORAGE_MODE=memory python service/app.py
INSTANCE_ID=service-2 PORT=5002 STORAGE_MODE=memory python service/app.py
INSTANCE_ID=service-3 PORT=5003 STORAGE_MODE=memory python service/app.py
# для разделов IV.2–V: STORAGE_MODE=postgres (по умолчанию), ENABLE_JOB=1

# Раздел III: балансировщик
INSTANCES=localhost:5001,localhost:5002,localhost:5003 python balancer/app.py

curl localhost:8000/process
curl localhost:8000/instances
curl -X POST localhost:8000/instances -H 'Content-Type: application/json' -d '{"host":"localhost","port":5003}'
curl -X DELETE localhost:8000/instances/localhost:5003
curl -X POST localhost:8000/visits ; curl localhost:8000/visits
```

Все проверки разом (скрипт сам запускает 3 экземпляра и балансировщик, ~5 минут):

```bash
python scripts/verify_all.py --mode local
```

## Запуск в Docker (раздел VI)

```bash
docker compose -f docker-compose.base.yml down   # если базовый этап ещё запущен
docker compose up -d --build
docker compose ps                     # 5 контейнеров, порт опубликован только у balancer
curl localhost:8000/process
python scripts/verify_all.py --mode docker       # проверки III–V в контейнерах
docker compose exec postgres psql -U lab7 -d lab7 -c "SELECT * FROM job_runs ORDER BY slot;"
docker compose logs -f service-1                 # лог фоновой задачи
docker compose down -v                           # остановить и удалить данные
```

Если порт 8000 занят: HOST_PORT=8080 docker compose up -d --build и BASE_URL=http://localhost:8080.
