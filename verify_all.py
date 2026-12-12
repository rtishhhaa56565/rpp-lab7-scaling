"""
Скрипт проверки ЛР7: прогоняет эксперименты разделов III–V и печатает результаты.

Режимы:
  python scripts/verify_all.py --mode local   – сам запускает 3 экземпляра сервиса и
        балансировщик как процессы Python (нужен PostgreSQL из docker-compose.base.yml);
  python scripts/verify_all.py --mode docker  – работает с уже поднятым
        docker compose up -d --build (останавливает/запускает контейнеры сам).
Можно запустить отдельные разделы: --only rr,failover,pool,memory,pg,jobs
"""
import argparse
import json
import os
import pathlib
import subprocess
import sys
import time
from collections import Counter

import requests

ROOT = pathlib.Path(__file__).resolve().parent.parent
LOGS = ROOT / "logs"
args = None
procs = {}  # локальный режим: имя экземпляра -> процесс
CUR_MODE = "postgres"  # в каком режиме хранения сейчас запущены локальные экземпляры


def say(text=""):
    print(text, flush=True)


def head(title):
    say("\n" + "=" * 72 + f"\n{title}\n" + "=" * 72)


def B(path):
    return f"{args.base_url}{path}"


# ---------------------------------------------------------------- управление экземплярами
def start_service(n, mode=None):
    """Запустить экземпляр n (1..3). Локально – процесс на порту 500n, в Docker – контейнер."""
    if args.mode == "docker":
        subprocess.run(["docker", "compose", "start", f"service-{n}"], cwd=ROOT, check=True,
                       capture_output=True)
        return
    mode = mode or CUR_MODE
    env = dict(os.environ, INSTANCE_ID=f"service-{n}", PORT=str(5000 + n), STORAGE_MODE=mode,
               DATABASE_URL=args.db, ENABLE_JOB="1" if mode == "postgres" else "0")
    LOGS.mkdir(exist_ok=True)
    out = open(LOGS / f"service-{n}.log", "a")
    procs[n] = subprocess.Popen([sys.executable, str(ROOT / "service" / "app.py")], env=env,
                                stdout=out, stderr=subprocess.STDOUT)


def stop_service(n):
    if args.mode == "docker":
        subprocess.run(["docker", "compose", "stop", f"service-{n}"], cwd=ROOT, check=True,
                       capture_output=True)
        return
    p = procs.pop(n, None)
    if p:
        p.terminate()
        p.wait(5)


def start_balancer():
    if args.mode == "docker":
        return
    LOGS.mkdir(exist_ok=True)
    procs["balancer"] = subprocess.Popen(
        [sys.executable, str(ROOT / "balancer" / "app.py")],
        env=dict(os.environ, PORT="8000", INSTANCES="localhost:5001,localhost:5002,localhost:5003"),
        stdout=open(LOGS / "balancer.log", "a"), stderr=subprocess.STDOUT)


def wait_all_available(k=3, limit=30):
    """Ждём, пока балансировщик увидит k доступных экземпляров."""
    for _ in range(limit * 2):
        try:
            if sum(i["available"] for i in requests.get(B("/instances"), timeout=1).json()) >= k:
                return
        except requests.RequestException:
            pass
        time.sleep(0.5)
    raise SystemExit("экземпляры не поднялись")


def sql(query):
    """Выполнить SQL и вернуть текст результата (как в psql)."""
    if args.mode == "docker":
        r = subprocess.run(["docker", "compose", "exec", "-T", "postgres", "psql", "-U", "lab7",
                            "-d", "lab7", "-c", query], cwd=ROOT, capture_output=True, text=True)
        return r.stdout.rstrip()
    import psycopg2
    with psycopg2.connect(args.db, options="-c timezone=Asia/Novosibirsk") as conn, conn.cursor() as cur:
        cur.execute(query)
        if cur.description is None:
            return cur.statusmessage
        cols = [c[0] for c in cur.description]
        rows = cur.fetchall()
    w = [max(len(str(x)) for x in [c] + [r[i] for r in rows]) for i, c in enumerate(cols)]
    lines = [" | ".join(str(c).ljust(w[i]) for i, c in enumerate(cols)),
             "-+-".join("-" * x for x in w)]
    lines += [" | ".join(str(v).ljust(w[i]) for i, v in enumerate(r)) for r in rows]
    return "\n".join(lines) + f"\n({len(rows)} rows)"


def show_instances():
    for i in requests.get(B("/instances"), timeout=2).json():
        say(f"  {i['host']}:{i['port']:<5}  available={str(i['available']).lower()}")


def series(n, path="/process"):
    """n запросов через балансировщик; печатает, какой экземпляр ответил."""
    got = []
    for k in range(1, n + 1):
        r = requests.get(B(path), timeout=15)
        iid = r.json().get("instance_id", r.status_code)
        got.append(iid)
        say(f"  {k:>2}. GET {path} -> {r.status_code} {iid}  (upstream {r.headers.get('X-Upstream')})")
    say("  итого: " + ", ".join(f"{k}={v}" for k, v in sorted(Counter(got).items())))
    return got


# ---------------------------------------------------------------- разделы
def sec_rr():
    head("III.1  Round Robin: 9 запросов GET /process")
    show_instances()
    series(9)


