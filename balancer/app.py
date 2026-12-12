"""
Балансировщик нагрузки ЛР7 – Flask-приложение, которое стоит перед экземплярами
сервиса и распределяет между ними запросы клиентов.

Маршруты самого балансировщика:
  GET    /instances               – список экземпляров и их доступность;
  POST   /instances               – добавить экземпляр {"host": ..., "port": ...};
  DELETE /instances/<host>:<port> – убрать экземпляр из пула.
Все остальные запросы (/process, /visits, ...) проксируются на доступные
экземпляры по алгоритму Round Robin. Если доступных нет – ответ 503.
"""
import logging
import os
import threading
import time

import requests
from flask import Flask, Response, jsonify, request

PORT = int(os.getenv("PORT", "8000"))
# Начальный список экземпляров: "host:port,host:port,..."
INSTANCES = os.getenv("INSTANCES", "localhost:5001,localhost:5002,localhost:5003")
HEALTH_INTERVAL_SEC = float(os.getenv("HEALTH_INTERVAL_SEC", "5"))  # период проверки /health
HEALTH_TIMEOUT_SEC = float(os.getenv("HEALTH_TIMEOUT_SEC", "1"))    # сколько ждать ответа /health
PROXY_TIMEOUT_SEC = float(os.getenv("PROXY_TIMEOUT_SEC", "5"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s [balancer] %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger("balancer")
logging.getLogger("werkzeug").setLevel(logging.WARNING)

app = Flask(__name__)

# ---------------------------------------------------------------------------
# 1. Пул экземпляров
# ---------------------------------------------------------------------------
# Список словарей {"host", "port", "available"}. С ним работают сразу несколько
# потоков (запросы клиентов + фоновый health check), поэтому любое чтение/изменение
# идёт под одной блокировкой pool_lock.
pool = []
pool_lock = threading.Lock()
rr_counter = 0  # n – сколько запросов уже распределено (для Round Robin)


def key(inst):
    return f"{inst['host']}:{inst['port']}"


def parse(addr):
    host, port = addr.strip().rsplit(":", 1)
    return {"host": host, "port": int(port), "available": False}


def check(inst) -> bool:
    """Health check одного экземпляра: доступен, только если /health ответил 200 за 1 с.

    Любая сетевая ошибка (requests.RequestException: отказ в соединении, таймаут и т.д.)
    или код, отличный от 200, означает «недоступен».
    """
    try:
        r = requests.get(f"http://{key(inst)}/health", timeout=HEALTH_TIMEOUT_SEC)
        return r.status_code == 200
    except requests.RequestException:
        return False


def health_loop():
    """Фоновый поток: каждые 5 секунд проверяет все экземпляры."""
    while True:
        with pool_lock:
            snapshot = list(pool)  # копия, чтобы не держать lock во время сетевых запросов
        for inst in snapshot:
            ok = check(inst)
            with pool_lock:
                if inst["available"] != ok:
                    log.info("%s: %s", key(inst), "снова доступен" if ok else "НЕДОСТУПЕН")
                inst["available"] = ok
        time.sleep(HEALTH_INTERVAL_SEC)


def next_instance():
    """Round Robin: i = n mod k, где k – число ДОСТУПНЫХ экземпляров.

    Блокировка нужна, чтобы два параллельных запроса не получили одно и то же n
    (иначе очередь сбилась бы: оба ушли бы на один экземпляр).
    """
    global rr_counter
    with pool_lock:
        active = [inst for inst in pool if inst["available"]]
        if not active:
            return None
        inst = active[rr_counter % len(active)]
        rr_counter += 1
        return dict(inst)


# ---------------------------------------------------------------------------
# 2. Управление пулом
# ---------------------------------------------------------------------------
@app.get("/instances")
def list_instances():
    with pool_lock:
        return jsonify([dict(i) for i in pool])


@app.post("/instances")
def add_instance():
    data = request.get_json(silent=True) or {}
    if "host" not in data or "port" not in data:
        return jsonify(error="нужны поля host и port"), 400
    inst = {"host": str(data["host"]), "port": int(data["port"]), "available": False}
    inst["available"] = check(inst)  # сразу проверяем, чтобы не ждать следующего цикла
    with pool_lock:
        if any(key(i) == key(inst) for i in pool):
            return jsonify(error="экземпляр уже в пуле"), 409
        pool.append(inst)
    log.info("добавлен %s (available=%s)", key(inst), inst["available"])
    return jsonify(inst), 201


@app.delete("/instances/<addr>")
def delete_instance(addr):
    with pool_lock:
        for i in pool:
            if key(i) == addr:
                pool.remove(i)
                log.info("удалён %s", addr)
                return jsonify(deleted=addr)
    return jsonify(error="нет такого экземпляра"), 404


# ---------------------------------------------------------------------------
# 3. Проксирование всех остальных запросов
# ---------------------------------------------------------------------------
# Заголовки «одного соединения» (hop-by-hop) не пересылаем: они описывают связь
# клиент–балансировщик, а не сам ответ. Content-Encoding/Length убираем, потому что
# requests уже распаковал тело и Flask посчитает длину заново.
HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade",
              "proxy-authorization", "proxy-authenticate", "content-encoding", "content-length", "host"}


@app.route("/", defaults={"path": ""}, methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
@app.route("/<path:path>", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
def proxy(path):
    inst = next_instance()
    if inst is None:
        return jsonify(error="нет доступных экземпляров"), 503
    url = f"http://{key(inst)}/{path}"
    try:
        # Пересылаем метод, query-параметры, заголовки и тело как есть.
        r = requests.request(request.method, url, params=request.args,
                             headers={k: v for k, v in request.headers if k.lower() not in HOP_BY_HOP},
                             data=request.get_data(), timeout=PROXY_TIMEOUT_SEC)
    except requests.RequestException:
        # Экземпляр упал между проверками: сразу помечаем его недоступным,
        # чтобы следующие запросы на него не шли, а клиенту отвечаем 502.
        with pool_lock:
            for i in pool:
                if key(i) == key(inst):
                    i["available"] = False
        return jsonify(error=f"экземпляр {key(inst)} не ответил"), 502
    headers = [(k, v) for k, v in r.headers.items() if k.lower() not in HOP_BY_HOP]
    headers.append(("X-Upstream", key(inst)))  # куда ушёл запрос – удобно для проверки
    return Response(r.content, status=r.status_code, headers=headers)


if __name__ == "__main__":
    pool.extend(parse(a) for a in INSTANCES.split(",") if a.strip())
    for inst in pool:  # первая проверка до приёма запросов
        inst["available"] = check(inst)
    log.info("старт на порту %s, экземпляры: %s", PORT,
             ", ".join(f"{key(i)}={'ok' if i['available'] else 'нет'}" for i in pool))
    threading.Thread(target=health_loop, name="health", daemon=True).start()
    # debug=False и use_reloader=False: перезагрузчик Flask запустил бы второй процесс,
    # и фоновый поток health check работал бы дважды.
    app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False, threaded=True)
