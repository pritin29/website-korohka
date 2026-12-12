#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Корочка · коробка из булочной — локальный сервер и JSON-API.

    python app.py                  # http://localhost:8000
    python app.py --port 5173      # свой порт
    python app.py --no-browser     # не открывать браузер
    python app.py --reset          # пересоздать orders.json из data.json

Только стандартная библиотека Python 3.8+. Сервер отдаёт index.html,
style.css, data.json и хранит заказы в orders.json рядом с собой.

Маршруты:
    GET    /api/bootstrap            каталог + заказы + статистика
    GET    /api/orders               список (q, status, item, sort)
    POST   /api/orders               создать заказ
    PATCH  /api/orders/<id>          изменить заказ
    DELETE /api/orders/<id>          удалить заказ
    POST   /api/orders/bulk-delete   удалить несколько
    POST   /api/orders/restore       вернуть удалённые
    POST   /api/orders/reorder       порядок очереди
    GET    /api/stats                агрегаты
    GET    /api/health               проверка живости
"""

from __future__ import annotations

import argparse
import functools
import http.server
import json
import os
import re
import sys
import threading
import uuid
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
DATA_FILE = ROOT / "data.json"
DB_FILE = ROOT / "orders.json"
LOCK = threading.RLock()

DEFAULT_DATA = {
    "bakery": "Корочка", "slots": 4,
    "items": [
        {"key": "poppy", "name": "Булочка с маком", "price": 60},
        {"key": "cherry", "name": "Слойка с вишней", "price": 80},
        {"key": "pretzel", "name": "Крендель", "price": 70},
    ],
    "statuses": [{"id": "new", "name": "Новый"}, {"id": "baking", "name": "В работе"},
                 {"id": "ready", "name": "Готов"}, {"id": "picked", "name": "Выдан"}],
    "orders": [],
}


def read_catalog() -> dict:
    try:
        with DATA_FILE.open(encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict) or not data.get("items"):
            raise ValueError("пустой каталог")
        return data
    except Exception as exc:  # noqa: BLE001
        print(f"  ! data.json не читается ({exc}); использую встроенный каталог")
        return DEFAULT_DATA


CATALOG = read_catalog()
SLOTS = int(CATALOG.get("slots", 4))
PRICES = {i["key"]: int(i["price"]) for i in CATALOG["items"]}
STATUSES = {s["id"] for s in CATALOG.get("statuses", DEFAULT_DATA["statuses"])}


def total_of(items) -> int:
    return sum(PRICES.get(k, 0) for k in items)


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


def seed_orders() -> list:
    out = []
    for n, src in enumerate(CATALOG.get("orders", [])):
        items = [k for k in src.get("items", []) if k in PRICES][:SLOTS]
        created = datetime.now() - timedelta(minutes=int(src.get("offsetMinutes", 0)))
        out.append({
            "id": f"k-{1040 + n}",
            "name": str(src.get("name", "Без имени"))[:60],
            "note": str(src.get("note", ""))[:200],
            "items": items,
            "status": src.get("status") if src.get("status") in STATUSES else "new",
            "created": created.replace(microsecond=0).isoformat(),
        })
    return out


def write_db(orders: list) -> None:
    tmp = DB_FILE.with_suffix(".json.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump({"orders": orders}, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, DB_FILE)


def read_db() -> list:
    with LOCK:
        if DB_FILE.is_file():
            try:
                with DB_FILE.open(encoding="utf-8") as fh:
                    payload = json.load(fh)
                orders = payload.get("orders", payload if isinstance(payload, list) else [])
                if isinstance(orders, list):
                    return [o for o in orders if isinstance(o, dict) and o.get("id")]
            except Exception as exc:  # noqa: BLE001
                print(f"  ! orders.json повреждён ({exc}); пересоздаю из data.json")
        orders = seed_orders()
        write_db(orders)
        return orders


def serialize(order: dict) -> dict:
    out = dict(order)
    out["items"] = [k for k in order.get("items", []) if k in PRICES][:SLOTS]
    out["total"] = total_of(out["items"])
    return out


def all_orders() -> list:
    return [serialize(o) for o in read_db()]


def validate(payload: dict, partial: bool = False) -> dict:
    clean = {}
    if "name" in payload or not partial:
        name = str(payload.get("name", "")).strip()[:60]
        clean["name"] = name or "Без имени"
    if "note" in payload or not partial:
        clean["note"] = str(payload.get("note", "")).strip()[:200]
    if "status" in payload or not partial:
        status = payload.get("status", "new")
        if status not in STATUSES:
            raise ValueError(f"неизвестный статус: {status}")
        clean["status"] = status
    if "items" in payload or not partial:
        items = payload.get("items", [])
        if not isinstance(items, list):
            raise ValueError("items должен быть списком")
        items = [k for k in items if k]
        if len(items) > SLOTS:
            raise ValueError(f"в коробке только {SLOTS} ячейки")
        for k in items:
            if k not in PRICES:
                raise ValueError(f"нет такой выпечки: {k}")
        if not items and not partial:
            raise ValueError("коробка пустая")
        clean["items"] = items
    return clean


def compute_stats(orders: list) -> dict:
    revenue = sum(o["total"] for o in orders)
    by_item = {k: 0 for k in PRICES}
    by_status = {s: 0 for s in STATUSES}
    days = []
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    for i in range(6, -1, -1):
        start = today - timedelta(days=i)
        end = start + timedelta(days=1)
        value = 0
        for o in orders:
            try:
                t = datetime.fromisoformat(o["created"])
            except Exception:  # noqa: BLE001
                continue
            if start <= t < end:
                value += o["total"]
        days.append({"date": start.strftime("%Y-%m-%d"), "revenue": value})
    for o in orders:
        by_status[o["status"]] = by_status.get(o["status"], 0) + 1
        for k in o["items"]:
            by_item[k] = by_item.get(k, 0) + 1
    return {
        "orders": len(orders), "revenue": revenue,
        "average": round(revenue / len(orders), 1) if orders else 0,
        "byItem": by_item, "byStatus": by_status, "days": days,
    }


class Handler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".svg": "image/svg+xml",
        ".woff2": "font/woff2",
    }
    server_version = "Korochka/1.0"

    # --- служебное ---
    def end_headers(self):
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()

    def log_message(self, fmt, *args):
        sys.stdout.write("  " + (fmt % args) + "\n")
        sys.stdout.flush()

    def send_json(self, payload, code=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            raise ValueError("тело запроса не является JSON-объектом")

    # --- маршрутизация ---
    def do_GET(self):
        parts = urlsplit(self.path)
        if not parts.path.startswith("/api/"):
            return super().do_GET()
        route = parts.path.rstrip("/")
        try:
            if route == "/api/health":
                return self.send_json({"ok": True, "time": now_iso()})
            if route == "/api/bootstrap":
                orders = all_orders()
                return self.send_json({"mode": "server", "catalog": CATALOG,
                                       "orders": orders, "stats": compute_stats(orders)})
            if route == "/api/stats":
                return self.send_json({"stats": compute_stats(all_orders())})
            if route == "/api/orders":
                q = parse_qs(parts.query)
                orders = all_orders()
                search = (q.get("q", [""])[0] or "").lower().strip()
                status = q.get("status", ["all"])[0]
                item = q.get("item", ["all"])[0]
                sort = q.get("sort", ["manual"])[0]
                names = {i["key"]: i["name"].lower() for i in CATALOG["items"]}
                if status != "all":
                    orders = [o for o in orders if o["status"] == status]
                if item != "all":
                    orders = [o for o in orders if item in o["items"]]
                if search:
                    orders = [o for o in orders if search in (
                        o["name"] + " " + o.get("note", "") + " " +
                        " ".join(names.get(k, "") for k in o["items"])).lower()]
                keymap = {
                    "new": lambda o: o["created"], "old": lambda o: o["created"],
                    "sum-desc": lambda o: o["total"], "sum-asc": lambda o: o["total"],
                    "name": lambda o: o["name"].lower(),
                }
                if sort in keymap:
                    orders.sort(key=keymap[sort], reverse=sort in ("new", "sum-desc"))
                return self.send_json({"orders": orders})
            match = re.fullmatch(r"/api/orders/([\w\-.]+)", route)
            if match:
                order = next((o for o in all_orders() if o["id"] == match.group(1)), None)
                if not order:
                    return self.send_json({"error": "заказ не найден"}, 404)
                return self.send_json({"order": order})
            return self.send_json({"error": "неизвестный маршрут"}, 404)
        except Exception as exc:  # noqa: BLE001
            return self.send_json({"error": str(exc)}, 500)

    def do_POST(self):
        route = urlsplit(self.path).path.rstrip("/")
        try:
            payload = self.read_json()
            with LOCK:
                orders = read_db()
                if route == "/api/orders":
                    clean = validate(payload)
                    order = {"id": "k-" + uuid.uuid4().hex[:6], "created": now_iso(), **clean}
                    orders.insert(0, order)
                    write_db(orders)
                    return self.send_json({"order": serialize(order)}, 201)
                if route == "/api/orders/bulk-delete":
                    ids = set(payload.get("ids", []))
                    deleted = [serialize(o) for o in orders if o["id"] in ids]
                    orders = [o for o in orders if o["id"] not in ids]
                    write_db(orders)
                    return self.send_json({"deleted": deleted})
                if route == "/api/orders/restore":
                    known = {o["id"] for o in orders}
                    for src in payload.get("orders", []):
                        if not isinstance(src, dict) or not src.get("id") or src["id"] in known:
                            continue
                        clean = validate(src)
                        orders.append({"id": src["id"], "created": src.get("created") or now_iso(), **clean})
                        known.add(src["id"])
                    write_db(orders)
                    return self.send_json({"orders": all_orders()})
                if route == "/api/orders/reorder":
                    ids = payload.get("ids", [])
                    index = {oid: n for n, oid in enumerate(ids)}
                    orders.sort(key=lambda o: index.get(o["id"], len(index)))
                    write_db(orders)
                    return self.send_json({"orders": all_orders()})
            return self.send_json({"error": "неизвестный маршрут"}, 404)
        except ValueError as exc:
            return self.send_json({"error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001
            return self.send_json({"error": str(exc)}, 500)

    def do_PATCH(self):
        route = urlsplit(self.path).path.rstrip("/")
        match = re.fullmatch(r"/api/orders/([\w\-.]+)", route)
        if not match:
            return self.send_json({"error": "неизвестный маршрут"}, 404)
        try:
            patch = validate(self.read_json(), partial=True)
            with LOCK:
                orders = read_db()
                for order in orders:
                    if order["id"] == match.group(1):
                        order.update(patch)
                        write_db(orders)
                        return self.send_json({"order": serialize(order)})
            return self.send_json({"error": "заказ не найден"}, 404)
        except ValueError as exc:
            return self.send_json({"error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001
            return self.send_json({"error": str(exc)}, 500)

    def do_DELETE(self):
        route = urlsplit(self.path).path.rstrip("/")
        match = re.fullmatch(r"/api/orders/([\w\-.]+)", route)
        if not match:
            return self.send_json({"error": "неизвестный маршрут"}, 404)
        with LOCK:
            orders = read_db()
            deleted = [serialize(o) for o in orders if o["id"] == match.group(1)]
            if not deleted:
                return self.send_json({"error": "заказ не найден"}, 404)
            write_db([o for o in orders if o["id"] != match.group(1)])
        return self.send_json({"deleted": deleted})


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def bind(port: int, handler) -> Server:
    last = None
    for candidate in range(port, port + 20):
        try:
            return Server(("127.0.0.1", candidate), handler)
        except OSError as exc:
            last = exc
    raise SystemExit(f"Не удалось занять порт начиная с {port}: {last}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Корочка · коробка из булочной")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--reset", action="store_true", help="пересоздать orders.json из data.json")
    args = parser.parse_args()

    if args.reset:
        with LOCK:
            write_db(seed_orders())
        print("  orders.json пересоздан из data.json")

    missing = [n for n in ("index.html", "style.css", "data.json") if not (ROOT / n).is_file()]
    httpd = bind(args.port, functools.partial(Handler, directory=str(ROOT)))
    url = f"http://localhost:{httpd.server_address[1]}/"

    print("\n  КОРОЧКА · коробка из булочной")
    print(f"  папка: {ROOT}")
    if missing:
        print("  ! нет файлов: " + ", ".join(missing))
    print(f"  база:  {DB_FILE.name} ({len(read_db())} заказов)")
    print(f"  адрес: {url}")
    print("  остановка: Ctrl+C\n")

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n  сервер остановлен, печка выключена")
    finally:
        httpd.shutdown()
        httpd.server_close()


if __name__ == "__main__":
    main()