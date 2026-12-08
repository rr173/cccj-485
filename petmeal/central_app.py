"""Central meal kitchen: the only writer of released packages."""

from __future__ import annotations

import base64
import json

from .catalog import Catalog, CatalogView, normalize_term
from .db import CENTRAL_SCHEMA, Database
from .errors import (Conflict, NotFound, PetMealError, ValidationError,
                     digest, jdump, new_id, today, utc_now)
from .planner import find_replacement, plan_day
from .reimbursement import register_reimbursement_routes
from .safety import MACROS, new_version_allergy_hit

MEAL_NAMES = ("breakfast", "lunch", "dinner", "snack", "extra")


def _int(value, field, *, lo=None, hi=None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{field} must be an integer")
    if lo is not None and value < lo:
        raise ValidationError(f"{field} must be at least {lo}", details={"field": field})
    if hi is not None and value > hi:
        raise ValidationError(f"{field} must be at most {hi}", details={"field": field})
    return value


def _num(value, field, *, lo=None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{field} must be a number")
    f = float(value)
    if lo is not None and f < lo:
        raise ValidationError(f"{field} must be at least {lo}", details={"field": field})
    return f


def _text(value, field, *, required=True, max_len=4000):
    if value is None:
        if required:
            raise ValidationError(f"{field} is required", details={"field": field})
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{field} must be a string", details={"field": field})
    if required and not value.strip():
        raise ValidationError(f"{field} must not be empty", details={"field": field})
    if len(value) > max_len:
        raise ValidationError(f"{field} is too long", details={"field": field})
    return value.strip()


class CentralApp:
    kind = "central"

    def __init__(self, db_path: str, *, trace_gap_policy: str = "strict"):
        self.db = Database(db_path, CENTRAL_SCHEMA)
        self.catalog = Catalog(self.db)
        self.trace_gap_policy = trace_gap_policy
        self._token = None
        self._routes()

    # ----------------------------------------------------------------- plumbing
    def close(self):
        self.db.close()

    def config(self, key: str, default=None):
        return self.db.setting(key, default)

    def set_token(self, token: str | None) -> None:
        with self.db.tx():
            self.db.set_setting("auth_token", token or "")

    def token(self) -> str:
        return self.db.setting("auth_token", "") or ""

    def _routes(self):
        from .http import Router

        r = Router()
        r.add("GET", r"/api/v1/info", self.info)
        r.add("GET", r"/api/v1/stations", self.stations_get)
        r.add("POST", r"/api/v1/stations", self.stations_post)
        r.add("PATCH", r"/api/v1/stations/(?P<station_id>[\w\-]+)", self.station_patch)
        r.add("GET", r"/api/v1/stations/(?P<station_id>[\w\-]+)/interchange", self.station_interchange)
        r.add("GET", r"/api/v1/pets", self.pets_get)
        r.add("POST", r"/api/v1/pets", self.pets_post)
        r.add("GET", r"/api/v1/pets/(?P<pet_id>[\w\-]+)", self.pet_get)
        r.add("PATCH", r"/api/v1/pets/(?P<pet_id>[\w\-]+)", self.pet_patch)
        r.add("PUT", r"/api/v1/pets/(?P<pet_id>[\w\-]+)/allergens", self.allergens_put)
        r.add("PUT", r"/api/v1/pets/(?P<pet_id>[\w\-]+)/requirement", self.requirement_put)
        r.add("GET", r"/api/v1/batches", self.batches_get)
        r.add("POST", r"/api/v1/batches", self.batches_post)
        r.add("GET", r"/api/v1/catalog", self.catalog_get)
        r.add("GET", r"/api/v1/catalog/labels", self.labels_get)
        r.add("GET", r"/api/v1/catalog/labels/(?P<label_id>[\w\-]+)", self.label_get)
        r.add("POST", r"/api/v1/catalog/labels/(?P<label_id>[\w\-]+)/gap", self.label_gap)
        r.add("POST", r"/api/v1/catalog/imports", self.catalog_import)
        r.add("GET", r"/api/v1/catalog/imports", self.catalog_imports_get)
        r.add("POST", r"/api/v1/catalog/imports/publish", self.catalog_publish)
        r.add("POST", r"/api/v1/catalog/withdraw", self.catalog_withdraw)
        r.add("POST", r"/api/v1/catalog/versions", self.catalog_version_post)
        r.add("GET", r"/api/v1/catalog/versions", self.catalog_versions_get)
        r.add("GET", r"/api/v1/catalog/versions/(?P<version_id>[\w\-]+)", self.catalog_version_get)
        r.add("POST", r"/api/v1/menus/preview", self.menu_preview)
        r.add("POST", r"/api/v1/menus", self.menu_create)
        r.add("GET", r"/api/v1/menus", self.menus_get)
        r.add("GET", r"/api/v1/menus/(?P<menu_id>[\w\-]+)", self.menu_get)
        r.add("POST", r"/api/v1/menus/(?P<menu_id>[\w\-]+)/release", self.menu_release)
        r.add("GET", r"/api/v1/packages", self.packages_get)
        r.add("GET", r"/api/v1/packages/(?P<package_id>[\w\-]+)", self.package_get)
        r.add("POST", r"/api/v1/packages/(?P<package_id>[\w\-]+)/replacement-preview",
              self.replacement_preview)
        r.add("POST", r"/api/v1/dispatches", self.dispatch)
        r.add("GET", r"/api/v1/dispatches", self.dispatches_get)
        r.add("POST", r"/api/v1/feed-events", self.feed_event)
        r.add("GET", r"/api/v1/stations/(?P<station_id>[\w\-]+)/handover", self.handover)
        r.add("POST", r"/api/v1/stations/(?P<station_id>[\w\-]+)/report", self.station_report)
        r.add("POST", r"/api/v1/impacts", self.impact_run)
        r.add("GET", r"/api/v1/impacts", self.impacts_get)
        r.add("GET", r"/api/v1/impacts/(?P<run_id>[\w\-]+)", self.impact_get)
        r.add("POST", r"/api/v1/impacts/(?P<run_id>[\w\-]+)/apply", self.impact_apply)
        r.add("GET", r"/api/v1/traceability", self.traceability)
        r.add("POST", r"/api/v1/exchanges", self.exchange_post)
        register_reimbursement_routes(self, r)
        self.router = r

    @staticmethod
    def _ok(payload, status=200):
        return status, payload

    # ------------------------------------------------------------------ info
    def info(self, body, meta, query, headers):
        head = self.db.one("SELECT version_id FROM catalog_version ORDER BY seq DESC LIMIT 1")
        last_dispatch = self.db.one("SELECT seq FROM dispatch_event ORDER BY seq DESC LIMIT 1")
        return self._ok(
            {
                "kind": "central",
                "today": today(),
                "trace_gap_policy": self.trace_gap_policy,
                "catalog_version": head["version_id"] if head else None,
                "dispatch_seq": last_dispatch["seq"] if last_dispatch else 0,
                "stations": [r["station_id"] for r in self.db.all("SELECT station_id FROM station ORDER BY station_id")],
                "pets": self.db.one("SELECT COUNT(*) AS n FROM pet")["n"],
            }
        )

    # --------------------------------------------------------------- stations
    def stations_get(self, body, meta, query, headers):
        rows = [dict(r) for r in self.db.all(
            "SELECT station_id, name, mode, updated_at FROM station ORDER BY station_id")]
        return self._ok({"stations": rows})

    def stations_post(self, body, meta, query, headers):
        sid = _text(body.get("station_id"), "station_id")
        name = _text(body.get("name"), "name")
        mode = body.get("mode", "online")
        if mode not in ("online", "offline", "unknown"):
            raise ValidationError("mode must be online, offline or unknown")
        now = utc_now()
        with self.db.tx() as t:
            row = t.one("SELECT station_id FROM station WHERE station_id=?", (sid,))
            if row is not None:
                raise Conflict(f"station {sid} already exists")
            t.execute("INSERT INTO station(station_id, name, mode, updated_at) VALUES (?,?,?,?)",
                      (sid, name, mode, now))
        return self._ok({"station_id": sid, "name": name, "mode": mode}, 201)

    def station_patch(self, body, meta, query, headers):
        sid = meta["station_id"]
        row = self.db.one("SELECT * FROM station WHERE station_id=?", (sid,))
        if row is None:
            raise NotFound(f"station {sid} not found")
        mode = body.get("mode")
        if mode not in ("online", "offline", "unknown"):
            raise ValidationError("mode must be online, offline or unknown")
        with self.db.tx() as t:
            t.execute("UPDATE station SET mode=?, updated_at=? WHERE station_id=?",
                      (mode, utc_now(), sid))
        return self._ok({"station_id": sid, "mode": mode})

    def station_interchange(self, body, meta, query, headers):
        """Export packages + plan-time snapshots for a station working offline."""
        sid = meta["station_id"]
        if self.db.one("SELECT 1 FROM station WHERE station_id=?", (sid,)) is None:
            raise NotFound(f"station {sid} not found")
        return self._ok(self._interchange_payload(sid))

    # -------------------------------------------------------------------- pets
    def pets_get(self, body, meta, query, headers):
        rows = [dict(r) for r in self.db.all(
            "SELECT p.pet_id, p.name, p.species, p.station_id, s.name AS station_name, p.code, "
            "p.notes, r.kcal_min, r.kcal_max, r.protein_min, r.protein_max, r.fat_min, r.fat_max, "
            "r.calcium_min, r.calcium_max, r.portion_min, r.portion_max, r.servings, r.source AS requirement_source "
            "FROM pet p JOIN station s ON s.station_id=p.station_id "
            "LEFT JOIN feeding_requirement r ON r.pet_id=p.pet_id ORDER BY p.name")]
        return self._ok({"pets": rows})

    def pets_post(self, body, meta, query, headers):
        pid = body.get("pet_id") or new_id("pet")
        pid = _text(pid, "pet_id")
        name = _text(body.get("name"), "name")
        species = body.get("species")
        if species not in ("cat", "dog"):
            raise ValidationError("species must be cat or dog")
        station_id = _text(body.get("station_id"), "station_id")
        code = _text(body.get("code"), "code", required=False)
        notes = _text(body.get("notes"), "notes", required=False)
        now = utc_now()
        with self.db.tx() as t:
            if t.one("SELECT 1 FROM station WHERE station_id=?", (station_id,)) is None:
                raise NotFound(f"station {station_id} not found")
            if t.one("SELECT 1 FROM pet WHERE pet_id=?", (pid,)) is not None:
                raise Conflict(f"pet {pid} already exists")
            t.execute("INSERT INTO pet(pet_id, name, species, station_id, code, notes, created_at) "
                      "VALUES (?,?,?,?,?,?,?)", (pid, name, species, station_id, code, notes, now))
        return self._ok({"pet_id": pid, "name": name, "species": species,
                         "station_id": station_id}, 201)

    def _pet(self, pet_id: str) -> dict:
        row = self.db.one(
            "SELECT p.pet_id, p.name, p.species, p.station_id, s.name AS station_name FROM pet p "
            "JOIN station s ON s.station_id=p.station_id WHERE p.pet_id=?", (pet_id,))
        if row is None:
            raise NotFound(f"pet {pet_id} not found")
        return dict(row)

    def pet_get(self, body, meta, query, headers):
        pet = self._pet(meta["pet_id"])
        allergens = [dict(r) for r in self.db.all(
            "SELECT pa.substance_id, s.name, pa.source, pa.notes FROM pet_allergen pa "
            "JOIN substance s ON s.substance_id=pa.substance_id WHERE pa.pet_id=? ORDER BY s.name",
            (pet["pet_id"],))]
        req = self.db.one("SELECT * FROM feeding_requirement WHERE pet_id=?", (pet["pet_id"],))
        return self._ok({"pet": pet, "allergens": allergens,
                         "requirement": dict(req) if req else None})

    def pet_patch(self, body, meta, query, headers):
        pet = self._pet(meta["pet_id"])
        updates = {}
        if "name" in body:
            updates["name"] = _text(body["name"], "name")
        if "station_id" in body:
            sid = _text(body["station_id"], "station_id")
            if self.db.one("SELECT 1 FROM station WHERE station_id=?", (sid,)) is None:
                raise NotFound(f"station {sid} not found")
            updates["station_id"] = sid
        if "notes" in body:
            updates["notes"] = _text(body["notes"], "notes", required=False)
        if not updates:
            raise ValidationError("nothing to update")
        sets = ", ".join(f"{k}=?" for k in updates)
        with self.db.tx() as t:
            t.execute(f"UPDATE pet SET {sets} WHERE pet_id=?", (*updates.values(), pet["pet_id"]))
        return self._ok({"updated": sorted(updates), "pet_id": pet["pet_id"]})

    def allergens_put(self, body, meta, query, headers):
        pet = self._pet(meta["pet_id"])
        items = body.get("allergens")
        if not isinstance(items, list):
            raise ValidationError("allergens must be a list")
        prepared = []
        for item in items:
            if not isinstance(item, dict):
                raise ValidationError("each allergen must be an object")
            name = _text(item.get("name"), "allergen name")
            norm = normalize_term(name)
            source = _text(item.get("source", "veterinarian"), "source")
            notes = _text(item.get("notes"), "notes", required=False)
            prepared.append((norm, name, source, notes))
        now = utc_now()
        with self.db.tx() as t:
            t.execute("DELETE FROM pet_allergen WHERE pet_id=?", (pet["pet_id"],))
            for norm, name, source, notes in prepared:
                sub = t.one("SELECT substance_id FROM substance WHERE name=?", (norm,))
                if sub is None:
                    substance_id = new_id("sub")
                    t.execute("INSERT INTO substance(substance_id, name, kind) "
                              "VALUES (?, ?, 'ingredient')",
                              (substance_id, norm))
                else:
                    substance_id = sub["substance_id"]
                t.execute(
                    "INSERT INTO pet_allergen(pet_id, substance_id, source, notes, created_at) "
                    "VALUES (?,?,?,?,?)",
                    (pet["pet_id"], substance_id, source, notes, now),
                )
        return self._ok({"pet_id": pet["pet_id"],
                         "allergens": [{"name": name, "substance_id": None} for _, name, _, _ in prepared],
                         "count": len(prepared)})

    def requirement_put(self, body, meta, query, headers):
        pet = self._pet(meta["pet_id"])
        ranges = {}
        for m in MACROS:
            lo = _num(body.get(f"{m}_min"), f"{m}_min", lo=0)
            hi = _num(body.get(f"{m}_max"), f"{m}_max", lo=0)
            if hi < lo:
                raise ValidationError(f"{m}_max must be at least {m}_min")
            ranges[f"{m}_min"] = lo
            ranges[f"{m}_max"] = hi
        p_lo = _int(body.get("portion_min"), "portion_min", lo=0)
        p_hi = _int(body.get("portion_max"), "portion_max", lo=0)
        if p_hi < p_lo:
            raise ValidationError("portion_max must be at least portion_min")
        servings = _int(body.get("servings", 3), "servings", lo=1, hi=8)
        if p_lo < servings:
            raise ValidationError("portion_min must cover at least one portion per meal",
                                  details={"servings": servings})
        source = _text(body.get("source"), "source")
        now = utc_now()
        with self.db.tx() as t:
            t.execute(
                "INSERT INTO feeding_requirement(pet_id, kcal_min, kcal_max, protein_min, "
                "protein_max, fat_min, fat_max, calcium_min, calcium_max, portion_min, "
                "portion_max, servings, source, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(pet_id) DO UPDATE SET kcal_min=excluded.kcal_min, "
                "kcal_max=excluded.kcal_max, protein_min=excluded.protein_min, "
                "protein_max=excluded.protein_max, fat_min=excluded.fat_min, "
                "fat_max=excluded.fat_max, calcium_min=excluded.calcium_min, "
                "calcium_max=excluded.calcium_max, portion_min=excluded.portion_min, "
                "portion_max=excluded.portion_max, servings=excluded.servings, "
                "source=excluded.source, updated_at=excluded.updated_at",
                (pet["pet_id"], ranges["kcal_min"], ranges["kcal_max"], ranges["protein_min"],
                 ranges["protein_max"], ranges["fat_min"], ranges["fat_max"],
                 ranges["calcium_min"], ranges["calcium_max"], p_lo, p_hi, servings, source, now),
            )
        return self._ok({"pet_id": pet["pet_id"], "requirement": {**ranges,
                         "portion_min": p_lo, "portion_max": p_hi, "servings": servings,
                         "source": source}})

    def _requirement(self, pet_id: str) -> dict:
        row = self.db.one("SELECT * FROM feeding_requirement WHERE pet_id=?", (pet_id,))
        if row is None:
            raise NotFound(f"pet {pet_id} has no registered feeding requirement")
        return dict(row)

    def _allergens(self, pet_id: str) -> list[dict]:
        return [
            {"substance_id": r["substance_id"], "name": r["name"], "source": r["source"]}
            for r in self.db.all(
                "SELECT pa.substance_id, s.name, pa.source FROM pet_allergen pa "
                "JOIN substance s ON s.substance_id=pa.substance_id WHERE pa.pet_id=?",
                (pet_id,))
        ]

    # ----------------------------------------------------------------- batches
    def batches_get(self, body, meta, query, headers):
        rows = [dict(r) for r in self.db.all(
            "SELECT batch_id, food_name, supplier_lot, available_portions, kcal, protein, fat, "
            "calcium, trace_gap, gap_reason, received_at, note FROM ingredient_batch "
            "ORDER BY batch_id")]
        view = self._view_or_none()
        for row in rows:
            row["trace_gap"] = bool(row["trace_gap"])
            if view:
                row["catalog"] = view.trace_assessment(row["food_name"])
                if row["trace_gap"]:
                    row["catalog"]["trace_gap"] = True
                    if row["gap_reason"]:
                        row["catalog"]["gap_reasons"] = list(
                            row["catalog"].get("gap_reasons") or []) + [row["gap_reason"]]
        return self._ok({"batches": rows})

    def batches_post(self, body, meta, query, headers):
        batch_id = _text(body.get("batch_id") or new_id("bat"), "batch_id")
        food_name = _text(body.get("food_name"), "food_name")
        portions = _int(body.get("available_portions"), "available_portions", lo=0)
        macros = {m: _num(body.get(m), m, lo=0) for m in MACROS}
        supplier_lot = _text(body.get("supplier_lot"), "supplier_lot", required=False)
        note = _text(body.get("note"), "note", required=False)
        trace_gap = body.get("trace_gap", False)
        if not isinstance(trace_gap, bool):
            raise ValidationError("trace_gap must be a boolean", details={"field": "trace_gap"})
        gap_reason = _text(body.get("gap_reason"), "gap_reason", required=False)
        if gap_reason and not trace_gap:
            trace_gap = True
        view = self._view_or_none()
        assessment = view.trace_assessment(food_name) if view else None
        now = utc_now()
        with self.db.tx() as t:
            if t.one("SELECT 1 FROM ingredient_batch WHERE batch_id=?", (batch_id,)):
                raise Conflict(f"batch {batch_id} already exists")
            t.execute(
                "INSERT INTO ingredient_batch(batch_id, food_name, supplier_lot, available_portions, "
                "kcal, protein, fat, calcium, trace_gap, gap_reason, received_at, note) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (batch_id, food_name, supplier_lot, portions, macros["kcal"], macros["protein"],
                 macros["fat"], macros["calcium"], 1 if trace_gap else 0, gap_reason, now, note),
            )
        return self._ok({"batch_id": batch_id, "food_name": food_name,
                         "available_portions": portions, "catalog": assessment}, 201)

    def _view_or_none(self) -> CatalogView | None:
        head = self.db.one("SELECT version_id FROM catalog_version ORDER BY seq DESC LIMIT 1")
        if head is None:
            return None
        return self.catalog.current_view(head["version_id"])

    def _current_view(self) -> CatalogView:
        view = self._view_or_none()
        if view is None:
            raise ValidationError("no catalogue version exists; import and publish a catalogue first")
        return view

    # --------------------------------------------------------------- catalogue
    def catalog_get(self, body, meta, query, headers):
        head = self.db.one("SELECT * FROM catalog_version ORDER BY seq DESC LIMIT 1")
        if head is None:
            raise NotFound("no catalogue version exists yet")
        version = self.catalog.get_version(head["version_id"])
        return self._ok({"version": version, "checksum_fields": ["entries", "gaps"]})

    def labels_get(self, body, meta, query, headers):
        return self._ok({"labels": self.catalog.labels()})

    def label_get(self, body, meta, query, headers):
        data = self.catalog.label_view(meta["label_id"])
        view = self._view_or_none()
        data["in_current_version"] = (
            self.catalog.current_view() .substances_for_label(meta["label_id"]) if view else []
        )
        return self._ok(data)

    def label_gap(self, body, meta, query, headers):
        reason = body.get("reason")
        if reason is not None:
            reason = _text(reason, "reason")
        result = self.catalog.set_gap(meta["label_id"], reason=reason)
        return self._ok(result)

    def catalog_import(self, body, meta, query, headers):
        observations = body.get("observations")
        if observations is None and body.get("csv") is not None:
            observations = parse_catalog_csv(_text(body["csv"], "csv", max_len=1_000_000))
        if observations is None and body.get("csv_base64") is not None:
            try:
                decoded = base64.b64decode(body["csv_base64"]).decode("utf-8")
            except Exception as exc:
                raise ValidationError("csv_base64 is not valid base64 UTF-8") from exc
            observations = parse_catalog_csv(decoded)
        if observations is None:
            raise ValidationError("provide observations, csv or csv_base64")
        result = self.catalog.import_observations(
            observations,
            source_file=body.get("source_file"),
            source_sha=body.get("source_sha"),
            import_id=body.get("import_id"),
            note=body.get("note"),
        )
        labels = self.catalog.labels()
        return self._ok({**result, "labels": labels}, 201)

    def catalog_imports_get(self, body, meta, query, headers):
        return self._ok({"imports": self.catalog.imports()})

    def catalog_publish(self, body, meta, query, headers):
        note = _text(body.get("note"), "note", required=False) if body else None
        result = self.catalog.publish_latest_import(note=note)
        return self._ok(result, 201)

    def catalog_withdraw(self, body, meta, query, headers):
        alias_term = _text(body.get("alias_term"), "alias_term")
        reason = _text(body.get("reason", "operator correction"), "reason")
        return self._ok(self.catalog.withdraw_term(alias_term, reason=reason))

    def catalog_version_post(self, body, meta, query, headers):
        note = _text(body.get("note"), "note", required=False) if body else None
        version = self.catalog.freeze_version(note=note)
        return self._ok({"version": version}, 201)

    def catalog_versions_get(self, body, meta, query, headers):
        return self._ok({"versions": self.catalog.versions()})

    def catalog_version_get(self, body, meta, query, headers):
        return self._ok({"version": self.catalog.get_version(meta["version_id"])})

    # -------------------------------------------------------------------- menus
    def _meal_labels(self, servings: int, requested) -> list[str]:
        if requested is None:
            return ["meal_1", "meal_2", "meal_3"][:servings]
        if not isinstance(requested, list) or len(requested) != servings:
            raise ValidationError(f"meals must list exactly {servings} names")
        names = []
        for name in requested:
            name = _text(name, "meal name")
            if len(name) > 40:
                raise ValidationError("meal name is too long")
            if name in names:
                raise ValidationError("meal names must be unique")
            names.append(name)
        return names

    def menu_preview(self, body, meta, query, headers):
        pet_id = _text(body.get("pet_id"), "pet_id")
        day = body.get("day")
        pet = self._pet(pet_id)
        view = self._current_view()
        if day is None:
            day = today()
        from .errors import parse_day
        parse_day(day)
        if body.get("catalog_version_id") and body["catalog_version_id"] != view.version_id:
            view = self.catalog.current_view(body["catalog_version_id"])
        req = self._requirement(pet_id)
        allergens = self._allergens(pet_id)
        servings = _int(body.get("servings", req["servings"]), "servings", lo=1, hi=8)
        if body.get("requirement"):
            raise ValidationError(
                "custom requirement ranges are not accepted; register them with the veterinarian "
                "through PUT /pets/{pet_id}/requirement")
        plan = plan_day(self.db, pet, req, day, view, allergens,
                        policy=self.trace_gap_policy, servings=servings,
                        meal_labels=self._meal_labels(servings, body.get("meals")))
        return self._ok(plan)

    def _committed_already(self, pet_id: str, day: str, exclude_menu_id: str) -> dict:
        """Nutrients already fixed for a pet's day by other released menus.

        Packages created by the menu being revised are excluded; anything
        released for the same pet/day from another menu counts at its planned
        value, so a revision cannot silently double the day.
        """
        totals = {m: 0.0 for m in MACROS}
        portions = 0
        rows = self.db.all(
            "SELECT p.portions_total, p.kcal, p.protein, p.fat, p.calcium, p.meal FROM package p "
            "JOIN menu_version m ON m.menu_id=p.menu_id "
            "WHERE p.pet_id=? AND p.day=? AND p.status IN ('released','dispatched') "
            "AND m.menu_id<>? AND m.status<>'closed'",
            (pet_id, day, exclude_menu_id))
        for r in rows:
            portions += int(r["portions_total"])
            for m in MACROS:
                totals[m] += float(r[m])
        return {"totals": totals, "portions": portions}

    def menu_create(self, body, meta, query, headers):
        pet_id = _text(body.get("pet_id"), "pet_id")
        day = _text(body.get("day"), "day")
        from .errors import parse_day
        parse_day(day)
        pet = self._pet(pet_id)
        view = self._current_view()
        req = self._requirement(pet_id)
        allergens = self._allergens(pet_id)
        servings = _int(body.get("servings", req["servings"]), "servings", lo=1, hi=8)
        meal_labels = self._meal_labels(servings, body.get("meals"))
        if body.get("catalog_version_id") and body["catalog_version_id"] != view.version_id:
            raise ValidationError(
                "menus are planned against the current catalogue version",
                details={"current": view.version_id})
        committed = self._committed_already(pet_id, day, "")
        if committed["portions"]:
            raise Conflict(
                "this pet already has released packages for the day; revise the existing menu "
                "instead so portions are not double-issued",
                details=committed)
        plan = plan_day(self.db, pet, req, day, view, allergens,
                        policy=self.trace_gap_policy, servings=servings,
                        meal_labels=meal_labels)
        menu_id = new_id("menu")
        now = utc_now()
        status = "draft" if plan["status"] == "ok" else "blocked"
        with self.db.tx() as t:
            t.execute(
                "INSERT INTO menu_version(menu_id, seq, pet_id, day, catalog_version_id, purpose, "
                "status, created_at, note) VALUES (?,?,?,?,?,?,?,?,?)",
                (menu_id, self._next_menu_seq(t), pet_id, day, view.version_id,
                 body.get("purpose", "daily_plan"), status, now, body.get("note")),
            )
            for meal_name, meal in plan["meals"].items():
                for item in meal["items"]:
                    t.execute(
                        "INSERT INTO menu_version_item(menu_id, meal, batch_id, portions, kcal, "
                        "protein, fat, calcium) VALUES (?,?,?,?,?,?,?,?)",
                        (menu_id, meal_name, item["batch_id"], item["portions"], item["kcal"],
                         item["protein"], item["fat"], item["calcium"]),
                    )
            for c in plan["constraints"]:
                t.execute(
                    "INSERT INTO menu_constraint(menu_id, meal, code, ref, message) VALUES (?,?,?,?,?)",
                    (menu_id, c["meal"], c["code"], c["ref"], c["message"]),
                )
            if plan["status"] == "ok" and body.get("auto_release"):
                self._release_menu_tx(t, menu_id, allergens, view)
                status = "released"
        response = {"menu_id": menu_id, "status": status, "plan": plan}
        if status == "released":
            receipt = self.db.one("SELECT * FROM release_receipt WHERE menu_id=?", (menu_id,))
            response["receipt"] = json.loads(receipt["payload_json"])
        return self._ok(response, 201)

    @staticmethod
    def _next_menu_seq(conn) -> int:
        row = conn.execute("SELECT seq FROM menu_version ORDER BY seq DESC LIMIT 1").fetchone()
        return (row["seq"] + 1) if row else 1

    def _batch_snapshot(self, food_name: str, view: CatalogView, *,
                        batch_trace_gap: bool = False,
                        batch_gap_reason: str | None = None) -> dict:
        assessment = view.trace_assessment(food_name)
        trace_gap = assessment["trace_gap"] or batch_trace_gap
        reasons = list(assessment["gap_reasons"])
        if batch_trace_gap and batch_gap_reason:
            reasons.append(batch_gap_reason)
        return {
            "food_name": food_name,
            "label_ids": assessment["label_ids"],
            "label_names": assessment["label_names"],
            "substances": assessment["substances"],
            "trace_gap": trace_gap,
            "gap_reasons": reasons,
            "aliases": sorted(
                {e["normalized_term"] for lid in assessment["label_ids"]
                 for e in view.label_entries(lid)}
                | (assessment["label_ids"] and set() or set())
            ),
        }

    def _release_menu_tx(self, t, menu_id: str, allergens: list[dict], view: CatalogView) -> dict:
        menu = t.one("SELECT * FROM menu_version WHERE menu_id=?", (menu_id,))
        if menu is None:
            raise NotFound(f"menu {menu_id} not found")
        if menu["status"] not in ("draft", "blocked"):
            raise Conflict(f"menu {menu_id} is already {menu['status']}")
        rows = t.all("SELECT * FROM menu_version_item WHERE menu_id=?", (menu_id,))
        if not rows:
            raise Conflict("a menu without placed meals cannot be released; see its constraints")
        req = self._requirement(menu["pet_id"])
        pet = self._pet(menu["pet_id"])
        station = t.one("SELECT * FROM station WHERE station_id=?", (pet["station_id"],))
        # Re-check each batch against the same catalogue state the menu used.
        checks = {}
        for r in rows:
            if r["batch_id"] not in checks:
                batch = t.one("SELECT food_name, trace_gap, gap_reason FROM ingredient_batch "
                              "WHERE batch_id=?", (r["batch_id"],))
                checks[r["batch_id"]] = self._batch_snapshot(
                    batch["food_name"], view, batch_trace_gap=bool(batch["trace_gap"]),
                    batch_gap_reason=batch["gap_reason"])
        from .safety import snapshot_allergy_check
        snapshot_ok = snapshot_allergy_check(
            {"pet": {"allergens": allergens}, "batches": list(checks.values()),
             "trace_gap_policy": self.trace_gap_policy})
        if not snapshot_ok["ok"]:
            raise Conflict("releasing would violate the pet's registered allergens",
                           details=snapshot_ok)
        # Validate stock one final time and deduct.
        usage: dict[str, int] = {}
        for r in rows:
            usage[r["batch_id"]] = usage.get(r["batch_id"], 0) + int(r["portions"])
        for batch_id, portions in usage.items():
            batch = t.one("SELECT * FROM ingredient_batch WHERE batch_id=?", (batch_id,))
            if batch["available_portions"] < portions:
                raise Conflict("insufficient stock while releasing a menu",
                               details={"batch_id": batch_id, "needed": portions,
                                        "available": batch["available_portions"]})
        now = utc_now()
        for batch_id, portions in usage.items():
            t.execute("UPDATE ingredient_batch SET available_portions=available_portions-? "
                      "WHERE batch_id=?", (portions, batch_id))
        meals = sorted({r["meal"] for r in rows})
        packages = []
        consumed_by_menu: dict[str, list] = {}
        for r in rows:
            consumed_by_menu.setdefault(r["meal"], []).append(r)
        for meal in meals:
            items = consumed_by_menu[meal]
            totals = {m: round(sum(float(i[m]) for i in items), 3) for m in MACROS}
            portions = sum(int(i["portions"]) for i in items)
            catalogue_snapshot = {}
            for batch_id in sorted({i["batch_id"] for i in items}):
                snap = checks[batch_id]
                catalogue_snapshot[batch_id] = snap
            snapshot = {
                "pet": {"pet_id": pet["pet_id"], "name": pet["name"],
                        "species": pet["species"], "allergens": allergens},
                "trace_gap_policy": self.trace_gap_policy,
                "catalog_version_id": view.version_id,
                "labels": [
                    {"label_id": lid, "label_name": view.labels.get(lid, lid),
                     "aliases": sorted({e["normalized_term"] for e in view.label_entries(lid)})}
                    for lid in sorted({lid for snap in catalogue_snapshot.values()
                                       for lid in snap["label_ids"]})
                ],
                "batches": [
                    {"batch_id": bid,
                     **{k: catalogue_snapshot[bid][k] for k in
                        ("food_name", "label_ids", "label_names", "substances", "trace_gap",
                         "gap_reasons")}}
                    for bid in sorted(catalogue_snapshot)
                ],
                "menu": {"menu_id": menu_id, "catalog_version_id": view.version_id},
            }
            package_id = new_id("pkg")
            t.execute(
                "INSERT INTO package(package_id, menu_id, pet_id, station_id, day, meal, "
                "portions_total, kcal, protein, fat, calcium, catalog_version_id, status, "
                "created_at, released_at, safety_snapshot_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'released', ?,?,?)",
                (package_id, menu_id, pet["pet_id"], pet["station_id"], menu["day"], meal,
                 portions, totals["kcal"], totals["protein"], totals["fat"], totals["calcium"],
                 view.version_id, now, now, jdump(snapshot)),
            )
            for i in items:
                t.execute(
                    "INSERT INTO package_consumption(package_id, batch_id, portions, kcal, "
                    "protein, fat, calcium) VALUES (?,?,?,?,?,?,?)",
                    (package_id, i["batch_id"], i["portions"], i["kcal"], i["protein"],
                     i["fat"], i["calcium"]),
                )
            packages.append({
                "package_id": package_id, "meal": meal, "portions": portions,
                "totals": totals, "batch_ids": sorted({i["batch_id"] for i in items}),
            })
        t.execute("UPDATE menu_version SET status='released' WHERE menu_id=?", (menu_id,))
        receipt_payload = {
            "menu_id": menu_id,
            "pet_id": pet["pet_id"],
            "day": menu["day"],
            "station_id": pet["station_id"],
            "catalog_version_id": view.version_id,
            "released_at": now,
            "packages": packages,
        }
        receipt_id = new_id("rcpt")
        receipt_digest = digest(receipt_payload)
        t.execute(
            "INSERT INTO release_receipt(receipt_id, menu_id, released_at, payload_json, "
            "payload_digest) VALUES (?,?,?,?,?)",
            (receipt_id, menu_id, now, jdump(receipt_payload), receipt_digest),
        )
        payload = {**receipt_payload, "receipt_id": receipt_id, "digest": receipt_digest}
        return payload

    def menu_release(self, body, meta, query, headers):
        menu_id = meta["menu_id"]
        menu = self.db.one("SELECT * FROM menu_version WHERE menu_id=?", (menu_id,))
        if menu is None:
            raise NotFound(f"menu {menu_id} not found")
        if menu["status"] == "released":
            receipt = self.db.one("SELECT * FROM release_receipt WHERE menu_id=?", (menu_id,))
            return self._ok({"already_released": True,
                             "receipt": json.loads(receipt["payload_json"])})
        if menu["status"] == "closed":
            raise Conflict("a closed menu cannot be released")
        view = self.catalog.current_view(menu["catalog_version_id"])
        allergens = self._allergens(menu["pet_id"])
        with self.db.tx() as t:
            payload = self._release_menu_tx(t, menu_id, allergens, view)
        return self._ok(payload, 201)

    def menus_get(self, body, meta, query, headers):
        rows = [dict(r) for r in self.db.all(
            "SELECT menu_id, seq, pet_id, day, catalog_version_id, purpose, status, created_at, note "
            "FROM menu_version ORDER BY seq DESC")]
        return self._ok({"menus": rows})

    def menu_get(self, body, meta, query, headers):
        menu_id = meta["menu_id"]
        menu = self.db.one("SELECT * FROM menu_version WHERE menu_id=?", (menu_id,))
        if menu is None:
            raise NotFound(f"menu {menu_id} not found")
        items = [dict(r) for r in self.db.all(
            "SELECT meal, batch_id, portions, kcal, protein, fat, calcium FROM menu_version_item "
            "WHERE menu_id=? ORDER BY meal, batch_id", (menu_id,))]
        constraints = [dict(r) for r in self.db.all(
            "SELECT meal, code, ref, message FROM menu_constraint WHERE menu_id=? "
            "ORDER BY meal, code, ref", (menu_id,))]
        packages = [dict(r) for r in self.db.all(
            "SELECT package_id, meal, status, portions_total, kcal, protein, fat, calcium, "
            "dispatched_at, revoked_at FROM package WHERE menu_id=?", (menu_id,))]
        return self._ok({"menu": dict(menu), "items": items, "constraints": constraints,
                         "packages": packages})

    def packages_get(self, body, meta, query, headers):
        where = []
        params = []
        for key in ("pet_id", "day", "station_id", "status"):
            if query.get(key):
                where.append(f"p.{key}=?")
                params.append(query[key])
        sql = ("SELECT p.package_id, p.menu_id, p.pet_id, p.station_id, p.day, p.meal, "
               "p.portions_total, p.kcal, p.protein, p.fat, p.calcium, p.status, p.created_at, "
               "p.released_at, p.dispatched_at, p.revoked_at, p.catalog_version_id "
               "FROM package p ")
        if where:
            sql += "WHERE " + " AND ".join(where) + " "
        sql += "ORDER BY p.day, p.pet_id, p.meal"
        rows = [dict(r) for r in self.db.all(sql, tuple(params))]
        return self._ok({"packages": rows})

    def package_get(self, body, meta, query, headers):
        pkg = self.db.one("SELECT * FROM package WHERE package_id=?", (meta["package_id"],))
        if pkg is None:
            raise NotFound(f"package {meta['package_id']} not found")
        data = dict(pkg)
        data["safety_snapshot"] = json.loads(pkg["safety_snapshot_json"])
        data["consumption"] = [dict(r) for r in self.db.all(
            "SELECT batch_id, portions, kcal, protein, fat, calcium FROM package_consumption "
            "WHERE package_id=?", (pkg["package_id"],))]
        data["dispatch_events"] = [dict(r) for r in self.db.all(
            "SELECT seq, station_id, exchange_id, shipped_at, note FROM dispatch_event "
            "WHERE package_id=? ORDER BY seq", (pkg["package_id"],))]
        data["feed_events"] = [dict(r) for r in self.db.all(
            "SELECT event_id, station_id, status, consumed_portions, kcal, protein, fat, calcium, "
            "recorded_at, received_at, note FROM feed_event WHERE package_id=?",
            (pkg["package_id"],))]
        data["impacts"] = [dict(r) for r in self.db.all(
            "SELECT run_id, bucket, action_status, detail_json FROM impact_item WHERE package_id=?",
            (pkg["package_id"],))]
        data["impact_actions"] = [dict(r) for r in self.db.all(
            "SELECT run_id, kind, created_at, replacement_package_id, note FROM impact_action "
            "WHERE package_id=?", (pkg["package_id"],))]
        return self._ok(data)

    # -------------------------------------------------------------- dispatches
    def dispatch(self, body, meta, query, headers):
        package_ids = body.get("package_ids")
        if not isinstance(package_ids, list) or not package_ids:
            raise ValidationError("package_ids must be a non-empty list")
        exchange_id = body.get("exchange_id") or new_id("exc")
        now = utc_now()
        dispatched = []
        with self.db.tx() as t:
            for pid in package_ids:
                pkg = t.one("SELECT * FROM package WHERE package_id=?", (pid,))
                if pkg is None:
                    raise NotFound(f"package {pid} not found")
                if pkg["status"] == "dispatched":
                    existing = t.one(
                        "SELECT exchange_id FROM dispatch_event WHERE package_id=? ORDER BY seq DESC LIMIT 1",
                        (pid,))
                    dispatched.append({"package_id": pid, "already_dispatched": True,
                                       "exchange_id": existing["exchange_id"] if existing else None})
                    continue
                if pkg["status"] != "released":
                    raise Conflict(f"package {pid} is {pkg['status']} and cannot be dispatched")
                t.execute("UPDATE package SET status='dispatched', dispatched_at=? WHERE package_id=?",
                          (now, pid))
                t.execute(
                    "INSERT INTO dispatch_event(package_id, station_id, exchange_id, shipped_at, note) "
                    "VALUES (?,?,?,?,?)", (pid, pkg["station_id"], exchange_id, now, body.get("note")))
                dispatched.append({"package_id": pid, "exchange_id": exchange_id, "station_id": pkg["station_id"],
                                   "day": pkg["day"], "meal": pkg["meal"]})
        return self._ok({"exchange_id": exchange_id, "dispatched": dispatched,
                         "already_dispatched_count": sum(1 for d in dispatched if d.get("already_dispatched"))},
                        201 if any(not d.get("already_dispatched") for d in dispatched) else 200)

    def dispatches_get(self, body, meta, query, headers):
        rows = [dict(r) for r in self.db.all(
            "SELECT seq, package_id, station_id, exchange_id, shipped_at, note FROM dispatch_event "
            "ORDER BY seq")]
        return self._ok({"dispatch_events": rows,
                         "high_water_seq": rows[-1]["seq"] if rows else 0})

    # ------------------------------------------------------------- feed events
    def feed_event(self, body, meta, query, headers):
        station_id = _text(body.get("station_id"), "station_id")
        event_key = _text(body.get("event_key"), "event_key", max_len=200)
        day = _text(body.get("day"), "day")
        from .errors import parse_day
        parse_day(day)
        meal = _text(body.get("meal"), "meal", max_len=40)
        package_id = body.get("package_id")
        status = body.get("status")
        if status not in ("fed", "refused"):
            raise ValidationError("status must be fed or refused")
        consumed = _num(body.get("consumed_portions", 0 if status == "refused" else None),
                        "consumed_portions")
        recorded_at = _text(body.get("recorded_at", utc_now()), "recorded_at", max_len=40)
        if recorded_at.endswith("Z") is False:
            recorded_at = recorded_at + "Z" if "T" in recorded_at else recorded_at
        if consumed < 0:
            raise ValidationError("consumed_portions must not be negative")
        station = self.db.one("SELECT * FROM station WHERE station_id=?", (station_id,))
        if station is None:
            raise NotFound(f"station {station_id} not found")
        pkg = None
        if package_id is not None:
            package_id = _text(package_id, "package_id")
            pkg = self.db.one("SELECT * FROM package WHERE package_id=?", (package_id,))
            if pkg is None:
                raise NotFound(f"package {package_id} not found")
            if pkg["station_id"] != station_id:
                raise Conflict("package belongs to a different station",
                               details={"package_station": pkg["station_id"]})
        if pkg is not None and consumed > 0:
            if day != pkg["day"] or meal != pkg["meal"]:
                raise Conflict("fed portions must refer to the package's own day and meal",
                               details={"package_day": pkg["day"], "package_meal": pkg["meal"]})
        if pkg is not None and pkg["status"] == "revoked":
            raise Conflict("package was revoked by the kitchen; a revoked package "
                           "cannot be recorded as fed", details={"package_id": package_id})
        pet_id = body.get("pet_id")
        if pet_id is not None:
            pet_id = _text(pet_id, "pet_id")
        if pkg is not None:
            if pet_id is not None and pet_id != pkg["pet_id"]:
                raise Conflict("package belongs to a different pet",
                               details={"package_pet": pkg["pet_id"]})
            pet_id = pkg["pet_id"]
        if pet_id is None:
            raise ValidationError("pet_id is required when no package is supplied",
                                  details={"field": "pet_id"})
        if pet_id is not None and self.db.one("SELECT 1 FROM pet WHERE pet_id=?", (pet_id,)) is None:
            raise NotFound(f"pet {pet_id} not found")
        if pkg is not None:
            hold = self.db.one(
                "SELECT kind FROM impact_action WHERE package_id=? AND kind='hold'",
                (package_id,))
            if hold is not None and status == "fed" and not body.get("force"):
                raise Conflict(
                    "package is held by a catalogue correction; feeding can only be "
                    "recorded with force=true and an explicit note",
                    details={"package_id": package_id, "action": "hold"})
        payload_for_digest = {
            "station_id": station_id, "event_key": event_key, "day": day, "meal": meal,
            "pet_id": pet_id, "package_id": package_id, "status": status,
            "consumed_portions": consumed, "recorded_at": recorded_at,
        }
        payload_digest = digest(payload_for_digest)
        now = utc_now()
        # Nutrient content of what was actually eaten is proportional by portion.
        planned_portions = _num(body.get("planned_portions"), "planned_portions", lo=0) if body.get("planned_portions") is not None else None
        eaten = None
        if pkg is not None:
            portions_total = pkg["portions_total"]
            ratio = min(consumed / portions_total, 1.0) if portions_total else 0.0
            eaten = {m: round(float(pkg[m]) * ratio, 3) for m in MACROS}
        else:
            supplied = body.get("actual_nutrients")
            if supplied is not None:
                if not isinstance(supplied, dict):
                    raise ValidationError("actual_nutrients must be an object")
                eaten = {m: _num(supplied.get(m, 0), m, lo=0) for m in MACROS}
            else:
                eaten = {m: 0.0 for m in MACROS}
        with self.db.tx() as t:
            existing = t.one(
                "SELECT * FROM feed_event WHERE station_id=? AND event_key=?",
                (station_id, event_key))
            if existing is not None:
                # Same event key = retransmission of the same meal.  The
                # original record is authoritative and is never rewritten.
                self._observe_meal(t, station_id, day, meal, pet_id, package_id, status, existing)
                return self._ok({
                    "duplicate": True,
                    "event_key": event_key,
                    "event_id": existing["event_id"],
                    "consumed_portions": existing["consumed_portions"],
                    "applied": True,
                    "status": existing["status"],
                    "payload_mismatch": existing["payload_digest"] != payload_digest,
                    "note": "original record kept; a retransmission never overwrites it",
                })
            # A different key for a slot that already has an outcome is a
            # replay with a fresh key.  Keep the original record rather than
            # letting a retransmission silently change the intake.
            prior_obs = t.one(
                "SELECT * FROM station_meal_observation WHERE station_id=? AND day=? "
                "AND meal=? AND pet_id=?", (station_id, day, meal, pet_id))
            if prior_obs is not None and prior_obs["status"] in ("fed", "refused") \
                    and prior_obs["status"] != status:
                raise Conflict(
                    "this meal already has a recorded outcome that contradicts this report",
                    details={"existing_status": prior_obs["status"], "reported_status": status,
                             "day": day, "meal": meal})
            prior_slot = t.one(
                "SELECT * FROM feed_event WHERE station_id=? AND day=? AND meal=? "
                "AND pet_id=? ORDER BY received_at DESC LIMIT 1",
                (station_id, day, meal, pet_id))
            if prior_slot is not None:
                if prior_slot["payload_digest"] == payload_digest:
                    return self._ok({"duplicate": True, "event_key": event_key,
                                     "event_id": prior_slot["event_id"],
                                     "consumed_portions": prior_slot["consumed_portions"],
                                     "status": prior_slot["status"],
                                     "note": "same meal replayed under a new event key; "
                                             "original record kept"})
                raise Conflict(
                    "this meal already has a recorded outcome under another event key",
                    details={"existing_event_key": prior_slot["event_key"],
                             "existing_event_id": prior_slot["event_id"],
                             "existing_status": prior_slot["status"],
                             "existing_consumed_portions": prior_slot["consumed_portions"]})
            t.execute(
                "INSERT INTO feed_event(event_id, station_id, event_key, day, meal, pet_id, "
                "package_id, status, planned_portions, consumed_portions, kcal, protein, fat, "
                "calcium, note, recorded_at, received_at, payload_digest, payload_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_id("evt"), station_id, event_key, day, meal, pet_id, package_id, status,
                 planned_portions, consumed, eaten["kcal"], eaten["protein"], eaten["fat"],
                 eaten["calcium"], body.get("note"), recorded_at, now, payload_digest,
                 jdump(payload_for_digest)),
            )
            event = t.one(
                "SELECT * FROM feed_event WHERE station_id=? AND event_key=?",
                (station_id, event_key))
            self._observe_meal(t, station_id, day, meal, pet_id, package_id, status, event)
        return self._ok({"duplicate": False, "event_key": event_key,
                         "event_id": event["event_id"],
                         "consumed_portions": consumed, "status": status,
                         "actual_nutrients": eaten}, 201)

    def _observe_meal(self, t, station_id, day, meal, pet_id, package_id, status, event):
        t.execute(
            "INSERT INTO station_meal_observation(station_id, day, meal, pet_id, status, "
            "event_id, package_id, consumed_portions, recorded_at) VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(station_id, day, meal, pet_id) DO UPDATE SET status=excluded.status, "
            "event_id=excluded.event_id, package_id=excluded.package_id, "
            "consumed_portions=excluded.consumed_portions, recorded_at=excluded.recorded_at",
            (station_id, day, meal, pet_id, status, event["event_id"], package_id,
             event["consumed_portions"], event["recorded_at"]),
        )

    # ------------------------------------------------------------ station state
    def _packages_for_state(self, station_id: str) -> list[dict]:
        return [dict(r) for r in self.db.all(
            "SELECT package_id, pet_id, day, meal, status, portions_total, kcal, protein, fat, "
            "calcium, catalog_version_id FROM package WHERE station_id=? "
            "AND status IN ('released','dispatched','revoked') ORDER BY day, pet_id, meal",
            (station_id,))]

    def _observed(self, station_id: str) -> dict[tuple[str, str, str], dict]:
        return {(r["day"], r["meal"], r["pet_id"]): dict(r) for r in self.db.all(
            "SELECT day, meal, pet_id, status, event_id, package_id, consumed_portions, "
            "recorded_at FROM station_meal_observation WHERE station_id=?", (station_id,))}

    def handover(self, body, meta, query, headers):
        """Station handover from the kitchen's point of view.

        Slots are keyed by (day, meal, pet_id): two pets at the same station
        commonly share meal labels, so the pet is part of the identity.
        """
        station_id = meta["station_id"]
        station = self.db.one("SELECT * FROM station WHERE station_id=?", (station_id,))
        if station is None:
            raise NotFound(f"station {station_id} not found")
        mode = station["mode"]
        observed = self._observed(station_id)
        packages = self._packages_for_state(station_id)
        package_slots = {(p["day"], p["meal"], p["pet_id"]) for p in packages}
        keys = set(package_slots) | set(observed)
        days = sorted({k[0] for k in keys})
        slots_by_day: dict[str, list] = {}
        for day, meal, pet_id in keys:
            slots_by_day.setdefault(day, []).append((meal, pet_id))
        out_days = []
        fed, unknown, refused = [], [], []
        for day in days:
            entries = []
            for meal, pet_id in sorted(slots_by_day[day]):
                pkgs = [p for p in packages
                        if p["day"] == day and p["meal"] == meal and p["pet_id"] == pet_id]
                obs = observed.get((day, meal, pet_id))
                entry = {
                    "day": day,
                    "meal": meal,
                    "pet_id": pet_id,
                    "packages": [
                        {"package_id": p["package_id"], "status": p["status"],
                         "portions": p["portions_total"]} for p in pkgs],
                    "observation": obs,
                }
                if obs and obs["status"] in ("fed", "refused"):
                    entry["state"] = obs["status"]
                    pkg = next((p for p in pkgs if p["package_id"] == obs["package_id"]), None)
                    if obs["status"] == "fed":
                        ratio = 0.0
                        if pkg is not None and pkg["portions_total"]:
                            ratio = min(obs["consumed_portions"] / pkg["portions_total"], 1.0)
                        entry["planning_treatment"] = {
                            "counts_as": "actual",
                            "nutrients": ({m: round(float(pkg[m]) * ratio, 3) for m in MACROS}
                                          if pkg is not None else
                                          {"kcal": 0.0, "protein": 0.0, "fat": 0.0,
                                           "calcium": 0.0}),
                            "rule": "actual eaten portions count towards the daily upper limit",
                        }
                        fed.append({"day": day, "meal": meal, "pet_id": pet_id,
                                    "event_id": obs["event_id"],
                                    "consumed_portions": obs["consumed_portions"]})
                    else:
                        entry["planning_treatment"] = {
                            "counts_as": "zero_by_record",
                            "rule": "a recorded refusal is a known zero, not an unknown",
                        }
                        refused.append({"day": day, "meal": meal, "pet_id": pet_id,
                                        "event_id": obs["event_id"]})
                elif obs is not None:
                    entry["state"] = "unknown"
                    entry["planning_treatment"] = {
                        "counts_as": "full_planned",
                        "rule": "unknown is never zero; the planned value stays committed"}
                    unknown.append({"day": day, "meal": meal, "pet_id": pet_id,
                                    "reason": "station reported the meal as unknown",
                                    "package_ids": [p["package_id"] for p in pkgs]})
                else:
                    entry["state"] = "unknown"
                    entry["planning_treatment"] = {
                        "counts_as": "full_planned",
                        "rule": "an unreported meal is unknown; its full planned nutrients "
                                "stay committed and it can never be treated as zero",
                        "package_ids": [p["package_id"] for p in pkgs],
                    }
                    unknown.append({"day": day, "meal": meal, "pet_id": pet_id,
                                    "reason": "no station record; the package may have "
                                              "arrived and been fed",
                                    "package_ids": [p["package_id"] for p in pkgs]})
                entries.append(entry)
            out_days.append({"day": day, "meals": entries})
        interchange = self._interchange_payload(station_id) if mode == "offline" else None
        return self._ok({
            "station_id": station_id,
            "station_mode": mode,
            "generated_at": utc_now(),
            "days": out_days,
            "summary": {
                "fed": fed,
                "refused": refused,
                "unknown": unknown,
                "known_count": len(fed) + len(refused),
                "unknown_count": len(unknown),
                "rule": "unknown meals are never treated as zero when planning replacements",
            },
            "offline_interchange": interchange,
        })

    def _interchange_payload(self, station_id: str) -> dict:
        """Signed-data-style package export for a station working offline.

        Each package carries its plan-time safety snapshot and frozen
        catalogue references, so the station can pre-check offline without
        ever needing the kitchen's live catalogue.
        """
        packages = []
        for p in self.db.all(
                "SELECT * FROM package WHERE station_id=? AND status IN "
                "('released','dispatched') ORDER BY day, meal, package_id", (station_id,)):
            snap = json.loads(p["safety_snapshot_json"])
            packages.append({
                "package_id": p["package_id"], "pet_id": p["pet_id"],
                "day": p["day"], "meal": p["meal"],
                "status": p["status"], "portions_total": p["portions_total"],
                "totals": {m: p[m] for m in MACROS},
                "catalog_version_id": p["catalog_version_id"],
                "safety_snapshot": snap,
                "consumption": [dict(r) for r in self.db.all(
                    "SELECT batch_id, portions, kcal, protein, fat, calcium FROM package_consumption "
                    "WHERE package_id=?", (p["package_id"],))],
            })
        pet_ids = sorted({p["pet_id"] for p in packages})
        pets = {}
        for pid in pet_ids:
            pet = self.db.one(
                "SELECT p.pet_id, p.name, p.species, p.station_id, s.name AS station_name "
                "FROM pet p JOIN station s ON s.station_id=p.station_id WHERE p.pet_id=?", (pid,))
            req = self.db.one("SELECT * FROM feeding_requirement WHERE pet_id=?", (pid,))
            pets[pid] = {
                "pet": dict(pet),
                "requirement": dict(req) if req else None,
                "allergens": self._allergens(pid),
            }
        high_water = self.db.one("SELECT seq FROM dispatch_event ORDER BY seq DESC LIMIT 1")
        payload = {
            "kind": "station_interchange",
            "station_id": station_id,
            "generated_at": utc_now(),
            "high_water_dispatch_seq": high_water["seq"] if high_water else 0,
            "pets": pets,
            "packages": packages,
        }
        payload["digest"] = digest(payload)
        return payload

    def station_report(self, body, meta, query, headers):
        """A station (offline or online) reports its handover and its records."""
        station_id = meta["station_id"]
        station = self.db.one("SELECT * FROM station WHERE station_id=?", (station_id,))
        if station is None:
            raise NotFound(f"station {station_id} not found")
        if body.get("mode") in ("online", "offline", "unknown"):
            with self.db.tx() as t:
                t.execute("UPDATE station SET mode=?, updated_at=? WHERE station_id=?",
                          (body["mode"], utc_now(), station_id))
        handover_payload = body.get("handover")
        if handover_payload is not None:
            self._ingest_station_handover(station_id, handover_payload)
        events = body.get("events") or []
        if not isinstance(events, list):
            raise ValidationError("events must be a list")
        results = []
        for ev in events:
            results.append(self._ingest_station_event(station_id, ev))
        return self._ok({"station_id": station_id, "accepted": len(results),
                         "duplicates": sum(1 for r in results if r.get("duplicate")),
                         "rejected": [r for r in results if r.get("error")],
                         "results": results})

    def _ingest_station_handover(self, station_id: str, handover: dict) -> None:
        """Core rule: a known record is never replaced by an unknown one.

        A station handover may say "unknown" for a meal it did not see; that
        never erases a fed/refused record already held centrally.  A known
        record does supersede an unknown placeholder for the same slot.
        """
        if not isinstance(handover, dict) or not isinstance(handover.get("days"), list):
            raise ValidationError("handover.days must be a list")
        for day_block in handover["days"]:
            day = _text(day_block.get("day"), "handover day")
            for entry in day_block.get("meals", []):
                meal = _text(entry.get("meal"), "handover meal")
                state = entry.get("state")
                if state not in ("fed", "refused", "unknown"):
                    raise ValidationError("handover meal state must be fed, refused or unknown")
                if state == "unknown":
                    continue
                package_id = entry.get("package_id")
                pet_id = entry.get("pet_id")
                pkg = None
                if package_id is not None:
                    pkg = self.db.one("SELECT package_id, pet_id FROM package WHERE package_id=?",
                                      (package_id,))
                    if pkg is None:
                        raise NotFound(f"package {package_id} not found")
                    pet_id = pkg["pet_id"]
                if pet_id is None:
                    raise ValidationError("handover entry needs pet_id or package_id",
                                          details={"day": day, "meal": meal})
                pet_id = _text(pet_id, "pet_id")
                if self.db.one("SELECT 1 FROM pet WHERE pet_id=?", (pet_id,)) is None:
                    raise NotFound(f"pet {pet_id} not found")
                with self.db.tx() as t:
                    existing = t.one(
                        "SELECT * FROM station_meal_observation WHERE station_id=? AND day=? "
                        "AND meal=? AND pet_id=?", (station_id, day, meal, pet_id))
                    if existing is not None and existing["status"] in ("fed", "refused") \
                            and existing["status"] != state:
                        raise Conflict(
                            "station handover contradicts a fed/refused record already held",
                            details={"day": day, "meal": meal, "pet_id": pet_id,
                                     "held": existing["status"], "reported": state})
                    if existing is not None and existing["status"] == state:
                        continue
                    t.execute(
                        "INSERT INTO station_meal_observation(station_id, day, meal, pet_id, "
                        "status, event_id, package_id, consumed_portions, recorded_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(station_id, day, meal, pet_id) DO UPDATE SET "
                        "status=excluded.status, package_id=excluded.package_id, "
                        "consumed_portions=excluded.consumed_portions, "
                        "recorded_at=excluded.recorded_at",
                        (station_id, day, meal, pet_id, state, None, package_id,
                         _num(entry.get("consumed_portions", 0), "consumed_portions", lo=0),
                         utc_now()))

    def _ingest_station_event(self, station_id: str, ev: dict) -> dict:
        try:
            body = dict(ev)
            body["station_id"] = station_id
            body.setdefault("recorded_at", utc_now())
            if body.get("event_key") is None:
                raise ValidationError("event_key is required")
            if body.get("day") is None or body.get("meal") is None:
                raise ValidationError("day and meal are required")
            result = self.feed_event(body, {}, {}, {})
            if isinstance(result, tuple):
                _, payload = result
            else:
                payload = result
            return payload
        except PetMealError as exc:
            return {"error": exc.code, "message": exc.message,
                    "event_key": ev.get("event_key"), "details": exc.details}

    # ------------------------------------------------------- correction impact
    def impact_run(self, body, meta, query, headers):
        import_id = body.get("import_id")
        if import_id:
            imp = self.db.one("SELECT * FROM catalog_import WHERE import_id=?", (import_id,))
            if imp is None:
                raise NotFound(f"import {import_id} not found")
            if imp["resulting_version_id"] is None:
                raise Conflict("the import has not been published; publish it first so an "
                               "immutable version exists to compare",
                               details={"import_id": import_id})
            version_id = imp["resulting_version_id"]
        else:
            head = self.db.one("SELECT version_id FROM catalog_version ORDER BY seq DESC LIMIT 1")
            if head is None:
                raise NotFound("no catalogue version exists")
            version_id = head["version_id"]
        view = self.catalog.current_view(version_id)
        run_id = new_id("impact")
        now = utc_now()
        with self.db.tx() as t:
            t.execute("INSERT INTO impact_run(run_id, catalog_version_id, created_at, note) "
                      "VALUES (?,?,?,?)", (run_id, version_id, now, body.get("note")))
        buckets = {"fed": [], "in_transit": [], "unissued": []}
        with self.db.tx() as t:
            pkg_rows = t.all(
                "SELECT * FROM package WHERE status IN "
                "('released','dispatched','revoked') ORDER BY day, pet_id, meal")
            for pkg in pkg_rows:
                snapshot = json.loads(pkg["safety_snapshot_json"])
                pet = t.one("SELECT p.pet_id, p.name, p.species, s.name AS station_name "
                            "FROM pet p JOIN station s ON s.station_id=p.station_id "
                            "WHERE p.pet_id=?", (pkg["pet_id"],))
                allergens = self._allergens(pkg["pet_id"])
                hit = new_version_allergy_hit(view, snapshot, allergens)
                obs = t.one(
                    "SELECT * FROM station_meal_observation WHERE station_id=? AND day=? "
                    "AND meal=? AND pet_id=?",
                    (pkg["station_id"], pkg["day"], pkg["meal"], pkg["pet_id"]))
                fed_event = t.one(
                    "SELECT * FROM feed_event WHERE package_id=? ORDER BY received_at DESC LIMIT 1",
                    (pkg["package_id"],))
                state = self._bucket_for(pkg, fed_event)
                hit["snapshot_food_names"] = [b.get("food_name") for b in snapshot.get("batches", [])]
                detail = {
                    "package_id": pkg["package_id"],
                    "pet": {"pet_id": pet["pet_id"], "name": pet["name"], "species": pet["species"]},
                    "station_name": pet["station_name"],
                    "day": pkg["day"], "meal": pkg["meal"],
                    "package_status": pkg["status"],
                    "catalog_version_id": pkg["catalog_version_id"],
                    "safety_snapshot": snapshot,
                    "allergen_hit": hit,
                    "recorded_by_station": bool(obs is not None and obs["status"] in ("fed", "refused")),
                }
                if state == "fed":
                    if fed_event is None and obs is None:
                        detail["action_status"] = "not_applicable"
                        detail["action_message"] = "package shows no delivery; nothing recorded"
                        detail["actual"] = {"consumed_portions": 0.0, "totals": {m: 0.0 for m in MACROS}}
                        detail["display"] = "no-feed-record"
                        buckets["unissued"].append(detail)
                        self._record_item(t, run_id, pkg, "unissued", "not_applicable", detail)
                        continue
                    actual = self._actual_for_package(fed_event, obs, pkg)
                    detail["actual"] = actual
                    detail["display"] = "recorded_actual"
                    detail["action_status"] = "historical_record_only"
                    detail["action_message"] = (
                        "already fed or refused; the historical record keeps the original actual "
                        "intake and is flagged for clinical review, it is not rewritten")
                    if fed_event is not None and obs is not None and fed_event["event_id"] != obs["event_id"]:
                        detail["action_message"] += "; central and station records disagree on the event"
                    buckets["fed"].append(detail)
                    self._record_item(t, run_id, pkg, "fed", "historical_record_only", detail)
                elif state == "in_transit":
                    detail["display"] = "intercepted"
                    if hit["affected"]:
                        detail["action_status"] = "held_withhold"
                        detail["action_message"] = (
                            "package is in transit; it is blocked from dispatch/feeding pending "
                            "replacement re-scheduling")
                    else:
                        detail["action_status"] = "in_transit_unaffected"
                        detail["action_message"] = "no new allergen mapping for this pet"
                    buckets["in_transit"].append(detail)
                    self._record_item(t, run_id, pkg, "in_transit", detail["action_status"], detail)
                else:
                    detail["display"] = "intercepted" if hit["affected"] else "unissued_unaffected"
                    if hit["affected"]:
                        detail["action_status"] = "reschedule_required"
                        detail["action_message"] = (
                            "not yet issued; it is withdrawn from the dispatch queue and a "
                            "replacement is offered, never silently substituted")
                    else:
                        detail["action_status"] = "unissued_unaffected"
                        detail["action_message"] = "no new allergen mapping for this pet"
                    buckets["unissued"].append(detail)
                    self._record_item(t, run_id, pkg, "unissued", detail["action_status"], detail)

        summary = {k: len(v) for k, v in buckets.items()}
        affected = sum(1 for b in buckets.values() for d in b if d["allergen_hit"]["affected"])
        return self._ok({
            "run_id": run_id, "catalog_version_id": version_id,
            "summary": {**summary, "affected": affected,
                        "rule": "fed keeps its actual record; in-transit is intercepted; "
                                "unissued is withdrawn and re-scheduled explicitly"},
            "fed": buckets["fed"], "in_transit": buckets["in_transit"],
            "unissued": buckets["unissued"],
        }, 201)

    def _bucket_for(self, pkg, fed_event) -> str:
        if fed_event is not None:
            return "fed"
        if pkg["status"] in ("fed", "refused"):
            return "fed"
        if pkg["status"] == "dispatched":
            return "in_transit"
        if pkg["status"] == "revoked":
            rev = self.db.one(
                "SELECT * FROM impact_action WHERE package_id=? AND kind='revoke'",
                (pkg["package_id"],))
            return "unissued" if rev else "in_transit"
        return "unissued"

    def _actual_for_package(self, fed_event, obs, pkg) -> dict:
        if fed_event is not None:
            return {"consumed_portions": fed_event["consumed_portions"],
                    "recorded_by": "central",
                    "status": fed_event["status"],
                    "totals": {m: fed_event[m] for m in MACROS}}
        if obs is not None and obs["status"] in ("fed", "refused"):
            ratio = min(obs["consumed_portions"] / max(pkg["portions_total"], 1), 1.0)
            return {"consumed_portions": obs["consumed_portions"],
                    "recorded_by": "station_handover",
                    "status": obs["status"],
                    "totals": {m: round(float(pkg[m]) * ratio, 3) for m in MACROS}}
        return {"consumed_portions": 0.0, "recorded_by": None, "status": None,
                "totals": {m: 0.0 for m in MACROS}}

    def _record_item(self, t, run_id, pkg, bucket, action_status, detail):
        t.execute(
            "INSERT INTO impact_item(run_id, package_id, bucket, action_status, detail_json) "
            "VALUES (?,?,?,?,?)", (run_id, pkg["package_id"], bucket, action_status, jdump(detail)))

    def impacts_get(self, body, meta, query, headers):
        rows = [dict(r) for r in self.db.all(
            "SELECT r.run_id, r.catalog_version_id, r.created_at, r.note, "
            "COUNT(i.package_id) AS packages, "
            "SUM(CASE WHEN i.bucket='fed' THEN 1 ELSE 0 END) AS fed, "
            "SUM(CASE WHEN i.bucket='in_transit' THEN 1 ELSE 0 END) AS in_transit, "
            "SUM(CASE WHEN i.bucket='unissued' THEN 1 ELSE 0 END) AS unissued, "
            "SUM(CASE WHEN i.action_status<>'unaffected' AND json_extract(i.detail_json,'$.allergen_hit.affected') "
            "THEN 1 ELSE 0 END) AS affected "
            "FROM impact_run r LEFT JOIN impact_item i ON i.run_id=r.run_id "
            "GROUP BY r.run_id ORDER BY r.created_at DESC")]
        return self._ok({"runs": rows})

    def impact_get(self, body, meta, query, headers):
        run_id = meta["run_id"]
        run = self.db.one("SELECT * FROM impact_run WHERE run_id=?", (run_id,))
        if run is None:
            raise NotFound(f"impact run {run_id} not found")
        items = [dict(r) for r in self.db.all(
            "SELECT package_id, bucket, action_status, detail_json FROM impact_item WHERE run_id=?",
            (run_id,))]
        buckets = {"fed": [], "in_transit": [], "unissued": []}
        for item in items:
            detail = json.loads(item["detail_json"])
            buckets[item["bucket"]].append(
                {"package_id": item["package_id"], "action_status": item["action_status"], **detail})
        actions = [dict(r) for r in self.db.all(
            "SELECT package_id, kind, created_at, replacement_package_id, note FROM impact_action "
            "WHERE run_id=?", (run_id,))]
        return self._ok({"run_id": run_id, "catalog_version_id": run["catalog_version_id"],
                         "created_at": run["created_at"],
                         "summary": {k: len(v) for k, v in buckets.items()},
                         "fed": buckets["fed"], "in_transit": buckets["in_transit"],
                         "unissued": buckets["unissued"], "actions": actions})

    def impact_apply(self, body, meta, query, headers):
        """Apply the explicit actions chosen for a run.

        Nothing is applied automatically: the operator submits
        ``actions`` as [{"package_id", "kind": "hold"|"revoke"|"reoffer"}].
        """
        run_id = meta["run_id"]
        run = self.db.one("SELECT * FROM impact_run WHERE run_id=?", (run_id,))
        if run is None:
            raise NotFound(f"impact run {run_id} not found")
        actions = body.get("actions")
        if not isinstance(actions, list) or not actions:
            raise ValidationError("actions must be a non-empty list")
        view = self.catalog.current_view(run["catalog_version_id"])
        results = []
        with self.db.tx() as t:
            for action in actions:
                pid = _text(action.get("package_id"), "package_id")
                kind = action.get("kind")
                if kind not in ("hold", "revoke", "reoffer"):
                    raise ValidationError("kind must be hold, revoke or reoffer")
                item = t.one("SELECT * FROM impact_item WHERE run_id=? AND package_id=?",
                             (run_id, pid))
                if item is None:
                    raise NotFound(f"package {pid} is not part of this impact run")
                existing = t.one(
                    "SELECT * FROM impact_action WHERE package_id=? AND kind=?",
                    (pid, kind))
                if existing is not None:
                    raise Conflict(f"package {pid} already has a {kind} action",
                                   details={"kind": existing["kind"], "run_id": existing["run_id"]})
                pkg = t.one("SELECT * FROM package WHERE package_id=?", (pid,))
                if item["bucket"] == "fed":
                    raise Conflict(
                        "a fed package keeps its historical actual record; it cannot be held, "
                        "revoked or re-offered", details={"package_id": pid})
                if kind == "hold":
                    if pkg["status"] != "dispatched":
                        raise Conflict("only in-transit packages can be held")
                    t.execute(
                        "INSERT INTO impact_action(package_id, run_id, kind, created_at, note) "
                        "VALUES (?,?,?,?,?)", (pid, run_id, kind, utc_now(), action.get("note")))
                    results.append({"package_id": pid, "kind": "hold"})
                elif kind == "revoke":
                    if pkg["status"] != "released":
                        raise Conflict("only not-yet-dispatched packages can be revoked")
                    self._revoke_package(t, pkg, reason=f"catalogue correction {run['catalog_version_id']}",
                                         run_id=run_id)
                    t.execute(
                        "INSERT INTO impact_action(package_id, run_id, kind, created_at, note) "
                        "VALUES (?,?,?,?,?)", (pid, run_id, kind, utc_now(), action.get("note")))
                    results.append({"package_id": pid, "kind": "revoke"})
                else:  # reoffer
                    if item["bucket"] != "unissued":
                        raise Conflict("only unissued packages can be re-offered")
                    if pkg["status"] != "revoked":
                        raise Conflict(
                            f"package {pid} is {pkg['status']}; revoke it first, then re-offer",
                            details={"package_id": pid})
                    replacement = self._reschedule_meal(t, pkg, view, run_id, action.get("note"))
                    t.execute(
                        "INSERT INTO impact_action(package_id, run_id, kind, created_at, "
                        "replacement_package_id, note) VALUES (?,?,?,?,?,?)",
                        (pid, run_id, kind, utc_now(), replacement["package_id"], action.get("note")))
                    results.append({"package_id": pid, "kind": "reoffer",
                                    "replacement": replacement})
        return self._ok({"run_id": run_id, "applied": results})

    def _revoke_package(self, t, pkg, *, reason, run_id):
        t.execute("UPDATE package SET status='revoked', revoked_at=?, revocation_reason=? "
                  "WHERE package_id=?", (utc_now(), reason, pkg["package_id"]))
        # Only a pack that was never issued can return its stock.  Stock for a
        # dispatched (in-transit) pack stays committed: it left the kitchen.
        if pkg["status"] == "released":
            for c in t.all(
                    "SELECT batch_id, portions FROM package_consumption WHERE package_id=?",
                    (pkg["package_id"],)):
                t.execute("UPDATE ingredient_batch SET available_portions=available_portions+? "
                          "WHERE batch_id=?", (c["portions"], c["batch_id"]))

    def _committed_for_day(self, conn, pet_id: str, day: str, exclude_package_id: str,
                           following_packages: list | None = None) -> dict:
        """Committed nutrients for a pet's day.

        Known feedings count as actual; every package with no known outcome
        counts at its full planned value.  ``following_packages`` are
        packages that remain to be planned in the same day (e.g. other meals
        of a bigger replacement) and are counted at their planned values too.
        """
        totals = {m: 0.0 for m in MACROS}
        portions = 0.0
        rows = conn.execute(
            "SELECT * FROM package WHERE pet_id=? AND day=? AND package_id<>? "
            "AND status IN ('released','dispatched')",
            (pet_id, day, exclude_package_id)).fetchall()
        for other in rows:
            actual = self._actual_for_package(
                conn.execute("SELECT * FROM feed_event WHERE package_id=? LIMIT 1",
                             (other["package_id"],)).fetchone(),
                conn.execute(
                    "SELECT * FROM station_meal_observation WHERE station_id=? AND day=? "
                    "AND meal=? AND pet_id=?",
                    (other["station_id"], other["day"], other["meal"],
                     other["pet_id"])).fetchone(),
                other)
            if actual["recorded_by"] is not None:
                for m in MACROS:
                    totals[m] += float(actual["totals"].get(m, 0.0))
                portions += float(actual["consumed_portions"])
            else:
                for m in MACROS:
                    totals[m] += float(other[m])
                portions += float(other["portions_total"])
        for following in following_packages or []:
            for m in MACROS:
                totals[m] += float(following[m])
            portions += float(following["portions_total"])
        return {"totals": totals, "portions": portions}

    def replacement_preview(self, body, meta, query, headers):
        """Dry run: what safe replacement could be offered for this package?"""
        pkg = self.db.one("SELECT * FROM package WHERE package_id=?", (meta["package_id"],))
        if pkg is None:
            raise NotFound(f"package {meta['package_id']} not found")
        if pkg["status"] == "fed":
            raise Conflict("a fed package keeps its record; no replacement is planned")
        view = self.catalog.current_view()
        req = self._requirement(pkg["pet_id"])
        allergens = self._allergens(pkg["pet_id"])
        with self.db.tx() as t:
            committed = self._committed_for_day(t, pkg["pet_id"], pkg["day"], pkg["package_id"])
            result = find_replacement(
                t, view, allergens, req, target_portions=pkg["portions_total"],
                committed_totals=committed["totals"],
                committed_portions=committed["portions"],
                original_totals={m: float(pkg[m]) for m in MACROS},
                policy=self.trace_gap_policy)
        return self._ok({
            "package_id": pkg["package_id"],
            "day": pkg["day"],
            "meal": pkg["meal"],
            "committed_from_other_meals": {
                m: round(committed["totals"][m], 3) for m in MACROS},
            "committed_portions": committed["portions"],
            "daily_limits": {m: float(req[f"{m}_max"]) for m in MACROS},
            "would_release": result.get("ok", False),
            "replacement": result if result.get("ok") else None,
            "blocked": None if result.get("ok") else result,
            "rule": "unknown meals are counted at full planned value; a replacement "
                    "that cannot fit under the daily upper limits is never released",
        })

    def _reschedule_meal(self, t, pkg, view, run_id, note) -> dict:
        pet = self._pet(pkg["pet_id"])
        req = self._requirement(pkg["pet_id"])
        allergens = self._allergens(pkg["pet_id"])
        # A replacement must never assume an unknown meal was zero, so every
        # other package for this pet/day counts at its planned value until an
        # actual record supersedes it.
        committed = self._committed_for_day(t, pkg["pet_id"], pkg["day"], pkg["package_id"])
        committed_totals = committed["totals"]
        result = find_replacement(
            t, view, allergens, req,
            target_portions=pkg["portions_total"],
            committed_totals=committed_totals,
            committed_portions=committed["portions"],
            original_totals={m: float(pkg[m]) for m in MACROS},
            policy=self.trace_gap_policy,
        )
        if not result.get("ok"):
            raise Conflict(
                "no safe replacement fits within the day's remaining upper limits",
                details=result)
        station = t.one("SELECT station_id FROM station WHERE station_id=?", (pet["station_id"],))
        now = utc_now()
        totals = result["totals"]
        portions = result["portions"]
        snapshot_batches = {}
        for item in result["items"]:
            if item["batch_id"] not in snapshot_batches:
                batch = t.one("SELECT food_name, trace_gap, gap_reason FROM ingredient_batch "
                              "WHERE batch_id=?", (item["batch_id"],))
                snapshot_batches[item["batch_id"]] = self._batch_snapshot(
                    batch["food_name"], view, batch_trace_gap=bool(batch["trace_gap"]),
                    batch_gap_reason=batch["gap_reason"])
        snapshot = {
            "pet": {"pet_id": pet["pet_id"], "name": pet["name"], "species": pet["species"],
                    "allergens": allergens},
            "trace_gap_policy": self.trace_gap_policy,
            "catalog_version_id": view.version_id,
            "labels": [{"label_id": lid, "label_name": view.labels.get(lid, lid)}
                       for lid in sorted({lid for b in snapshot_batches.values()
                                          for lid in b["label_ids"]})],
            "batches": [{"batch_id": bid, **snap} for bid, snap in sorted(snapshot_batches.items())],
            "replaces_package_id": pkg["package_id"],
            "committed_at_release": {m: round(committed_totals[m], 3) for m in MACROS},
        }
        from .safety import snapshot_allergy_check
        if not snapshot_allergy_check(snapshot)["ok"]:
            raise Conflict("replacement would violate an allergen", details=snapshot)
        # Deduct the replacement stock atomically.
        for item in result["items"]:
            batch = t.one("SELECT available_portions FROM ingredient_batch WHERE batch_id=?",
                          (item["batch_id"],))
            if batch["available_portions"] < item["portions"]:
                raise Conflict("insufficient stock for a replacement",
                               details={"batch_id": item["batch_id"], "needed": item["portions"],
                                        "available": batch["available_portions"]})
        for item in result["items"]:
            t.execute("UPDATE ingredient_batch SET available_portions=available_portions-? "
                      "WHERE batch_id=?", (item["portions"], item["batch_id"]))
        replacement_id = new_id("pkg")
        t.execute(
            "INSERT INTO package(package_id, menu_id, pet_id, station_id, day, meal, portions_total, "
            "kcal, protein, fat, calcium, catalog_version_id, status, created_at, released_at, "
            "replaces_package_id, safety_snapshot_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'released',?,?,?,?)",
            (replacement_id, pkg["menu_id"], pkg["pet_id"], pkg["station_id"], pkg["day"],
             pkg["meal"], portions, totals["kcal"], totals["protein"], totals["fat"],
             totals["calcium"], view.version_id, now, now, pkg["package_id"], jdump(snapshot)),
        )
        for item in result["items"]:
            t.execute(
                "INSERT INTO package_consumption(package_id, batch_id, portions, kcal, protein, "
                "fat, calcium) VALUES (?,?,?,?,?,?,?)",
                (replacement_id, item["batch_id"], item["portions"], item["kcal"],
                 item["protein"], item["fat"], item["calcium"]),
            )
        return {
            "package_id": replacement_id,
            "portions": portions,
            "totals": totals,
            "committed": result["committed"],
            "headroom": result["headroom"],
            "excluded_batches": result.get("excluded", []),
        }

    # ------------------------------------------------------------ traceability
    def traceability(self, body, meta, query, headers):
        """All known consumers of a label or batch term, with safe catalogue age."""
        body = body or {}
        term = query.get("term") or body.get("term")
        alias = query.get("alias") or body.get("alias")
        batch_id = query.get("batch_id") or body.get("batch_id")
        label_id = query.get("label_id") or body.get("label_id")
        if batch_id:
            batch = self.db.one("SELECT * FROM ingredient_batch WHERE batch_id=?", (batch_id,))
            if batch is None:
                raise NotFound(f"batch {batch_id} not found")
            alias = batch["food_name"]
        if not any([alias, term, label_id]):
            raise ValidationError("provide term, alias, batch_id or label_id")
        if label_id:
            data = self.catalog.label_view(label_id)
            label_name = data["name"]
            aliases = sorted({o["normalized_term"] for o in data["observations"] if o["active"]})
            label_ids = [label_id]
        else:
            base_view_probe = self._view_or_none()
            probe = base_view_probe or self._empty_view()
            label_ids = sorted(probe.labels_for_term(alias or term))
            label_name = probe.labels.get(label_ids[0]) if label_ids else (alias or term)
            aliases = sorted({e["normalized_term"] for lid in label_ids
                              for e in probe.label_entries(lid)})
            if alias:
                aliases = sorted(set(aliases) | {normalize_term(alias)})
        batch_alias_matches = []
        norm_aliases = {normalize_term(a) for a in aliases} | {normalize_term(label_name)}
        for b in self.db.all("SELECT batch_id, food_name, available_portions FROM ingredient_batch"):
            if normalize_term(b["food_name"]) in norm_aliases:
                batch_alias_matches.append({"batch_id": b["batch_id"], "food_name": b["food_name"],
                                            "available_portions": b["available_portions"]})
        packages = []
        for p in self.db.all("SELECT * FROM package ORDER BY day, pet_id, meal"):
            snapshot = json.loads(p["safety_snapshot_json"])
            node_ids = set()
            for batch in snapshot.get("batches", []):
                node_ids |= set(batch.get("label_ids", []))
            for label in snapshot.get("labels", []):
                if label.get("label_id"):
                    node_ids.add(label["label_id"])
            used_batches = [c["batch_id"] for c in self.db.all(
                "SELECT batch_id FROM package_consumption WHERE package_id=?", (p["package_id"],))]
            food_names = {b["food_name"] for b in self.db.all(
                "SELECT food_name FROM ingredient_batch WHERE batch_id IN (%s)"
                % ",".join("?" * len(used_batches)), tuple(used_batches))} if used_batches else set()
            matched = (set(label_ids) & node_ids) or any(
                normalize_term(f) in norm_aliases for f in food_names)
            if matched:
                packages.append({
                    "package_id": p["package_id"],
                    "pet_id": p["pet_id"],
                    "station_id": p["station_id"],
                    "day": p["day"],
                    "meal": p["meal"],
                    "status": p["status"],
                    "portions_total": p["portions_total"],
                    "catalog_version_id": p["catalog_version_id"],
                    "released_at": p["released_at"],
                    "revoked_at": p["revoked_at"],
                    "revocation_reason": p["revocation_reason"],
                    "replaces_package_id": p["replaces_package_id"],
                    "safety_snapshot_batches": snapshot.get("batches", []),
                    "old_catalog_version_id": p["catalog_version_id"],
                })
                # Attach actual feed records so the historical record is complete.
                for ev in self.db.all(
                        "SELECT event_id, status, consumed_portions, kcal, protein, fat, calcium, "
                        "recorded_at, received_at FROM feed_event WHERE package_id=?",
                        (p["package_id"],)):
                    packages[-1].setdefault("feed_events", []).append(dict(ev))
        observations = [dict(r) for r in self.db.all(
            "SELECT obs_id, product_name, alias_term, substance_name, resolution, source_name, "
            "received_at, active, label_id FROM catalog_observation WHERE label_id IN (%s) "
            "ORDER BY received_at" % ",".join("?" * len(label_ids) if label_ids else ["?"]),
            tuple(label_ids) if label_ids else ("__none__",))]
        versions = [dict(r) for r in self.db.all(
            "SELECT v.version_id, v.seq, v.created_at, v.note, "
            "(SELECT COUNT(*) FROM catalog_version_entry e WHERE e.version_id=v.version_id "
            "AND e.label_id IN (%s)) AS entries_for_label "
            "FROM catalog_version v ORDER BY v.seq" % ",".join("?" * len(label_ids) if label_ids else ["?"]),
            tuple(label_ids) if label_ids else ("__none__",))]
        imports = [dict(r) for r in self.db.all(
            "SELECT import_id, imported_at, source_file, action, resulting_version_id FROM "
            "catalog_import ORDER BY imported_at")]
        current_head = self.db.one("SELECT version_id FROM catalog_version ORDER BY seq DESC LIMIT 1")
        return self._ok({
            "term": term or alias or label_name,
            "label_ids": label_ids,
            "label_names": [self.db.one("SELECT name FROM product_label WHERE label_id=?", (lid,))["name"]
                            for lid in label_ids if self.db.one("SELECT name FROM product_label WHERE label_id=?", (lid,))],
            "aliases": aliases,
            "batches": batch_alias_matches,
            "packages": packages,
            "catalog_observations": observations,
            "catalog_versions": versions,
            "imports": imports,
            "current_catalog_version": current_head["version_id"] if current_head else None,
            "note": "packages keep their version and safety snapshot; corrections do not rewrite history",
        })

    def _empty_view(self) -> CatalogView:
        return CatalogView("none", [], {}, {})

    # ---------------------------------------------------------------- exchange
    def exchange_post(self, body, meta, query, headers):
        """Receive a station's interchange file and update the station mirror."""
        station_id = _text(body.get("station_id"), "station_id")
        station = self.db.one("SELECT * FROM station WHERE station_id=?", (station_id,))
        if station is None:
            raise NotFound(f"station {station_id} not found")
        exchange_id = _text(body.get("exchange_id"), "exchange_id")
        kind = body.get("kind")
        if kind not in ("station_ready", "handover_report", "offline_sync"):
            raise ValidationError("kind must be station_ready, handover_report or offline_sync")
        payload = {k: v for k, v in body.items() if k not in ("exchange_id", "kind", "digest")}
        payload_digest = body.get("digest")
        received_at = utc_now()
        with self.db.tx() as t:
            prior = t.one("SELECT * FROM inbox_exchange WHERE exchange_id=?", (exchange_id,))
            if prior is not None:
                result = json.loads(prior["result_json"])
                return self._ok({"duplicate": True, "exchange_id": exchange_id, **result})
            t.execute(
                "INSERT INTO exchange(exchange_id, direction, station_id, kind, created_at, "
                "payload_json, payload_digest) VALUES (?,?,?,?,?,?,?)",
                (exchange_id, "central_to_station" if kind == "station_ready" else "station_to_central",
                 station_id, kind, received_at, jdump(body), payload_digest or digest(payload)),
            )
            result = {"exchange_id": exchange_id, "kind": kind, "received_at": received_at}
            if kind == "handover_report":
                handover = body.get("handover")
                if handover is not None:
                    self._ingest_station_handover(station_id, handover)
                    result["handover_processed"] = True
                evs = body.get("events") or []
                for ev in evs:
                    if ev.get("event_key") is None or ev.get("day") is None or ev.get("meal") is None:
                        continue
                    self._ingest_station_event(station_id, ev)
                result["events_processed"] = len(evs)
            t.execute(
                "INSERT INTO inbox_exchange(exchange_id, direction, station_id, received_at, "
                "payload_digest, result_json) VALUES (?,?,?,?,?,?)",
                (exchange_id, "station_to_central", station_id, received_at,
                 payload_digest or digest(payload), jdump(result)),
            )
            # Mirror handover into station modes: a station that reports is online.
            t.execute("UPDATE station SET updated_at=? WHERE station_id=?", (received_at, station_id))
        return self._ok({"duplicate": False, **result}, 201)


def parse_catalog_csv(text: str) -> list[dict]:
    """CSV with header columns product_name, alias_term, substance_name[, substance_kind]."""
    import csv
    import io

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValidationError("csv has no header row")
    required = {"product_name", "alias_term", "substance_name"}
    if not required & {h.strip() for h in reader.fieldnames}:
        raise ValidationError("csv must contain product_name, alias_term and substance_name columns")
    missing = required - {h.strip() for h in reader.fieldnames}
    if missing:
        raise ValidationError("csv is missing columns", details={"missing": sorted(missing)})
    rows = []
    for raw in reader:
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
        if not any(row.values()):
            continue
        for field in required:
            if not row.get(field):
                raise ValidationError(f"csv row is missing {field}",
                                      details={"row": raw})
        obs = {
            "product_name": row["product_name"],
            "alias_term": row["alias_term"],
            "substance_name": row["substance_name"],
            "substance_kind": row.get("substance_kind") or "ingredient",
            "source_name": row.get("source_name"),
            "source_ref": row.get("source_ref"),
            "note": row.get("note"),
        }
        rows.append(obs)
    if not rows:
        raise ValidationError("csv contains no observations")
    return rows
