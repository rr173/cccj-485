"""SQLite storage.  One connection guarded by a lock, explicit transactions.

Central and stations use separate database files and separate schema
sets.  Neither schema accesses the other's file.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

CENTRAL_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS station(
    station_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'online' CHECK(mode IN ('online','offline','unknown')),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pet(
    pet_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    species TEXT NOT NULL CHECK(species IN ('cat','dog')),
    station_id TEXT NOT NULL REFERENCES station(station_id),
    code TEXT,
    notes TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS substance(
    substance_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'ingredient' CHECK(kind IN ('ingredient','additive','other')),
    UNIQUE(name, kind)
);

CREATE TABLE IF NOT EXISTS pet_allergen(
    pet_id TEXT NOT NULL REFERENCES pet(pet_id),
    substance_id TEXT NOT NULL REFERENCES substance(substance_id),
    source TEXT NOT NULL,
    notes TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY(pet_id, substance_id)
);

-- Fixed daily nutrient range registered by the attending veterinarian.
CREATE TABLE IF NOT EXISTS feeding_requirement(
    pet_id TEXT PRIMARY KEY REFERENCES pet(pet_id),
    kcal_min REAL NOT NULL, kcal_max REAL NOT NULL,
    protein_min REAL NOT NULL, protein_max REAL NOT NULL,
    fat_min REAL NOT NULL, fat_max REAL NOT NULL,
    calcium_min REAL NOT NULL, calcium_max REAL NOT NULL,
    portion_min INTEGER NOT NULL, portion_max INTEGER NOT NULL,
    servings INTEGER NOT NULL DEFAULT 3 CHECK(servings BETWEEN 1 AND 8),
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK(portion_min >= 0 AND portion_max >= portion_min),
    CHECK(servings >= 1)
);

CREATE TABLE IF NOT EXISTS ingredient_batch(
    batch_id TEXT PRIMARY KEY,
    food_name TEXT NOT NULL,
    supplier_lot TEXT,
    available_portions INTEGER NOT NULL CHECK(available_portions >= 0),
    kcal REAL NOT NULL, protein REAL NOT NULL, fat REAL NOT NULL, calcium REAL NOT NULL,
    trace_gap INTEGER NOT NULL DEFAULT 0,
    gap_reason TEXT,
    received_at TEXT,
    note TEXT
);

CREATE TABLE IF NOT EXISTS product_label(
    label_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    notes TEXT
);
CREATE INDEX IF NOT EXISTS idx_label_named ON product_label(normalized_name);

CREATE TABLE IF NOT EXISTS supply_gap(
    label_id TEXT PRIMARY KEY REFERENCES product_label(label_id),
    reason TEXT NOT NULL,
    first_catalog_version_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS catalog_observation(
    obs_id TEXT PRIMARY KEY,
    digest TEXT NOT NULL UNIQUE,
    source_name TEXT,
    source_ref TEXT,
    product_name TEXT NOT NULL,
    alias_term TEXT NOT NULL,
    normalized_term TEXT NOT NULL,
    raw_term TEXT NOT NULL DEFAULT '',
    substance_name TEXT NOT NULL,
    substance_kind TEXT NOT NULL DEFAULT 'ingredient',
    note TEXT,
    received_at TEXT NOT NULL,
    import_id TEXT,
    label_id TEXT REFERENCES product_label(label_id),
    substance_id TEXT REFERENCES substance(substance_id),
    resolution TEXT NOT NULL DEFAULT 'pending',
    active INTEGER NOT NULL DEFAULT 1,
    superseded_in_version TEXT
);
CREATE INDEX IF NOT EXISTS idx_obs_label ON catalog_observation(label_id, active);

CREATE TABLE IF NOT EXISTS catalog_import(
    import_id TEXT PRIMARY KEY,
    imported_at TEXT NOT NULL,
    source_file TEXT,
    source_sha TEXT,
    observation_count INTEGER NOT NULL,
    new_observations INTEGER NOT NULL,
    resulting_version_id TEXT,
    action TEXT,
    note TEXT
);

CREATE TABLE IF NOT EXISTS catalog_version(
    version_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    source_file TEXT,
    source_sha TEXT,
    note TEXT
);

CREATE TABLE IF NOT EXISTS catalog_version_entry(
    version_id TEXT NOT NULL REFERENCES catalog_version(version_id),
    entry_id INTEGER NOT NULL,
    label_id TEXT NOT NULL REFERENCES product_label(label_id),
    raw_term TEXT NOT NULL,
    normalized_term TEXT NOT NULL,
    substance_id TEXT NOT NULL REFERENCES substance(substance_id),
    PRIMARY KEY(version_id, entry_id)
);
CREATE INDEX IF NOT EXISTS idx_cve_version_term ON catalog_version_entry(version_id, normalized_term);
CREATE INDEX IF NOT EXISTS idx_cve_version_label ON catalog_version_entry(version_id, label_id);

CREATE TABLE IF NOT EXISTS catalog_version_gap(
    version_id TEXT NOT NULL REFERENCES catalog_version(version_id),
    label_id TEXT NOT NULL REFERENCES product_label(label_id),
    reason TEXT NOT NULL,
    PRIMARY KEY(version_id, label_id)
);

CREATE TABLE IF NOT EXISTS menu_version(
    menu_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL UNIQUE,
    pet_id TEXT NOT NULL REFERENCES pet(pet_id),
    day TEXT NOT NULL,
    catalog_version_id TEXT NOT NULL REFERENCES catalog_version(version_id),
    purpose TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('draft','blocked','released','closed')),
    created_at TEXT NOT NULL,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_menu_pet_day ON menu_version(pet_id, day);

CREATE TABLE IF NOT EXISTS menu_version_item(
    menu_id TEXT NOT NULL REFERENCES menu_version(menu_id),
    meal TEXT NOT NULL,
    batch_id TEXT NOT NULL REFERENCES ingredient_batch(batch_id),
    portions INTEGER NOT NULL CHECK(portions > 0),
    kcal REAL NOT NULL, protein REAL NOT NULL, fat REAL NOT NULL, calcium REAL NOT NULL,
    PRIMARY KEY(menu_id, meal, batch_id)
);

CREATE TABLE IF NOT EXISTS menu_constraint(
    menu_id TEXT NOT NULL REFERENCES menu_version(menu_id),
    meal TEXT NOT NULL,
    code TEXT NOT NULL,
    ref TEXT NOT NULL,
    message TEXT NOT NULL,
    PRIMARY KEY(menu_id, meal, code, ref)
);

CREATE TABLE IF NOT EXISTS package(
    package_id TEXT PRIMARY KEY,
    menu_id TEXT NOT NULL REFERENCES menu_version(menu_id),
    pet_id TEXT NOT NULL REFERENCES pet(pet_id),
    station_id TEXT NOT NULL REFERENCES station(station_id),
    day TEXT NOT NULL,
    meal TEXT NOT NULL,
    portions_total INTEGER NOT NULL CHECK(portions_total > 0),
    kcal REAL NOT NULL, protein REAL NOT NULL, fat REAL NOT NULL, calcium REAL NOT NULL,
    catalog_version_id TEXT NOT NULL REFERENCES catalog_version(version_id),
    status TEXT NOT NULL DEFAULT 'released' CHECK(status IN ('released','dispatched','revoked')),
    created_at TEXT NOT NULL,
    released_at TEXT NOT NULL,
    dispatched_at TEXT,
    revoked_at TEXT,
    revocation_reason TEXT,
    replaces_package_id TEXT REFERENCES package(package_id),
    safety_snapshot_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_package_pet_day ON package(pet_id, day, meal);
CREATE INDEX IF NOT EXISTS idx_package_station ON package(station_id, day);

CREATE TABLE IF NOT EXISTS package_consumption(
    package_id TEXT NOT NULL REFERENCES package(package_id),
    batch_id TEXT NOT NULL REFERENCES ingredient_batch(batch_id),
    portions INTEGER NOT NULL CHECK(portions > 0),
    kcal REAL NOT NULL, protein REAL NOT NULL, fat REAL NOT NULL, calcium REAL NOT NULL,
    PRIMARY KEY(package_id, batch_id)
);

CREATE TABLE IF NOT EXISTS feed_event(
    event_id TEXT PRIMARY KEY,
    station_id TEXT NOT NULL REFERENCES station(station_id),
    event_key TEXT NOT NULL,
    day TEXT NOT NULL,
    meal TEXT NOT NULL,
    pet_id TEXT,
    package_id TEXT REFERENCES package(package_id),
    status TEXT NOT NULL CHECK(status IN ('fed','refused')),
    planned_portions INTEGER,
    consumed_portions REAL NOT NULL CHECK(consumed_portions >= 0),
    kcal REAL NOT NULL, protein REAL NOT NULL, fat REAL NOT NULL, calcium REAL NOT NULL,
    note TEXT,
    recorded_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    UNIQUE(station_id, event_key)
);

CREATE TABLE IF NOT EXISTS station_meal_observation(
    station_id TEXT NOT NULL REFERENCES station(station_id),
    day TEXT NOT NULL,
    meal TEXT NOT NULL,
    pet_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('fed','refused','unknown')),
    event_id TEXT REFERENCES feed_event(event_id),
    package_id TEXT,
    consumed_portions REAL NOT NULL DEFAULT 0,
    recorded_at TEXT,
    PRIMARY KEY(station_id, day, meal, pet_id)
);

CREATE TABLE IF NOT EXISTS dispatch_event(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    package_id TEXT NOT NULL REFERENCES package(package_id),
    station_id TEXT NOT NULL,
    exchange_id TEXT,
    shipped_at TEXT NOT NULL,
    note TEXT
);

CREATE TABLE IF NOT EXISTS exchange(
    exchange_id TEXT PRIMARY KEY,
    direction TEXT NOT NULL CHECK(direction IN ('central_to_station','station_to_central')),
    station_id TEXT NOT NULL REFERENCES station(station_id),
    kind TEXT NOT NULL,
    created_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    payload_digest TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_exchange_station ON exchange(station_id, created_at);

CREATE TABLE IF NOT EXISTS inbox_exchange(
    exchange_id TEXT PRIMARY KEY,
    direction TEXT NOT NULL,
    station_id TEXT NOT NULL,
    received_at TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    result_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS impact_run(
    run_id TEXT PRIMARY KEY,
    catalog_version_id TEXT NOT NULL REFERENCES catalog_version(version_id),
    created_at TEXT NOT NULL,
    note TEXT
);

CREATE TABLE IF NOT EXISTS impact_item(
    run_id TEXT NOT NULL REFERENCES impact_run(run_id),
    package_id TEXT NOT NULL REFERENCES package(package_id),
    bucket TEXT NOT NULL CHECK(bucket IN ('fed','in_transit','unissued')),
    action_status TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    PRIMARY KEY(run_id, package_id)
);

CREATE TABLE IF NOT EXISTS impact_action(
    action_id INTEGER PRIMARY KEY AUTOINCREMENT,
    package_id TEXT NOT NULL REFERENCES package(package_id),
    kind TEXT NOT NULL CHECK(kind IN ('hold','revoke','reoffer')),
    run_id TEXT NOT NULL REFERENCES impact_run(run_id),
    created_at TEXT NOT NULL,
    replacement_package_id TEXT,
    note TEXT,
    UNIQUE(package_id, kind)
);

CREATE TABLE IF NOT EXISTS release_receipt(
    receipt_id TEXT PRIMARY KEY,
    menu_id TEXT NOT NULL UNIQUE REFERENCES menu_version(menu_id),
    released_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    payload_digest TEXT NOT NULL
);

-- =====================================================================
-- Meal-fee reimbursement against restricted-purpose donations.
-- Every monetary amount is an integer number of cents.
-- =====================================================================

-- A restricted donation: received amount, the stations it may pay for and the
-- inclusive feeding-day range it applies to.  refunded_cents and paid_cents
-- are cached totals derived from the immutable ledgers below.
CREATE TABLE IF NOT EXISTS donation(
    donation_id TEXT PRIMARY KEY,
    received_cents INTEGER NOT NULL CHECK(received_cents > 0),
    refunded_cents INTEGER NOT NULL DEFAULT 0 CHECK(refunded_cents >= 0),
    paid_cents INTEGER NOT NULL DEFAULT 0 CHECK(paid_cents >= 0),
    station_ids_json TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    valid_to TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL,
    CHECK(valid_to >= valid_from)
);

-- Partial returns of a specified donation.  refund_id is the retransmission
-- number; the generic op_receipt table keeps same-number/same-content results.
CREATE TABLE IF NOT EXISTS donation_refund(
    refund_id TEXT PRIMARY KEY,
    donation_id TEXT NOT NULL REFERENCES donation(donation_id),
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    reason TEXT,
    created_at TEXT NOT NULL
);

-- A reimbursement claim is anchored to exactly one centre-received positive
-- fed record.  station_id/feeding_day are snapshots taken from that record so
-- that a later pet transfer does not change attribution.
CREATE TABLE IF NOT EXISTS reimbursement_claim(
    claim_id TEXT PRIMARY KEY,
    feeding_event_id TEXT NOT NULL UNIQUE REFERENCES feed_event(event_id),
    station_id TEXT NOT NULL,
    feeding_day TEXT NOT NULL,
    meal TEXT,
    pet_id TEXT,
    requested_cents INTEGER NOT NULL CHECK(requested_cents > 0),
    approved_cents INTEGER NOT NULL DEFAULT 0 CHECK(approved_cents >= 0),
    paid_cents INTEGER NOT NULL DEFAULT 0 CHECK(paid_cents >= 0),
    status TEXT NOT NULL DEFAULT 'registered'
        CHECK(status IN ('registered','approved')),
    note TEXT,
    created_at TEXT NOT NULL,
    approved_at TEXT,
    approval_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_claim_station_day
    ON reimbursement_claim(station_id, feeding_day);

-- One open payment instruction per claim at a time.  amount_cents is the
-- outstanding approved amount at creation and never changes.
CREATE TABLE IF NOT EXISTS payment_order(
    payment_id TEXT PRIMARY KEY,
    claim_id TEXT NOT NULL REFERENCES reimbursement_claim(claim_id),
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','closed')),
    note TEXT,
    created_at TEXT NOT NULL,
    closed_at TEXT,
    settled_cents INTEGER NOT NULL DEFAULT 0 CHECK(settled_cents >= 0)
);
CREATE INDEX IF NOT EXISTS idx_payment_claim ON payment_order(claim_id, status);

-- Bank flow detail: globally unique serial number with a positive debit.
CREATE TABLE IF NOT EXISTS bank_flow(
    serial_no TEXT PRIMARY KEY,
    payment_id TEXT NOT NULL REFERENCES payment_order(payment_id),
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    occurred_at TEXT,
    received_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bank_flow_payment ON bank_flow(payment_id);

-- Bank closure receipt listing every serial of one payment instruction.
CREATE TABLE IF NOT EXISTS bank_closure(
    closure_id TEXT PRIMARY KEY,
    payment_id TEXT NOT NULL UNIQUE REFERENCES payment_order(payment_id),
    serial_numbers_json TEXT NOT NULL,
    received_at TEXT NOT NULL
);

-- Current reallocatable cover plan: unpaid claim obligations assigned to
-- free donation balances over eligibility edges.  Replaced wholesale by the
-- feasibility solver after every coverage-affecting operation.  These rows
-- are promises/plans, never money movements.
CREATE TABLE IF NOT EXISTS claim_donation_plan(
    claim_id TEXT NOT NULL REFERENCES reimbursement_claim(claim_id),
    donation_id TEXT NOT NULL REFERENCES donation(donation_id),
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    updated_at TEXT NOT NULL,
    PRIMARY KEY(claim_id, donation_id)
);
CREATE INDEX IF NOT EXISTS idx_plan_donation ON claim_donation_plan(donation_id);

-- Immutable settlement allocation: once a payment closes, its actual debit
-- total is split across the donations that funded that claim.  These rows
-- are never updated or deleted and reduce donation free balances forever.
CREATE TABLE IF NOT EXISTS payment_donation_allocation(
    allocation_id TEXT PRIMARY KEY,
    payment_id TEXT NOT NULL REFERENCES payment_order(payment_id),
    claim_id TEXT NOT NULL REFERENCES reimbursement_claim(claim_id),
    donation_id TEXT NOT NULL REFERENCES donation(donation_id),
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    created_at TEXT NOT NULL,
    UNIQUE(payment_id, donation_id)
);
CREATE INDEX IF NOT EXISTS idx_pda_donation ON payment_donation_allocation(donation_id);
CREATE INDEX IF NOT EXISTS idx_pda_claim ON payment_donation_allocation(claim_id);

-- Idempotency ledger for numbered write operations (claim registration,
-- approval, refund, payment opening, bank flow and closure receipts).
-- Same (kind, key) with the same request digest replays the stored result;
-- the same number with different content is a conflict.
CREATE TABLE IF NOT EXISTS op_receipt(
    op_kind TEXT NOT NULL,
    op_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(op_kind, op_key)
);
"""

