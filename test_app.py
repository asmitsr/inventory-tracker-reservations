import json
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from app import Inventory, InventoryError, make_handler


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class InventoryTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.inv = Inventory(":memory:", clock=self.clock)
        self.inv.create_product("SKU-1", "Widget", 10)

    def test_reserve_reduces_available_not_stock(self):
        r, created = self.inv.reserve("SKU-1", 4)
        self.assertTrue(created)
        view = self.inv.get_product("SKU-1")
        self.assertEqual((view["stock"], view["reserved"], view["available"]),
                         (10, 4, 6))

    def test_commit_deducts_stock(self):
        r, _ = self.inv.reserve("SKU-1", 4)
        self.inv.commit(r["id"])
        view = self.inv.get_product("SKU-1")
        self.assertEqual((view["stock"], view["reserved"], view["available"]),
                         (6, 0, 6))
        with self.assertRaises(InventoryError):      # double commit
            self.inv.commit(r["id"])

    def test_release_frees_stock(self):
        r, _ = self.inv.reserve("SKU-1", 10)
        self.inv.release(r["id"])
        self.assertEqual(self.inv.get_product("SKU-1")["available"], 10)
        with self.assertRaises(InventoryError):      # commit after release
            self.inv.commit(r["id"])

    def test_reservation_expires_and_frees_stock(self):
        r, _ = self.inv.reserve("SKU-1", 10, ttl_seconds=60)
        self.assertEqual(self.inv.get_product("SKU-1")["available"], 0)
        self.clock.t += 61
        self.assertEqual(self.inv.get_product("SKU-1")["available"], 10)
        self.assertEqual(self.inv.get_reservation(r["id"])["state"], "expired")
        with self.assertRaises(InventoryError):      # commit after expiry
            self.inv.commit(r["id"])

    def test_cannot_reserve_more_than_available(self):
        self.inv.reserve("SKU-1", 8)
        with self.assertRaises(InventoryError) as ctx:
            self.inv.reserve("SKU-1", 3)
        self.assertEqual(ctx.exception.status, 422)

    def test_concurrent_reservations_never_oversell(self):
        self.inv.create_product("SKU-HOT", "Last units", 5)
        results, lock = [], threading.Lock()

        def shopper(n):
            try:
                self.inv.reserve("SKU-HOT", 1, idempotency_key=f"cart-{n}")
                outcome = "ok"
            except InventoryError:
                outcome = "rejected"
            with lock:
                results.append(outcome)

        threads = [threading.Thread(target=shopper, args=(n,)) for n in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count("ok"), 5)     # exactly the stock
        view = self.inv.get_product("SKU-HOT")
        self.assertEqual((view["reserved"], view["available"]), (5, 0))

    def test_adjustment_cannot_drop_below_reserved(self):
        self.inv.reserve("SKU-1", 8)
        with self.assertRaises(InventoryError):
            self.inv.adjust("SKU-1", -5, "damage")   # would leave 5 < 8 reserved
        view = self.inv.adjust("SKU-1", -2, "damage")
        self.assertEqual(view["stock"], 8)
        view = self.inv.adjust("SKU-1", 20, "restock")
        self.assertEqual(view["stock"], 28)

    def test_idempotent_reservation(self):
        first, created1 = self.inv.reserve("SKU-1", 3, idempotency_key="cart-9")
        second, created2 = self.inv.reserve("SKU-1", 3, idempotency_key="cart-9")
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(self.inv.get_product("SKU-1")["reserved"], 3)
        with self.assertRaises(InventoryError):      # same key, other quantity
            self.inv.reserve("SKU-1", 4, idempotency_key="cart-9")

    def test_low_stock_listing(self):
        self.inv.create_product("SKU-2", "Gadget", 2)
        self.inv.reserve("SKU-1", 9)                 # available 1
        low = self.inv.list_products(low_stock_below=3)
        self.assertEqual([p["sku"] for p in low], ["SKU-1", "SKU-2"])

    def test_validation(self):
        with self.assertRaises(InventoryError):
            self.inv.create_product("SKU-1", "dup", 1)
        with self.assertRaises(InventoryError):
            self.inv.create_product("SKU-3", "x", -1)
        with self.assertRaises(InventoryError):
            self.inv.reserve("SKU-1", 0)
        with self.assertRaises(InventoryError):
            self.inv.reserve("NOPE", 1)
        with self.assertRaises(InventoryError):
            self.inv.adjust("SKU-1", 0, "noop")
        with self.assertRaises(InventoryError):
            self.inv.adjust("SKU-1", 5, "")

    def test_http_health_and_flow(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.inv))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with urllib.request.urlopen(base + "/health") as r:
                self.assertEqual(json.load(r), {"status": "ok"})
            req = urllib.request.Request(
                base + "/reservations", method="POST",
                data=json.dumps({"sku": "SKU-1", "quantity": 2}).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req) as r:
                self.assertEqual(r.status, 201)
                reservation = json.load(r)
            req = urllib.request.Request(
                base + f"/reservations/{reservation['id']}/commit",
                method="POST", data=b"{}",
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req) as r:
                self.assertEqual(json.load(r)["state"], "committed")
            with urllib.request.urlopen(base + "/products/SKU-1") as r:
                self.assertEqual(json.load(r)["stock"], 8)
        finally:
            server.shutdown()


if __name__ == "__main__":
    unittest.main()
