"""Inventory tracker with TTL stock reservations (no oversell).

Core ideas demonstrated:
- Reserve-then-commit: checkout first *reserves* stock for a short TTL,
  then commits (payment succeeded) or releases (cart abandoned). If neither
  happens, the reservation expires and the stock returns automatically.
- No oversell under concurrency: availability check + reservation insert
  happen in one ``BEGIN IMMEDIATE`` transaction, so 50 shoppers racing for
  the last unit produce exactly one reservation.
- Derived availability: ``available = stock - sum(active reservations)``.
  There is no separate "reserved counter" to drift out of sync; expiry is
  just a state transition on the reservation row.
- Audit trail: every stock adjustment is recorded with its reason.
- Idempotent reservation creation via ``idempotency_key``.

Python 3 standard library only. Run:  python3 app.py   (PORT env, default 8012)
"""
import json
import os
import sqlite3
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


class InventoryError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class Inventory:
    """SQLite-backed inventory. ``clock`` is injectable for tests."""

    def __init__(self, db_path="inventory.db", clock=None):
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._db = sqlite3.connect(db_path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(
                """CREATE TABLE IF NOT EXISTS products (
                       sku TEXT PRIMARY KEY,
                       name TEXT NOT NULL,
                       stock INTEGER NOT NULL CHECK (stock >= 0)
                   );
                   CREATE TABLE IF NOT EXISTS reservations (
                       id TEXT PRIMARY KEY,
                       sku TEXT NOT NULL REFERENCES products(sku),
                       quantity INTEGER NOT NULL,
                       state TEXT NOT NULL,  -- active|committed|released|expired
                       expires_at REAL NOT NULL,
                       idempotency_key TEXT UNIQUE,
                       created_at REAL NOT NULL
                   );
                   CREATE INDEX IF NOT EXISTS idx_res_sku
                       ON reservations(sku, state);
                   CREATE TABLE IF NOT EXISTS adjustments (
                       id INTEGER PRIMARY KEY AUTOINCREMENT,
                       sku TEXT NOT NULL,
                       delta INTEGER NOT NULL,
                       reason TEXT NOT NULL,
                       created_at REAL NOT NULL
                   );"""
            )
            self._db.commit()

    # -- internal ---------------------------------------------------------
    def _expire_stale(self, now):
        """Lazy expiry sweep; caller must hold the lock/transaction."""
        self._db.execute(
            "UPDATE reservations SET state='expired' "
            "WHERE state='active' AND expires_at<=?", (now,))

    def _product(self, sku):
        row = self._db.execute("SELECT * FROM products WHERE sku=?", (sku,)).fetchone()
        if row is None:
            raise InventoryError(404, "product not found")
        return row

    def _reserved(self, sku):
        return self._db.execute(
            "SELECT COALESCE(SUM(quantity),0) AS s FROM reservations "
            "WHERE sku=? AND state='active'", (sku,)).fetchone()["s"]

    def _view(self, sku):
        row = self._product(sku)
        reserved = self._reserved(sku)
        return {"sku": sku, "name": row["name"], "stock": row["stock"],
                "reserved": reserved, "available": row["stock"] - reserved}

    @staticmethod
    def _valid_sku(sku):
        if not isinstance(sku, str) or not sku.strip() or len(sku) > 64:
            raise InventoryError(400, "sku must be a non-empty string (max 64 chars)")
        return sku

    # -- API --------------------------------------------------------------
    def create_product(self, sku, name, stock):
        self._valid_sku(sku)
        if not isinstance(name, str) or not name.strip():
            raise InventoryError(400, "name must be a non-empty string")
        if not _is_int(stock) or stock < 0:
            raise InventoryError(400, "stock must be a non-negative integer")
        with self._lock:
            if self._db.execute("SELECT 1 FROM products WHERE sku=?",
                                 (sku,)).fetchone():
                raise InventoryError(409, "product already exists")
            self._db.execute("INSERT INTO products VALUES (?,?,?)", (sku, name, stock))
            self._db.commit()
            return self._view(sku)

    def get_product(self, sku):
        with self._lock:
            self._expire_stale(self._clock())
            self._db.commit()
            return self._view(sku)

    def list_products(self, low_stock_below=None):
        with self._lock:
            self._expire_stale(self._clock())
            self._db.commit()
            skus = [r["sku"] for r in
                    self._db.execute("SELECT sku FROM products ORDER BY sku")]
            views = [self._view(s) for s in skus]
        if low_stock_below is not None:
            views = [v for v in views if v["available"] < low_stock_below]
        return views

    def adjust(self, sku, delta, reason):
        self._valid_sku(sku)
        if not _is_int(delta) or delta == 0:
            raise InventoryError(400, "delta must be a non-zero integer")
        if not isinstance(reason, str) or not reason.strip():
            raise InventoryError(400, "reason must be a non-empty string")
        now = self._clock()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._expire_stale(now)
                row = self._product(sku)
                new_stock = row["stock"] + delta
                # Stock may not drop below what active reservations hold,
                # otherwise a later commit would oversell.
                if new_stock < self._reserved(sku):
                    raise InventoryError(
                        422, "adjustment would drop stock below reserved quantity")
                self._db.execute("UPDATE products SET stock=? WHERE sku=?",
                                 (new_stock, sku))
                self._db.execute(
                    "INSERT INTO adjustments (sku,delta,reason,created_at) "
                    "VALUES (?,?,?,?)", (sku, delta, reason, now))
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise
            return self._view(sku)

    def reserve(self, sku, quantity, ttl_seconds=300, idempotency_key=None):
        self._valid_sku(sku)
        if not _is_int(quantity) or quantity <= 0:
            raise InventoryError(400, "quantity must be a positive integer")
        if not isinstance(ttl_seconds, (int, float)) or isinstance(ttl_seconds, bool) \
                or not 1 <= ttl_seconds <= 86400:
            raise InventoryError(400, "ttl_seconds must be a number in 1..86400")
        if idempotency_key is not None and (
                not isinstance(idempotency_key, str) or not idempotency_key):
            raise InventoryError(400, "idempotency_key must be a non-empty string")
        now = self._clock()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._expire_stale(now)
                if idempotency_key:
                    existing = self._db.execute(
                        "SELECT * FROM reservations WHERE idempotency_key=?",
                        (idempotency_key,)).fetchone()
                    if existing:
                        if (existing["sku"], existing["quantity"]) != (sku, quantity):
                            raise InventoryError(
                                409, "idempotency_key already used with different parameters")
                        self._db.commit()
                        return dict(existing), False
                view = self._view(sku)  # 404 if unknown
                if quantity > view["available"]:
                    raise InventoryError(
                        422, f"insufficient stock: {view['available']} available")
                reservation_id = uuid.uuid4().hex
                self._db.execute(
                    "INSERT INTO reservations VALUES (?,?,?,'active',?,?,?)",
                    (reservation_id, sku, quantity, now + ttl_seconds,
                     idempotency_key, now))
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise
            row = self._db.execute("SELECT * FROM reservations WHERE id=?",
                                   (reservation_id,)).fetchone()
            return dict(row), True

    def _transition(self, reservation_id, target):
        now = self._clock()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._expire_stale(now)
                row = self._db.execute("SELECT * FROM reservations WHERE id=?",
                                       (reservation_id,)).fetchone()
                if row is None:
                    raise InventoryError(404, "reservation not found")
                if row["state"] != "active":
                    # Covers double-commit, commit-after-release and
                    # commit-after-expiry (state already flipped to expired).
                    raise InventoryError(
                        409, f"reservation is {row['state']}, not active")
                if target == "committed":
                    self._db.execute(
                        "UPDATE products SET stock=stock-? WHERE sku=?",
                        (row["quantity"], row["sku"]))
                self._db.execute("UPDATE reservations SET state=? WHERE id=?",
                                 (target, reservation_id))
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise
            return dict(self._db.execute(
                "SELECT * FROM reservations WHERE id=?", (reservation_id,)).fetchone())

    def commit(self, reservation_id):
        return self._transition(reservation_id, "committed")

    def release(self, reservation_id):
        return self._transition(reservation_id, "released")

    def get_reservation(self, reservation_id):
        with self._lock:
            self._expire_stale(self._clock())
            self._db.commit()
            row = self._db.execute("SELECT * FROM reservations WHERE id=?",
                                   (reservation_id,)).fetchone()
        if row is None:
            raise InventoryError(404, "reservation not found")
        return dict(row)


# -- HTTP layer ------------------------------------------------------------

def make_handler(inventory):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length > 64 * 1024:
                raise InventoryError(413, "request body too large")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw or b"{}")
            except json.JSONDecodeError:
                raise InventoryError(400, "body must be valid JSON")
            if not isinstance(body, dict):
                raise InventoryError(400, "body must be a JSON object")
            return body

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                if path == "/health":
                    self._send(200, {"status": "ok"})
                elif path == "/products":
                    raw = parse_qs(parsed.query).get("low_stock_below", [None])[0]
                    threshold = None
                    if raw is not None:
                        try:
                            threshold = int(raw)
                        except ValueError:
                            raise InventoryError(400, "low_stock_below must be an integer")
                    self._send(200, {"products": inventory.list_products(threshold)})
                elif path.startswith("/products/"):
                    self._send(200, inventory.get_product(path[len("/products/"):]))
                elif path.startswith("/reservations/"):
                    self._send(200, inventory.get_reservation(
                        path[len("/reservations/"):]))
                else:
                    self._send(404, {"error": "not found"})
            except InventoryError as e:
                self._send(e.status, {"error": e.message})

        def do_POST(self):
            path = urlparse(self.path).path
            try:
                body = self._body()
                if path == "/products":
                    product = inventory.create_product(
                        body.get("sku"), body.get("name"), body.get("stock"))
                    self._send(201, product)
                elif path.startswith("/products/") and path.endswith("/adjust"):
                    sku = path[len("/products/"):-len("/adjust")]
                    self._send(200, inventory.adjust(
                        sku, body.get("delta"), body.get("reason")))
                elif path == "/reservations":
                    reservation, created = inventory.reserve(
                        body.get("sku"), body.get("quantity"),
                        ttl_seconds=body.get("ttl_seconds", 300),
                        idempotency_key=body.get("idempotency_key"))
                    self._send(201 if created else 200, reservation)
                elif path.startswith("/reservations/") and path.endswith("/commit"):
                    rid = path[len("/reservations/"):-len("/commit")]
                    self._send(200, inventory.commit(rid))
                elif path.startswith("/reservations/") and path.endswith("/release"):
                    rid = path[len("/reservations/"):-len("/release")]
                    self._send(200, inventory.release(rid))
                else:
                    self._send(404, {"error": "not found"})
            except InventoryError as e:
                self._send(e.status, {"error": e.message})

    return Handler


def main():
    port = int(os.environ.get("PORT", "8012"))
    inventory = Inventory(os.environ.get("DB_PATH", "inventory.db"))
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(inventory))
    print(f"inventory tracker listening on http://127.0.0.1:{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