STATION_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS config(key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS local_pet(
    pet_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    species TEXT NOT NULL CHECK(species IN ('cat','dog')),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS local_allergen(
    pet_id TEXT NOT NULL REFERENCES local_pet(pet_id),
    substance_id TEXT NOT NULL,
    substance_name TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(pet_id, substance_id)
);

CREATE TABLE IF NOT EXISTS local_requirement(
    pet_id TEXT PRIMARY KEY REFERENCES local_pet(pet_id),
    kcal_min REAL NOT NULL, kcal_max REAL NOT NULL,
    protein_min REAL NOT NULL, protein_max REAL NOT NULL,
    fat_min REAL NOT NULL, fat_max REAL NOT NULL,
    calcium_min REAL NOT NULL, calcium_max REAL NOT NULL,
    portion_min INTEGER NOT NULL, portion_max INTEGER NOT NULL,
    servings INTEGER NOT NULL,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS local_package(
    package_id TEXT PRIMARY KEY,
    pet_id TEXT NOT NULL,
    pet_name TEXT NOT NULL,
    species TEXT NOT NULL,
    day TEXT NOT NULL,
    meal TEXT NOT NULL,
    station_id TEXT NOT NULL,
    portions_total INTEGER NOT NULL,
    kcal REAL NOT NULL, protein REAL NOT NULL, fat REAL NOT NULL, calcium REAL NOT NULL,
    catalog_version_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('in_transit','delivered','consumed','recalled','cancelled')),
    delivered_at TEXT,
    conflict_flag INTEGER NOT NULL DEFAULT 0,
    conflict_detail TEXT,
    source_exchange_id TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_local_package_day ON local_package(day, pet_id);

CREATE TABLE IF NOT EXISTS local_package_batch(
    package_id TEXT NOT NULL REFERENCES local_package(package_id),
    batch_id TEXT NOT NULL,
    food_name TEXT NOT NULL,
    portions INTEGER NOT NULL,
    kcal REAL NOT NULL, protein REAL NOT NULL, fat REAL NOT NULL, calcium REAL NOT NULL,
    substances_json TEXT NOT NULL,
    trace_gap INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(package_id, batch_id)
);

CREATE TABLE IF NOT EXISTS local_package_allergen(
    package_id TEXT NOT NULL REFERENCES local_package(package_id),
    substance_id TEXT NOT NULL,
    substance_name TEXT NOT NULL,
    PRIMARY KEY(package_id, substance_id)
);

-- Terminal outcome for a meal slot.  Absence of a row with a package that
-- was delivered is an UNKNOWN state; it is never interpreted as zero.
CREATE TABLE IF NOT EXISTS local_meal(
    day TEXT NOT NULL,
    meal TEXT NOT NULL,
    pet_id TEXT NOT NULL,
    package_id TEXT,
    status TEXT NOT NULL CHECK(status IN ('fed','refused')),
    consumed_portions REAL NOT NULL CHECK(consumed_portions >= 0),
    kcal REAL NOT NULL, protein REAL NOT NULL, fat REAL NOT NULL, calcium REAL NOT NULL,
    note TEXT,
    recorded_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    local_event_key TEXT NOT NULL UNIQUE,
    PRIMARY KEY(day, meal, pet_id)
);

CREATE TABLE IF NOT EXISTS local_outbox(
    event_id TEXT PRIMARY KEY,
    event_key TEXT NOT NULL UNIQUE,
    day TEXT NOT NULL,
    meal TEXT NOT NULL,
    pet_id TEXT NOT NULL,
    package_id TEXT,
    status TEXT NOT NULL CHECK(status IN ('fed','refused')),
    consumed_portions REAL NOT NULL,
    kcal REAL NOT NULL, protein REAL NOT NULL, fat REAL NOT NULL, calcium REAL NOT NULL,
    recorded_at TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    synced INTEGER NOT NULL DEFAULT 0,
    synced_at TEXT,
    state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','synced','rejected')),
    rejected_reason TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_receipt_json TEXT
);

CREATE TABLE IF NOT EXISTS local_exchange(
    exchange_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    received_at TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    result_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS local_alert(
    alert_id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    meal TEXT NOT NULL,
    pet_id TEXT NOT NULL,
    code TEXT NOT NULL,
    message TEXT NOT NULL,
    package_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS local_precheck(
    pet_id TEXT NOT NULL,
    day TEXT NOT NULL,
    macro TEXT NOT NULL CHECK(macro IN ('kcal','protein','fat','calcium')),
    observed_value REAL NOT NULL,
    label TEXT NOT NULL,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(pet_id, day, macro)
);
"""


class Database:
    """One SQLite connection, serialised with a re-entrant lock."""

    def __init__(self, path: str | Path, schema: str):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self._lock = threading.RLock()
        self._tx_depth = 0
        self._closed = False
        with self._lock:
            self.conn.executescript(schema)
            self.conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version','1')"
            )
            self.conn.execute("UPDATE meta SET value='1' WHERE key='schema_version'")

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self.conn.close()

    @contextmanager
    def tx(self):
        """Re-entrant transaction: a nested ``with db.tx()`` joins the outer one."""
        with self._lock:
            outer = self._tx_depth == 0
            if outer:
                self.conn.execute("BEGIN IMMEDIATE")
            self._tx_depth += 1
            try:
                yield self
            except Exception:
                self._tx_depth -= 1
                if outer:
                    self.conn.execute("ROLLBACK")
                raise
            else:
                self._tx_depth -= 1
                if outer:
                    self.conn.execute("COMMIT")

    def execute(self, sql: str, params=()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, params)

    def executemany(self, sql: str, seq) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.executemany(sql, seq)

    def one(self, sql: str, params=()) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(sql, params).fetchone()

    def all(self, sql: str, params=()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self.conn.execute(sql, params).fetchall())

    def setting(self, key: str, default=None):
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    def config(self, key: str, default=None):
        row = self.one("SELECT value FROM config WHERE key=?", (key,))
        return row["value"] if row else default

    def set_config(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO config(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )
