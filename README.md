# Inventory Tracker

Stock tracking with TTL reservations: reserve during checkout, commit on
payment, release or auto-expire otherwise — with a hard guarantee against
overselling under concurrency.

Python 3 standard library only, SQLite for storage. No dependencies.

## The lesson

The classic e-commerce bug: 1 unit left, 50 shoppers check out, 50 orders
confirm. Preventing it is a state-machine + atomicity problem:

- **Reserve → commit/release.** Stock isn't deducted when an item enters a
  cart; it's *reserved* for a short TTL. Payment success commits (stock
  drops), abandonment releases, and silence lets the reservation expire.
- **Atomic check-and-reserve.** "Is 1 available?" and "reserve it" happen in
  one `BEGIN IMMEDIATE` transaction. Split them and two shoppers both see
  the last unit as available.
- **Derived availability.** `available = stock − Σ(active reservations)`.
  There is no separate reserved counter to drift; expiry is just a state
  flip on the reservation row, swept lazily on each operation.
- **Guarded adjustments.** Manual stock corrections are recorded with a
  reason in an audit table, and may never drop stock below what active
  reservations already hold.
- **Idempotent reservations.** A retried checkout with the same
  `idempotency_key` returns its original reservation instead of holding
  stock twice.

Illegal transitions are rejected: double-commit, commit-after-release and
commit-after-expiry all return `409`.

## Architecture

```
POST /reservations ─▶ expire stale ─▶ check available ─▶ insert active
                                                              │  │
                                        commit ───────────────┘  └─ release / TTL expiry
                                        (stock -= qty)              (stock untouched)
GET /products/{sku} ─▶ stock · reserved (derived) · available
```

Tables: `products(sku, name, stock)`,
`reservations(id, sku, quantity, state, expires_at, idempotency_key)`,
`adjustments(sku, delta, reason)` for the audit trail.

## API

| Method | Path | Body | Notes |
|---|---|---|---|
| GET | `/health` | — | `{"status":"ok"}` |
| POST | `/products` | `sku`, `name`, `stock` | 409 if SKU exists |
| GET | `/products` | `?low_stock_below=N` | list, optionally only low-availability |
| GET | `/products/{sku}` | — | stock / reserved / available |
| POST | `/products/{sku}/adjust` | `delta`, `reason` | audited; 422 if it would undercut reservations |
| POST | `/reservations` | `sku`, `quantity`, optional `ttl_seconds`, `idempotency_key` | 201; 200 on idempotent retry; 422 insufficient stock |
| POST | `/reservations/{id}/commit` | — | deduct stock |
| POST | `/reservations/{id}/release` | — | free the hold |
| GET | `/reservations/{id}` | — | current state (expiry applied) |

```bash
python3 app.py &                                   # PORT=8012 default

curl -s -X POST localhost:8012/products -H 'Content-Type: application/json' \
  -d '{"sku": "SKU-1", "name": "Widget", "stock": 10}'

curl -s -X POST localhost:8012/reservations -H 'Content-Type: application/json' \
  -d '{"sku": "SKU-1", "quantity": 2, "ttl_seconds": 300,
       "idempotency_key": "cart-9"}'

curl -s -X POST localhost:8012/reservations/<id>/commit \
  -H 'Content-Type: application/json' -d '{}'

curl -s localhost:8012/products/SKU-1
curl -s 'localhost:8012/products?low_stock_below=3'
```

## Run / test

```bash
python3 app.py            # PORT and DB_PATH env vars optional
python3 -m unittest -v    # 11 tests
```

Tests cover reserve/commit/release/expiry semantics, illegal transitions,
oversell rejection, 50 concurrent shoppers racing for 5 units with exactly
5 reservations succeeding, adjustment guards, idempotency, low-stock
listing, validation, and the HTTP flow. A fake clock drives TTL expiry
deterministically.

## Scaling this to production (honest notes)

Single-node SQLite; no Redis/PostgreSQL is used. Production versions keep
the same reservation state machine and change the contention strategy:

- **PostgreSQL**: `SELECT … FOR UPDATE` on the product row serializes
  reservations per SKU; other SKUs proceed in parallel. Conditional
  `UPDATE … WHERE stock - reserved >= ?` is the lock-free variant.
- **Redis**: atomic Lua scripts or `DECRBY` with compensation handle
  flash-sale hot SKUs, at the cost of durability/auditability — usually
  paired with a database as the source of truth.
- **Expiry at scale**: lazy sweeping works here; large systems add a
  background reaper or delayed jobs so stock returns even with no traffic.
- **Multi-warehouse** inventory adds allocation policy (which location
  fulfils) on top of the same reserve/commit core.
