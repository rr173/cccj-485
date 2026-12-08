"""Care station: runs independently, works offline, syncs to the kitchen.

A station holds its own SQLite file.  It can import an interchange file from
the kitchen (packages + plan-time safety snapshots), record feeding offline,
and later hand the records to the kitchen idempotently.  The station never
releases packages and never rewrites a meal it has already recorded.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from .db import Database, STATION_SCHEMA
from .errors import (Conflict, NotFound, PetMealError, ValidationError, digest,
                     jdump, new_id, today, utc_now)
from .planner import MACROS


def _num(value, field, *, lo=None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{field} must be a number")
    f = float(value)
    if lo is not None and f < lo:
        raise ValidationError(f"{field} must be at least {lo}")
    return round(f, 6)


def _text(value, field, *, required=True, max_len=4000):
    if value is None:
        if required:
            raise ValidationError(f"{field} is required")
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{field} must be a string")
    if required and not value.strip():
        raise ValidationError(f"{field} must not be empty")
    if len(value) > max_len:
        raise ValidationError(f"{field} is too long")
    return value.strip()


class StationApp:
    kind = "station"

    def __init__(self, db_path: str, station_id: str, *, trace_gap_policy: str = "strict"):
        self.db = Database(db_path, STATION_SCHEMA)
        self.station_id = station_id
        self.trace_gap_policy = trace_gap_policy
        self._routes()
        self.ensure_identity()

    def close(self):
        self.db.close()

    def config(self, key: str, default=None):
        return self.db.config(key, default)

    def set_token(self, token: str | None) -> None:
        with self.db.tx():
            self.db.set_config("auth_token", token or "")

    def token(self) -> str:
        return self.db.config("auth_token", "") or ""

    def ensure_identity(self) -> None:
        with self.db.tx():
            self.db.set_config("station_id", self.station_id)

    def _routes(self):
        from .http import Router

        r = Router()
        r.add("GET", r"/api/v1/info", self.info)
        r.add("POST", r"/api/v1/interchange/import", self.interchange_import)
        r.add("GET", r"/api/v1/packages", self.packages_get)
        r.add("GET", r"/api/v1/packages/(?P<package_id>[\w\-]+)", self.package_get)
        r.add("POST", r"/api/v1/packages/(?P<package_id>[\w\-]+)/deliver", self.package_deliver)
        r.add("GET", r"/api/v1/meals", self.meals_get)
        r.add("POST", r"/api/v1/feedings", self.feeding_post)
        r.add("POST", r"/api/v1/feedings/(?P<day>[\d\-]+)/(?P<meal>[\w\-]+)", self.feeding_post_by_slot)
        r.add("GET", r"/api/v1/handover", self.handover)
        r.add("POST", r"/api/v1/plan", self.plan)
        r.add("GET", r"/api/v1/pets", self.pets_get)
        r.add("GET", r"/api/v1/pets/(?P<pet_id>[\w\-]+)/ledger", self.day_ledger)
        r.add("POST", r"/api/v1/precheck", self.precheck)
        r.add("PUT", r"/api/v1/pets/(?P<pet_id>[\w\-]+)/precheck", self.precheck_put)
        r.add("GET", r"/api/v1/outbox", self.outbox_get)
        r.add("POST", r"/api/v1/sync", self.sync)
        self.router = r

    @staticmethod
    def _ok(payload, status=200):
        return status, payload

    def info(self, body, meta, query, headers):
        return self._ok({
            "kind": "station",
            "station_id": self.station_id,
            "today": today(),
            "trace_gap_policy": self.trace_gap_policy,
            "catalog_version": self.db.config("catalog_version_id"),
            "kitchen_high_water": int(self.db.config("high_water_dispatch_seq", "0") or 0),
            "outbox_pending": self.db.one(
                "SELECT COUNT(*) AS n FROM local_outbox WHERE synced=0")["n"],
            "packages_in_transit": self.db.one(
                "SELECT COUNT(*) AS n FROM local_package WHERE status='in_transit'")["n"],
            "last_sync_at": self.db.config("last_sync_at"),
        })

    def pets_get(self, body, meta, query, headers):
        rows = [dict(r) for r in self.db.all(
            "SELECT p.pet_id, p.name, p.species, r.servings, "
            "(SELECT COUNT(*) FROM local_allergen a WHERE a.pet_id=p.pet_id) AS allergen_count "
            "FROM local_pet p LEFT JOIN local_requirement r ON r.pet_id=p.pet_id ORDER BY p.name")]
        return self._ok({"station_id": self.station_id, "pets": rows})

    # -------------------------------------------------------------- interchange
    def interchange_import(self, body, meta, query, headers):
        payload = body.get("interchange") if isinstance(body, dict) and "interchange" in body else body
        if not isinstance(payload, dict):
            raise ValidationError("interchange payload must be an object")
        if payload.get("kind") != "station_interchange":
            raise ValidationError("not a station_interchange payload")
        if payload.get("station_id") != self.station_id:
            raise ValidationError("interchange is for a different station",
                                  details={"expected": self.station_id})
        claimed = payload.get("digest")
        unverified = dict(payload)
        unverified.pop("digest", None)
        if claimed and claimed != digest(unverified):
            raise ValidationError("interchange digest does not match its content")
        high_water = int(payload.get("high_water_dispatch_seq") or 0)
        now = utc_now()
        applied = {"packages": 0, "pets": 0, "unchanged": 0, "cancelled_stale": 0}
        with self.db.tx() as t:
            for pet_id, info in (payload.get("pets") or {}).items():
                pet = info.get("pet") or {}
                t.execute(
                    "INSERT INTO local_pet(pet_id, name, species, updated_at) VALUES (?,?,?,?) "
                    "ON CONFLICT(pet_id) DO UPDATE SET name=excluded.name, "
                    "species=excluded.species, updated_at=excluded.updated_at",
                    (pet_id, pet.get("name", pet_id), pet.get("species", "dog"), now),
                )
                t.execute("DELETE FROM local_allergen WHERE pet_id=?", (pet_id,))
                for a in info.get("allergens") or []:
                    t.execute(
                        "INSERT INTO local_allergen(pet_id, substance_id, substance_name, updated_at) "
                        "VALUES (?,?,?,?)",
                        (pet_id, a.get("substance_id"), a.get("name"), now),
                    )
                req = info.get("requirement")
                if req:
                    t.execute(
                        "INSERT INTO local_requirement(pet_id, kcal_min, kcal_max, protein_min, "
                        "protein_max, fat_min, fat_max, calcium_min, calcium_max, portion_min, "
                        "portion_max, servings, source, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(pet_id) DO UPDATE SET kcal_min=excluded.kcal_min, "
                        "kcal_max=excluded.kcal_max, protein_min=excluded.protein_min, "
                        "protein_max=excluded.protein_max, fat_min=excluded.fat_min, "
                        "fat_max=excluded.fat_max, calcium_min=excluded.calcium_min, "
                        "calcium_max=excluded.calcium_max, portion_min=excluded.portion_min, "
                        "portion_max=excluded.portion_max, servings=excluded.servings, "
                        "source=excluded.source, updated_at=excluded.updated_at",
                        (pet_id, req["kcal_min"], req["kcal_max"], req["protein_min"],
                         req["protein_max"], req["fat_min"], req["fat_max"],
                         req["calcium_min"], req["calcium_max"], req["portion_min"],
                         req["portion_max"], req["servings"], req["source"], now),
                    )
                applied["pets"] += 1

            for pkg in payload.get("packages") or []:
                existing = t.one("SELECT * FROM local_package WHERE package_id=?",
                                 (pkg["package_id"],))
                # A meal already recorded locally is terminal; a later
                # interchange never rewrites it.
                local_meal = t.one(
                    "SELECT * FROM local_meal WHERE day=? AND meal=? AND pet_id=?",
                    (pkg["day"], pkg["meal"], pkg["pet_id"]))
                if existing is not None:
                    if local_meal is not None:
                        applied["unchanged"] += 1
                        continue
                    if existing["updated_at"] >= now:
                        applied["unchanged"] += 1
                        continue
                    t.execute("DELETE FROM local_package WHERE package_id=?", (pkg["package_id"],))
                    t.execute("DELETE FROM local_package_batch WHERE package_id=?",
                              (pkg["package_id"],))
                    t.execute("DELETE FROM local_package_allergen WHERE package_id=?",
                              (pkg["package_id"],))
                if local_meal is not None:
                    applied["unchanged"] += 1
                    continue
                # Every exported package arrives as in_transit until the
                # station physically receives it; "released" and
                # "dispatched" both mean it has been sent to us.
                status = "in_transit"
                snapshot = pkg.get("safety_snapshot") or {}
                t.execute(
                    "INSERT INTO local_package(package_id, pet_id, pet_name, species, day, meal, "
                    "station_id, portions_total, kcal, protein, fat, calcium, catalog_version_id, "
                    "status, conflict_flag, conflict_detail, source_exchange_id, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (pkg["package_id"], pkg["pet_id"],
                     (snapshot.get("pet") or {}).get("name", pkg["pet_id"]),
                     (snapshot.get("pet") or {}).get("species", "dog"),
                     pkg["day"], pkg["meal"], self.station_id,
                     int(pkg["portions_total"]), *(float(pkg["totals"][m]) for m in MACROS),
                     pkg["catalog_version_id"], status, 0, None,
                     payload.get("exchange_id"), now),
                )
                batches = snapshot.get("batches") or []
                for batch in batches:
                    t.execute(
                        "INSERT INTO local_package_batch(package_id, batch_id, food_name, portions, "
                        "kcal, protein, fat, calcium, substances_json, trace_gap) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (pkg["package_id"], batch["batch_id"], batch.get("food_name", ""), 0,
                         0, 0, 0, 0, jdump(batch.get("substances") or []),
                         1 if batch.get("trace_gap") else 0),
                    )
                for batch in snapshot.get("batches") or []:
                    for s in batch.get("substances") or []:
                        t.execute(
                            "INSERT OR IGNORE INTO local_package_allergen(package_id, substance_id, "
                            "substance_name) VALUES (?,?,?)",
                            (pkg["package_id"], s["substance_id"], s["substance_name"]),
                        )
                applied["packages"] += 1
            # Packages the kitchen no longer knows about (older high-water) are
            # left untouched; only packages in a new interchange are updated.
            t.execute(
                "INSERT INTO local_exchange(exchange_id, kind, received_at, payload_digest, result_json) "
                "VALUES (?,?,?,?,?) ON CONFLICT(exchange_id) DO NOTHING",
                (payload.get("exchange_id") or "interchange_" + digest(unverified)[:12],
                 "interchange", now, digest(unverified), jdump(applied)),
            )
            self.db.set_config("catalog_version_id", payload.get("catalog_version_id")
                               or (payload.get("packages") or [{}])[0].get("catalog_version_id", "") or "")
            if high_water > int(self.db.config("high_water_dispatch_seq", "0") or 0):
                self.db.set_config("high_water_dispatch_seq", str(high_water))
            self.db.set_config("last_interchange_at", now)
        return self._ok({"station_id": self.station_id, "applied": applied,
                         "catalog_version": self.db.config("catalog_version_id")}, 201)

    # ---------------------------------------------------------------- packages
    def packages_get(self, body, meta, query, headers):
        rows = [dict(r) for r in self.db.all(
            "SELECT package_id, pet_id, pet_name, day, meal, status, portions_total, kcal, protein, "
            "fat, calcium, catalog_version_id, conflict_flag, conflict_detail, delivered_at "
            "FROM local_package ORDER BY day, pet_id, meal")]
        for row in rows:
            row["conflict_detail"] = json.loads(row["conflict_detail"]) if row["conflict_detail"] else None
            meal = self.db.one(
                "SELECT status, consumed_portions, recorded_at FROM local_meal "
                "WHERE day=? AND meal=? AND pet_id=?", (row["day"], row["meal"], row["pet_id"]))
            row["meal_state"] = (
                {"state": meal["status"], "consumed_portions": meal["consumed_portions"],
                 "recorded_at": meal["recorded_at"]}
                if meal else {"state": "unknown", "reason": "no local feeding record"})
        return self._ok({"station_id": self.station_id, "packages": rows})

    def package_get(self, body, meta, query, headers):
        row = self.db.one("SELECT * FROM local_package WHERE package_id=?", (meta["package_id"],))
        if row is None:
            raise NotFound(f"package {meta['package_id']} not found at this station")
        data = dict(row)
        data["conflict_detail"] = json.loads(row["conflict_detail"]) if row["conflict_detail"] else None
        data["batches"] = [dict(r) for r in self.db.all(
            "SELECT batch_id, food_name, trace_gap, substances_json FROM local_package_batch "
            "WHERE package_id=?", (meta["package_id"],))]
        for b in data["batches"]:
            b["substances"] = json.loads(b.pop("substances_json"))
            b["trace_gap"] = bool(b["trace_gap"])
        data["allergens"] = [dict(r) for r in self.db.all(
            "SELECT substance_id, substance_name FROM local_package_allergen WHERE package_id=?",
            (meta["package_id"],))]
        meal = self.db.one("SELECT * FROM local_meal WHERE day=? AND meal=? AND pet_id=?",
                           (row["day"], row["meal"], row["pet_id"]))
        data["meal_state"] = dict(meal) if meal else None
        return self._ok(data)

    def package_deliver(self, body, meta, query, headers):
        """A physical package arrived; unknown until fed/refused is recorded."""
        pid = meta["package_id"]
        with self.db.tx() as t:
            row = t.one("SELECT * FROM local_package WHERE package_id=?", (pid,))
            if row is None:
                raise NotFound(f"package {pid} not found at this station")
            if row["status"] == "in_transit":
                t.execute("UPDATE local_package SET status='delivered', delivered_at=?, updated_at=? "
                          "WHERE package_id=?", (utc_now(), utc_now(), pid))
            elif row["status"] == "delivered":
                return self._ok({"package_id": pid, "already": True,
                                 "delivered_at": row["delivered_at"]})
            else:
                raise Conflict(f"package {pid} is {row['status']} and cannot be delivered",
                               details={"conflict_detail": json.loads(row["conflict_detail"])
                                        if row["conflict_detail"] else None})
        return self._ok({"package_id": pid, "status": "delivered", "event": "package_delivered"},
                        201)

    # -------------------------------------------------------------------- meals
    def meals_get(self, body, meta, query, headers):
        day = query.get("day")
        rows = [dict(r) for r in self.db.all(
            "SELECT day, meal, pet_id, package_id, status, consumed_portions, kcal, protein, fat, "
            "calcium, note, recorded_at, updated_at FROM local_meal "
            "WHERE (? IS NULL OR day=?) ORDER BY day, meal, pet_id", (day, day))]
        return self._ok({"meals": rows})

    def feeding_post_by_slot(self, body, meta, query, headers):
        body = dict(body or {})
        body.setdefault("day", meta["day"])
        body.setdefault("meal", meta["meal"])
        return self.feeding_post(body, {}, {}, {})

    def feeding_post(self, body, meta, query, headers):
        day = _text(body.get("day"), "day")
        meal = _text(body.get("meal"), "meal", max_len=40)
        pet_id = _text(body.get("pet_id"), "pet_id")
        status = body.get("status")
        if status not in ("fed", "refused"):
            raise ValidationError("status must be fed or refused")
        consumed = _num(body.get("consumed_portions", 0 if status == "refused" else None),
                        "consumed_portions", lo=0)
        package_id = body.get("package_id")
        if package_id is not None:
            package_id = _text(package_id, "package_id")
        recorded_at = _text(body.get("recorded_at", utc_now()), "recorded_at", max_len=40)
        note = _text(body.get("note"), "note", required=False)
        event_key = _text(
            body.get("event_key") or f"{day}|{meal}|{pet_id}|{package_id or 'nopkg'}",
            "event_key", max_len=200)
        now = utc_now()
        with self.db.tx() as t:
            meal_row = t.one("SELECT * FROM local_meal WHERE day=? AND meal=? AND pet_id=?",
                             (day, meal, pet_id))
            existing_outbox = t.one("SELECT * FROM local_outbox WHERE event_key=?", (event_key,))
            if existing_outbox is not None:
                if existing_outbox["day"] != day or existing_outbox["meal"] != meal:
                    raise Conflict("event_key is already used for a different meal slot")
                # Retransmission of the same meal: return the original record,
                # even if the caller now says something different.
                return self._ok({
                    "duplicate": True,
                    "event_key": event_key,
                    "meal_state": self._meal_state(t, day, meal, pet_id),
                    "message": "this meal was already recorded; the original record is kept",
                })
            if meal_row is not None:
                raise Conflict(
                    "this meal already has a recorded outcome; partials must use the same "
                    "original event key to be idempotent",
                    details={"day": day, "meal": meal, "pet_id": pet_id,
                             "event_key": meal_row["local_event_key"],
                             "status": meal_row["status"]})
            pkg = None
            if package_id is not None:
                pkg = t.one("SELECT * FROM local_package WHERE package_id=?", (package_id,))
                if pkg is None:
                    raise NotFound(f"package {package_id} not known at this station")
                if pkg["day"] != day or pkg["meal"] != meal or pkg["pet_id"] != pet_id:
                    raise Conflict("package does not belong to this pet's meal slot",
                                   details={"package_day": pkg["day"], "package_meal": pkg["meal"],
                                            "package_pet": pkg["pet_id"]})
                if not body.get("force"):
                    if pkg["conflict_flag"]:
                        raise Conflict(
                            "this package is blocked for this pet (allergen or trace gap); "
                            "feeding can only be recorded with force=true and a note",
                            details={"conflict_detail": json.loads(pkg["conflict_detail"] or "null")})
            if status == "fed" and consumed == 0:
                raise ValidationError("a fed record needs consumed_portions greater than zero; "
                                      "use status=refused for zero intake")
            if pkg is not None:
                planned = int(pkg["portions_total"])
                eaten_ratio = min(consumed / planned, 1.0) if planned else 0.0
                eaten = {m: round(float(pkg[m]) * eaten_ratio, 3) for m in MACROS}
                if consumed > planned:
                    # Partial above the pack is still clamped for daily totals.
                    eaten = {m: float(pkg[m]) for m in MACROS}
            else:
                supplied = body.get("actual_nutrients") or {}
                eaten = {m: _num(supplied.get(m, 0.0), m, lo=0) for m in MACROS}
            payload = {
                "day": day, "meal": meal, "pet_id": pet_id, "package_id": package_id,
                "status": status, "consumed_portions": consumed, "recorded_at": recorded_at,
            }
            payload_digest = digest(payload)
            t.execute(
                "INSERT INTO local_meal(day, meal, pet_id, package_id, status, consumed_portions, "
                "kcal, protein, fat, calcium, note, recorded_at, updated_at, local_event_key) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (day, meal, pet_id, package_id, status, consumed, eaten["kcal"], eaten["protein"],
                 eaten["fat"], eaten["calcium"], note, recorded_at, now, event_key),
            )
            if pkg is not None:
                t.execute("UPDATE local_package SET status='consumed', updated_at=? "
                          "WHERE package_id=?", (now, package_id))
            t.execute(
                "INSERT INTO local_outbox(event_id, event_key, day, meal, pet_id, package_id, status, "
                "consumed_portions, kcal, protein, fat, calcium, recorded_at, payload_digest) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_id("evt"), event_key, day, meal, pet_id, package_id, status, consumed,
                 eaten["kcal"], eaten["protein"], eaten["fat"], eaten["calcium"], recorded_at,
                 payload_digest),
            )
            # Partial feeding is applied to the day's upper-limit ledger.
            self._apply_daily_actual(t, pet_id, day)
        return self._ok({
            "duplicate": False,
            "event_key": event_key,
            "day": day, "meal": meal, "pet_id": pet_id,
            "status": status,
            "consumed_portions": consumed,
            "actual_totals": eaten,
            "meal_state": self._meal_state(self.db, day, meal, pet_id),
            "outbox": "queued for sync",
        }, 201)

    def _meal_state(self, t, day, meal, pet_id):
        row = t.one("SELECT * FROM local_meal WHERE day=? AND meal=? AND pet_id=?",
                    (day, meal, pet_id))
        if row is None:
            return {"state": "unknown", "reason": "no local feeding record"}
        return {"state": row["status"], "consumed_portions": row["consumed_portions"],
                "recorded_at": row["recorded_at"], "event_key": row["local_event_key"]}

    def _apply_daily_actual(self, t, pet_id: str, day: str) -> None:
        """Write partial actuals into the day's upper-limit ledger.

        Each macro is a separate row so a partial meal at 40% counts 40% of
        the registered ceiling, not zero and not the full pack.
        """
        rows = t.all("SELECT * FROM local_meal WHERE pet_id=? AND day=?", (pet_id, day))
        now = utc_now()
        for macro in MACROS:
            value = round(sum(float(r[macro]) for r in rows), 3)
            t.execute(
                "INSERT INTO local_precheck(pet_id, day, macro, observed_value, label, source, updated_at) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(pet_id, day, macro) DO UPDATE SET "
                "observed_value=excluded.observed_value, label=excluded.label, "
                "source=excluded.source, updated_at=excluded.updated_at",
                (pet_id, day, macro, value, "actual_eaten", "local_record", now),
            )

    # ------------------------------------------------------------- local planning
    def _local_requirement(self, pet_id: str) -> dict:
        row = self.db.one("SELECT * FROM local_requirement WHERE pet_id=?", (pet_id,))
        if row is None:
            raise NotFound(f"pet {pet_id} has no requirement at this station")
        return dict(row)

    def _local_allergens(self, pet_id: str) -> list[dict]:
        return [
            {"substance_id": r["substance_id"], "name": r["substance_name"]}
            for r in self.db.all("SELECT substance_id, substance_name FROM local_allergen WHERE pet_id=?",
                                 (pet_id,))
        ]

    def precheck(self, body, meta, query, headers):
        """Offline check: may this station feed its packages?  Read-only."""
        pets = body.get("pet_ids")
        if pets is not None and not isinstance(pets, list):
            raise ValidationError("pet_ids must be a list")
        result = self._precheck(pets)
        return self._ok(result)

    def precheck_put(self, body, meta, query, headers):
        raised = body.get("raise_alerts", True)
        result = self._precheck([meta["pet_id"]], persist=bool(raised))
        return self._ok(result)

    def _precheck(self, pet_ids=None, *, persist=False) -> dict:
        now = utc_now()
        findings = []
        alerts = []
        for pkg in self.db.all("SELECT * FROM local_package ORDER BY day, meal"):
            if pet_ids and pkg["pet_id"] not in pet_ids:
                continue
            allergens = self._local_allergens(pkg["pet_id"])
            batches = []
            for b in self.db.all(
                    "SELECT batch_id, food_name, substances_json, trace_gap FROM local_package_batch "
                    "WHERE package_id=?", (pkg["package_id"],)):
                assessment = {
                    "food_name": b["food_name"],
                    "label_ids": ["food:" + b["food_name"]],
                    "label_names": [b["food_name"]],
                    "substances": json.loads(b["substances_json"]),
                    "trace_gap": bool(b["trace_gap"]),
                    "gap_reasons": ["plan-time trace gap"] if b["trace_gap"] else [],
                }
                from .safety import batch_allergen_check
                check = batch_allergen_check(assessment, allergens, policy=self.trace_gap_policy)
                batches.append({"batch_id": b["batch_id"], "food_name": b["food_name"], **check})
            ok = all(x["ok"] for x in batches)
            meal = self.db.one(
                "SELECT status FROM local_meal WHERE day=? AND meal=? AND pet_id=?",
                (pkg["day"], pkg["meal"], pkg["pet_id"]))
            state = meal["status"] if meal else "unknown"
            findings.append({
                "package_id": pkg["package_id"], "pet_id": pkg["pet_id"],
                "pet_name": pkg["pet_name"], "day": pkg["day"], "meal": pkg["meal"],
                "meal_state": state, "ok": ok, "batches": batches,
            })
            if not ok and persist:
                alerts.append({"package_id": pkg["package_id"], "pet_id": pkg["pet_id"],
                               "day": pkg["day"], "meal": pkg["meal"]})
                with self.db.tx() as t:
                    t.execute(
                        "INSERT INTO local_alert(day, meal, pet_id, code, message, package_id, created_at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (pkg["day"], pkg["meal"], pkg["pet_id"], "allergen_precheck",
                         "; ".join(f"{b['batch_id']}: {b['blocked_by']}" for b in batches if not b["ok"]),
                         pkg["package_id"], now),
                    )
        return {
            "station_id": self.station_id,
            "checked_at": now,
            "ok": all(f["ok"] for f in findings) if findings else True,
            "findings": findings,
            "alerts_raised": len(alerts),
            "basis": "plan-time safety snapshots taken when the kitchen released the packages",
        }

    def _day_ledger(self, pet_id: str, day: str) -> dict:
        """Per-day ledger at the station: actuals, unknown commitments, headroom.

        A package counts at its full planned value until a local feeding
        record supersedes it.  Known refusals count zero.  The ledger is the
        single basis for handover and for any request to the kitchen.
        """
        req = self._local_requirement(pet_id)
        packages = [dict(r) for r in self.db.all(
            "SELECT * FROM local_package WHERE pet_id=? AND day=? AND status IN "
            "('in_transit','delivered','consumed','recalled')", (pet_id, day))]
        meals = {(r["meal"]): dict(r) for r in self.db.all(
            "SELECT * FROM local_meal WHERE pet_id=? AND day=?", (pet_id, day))}
        actual = {m: 0.0 for m in MACROS}
        committed = {m: 0.0 for m in MACROS}
        actual_portions = 0.0
        committed_portions = 0.0
        slots = []
        slot_names = sorted({p["meal"] for p in packages} | set(meals))
        for meal in slot_names:
            pkg = next((p for p in packages if p["meal"] == meal), None)
            rec = meals.get(meal)
            if rec is not None:
                state = rec["status"]
                for m in MACROS:
                    actual[m] += float(rec[m])
                    committed[m] += float(rec[m])
                actual_portions += float(rec["consumed_portions"])
                committed_portions += float(rec["consumed_portions"])
                entry = {"meal": meal, "state": state, "package_id": pkg["package_id"] if pkg else None,
                         "consumed_portions": rec["consumed_portions"],
                         "actual_totals": {m: rec[m] for m in MACROS},
                         "counts_as": "actual" if state == "fed" else "zero_by_record"}
            elif pkg is not None:
                state = "unknown"
                for m in MACROS:
                    committed[m] += float(pkg[m])
                committed_portions += float(pkg["portions_total"])
                entry = {"meal": meal, "state": "unknown", "package_id": pkg["package_id"],
                         "planned_portions": pkg["portions_total"],
                         "planned_totals": {m: pkg[m] for m in MACROS},
                         "counts_as": "full_planned",
                         "rule": "no local record; the kitchen must assume the full planned "
                                 "value, never zero"}
            else:
                entry = {"meal": meal, "state": "unknown", "package_id": None,
                         "counts_as": "unknown_slot",
                         "rule": "a meal slot exists with no package and no record"}
            slots.append(entry)
        headroom = {m: round(float(req[f"{m}_max"]) - committed[m], 3) for m in MACROS}
        return {
            "pet_id": pet_id,
            "day": day,
            "slots": slots,
            "known_actual": {m: round(actual[m], 3) for m in MACROS},
            "known_actual_portions": actual_portions,
            "committed_for_planning": {m: round(committed[m], 3) for m in MACROS},
            "committed_portions": committed_portions,
            "limits": {m: [float(req[f"{m}_min"]), float(req[f"{m}_max"])] for m in MACROS},
            "headroom_to_max": headroom,
            "unknown_slots": sum(1 for s in slots if s["state"] == "unknown"),
            "rule": "unknown meals are committed at full planned value and never treated as zero",
        }

    def day_ledger(self, body, meta, query, headers):
        pet_id = _text(meta.get("pet_id") or query.get("pet_id"), "pet_id")
        day = _text(query.get("day"), "day")
        if self.db.one("SELECT 1 FROM local_pet WHERE pet_id=?", (pet_id,)) is None:
            raise NotFound(f"pet {pet_id} is not known at this station")
        return self._ok(self._day_ledger(pet_id, day))

    def plan(self, body, meta, query, headers):
        """Offline assessment of what, if anything, the kitchen may re-plan.

        The station never releases packages and never re-uses an issued pack.
        If any meal is unknown, the full planned value stays committed; a
        request for a substitute is refused when the remaining headroom cannot
        even fit one minimum-size pack.  Otherwise the station only produces a
        request payload for the kitchen -- it never arranges the pack itself.
        """
        pet_id = _text(body.get("pet_id"), "pet_id")
        day = _text(body.get("day"), "day")
        if self.db.one("SELECT 1 FROM local_pet WHERE pet_id=?", (pet_id,)) is None:
            raise NotFound(f"pet {pet_id} is not known at this station")
        ledger = self._day_ledger(pet_id, day)
        req = self._local_requirement(pet_id)
        cheapest = None
        for pkg in self.db.all(
                "SELECT portions_total, kcal FROM local_package WHERE pet_id=? AND day=? "
                "AND status IN ('in_transit','delivered')", (pet_id, day)):
            if pkg["portions_total"] > 0:
                per_portion = float(pkg["kcal"]) / float(pkg["portions_total"])
                cheapest = per_portion if cheapest is None else min(cheapest, per_portion)
        constraints = []
        over = [m for m in MACROS if ledger["committed_for_planning"][m] > float(req[f"{m}_max"]) + 1e-6]
        if over:
            constraints.append({
                "code": "daily_max_exceeded",
                "ref": over[0],
                "message": "known actuals plus the full planned value of any unknown meals "
                           "already exceed the daily maximum; the kitchen cannot plan further "
                           "packs until this is reconciled with the veterinarian's range",
                "details": {"committed": ledger["committed_for_planning"],
                            "limits": {m: float(req[f"{m}_max"]) for m in MACROS}},
            })
        elif ledger["unknown_slots"] and cheapest is not None \
                and ledger["headroom_to_max"]["kcal"] < cheapest - 1e-6:
            constraints.append({
                "code": "unknown_meal_excludes_replacement",
                "ref": "kcal",
                "message": "one unknown meal leaves less headroom than even one portion; an "
                           "offline substitute would risk exceeding the daily maximum, so it "
                           "is not requested",
                "details": {"headroom": ledger["headroom_to_max"], "cheapest_portion_kcal": cheapest,
                            "unknown_slots": ledger["unknown_slots"]},
            })
        status = "blocked" if constraints else ("unknown_pending" if ledger["unknown_slots"] else "settled")
        request = None
        if status != "blocked":
            missing_servings = []
            if len(ledger["slots"]) < int(req["servings"]):
                missing_servings = [f"meal_{i}" for i in range(len(ledger["slots"]) + 1,
                                                               int(req["servings"]) + 1)]
            request = {
                "kind": "station_replan_request",
                "pet_id": pet_id,
                "day": day,
                "station_id": self.station_id,
                "known_actual": ledger["known_actual"],
                "committed": ledger["committed_for_planning"],
                "headroom": ledger["headroom_to_max"],
                "unknown_slots": ledger["unknown_slots"],
                "missing_meals": missing_servings,
                "rule": "the kitchen plans against committed values; unknown meals are not zero",
            }
        return self._ok({
            "station_id": self.station_id,
            "offline": True,
            "status": status,
            "ledger": ledger,
            "constraints": constraints,
            "kitchen_request": request,
            "note": "the station does not release packages; replacements come from the kitchen",
        })

    # ------------------------------------------------------------------ handover
    def handover(self, body, meta, query, headers):
        """Shift handover: explicit fed / refused / unknown per meal."""
        day_filter = query.get("day")
        packages = [dict(r) for r in self.db.all(
            "SELECT * FROM local_package ORDER BY day, meal, pet_id")]
        meals = {(p["day"], p["meal"], p["pet_id"]): p for p in packages}
        recorded = {(r["day"], r["meal"], r["pet_id"]): dict(r) for r in self.db.all(
            "SELECT * FROM local_meal")}
        extra = [(k, v) for k, v in recorded.items() if k not in meals]
        keys = set(meals) | set(recorded)
        if day_filter:
            keys = {k for k in keys if k[0] == day_filter}
        days = sorted({k[0] for k in keys})
        out = []
        summary = {"fed": [], "refused": [], "unknown": []}
        for day in days:
            day_meals = []
            for key in sorted(k for k in keys if k[0] == day):
                _, meal, pet_id = key
                pkg = meals.get(key)
                rec = recorded.get(key)
                entry = {
                    "day": day, "meal": meal, "pet_id": pet_id,
                    "package_id": pkg["package_id"] if pkg else None,
                    "pet_name": pkg["pet_name"] if pkg else None,
                }
                if rec is None:
                    entry["state"] = "unknown"
                    entry["rule"] = ("no feeding record; treat the full planned value as "
                                     "committed, never as zero")
                    entry["planned_portions"] = pkg["portions_total"] if pkg else None
                    summary["unknown"].append(entry)
                else:
                    entry["state"] = rec["status"]
                    entry["consumed_portions"] = rec["consumed_portions"]
                    entry["actual_totals"] = {m: rec[m] for m in MACROS}
                    entry["recorded_at"] = rec["recorded_at"]
                    summary[rec["status"]].append(entry)
                day_meals.append(entry)
            out.append({"day": day, "meals": day_meals})
        return self._ok({
            "station_id": self.station_id,
            "generated_at": utc_now(),
            "days": out,
            "summary": {k: len(v) for k, v in summary.items()},
            "known": summary["fed"] + summary["refused"],
            "unknown": summary["unknown"],
            "rule": "distinguish fed from unknown at handover; unknown is full-planned commitment",
        })

    # --------------------------------------------------------------- outbox/sync
    def outbox_get(self, body, meta, query, headers):
        rows = [dict(r) for r in self.db.all(
            "SELECT event_id, event_key, day, meal, pet_id, package_id, status, consumed_portions, "
            "kcal, protein, fat, calcium, recorded_at, payload_digest, synced, synced_at, state, "
            "rejected_reason, attempts, last_receipt_json FROM local_outbox ORDER BY recorded_at")]
        for r in rows:
            r["last_receipt"] = json.loads(r["last_receipt_json"]) if r["last_receipt_json"] else None
            r.pop("last_receipt_json", None)
        return self._ok({"station_id": self.station_id,
                         "pending": sum(1 for r in rows if r["state"] == "pending"),
                         "rejected": sum(1 for r in rows if r["state"] == "rejected"),
                         "events": rows})

    def _handover_payload(self) -> dict:
        rec = self.handover(None, None, {}, {})
        _, payload = rec
        events = [
            {"event_key": r["event_key"], "day": r["day"], "meal": r["meal"],
             "pet_id": r["pet_id"], "package_id": r["package_id"], "status": r["status"],
             "consumed_portions": r["consumed_portions"], "recorded_at": r["recorded_at"],
             "payload_digest": r["payload_digest"]}
            for r in self.db.all(
                "SELECT * FROM local_outbox WHERE state='pending' ORDER BY recorded_at")]
        handover = {"days": [
            {"day": d["day"], "meals": [
                {"meal": m["meal"], "pet_id": m["pet_id"], "state": m["state"],
                 "package_id": m["package_id"],
                 "consumed_portions": m.get("consumed_portions", 0)}
                for m in d["meals"]]} for d in payload["days"]]}
        known = payload["known"]
        return {"handover": handover, "events": events,
                "summary": {"unknown": len(payload["unknown"]),
                            "fed": len([x for x in known if x["state"] == "fed"]),
                            "refused": len([x for x in known if x["state"] == "refused"])}}

    def sync(self, body, meta, query, headers):
        """Push unsynced records to the kitchen, idempotently."""
        central_url = body.get("central_url") if body else None
        if not central_url:
            central_url = self.db.config("central_url")
        if not central_url:
            raise ValidationError("central_url is required (or configure it first)",
                                  details={"field": "central_url"})
        token = body.get("central_token") if body else None
        if not token:
            token = self.db.config("central_token")
        if not token:
            raise ValidationError("central_token is required")
        with self.db.tx():
            self.db.set_config("central_url", central_url.rstrip("/"))
        local_token = body.get("station_token") if body else None
        if local_token:
            with self.db.tx():
                self.db.set_config("station_token", local_token)
        pending = [dict(r) for r in self.db.all(
            "SELECT * FROM local_outbox WHERE state='pending' ORDER BY recorded_at")]
        handover = self._handover_payload()
        exchange_id = body.get("exchange_id") or new_id("exc")
        req_body = {
            "station_id": self.station_id,
            "exchange_id": exchange_id,
            "kind": "handover_report",
            "handover": handover["handover"],
            "events": handover["events"],
            "digest": digest(handover),
        }
        payload = json.dumps(req_body).encode()
        request = urllib.request.Request(
            central_url.rstrip("/") + "/api/v1/stations/%s/report" % self.station_id,
            data=payload, method="POST",
            headers={"Content-Type": "application/json",
                     "X-Central-Token": token,
                     "X-Station-Id": self.station_id})
        try:
            with urllib.request.urlopen(request, timeout=15) as resp:
                reply = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read().decode("utf-8"))
            except Exception:
                detail = {"http_status": exc.code}
            raise PetMealError("kitchen rejected the sync",
                               details={"reply": detail}) from exc
        except urllib.error.URLError as exc:
            raise Conflict("kitchen unreachable; records stay queued for the next sync",
                           details={"reason": str(exc.reason)})
        now = utc_now()
        with self.db.tx() as t:
            for ev in pending:
                receipt = self._find_receipt(reply, ev["event_key"])
                if receipt is None:
                    self.db.execute(
                        "UPDATE local_outbox SET attempts=attempts+1, last_receipt_json=? "
                        "WHERE event_id=?", (jdump(reply), ev["event_id"]))
                    continue
                if receipt.get("error"):
                    # Validation/conflict rejections are not retried blindly;
                    # they are left visible for an operator to reconcile.
                    non_retryable = receipt["error"] in ("conflict", "validation", "not_found")
                    t.execute(
                        "UPDATE local_outbox SET attempts=attempts+1, last_receipt_json=?, "
                        "state=?, rejected_reason=?, synced_at=? WHERE event_id=?",
                        (jdump(receipt),
                         "rejected" if non_retryable else "pending",
                         None if not non_retryable else
                         f"{receipt['error']}: {receipt.get('message')}",
                         now if non_retryable else ev["synced_at"],
                         ev["event_id"]))
                    continue
                t.execute(
                    "UPDATE local_outbox SET synced=1, synced_at=?, state='synced', attempts=attempts+1, "
                    "last_receipt_json=? WHERE event_id=?",
                    (now, jdump(receipt), ev["event_id"]))
            self.db.set_config("last_sync_at", now)
        return self._ok({
            "station_id": self.station_id,
            "exchange_id": exchange_id,
            "pending_sent": len(pending),
            "pending_confirmed": sum(1 for ev in pending if any(
                r.get("event_key") == ev["event_key"] and not r.get("error") and
                (r.get("duplicate") or r.get("event_id")) for r in reply.get("results", []))),
            "kitchen_reply": reply,
            "unknown_meals_reported": handover["summary"]["unknown"],
            "note": "a meal sent again keeps the kitchen's original record",
        }, 201)

    def _find_receipt(self, reply, event_key):
        for r in reply.get("results", []):
            if r.get("event_key") == event_key:
                return r
        return None