def sec_failover():
    head("III.2  Отказ и возврат экземпляра service-2")
    stop_service(2)
    t0 = time.time()
    say("  service-2 остановлен, ждём, пока проверка /health пометит его недоступным...")
    time.sleep(1)
    for _ in range(40):  # опрос GET /instances раз в 0,5 с
        inst = requests.get(B("/instances"), timeout=3).json()
        if not [i for i in inst if i["host"] in ("service-2", "localhost") and i["port"] in (5000, 5002)
                and i["available"] and (args.mode == "local" or i["host"] == "service-2")]:
            break
        time.sleep(0.5)
    say(f"  обнаружено балансировщиком через {time.time() - t0:.1f} с после остановки")
    show_instances()
    series(6)
    start_service(2)
    say("  service-2 запущен снова, ждём проверку /health...")
    time.sleep(3)
    wait_all_available(3)
    show_instances()
    series(6)


def sec_pool():
    head("III.3  Управление пулом: DELETE и POST /instances")
    third = "service-3:5000" if args.mode == "docker" else "localhost:5003"
    r = requests.delete(B(f"/instances/{third}"), timeout=2)
    say(f"  DELETE /instances/{third} -> {r.status_code} {r.json()}")
    series(4)
    host, port = third.split(":")
    r = requests.post(B("/instances"), json={"host": host, "port": int(port)}, timeout=3)
    say(f"  POST /instances {{host: {host}, port: {port}}} -> {r.status_code} {r.json()}")
    show_instances()
    series(3)


def visits_block():
    for _ in range(30):
        requests.post(B("/visits"), timeout=3)
    say("  выполнено 30 x POST /visits через балансировщик")
    for k in range(3):
        r = requests.get(B("/visits"), timeout=3).json()
        say(f"  GET /visits #{k + 1} -> visits={r['visits']:<3} instance_id={r['instance_id']}  storage={r['storage']}")


def sec_memory():
    head("IV.1  Счётчик в памяти процесса (STORAGE_MODE=memory)")
    visits_block()


def restart_all():
    for n in (1, 2, 3):
        stop_service(n)
    time.sleep(1)
    if args.mode == "docker":
        for n in (1, 2, 3):
            start_service(n)
    else:
        for n in (1, 2, 3):
            start_service(n)
    time.sleep(6)
    wait_all_available(3)


def sec_pg():
    head("IV.3  Счётчик в PostgreSQL (STORAGE_MODE=postgres)")
    say("  " + sql("UPDATE counters SET value = 0 WHERE name = 'visits'") + "   <- счётчик обнулён")
    visits_block()
    head("IV.4  Перезапуск всех трёх экземпляров – данные сохраняются")
    restart_all()
    say("  service-1, service-2, service-3 перезапущены")
    for k in range(3):
        r = requests.get(B("/visits"), timeout=3).json()
        say(f"  GET /visits #{k + 1} -> visits={r['visits']:<3} instance_id={r['instance_id']}")


def sec_jobs():
    head("V.4  Периодическая задача: 3 экземпляра работают 2 минуты")
    sql("TRUNCATE job_runs")
    t0 = time.time()
    time.sleep(args.job_seconds)
    say(f"  прошло {int(time.time() - t0)} с.  SELECT * FROM job_runs ORDER BY slot;")
    say(sql("SELECT * FROM job_runs ORDER BY slot"))
    last = sql("SELECT instance_id FROM job_runs ORDER BY slot DESC LIMIT 1")
    last_id = [ln.strip() for ln in last.splitlines() if ln.strip().startswith("service-")][0]
    head(f"V.5  Остановлен экземпляр, выполнивший последний запуск: {last_id}")
    stop_ts = int(time.time())
    stop_service(int(last_id[-1]))
    say(f"  {last_id} остановлен в slot {stop_ts // 10 * 10}, ждём 35 с...")
    time.sleep(35)
    say(sql(f"SELECT * FROM job_runs WHERE slot >= {stop_ts // 10 * 10 - 20} ORDER BY slot"))
    start_service(int(last_id[-1]))


def main():
    global args, CUR_MODE
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["local", "docker"], default="local")
    ap.add_argument("--base-url", default=os.getenv("BASE_URL", "http://localhost:8000"))
    ap.add_argument("--db", default=os.getenv("DATABASE_URL", "postgresql://lab7:lab7@localhost:5432/lab7"))
    ap.add_argument("--only", default="rr,failover,pool,memory,pg,jobs")
    ap.add_argument("--job-seconds", type=int, default=120)
    args = ap.parse_args()
    only = args.only.split(",")
    try:
        if args.mode == "local":
            # Этапы II–IV.1: экземпляры со счётчиком в памяти.
            first = CUR_MODE = "memory" if "memory" in only else "postgres"
            for n in (1, 2, 3):
                start_service(n, first)
            start_balancer()
            time.sleep(2)
        wait_all_available(3)
        for name in ("rr", "failover", "pool", "memory"):
            if name in only and not (name == "memory" and args.mode == "docker"):
                globals()[f"sec_{name}"]()
        if args.mode == "local" and first == "memory":
            CUR_MODE = "postgres"
            restart_all()  # переключаемся на PostgreSQL
        if "pg" in only:
            sec_pg()
        if "jobs" in only:
            sec_jobs()
    finally:
        for p in procs.values():
            p.terminate()


if __name__ == "__main__":
    main()
