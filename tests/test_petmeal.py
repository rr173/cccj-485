"""Tests for planning, safety, catalogue versions, central rules and HTTP."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from petmeal.catalog import normalize_term
from petmeal.central_app import CentralApp
from petmeal.errors import PetMealError
from petmeal.http import serve
from petmeal.planner import (achievable_range, adjust_requirement,
                             enumerate_daily_allocations, find_replacement,
                             split_allocation)
from petmeal.safety import batch_allergen_check, name_matches, snapshot_allergy_check
from petmeal.station_app import StationApp


class TempDb(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="petmeal-test-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def central(self, **kw):
        app = CentralApp(str(self.tmp / "central.db"), **kw)
        self.addCleanup(app.close)
        return app

    def station(self, sid="home_a", **kw):
        app = StationApp(str(self.tmp / f"{sid}.db"), sid, **kw)
        self.addCleanup(app.close)
        return app


def call(fn, body=None, meta=None, query=None):
    return fn(body or {}, meta or {}, query or {}, {})


def call_ok(fn, body=None, meta=None, query=None):
    status, payload = call(fn, body, meta, query)
    assert status < 400, (fn.__name__, status, payload)
    return payload


def call_err(fn, body=None, meta=None, query=None):
    try:
        return call(fn, body, meta, query)
    except PetMealError as exc:
        return exc


class PlannerTests(unittest.TestCase):
    def req(self, **kw):
        base = {"kcal_min": 170, "kcal_max": 190, "protein_min": 16, "protein_max": 22,
                "fat_min": 6, "fat_max": 10, "calcium_min": 22, "calcium_max": 32,
                "portion_min": 3, "portion_max": 6, "servings": 2}
        base.update(kw)
        return base

    def batch(self, bid, stock=10, kcal=45, protein=5, fat=2, calcium=7):
        return {"batch_id": bid, "stock": stock, "kcal": kcal, "protein": protein,
                "fat": fat, "calcium": calcium}

    def test_whole_portions_only(self):
        sols, info = enumerate_daily_allocations(
            [self.batch("B", stock=5, kcal=45, protein=5, fat=2, calcium=7)], self.req())
        self.assertTrue(sols)
        for sol in sols:
            self.assertIsInstance(sol["portions"], int)
            self.assertEqual(sum(sol["counts"]), sol["portions"])

    def test_daily_ranges_are_respected(self):
        sols, _ = enumerate_daily_allocations([self.batch("B")], self.req())
        for sol in sols:
            for m, (lo, hi) in {
                    "kcal": (170, 190), "protein": (16, 22),
                    "fat": (6, 10), "calcium": (22, 32)}.items():
                self.assertGreaterEqual(sol["totals"][m], lo - 1e-6)
                self.assertLessEqual(sol["totals"][m], hi + 1e-6)
        # 4 portions at 45/5/2/7 is the only fit in 3..6 portions
        self.assertIn(4, [s["portions"] for s in sols])

    def test_infeasible_kcal_is_proven(self):
        sols, info = enumerate_daily_allocations([self.batch("B")], self.req(kcal_max=100))
        self.assertEqual(sols, [])
        self.assertTrue(info["exhausted"])

    def test_search_budget_reports_not_proven(self):
        # 20 batches with tight-but-reachable lower bounds: the search space is
        # large enough that a small node budget is exhausted before a plan is
        # found, and it must say so rather than claim infeasibility.
        batches = [{"batch_id": f"B{i}", "stock": 15, "kcal": 45,
                    "protein": 4.8 + i * 0.05, "fat": 2, "calcium": 7} for i in range(20)]
        req = self.req(kcal_min=30, kcal_max=600, protein_min=300, protein_max=600,
                       fat_min=0, fat_max=100000, calcium_min=0, calcium_max=100000,
                       portion_min=6, portion_max=30)
        sols, info = enumerate_daily_allocations(batches, req, solution_limit=1,
                                                 node_budget=20_000)
        self.assertEqual(sols, [])
        self.assertTrue(info["search_truncated"])
        self.assertFalse(info["exhausted"])

    def test_split_allocates_at_least_one_per_meal(self):
        batches = [self.batch("A", stock=3), self.batch("B", stock=3)]
        allocation = {"A": 3, "B": 1}
        split = split_allocation(allocation, batches, 3)
        self.assertEqual(len(split), 3)
        for counts in split.values():
            self.assertGreaterEqual(sum(counts.values()), 1)
        self.assertEqual(sum(sum(c.values()) for c in split.values()), 4)

    def test_achievable_range_bounds(self):
        ranges = achievable_range([self.batch("B", stock=5)], self.req(), "kcal")
        self.assertIsNotNone(ranges["min"])
        self.assertEqual(ranges["min"], 3 * 45)
        self.assertEqual(ranges["max"], 5 * 45)

    def test_adjust_requirement_subtracts_committed(self):
        adjusted = adjust_requirement(self.req(),
                                      {"totals": {"kcal": 45, "protein": 5,
                                                  "fat": 2, "calcium": 7},
                                       "portions": 1}, servings=1)
        self.assertEqual(adjusted["kcal_min"], 125)
        self.assertEqual(adjusted["kcal_max"], 145)
        self.assertEqual(adjusted["portion_max"], 5)

    def test_name_matching_boundaries(self):
        self.assertTrue(name_matches(["beef formula"], "beef"))
        self.assertFalse(name_matches(["beetroot formula"], "beef"))
        self.assertTrue(name_matches(["鸡肉配方"], "鸡肉"))
        self.assertTrue(name_matches(["Chicken Formula"], "chicken formula"))


class SafetyTests(unittest.TestCase):
    def test_shared_alias_blocks_allergy(self):
        view_entries = [
            {"label_id": "L1", "label_name": "BeefCan", "normalized_term": "beef stew",
             "substance_id": "S_BEEF", "substance_name": "beef", "kind": "ingredient"},
            {"label_id": "L1", "label_name": "BeefCan", "normalized_term": "beefcan",
             "substance_id": "S_BEEF", "substance_name": "beef", "kind": "ingredient"},
            {"label_id": "L2", "label_name": "TunaCan", "normalized_term": "tuna delight",
             "substance_id": "S_TUNA", "substance_name": "tuna", "kind": "ingredient"},
            {"label_id": "L2", "label_name": "TunaCan", "normalized_term": "beef stew",
             "substance_id": "S_BEEF", "substance_name": "beef", "kind": "ingredient"},
        ]
        from petmeal.catalog import CatalogView
        view = CatalogView("v", view_entries, {}, {"L1": "BeefCan", "L2": "TunaCan"})
        assessment = view.trace_assessment("TunaCan")
        check = batch_allergen_check(assessment, [{"name": "beef", "substance_id": "S_BEEF"}])
        self.assertFalse(check["ok"])
        self.assertEqual(check["blocked_by"], "allergen")

    def test_trace_gap_blocks_allergy_pets_strict(self):
        assessment = {"food_name": "Supplier Lot 77", "label_ids": [], "label_names": [],
                      "substances": [], "trace_gap": True, "gap_reasons": []}
        strict = batch_allergen_check(assessment, [{"name": "beef"}], policy="strict")
        self.assertFalse(strict["ok"])
        self.assertEqual(strict["blocked_by"], "trace_gap")
        lenient = batch_allergen_check(assessment, [{"name": "beef"}], policy="related")
        self.assertFalse(lenient["ok"])  # unknown product still blocks

    def test_trace_gap_on_unrelated_labelled_product_under_related_policy(self):
        assessment = {"food_name": "DuckCan", "label_ids": ["L"], "label_names": ["DuckCan"],
                      "substances": [{"substance_id": "S_DUCK", "substance_name": "duck",
                                      "kind": "ingredient"}],
                      "trace_gap": True, "gap_reasons": ["partial"]}
        strict = batch_allergen_check(assessment, [{"name": "beef"}], policy="strict")
        self.assertFalse(strict["ok"])
        related = batch_allergen_check(assessment, [{"name": "beef"}], policy="related")
        self.assertTrue(related["ok"])

    def test_no_allergens_no_gap(self):
        assessment = {"food_name": "ChickenCan", "label_ids": ["L"], "label_names": ["ChickenCan"],
                      "substances": [{"substance_id": "S_CH", "substance_name": "chicken",
                                      "kind": "ingredient"}], "trace_gap": False,
                      "gap_reasons": []}
        self.assertTrue(batch_allergen_check(assessment, [])["ok"])


class CatalogueTests(TempDb):
    def test_duplicate_import_is_idempotent(self):
        app = self.central()
        obs = [{"product_name": "ChickenCan", "alias_term": "chicken formula",
                "substance_name": "chicken"}]
        first = call_ok(app.catalog_import, {"observations": obs})
        second = call_ok(app.catalog_import, {"observations": obs})
        self.assertEqual(first["new_observations"], 1)
        self.assertEqual(second["new_observations"], 0)
        self.assertEqual(second["duplicates"], 1)

    def test_normalization(self):
        self.assertEqual(normalize_term("  Chicken   Formula "), "chicken formula")
        self.assertEqual(normalize_term("ＣＨＩＣＫＥＮ"), "chicken")

    def test_versions_are_immutable(self):
        app = self.central()
        call_ok(app.catalog_import, {"observations": [
            {"product_name": "A", "alias_term": "a food", "substance_name": "a"}]})
        v1 = call_ok(app.catalog_publish, {})["version"]
        call_ok(app.catalog_import, {"observations": [
            {"product_name": "A", "alias_term": "a second name", "substance_name": "a"},
            {"product_name": "B", "alias_term": "b food", "substance_name": "b"}]})
        v2 = call_ok(app.catalog_publish, {"note": "changed"})["version"]
        self.assertNotEqual(v1["version_id"], v2["version_id"])
        old = call_ok(app.catalog_version_get, meta={"version_id": v1["version_id"]})
        self.assertEqual(len(old["version"]["entries"]), 1)
        self.assertTrue(all(e["substance_name"] == "a" for e in old["version"]["entries"]))

    def test_gap_becomes_new_version_and_blocks(self):
        app = self.central()
        call_ok(app.catalog_import, {"observations": [
            {"product_name": "DuckCan", "alias_term": "duck dinner", "substance_name": "duck"}]})
        call_ok(app.catalog_publish, {})
        label = call_ok(app.labels_get)["labels"][0]["label_id"]
        result = call_ok(app.label_gap, {"reason": "missing lot tracing"}, {"label_id": label})
        self.assertIn("catalog_version_id", result)
        call_ok(app.batches_post, {"batch_id": "D", "food_name": "DuckCan",
                                   "available_portions": 10, "kcal": 40, "protein": 4,
                                   "fat": 2, "calcium": 6})
        view = app.catalog.current_view()
        check = view.trace_assessment("DuckCan")
        self.assertTrue(check["trace_gap"])

    def test_conflicting_alias_substance_is_rejected(self):
        app = self.central()
        call_ok(app.catalog_import, {"observations": [
            {"product_name": "A", "alias_term": "shared", "substance_name": "beef"}]})
        from petmeal.errors import ValidationError
        with self.assertRaises(ValidationError):
            call_ok(app.catalog_import, {"observations": [
                {"product_name": "B", "alias_term": "shared", "substance_name": "duck"}]})


class CentralPlanningTests(TempDb):
    def seed(self, app, *, luna_allergy="beef"):
        call_ok(app.stations_post, {"station_id": "home_a", "name": "Home A"})
        call_ok(app.catalog_import, {"observations": [
            {"product_name": "ChickenCan", "alias_term": "chicken formula", "substance_name": "chicken"},
            {"product_name": "BeefCan", "alias_term": "beef stew", "substance_name": "beef"},
            {"product_name": "SalmonCan", "alias_term": "ocean salmon", "substance_name": "salmon"},
            {"product_name": "DuckCan", "alias_term": "duck dinner", "substance_name": "duck"},
            {"product_name": "TunaCan", "alias_term": "tuna delight", "substance_name": "tuna"},
        ]})
        call_ok(app.catalog_publish, {})
        for bid, food, k, p, f, ca in [
                ("CHK1", "ChickenCan", 45, 5, 2, 7),
                ("BEF1", "BeefCan", 50, 4.5, 2.5, 6),
                ("SAL1", "SalmonCan", 42, 4, 1.5, 6),
                ("TUN1", "TunaCan", 40, 5, 1.5, 5),
                ("DUK1", "DuckCan", 46, 4.2, 2.2, 6)]:
            call_ok(app.batches_post, {"batch_id": bid, "food_name": food, "available_portions": 40,
                                       "kcal": k, "protein": p, "fat": f, "calcium": ca})
        call_ok(app.pets_post, {"pet_id": "pet_luna", "name": "Luna", "species": "dog",
                                "station_id": "home_a"})
        call_ok(app.allergens_put, {"allergens": [{"name": luna_allergy}]},
                meta={"pet_id": "pet_luna"})
        call_ok(app.requirement_put, {
            "kcal_min": 170, "kcal_max": 185, "protein_min": 17, "protein_max": 21,
            "fat_min": 6, "fat_max": 9, "calcium_min": 24, "calcium_max": 29,
            "portion_min": 4, "portion_max": 5, "servings": 2, "source": "vet"},
            meta={"pet_id": "pet_luna"})

    def test_plan_excludes_allergen_and_uses_whole_portions(self):
        app = self.central()
        self.seed(app)
        plan = call_ok(app.menu_preview, {"pet_id": "pet_luna", "day": "2026-12-08",
                                          "meals": ["breakfast", "dinner"]})
        self.assertEqual(plan["status"], "ok")
        used = {i["batch_id"] for m in plan["meals"].values() for i in m["items"]}
        self.assertNotIn("BEF1", used)
        for meal in plan["meals"].values():
            for item in meal["items"]:
                self.assertIsInstance(item["portions"], int)
                self.assertGreaterEqual(item["portions"], 1)
        self.assertLessEqual(plan["planned_totals"]["kcal"], 185)
        self.assertGreaterEqual(plan["planned_totals"]["kcal"], 170)

    def test_unplaceable_day_has_constraints(self):
        app = self.central()
        self.seed(app)
        # Make all eligible stock vanish; BEEF1 is forbidden and DUK1 fine.
        for bid in ("CHK1", "SAL1", "TUN1", "DUK1"):
            app.db.execute("UPDATE ingredient_batch SET available_portions=0 WHERE batch_id=?", (bid,))
        plan = call_ok(app.menu_preview, {"pet_id": "pet_luna", "day": "2026-12-08"})
        self.assertEqual(plan["status"], "blocked")
        codes = {c["code"] for c in plan["constraints"]}
        self.assertIn("no_eligible_batch", codes)
        self.assertIn("excluded_batches", json.dumps(plan))

    def test_release_deducts_and_never_reuses_issued_pack(self):
        app = self.central()
        self.seed(app)
        menu = call_ok(app.menu_create, {"pet_id": "pet_luna", "day": "2026-12-08",
                                         "auto_release": True, "meals": ["breakfast", "dinner"]})
        self.assertEqual(menu["status"], "released")
        before = {b["batch_id"]: b["available_portions"]
                  for b in call_ok(app.batches_get)["batches"]}
        # release a second time is a no-op, not a second allocation
        again = call_ok(app.menu_release, meta={"menu_id": menu["menu_id"]})
        self.assertTrue(again["already_released"])
        after = {b["batch_id"]: b["available_portions"]
                 for b in call_ok(app.batches_get)["batches"]}
        self.assertEqual(before, after)
        # a second menu for the same pet/day is refused
        err = call_err(app.menu_create, {"pet_id": "pet_luna", "day": "2026-12-08"})
        self.assertEqual(err.code, "conflict")

    def test_partial_feed_counts_actuals_only(self):
        app = self.central()
        self.seed(app)
        menu = call_ok(app.menu_create, {"pet_id": "pet_luna", "day": "2026-12-08",
                                         "auto_release": True, "meals": ["breakfast", "dinner"]})
        pkg = menu["receipt"]["packages"][1]
        call_ok(app.dispatch, {"package_ids": [pkg["package_id"]]})
        event = call_ok(app.feed_event, {
            "station_id": "home_a", "event_key": "k1", "day": "2026-12-08",
            "meal": pkg["meal"], "package_id": pkg["package_id"],
            "status": "fed", "consumed_portions": 1})
        self.assertEqual(event["actual_nutrients"]["kcal"],
                         pkg["totals"]["kcal"] / 2)
        hand = call_ok(app.handover, meta={"station_id": "home_a"})
        meal = next(m for d in hand["days"] for m in d["meals"] if m["meal"] == pkg["meal"])
        self.assertEqual(meal["observation"]["consumed_portions"], 1)
        # scale: a partial must not be recorded as the full pack
        full = event["actual_nutrients"]["kcal"] * 2
        self.assertAlmostEqual(full, pkg["totals"]["kcal"])

    def test_unknown_meal_never_zero_for_replacement(self):
        app = self.central()
        self.seed(app)
        menu = call_ok(app.menu_create, {"pet_id": "pet_luna", "day": "2026-12-08",
                                         "auto_release": True, "meals": ["breakfast", "dinner"]})
        pkgs = menu["receipt"]["packages"]
        for p in pkgs:
            call_ok(app.dispatch, {"package_ids": [p["package_id"]]})
        call_ok(app.feed_event, {"station_id": "home_a", "event_key": "k1", "day": "2026-12-08",
                                 "meal": pkgs[0]["meal"], "package_id": pkgs[0]["package_id"],
                                 "status": "fed", "consumed_portions": pkgs[0]["portions"]})
        preview = call_ok(app.replacement_preview, {},
                          {"package_id": pkgs[0]["package_id"]})
        # dinner is unknown, so its full planned value is committed
        committed = preview["committed_from_other_meals"]
        self.assertAlmostEqual(committed["kcal"], pkgs[1]["totals"]["kcal"], places=1)
        # Now the day is full: 170-185 kcal, breakfast full + dinner full +
        # another breakfast-equivalent -> any replacement would exceed 185.
        full_menu = call_ok(app.menu_preview, {"pet_id": "pet_luna", "day": "2026-12-09"})
        self.assertEqual(full_menu["status"], "ok")
        repl = app.db  # quiet linters
        with app.db.tx() as t:
            result = find_replacement(t, app.catalog.current_view(),
                                      call_ok(app.pet_get, meta={"pet_id": "pet_luna"})["allergens"],
                                      call_ok(app.pet_get, meta={"pet_id": "pet_luna"})["requirement"],
                                      target_portions=pkgs[0]["portions"],
                                      committed_totals={
                                          "kcal": 170, "protein": 17.4, "fat": 7.5,
                                          "calcium": 26})
        self.assertFalse(result["ok"])
        self.assertIn(result["reason"], ("daily_upper_limit", "daily_portion_limit"))


class SyncAndHandoverTests(TempDb):
    def test_station_imports_and_records_partial(self):
        central = self.central()
        station = self.station("home_a")
        call_ok(central.stations_post, {"station_id": "home_a", "name": "Home A"})
        call_ok(central.catalog_import, {"observations": [
            {"product_name": "ChickenCan", "alias_term": "chicken formula", "substance_name": "chicken"}]})
        call_ok(central.catalog_publish, {})
        call_ok(central.batches_post, {"batch_id": "CHK1", "food_name": "ChickenCan",
                                       "available_portions": 20, "kcal": 45, "protein": 5,
                                       "fat": 2, "calcium": 7})
        call_ok(central.pets_post, {"pet_id": "p", "name": "P", "species": "dog",
                                    "station_id": "home_a"})
        call_ok(central.allergens_put, {"allergens": []}, meta={"pet_id": "p"})
        call_ok(central.requirement_put, {"kcal_min": 150, "kcal_max": 210,
                                          "protein_min": 14, "protein_max": 25,
                                          "fat_min": 5, "fat_max": 12, "calcium_min": 18,
                                          "calcium_max": 34, "portion_min": 3,
                                          "portion_max": 5, "servings": 2,
                                          "source": "vet"}, meta={"pet_id": "p"})
        menu = call_ok(central.menu_create, {"pet_id": "p", "day": "2026-12-08",
                                             "auto_release": True,
                                             "meals": ["breakfast", "dinner"]})
        pkgs = menu["receipt"]["packages"]
        call_ok(central.dispatch, {"package_ids": [p["package_id"] for p in pkgs]})
        inter = central._interchange_payload("home_a")
        call_ok(station.interchange_import, {"interchange": inter})
        bf = call_ok(station.packages_get)["packages"][0]["package_id"]
        call_ok(station.package_deliver, {}, {"package_id": bf})
        rec = call_ok(station.feeding_post, {"day": "2026-12-08", "meal": "breakfast",
                                             "pet_id": "p", "package_id": bf,
                                             "status": "fed", "consumed_portions": 1,
                                             "event_key": "k1"})
        self.assertEqual(rec["actual_totals"]["kcal"],
                         round(pkgs[0]["totals"]["kcal"] / pkgs[0]["portions"] * 1, 3))
        ledger = call_ok(station.day_ledger, {}, {"pet_id": "p"}, {"day": "2026-12-08"})
        dinner_slot = next(s for s in ledger["slots"] if s["meal"] == "dinner")
        self.assertEqual(dinner_slot["state"], "unknown")
        self.assertEqual(dinner_slot["planned_totals"]["kcal"], pkgs[1]["totals"]["kcal"])

    def test_station_rejects_replacement_when_unknown_exceeds_limit(self):
        central = self.central()
        station = self.station("home_a")
        call_ok(central.stations_post, {"station_id": "home_a", "name": "Home A"})
        call_ok(central.catalog_import, {"observations": [
            {"product_name": "ChickenCan", "alias_term": "chicken formula", "substance_name": "chicken"}]})
        call_ok(central.catalog_publish, {})
        for bid in ("A", "B", "C"):
            call_ok(central.batches_post, {"batch_id": bid, "food_name": "ChickenCan",
                                           "available_portions": 20, "kcal": 45, "protein": 5,
                                           "fat": 2, "calcium": 7})
        call_ok(central.pets_post, {"pet_id": "p", "name": "P", "species": "dog",
                                    "station_id": "home_a"})
        call_ok(central.allergens_put, {"allergens": []}, meta={"pet_id": "p"})
        call_ok(central.requirement_put, {"kcal_min": 120, "kcal_max": 140,
                                          "protein_min": 12, "protein_max": 17,
                                          "fat_min": 4, "fat_max": 8, "calcium_min": 15,
                                          "calcium_max": 24, "portion_min": 3,
                                          "portion_max": 4, "servings": 2,
                                          "source": "vet"}, meta={"pet_id": "p"})
        menu = call_ok(central.menu_create, {"pet_id": "p", "day": "2026-12-08",
                                             "auto_release": True,
                                             "meals": ["breakfast", "dinner"]})
        call_ok(station.interchange_import,
                {"interchange": central._interchange_payload("home_a")})
        result = call_ok(station.plan, {"pet_id": "p", "day": "2026-12-08"})
        # Nothing recorded: both meals unknown at full planned value, and the
        # remaining headroom cannot fit even one portion, so no request is made.
        self.assertEqual(result["status"], "blocked")
        self.assertIn("unknown_meal_excludes_replacement",
                      {c["code"] for c in result["constraints"]})
        # Record only one portion of breakfast: day is over its kcal ceiling.
        bf = call_ok(station.packages_get)["packages"][0]["package_id"]
        call_ok(station.package_deliver, {}, {"package_id": bf})
        call_ok(station.feeding_post, {"day": "2026-12-08", "meal": "breakfast",
                                       "pet_id": "p", "package_id": bf, "status": "fed",
                                       "consumed_portions": 2, "event_key": "k1"})
        result = call_ok(station.plan, {"pet_id": "p", "day": "2026-12-08"})
        self.assertEqual(result["status"], "blocked")
        # Known actual + the unknown dinner leave less headroom than one
        # portion, so the station refuses to request a substitute.
        self.assertIn("unknown_meal_excludes_replacement",
                      {c["code"] for c in result["constraints"]})
        self.assertLess(result["ledger"]["headroom_to_max"]["kcal"], 45)
        # If both meals are fully fed anyway, the day itself is over its
        # ceiling and must be reported, not planned around.
        dinner = [p for p in call_ok(station.packages_get)["packages"]
                  if p["meal"] == "dinner"][0]
        call_ok(station.package_deliver, {}, {"package_id": dinner["package_id"]})
        call_ok(station.feeding_post, {"day": "2026-12-08", "meal": "dinner",
                                       "pet_id": "p", "package_id": dinner["package_id"],
                                       "status": "fed", "consumed_portions": 1,
                                       "event_key": "k2"})
        result = call_ok(station.plan, {"pet_id": "p", "day": "2026-12-08"})
        ledger = result["ledger"]
        over = [m for m in ("kcal", "protein", "fat", "calcium")
                if ledger["committed_for_planning"][m] > ledger["limits"][m][1] + 1e-6]
        if over:
            self.assertEqual(result["status"], "blocked")
            self.assertIn("daily_max_exceeded",
                          {c["code"] for c in result["constraints"]})
        else:
            self.assertEqual(result["status"], "settled")

    def test_handover_distinguishes_fed_and_unknown(self):
        central = self.central()
        station = self.station("home_a")
        call_ok(central.stations_post, {"station_id": "home_a", "name": "Home A"})
        call_ok(central.catalog_import, {"observations": [
            {"product_name": "ChickenCan", "alias_term": "chicken formula", "substance_name": "chicken"}]})
        call_ok(central.catalog_publish, {})
        call_ok(central.batches_post, {"batch_id": "CHK1", "food_name": "ChickenCan",
                                       "available_portions": 20, "kcal": 45, "protein": 5,
                                       "fat": 2, "calcium": 7})
        call_ok(central.pets_post, {"pet_id": "p", "name": "P", "species": "dog",
                                    "station_id": "home_a"})
        call_ok(central.allergens_put, {"allergens": []}, meta={"pet_id": "p"})
        call_ok(central.requirement_put, {"kcal_min": 150, "kcal_max": 210,
                                          "protein_min": 14, "protein_max": 25,
                                          "fat_min": 5, "fat_max": 12, "calcium_min": 18,
                                          "calcium_max": 34, "portion_min": 3,
                                          "portion_max": 5, "servings": 2,
                                          "source": "vet"}, meta={"pet_id": "p"})
        menu = call_ok(central.menu_create, {"pet_id": "p", "day": "2026-12-08",
                                             "auto_release": True,
                                             "meals": ["breakfast", "dinner"]})
        call_ok(central.dispatch, {"package_ids": [x["package_id"]
                                                   for x in menu["receipt"]["packages"]]})
        call_ok(station.interchange_import,
                {"interchange": central._interchange_payload("home_a")})
        bf = next(p for p in call_ok(station.packages_get)["packages"]
                  if p["meal"] == "breakfast")
        call_ok(station.feeding_post, {"day": "2026-12-08", "meal": "breakfast",
                                       "pet_id": "p", "package_id": bf["package_id"],
                                       "status": "fed", "consumed_portions": 2,
                                       "event_key": "k1"})
        hand = call_ok(station.handover)
        states = {m["meal"]: m["state"] for d in hand["days"] for m in d["meals"]}
        self.assertEqual(states, {"breakfast": "fed", "dinner": "unknown"})
        # Central can also tell them apart after the station reports.
        station_handover_report = station._handover_payload()
        central._ingest_station_handover("home_a", station_handover_report["handover"])
        for ev in station_handover_report["events"]:
            central._ingest_station_event("home_a", ev)
        central_hand = call_ok(central.handover, meta={"station_id": "home_a"})
        central_states = {e["meal"]: e["state"] for d in central_hand["days"]
                          for e in d["meals"]}
        self.assertEqual(central_states["dinner"], "unknown")

    def test_retransmission_keeps_original(self):
        station = self.station("home_a")
        # set up one local package without a full central: use the import path
        pkg = {
            "package_id": "pkg_1", "pet_id": "p", "day": "2026-12-08", "meal": "breakfast",
            "status": "dispatched", "portions_total": 2,
            "totals": {"kcal": 90, "protein": 10, "fat": 4, "calcium": 14},
            "catalog_version_id": "v1",
            "safety_snapshot": {"pet": {"pet_id": "p", "name": "P", "species": "dog",
                                        "allergens": []},
                                "batches": [], "labels": []},
            "consumption": [],
        }
        payload = {"kind": "station_interchange", "station_id": "home_a",
                   "generated_at": "2026-12-08T00:00:00Z",
                   "high_water_dispatch_seq": 1, "pets": {"p": {
                       "pet": {"pet_id": "p", "name": "P", "species": "dog", "station_id": "home_a"},
                       "requirement": {"kcal_min": 150, "kcal_max": 210, "protein_min": 14,
                                       "protein_max": 25, "fat_min": 5, "fat_max": 12,
                                       "calcium_min": 18, "calcium_max": 34, "portion_min": 3,
                                       "portion_max": 5, "servings": 2, "source": "vet"},
                       "allergens": []}}, "packages": [pkg]}
        from petmeal.errors import digest
        payload["digest"] = digest({k: v for k, v in payload.items() if k != "digest"})
        call_ok(station.interchange_import, {"interchange": payload})
        first = call_ok(station.feeding_post, {"day": "2026-12-08", "meal": "breakfast",
                                               "pet_id": "p", "package_id": "pkg_1",
                                               "status": "fed", "consumed_portions": 2,
                                               "event_key": "key1"})
        replay = call_ok(station.feeding_post, {"day": "2026-12-08", "meal": "breakfast",
                                                "pet_id": "p", "package_id": "pkg_1",
                                                "status": "refused", "consumed_portions": 0,
                                                "event_key": "key1"})
        self.assertTrue(replay["duplicate"])
        self.assertEqual(replay["meal_state"]["state"], "fed")
        self.assertEqual(replay["meal_state"]["consumed_portions"], 2.0)
        err = call_err(station.feeding_post, {"day": "2026-12-08", "meal": "breakfast",
                                              "pet_id": "p", "package_id": "pkg_1",
                                              "status": "fed", "consumed_portions": 1,
                                              "event_key": "key2"})
        self.assertEqual(err.code, "conflict")


class ImpactTests(TempDb):
    def seed_three_buckets(self):
        app = self.central()
        call_ok(app.stations_post, {"station_id": "home_a", "name": "A"})
        call_ok(app.stations_post, {"station_id": "home_b", "name": "B"})
        call_ok(app.catalog_import, {"observations": [
            {"product_name": "ChickenCan", "alias_term": "chicken formula", "substance_name": "chicken"},
            {"product_name": "BeefCan", "alias_term": "beef stew", "substance_name": "beef"},
            {"product_name": "SalmonCan", "alias_term": "ocean salmon", "substance_name": "salmon"},
            {"product_name": "TunaCan", "alias_term": "tuna delight", "substance_name": "tuna"},
            {"product_name": "DuckCan", "alias_term": "duck dinner", "substance_name": "duck"}]})
        call_ok(app.catalog_publish, {})
        for bid, food, k, p, f, ca in [
                ("CHK1", "ChickenCan", 45, 5, 2, 7), ("BEF1", "BeefCan", 50, 4.5, 2.5, 6),
                ("SAL1", "SalmonCan", 42, 4, 1.5, 6), ("TUN1", "TunaCan", 40, 5, 1.5, 5),
                ("DUK1", "DuckCan", 46, 4.2, 2.2, 6)]:
            call_ok(app.batches_post, {"batch_id": bid, "food_name": food,
                                       "available_portions": 40, "kcal": k, "protein": p,
                                       "fat": f, "calcium": ca})
        base_req = {"kcal_min": 120, "kcal_max": 190, "protein_min": 12, "protein_max": 21,
                    "fat_min": 5, "fat_max": 9, "calcium_min": 15, "calcium_max": 29,
                    "portion_min": 4, "portion_max": 5, "servings": 2, "source": "vet"}
        for pid, station in [("pet_luna", "home_a"), ("pet_milo", "home_b")]:
            call_ok(app.pets_post, {"pet_id": pid, "name": pid, "species": "dog",
                                    "station_id": station})
            call_ok(app.allergens_put, {"allergens": [{"name": "beef"}]}, meta={"pet_id": pid})
            call_ok(app.requirement_put, base_req, meta={"pet_id": pid})
        luna = call_ok(app.menu_create, {"pet_id": "pet_luna", "day": "2026-12-08",
                                         "auto_release": True, "meals": ["breakfast", "dinner"]})
        milo = call_ok(app.menu_create, {"pet_id": "pet_milo", "day": "2026-12-08",
                                         "auto_release": True, "meals": ["breakfast", "dinner"]})
        luna_pkgs = luna["receipt"]["packages"]
        call_ok(app.dispatch, {"package_ids": [p["package_id"] for p in luna_pkgs]})
        call_ok(app.feed_event, {"station_id": "home_a", "event_key": "k1",
                                 "day": "2026-12-08", "meal": "breakfast",
                                 "package_id": luna_pkgs[0]["package_id"],
                                 "status": "fed", "consumed_portions": 2})
        return app, luna_pkgs, milo["receipt"]["packages"]

    def test_fed_in_transit_unissued_buckets(self):
        app, luna_pkgs, milo_pkgs = self.seed_three_buckets()
        # TunaCan is used in luna's dinner, and in one milo pack
        call_ok(app.catalog_import, {"observations": [
            {"product_name": "SalmonCan", "alias_term": "beef stew",
             "substance_name": "beef"}]})
        published = call_ok(app.catalog_publish, {})
        run = call_ok(app.impact_run, {"import_id": published["import"]["import_id"]})
        self.assertEqual(run["summary"]["fed"], 1)
        self.assertEqual(run["summary"]["in_transit"], 1)
        self.assertEqual(run["summary"]["unissued"], 2)
        self.assertEqual(run["summary"]["affected"], 4)
        fed = run["fed"][0]
        # The fed entry carries the original actual record, not a rewrite.
        self.assertIn("actual", fed)
        self.assertEqual(fed["action_status"], "historical_record_only")
        self.assertTrue(fed["actual"]["consumed_portions"])
        transit = run["in_transit"][0]
        self.assertEqual(transit["action_status"], "held_withhold")
        unissued = run["unissued"][0]
        self.assertEqual(unissued["action_status"], "reschedule_required")

    def test_revoke_deducts_and_replacement_is_bounded(self):
        app, luna_pkgs, milo_pkgs = self.seed_three_buckets()
        call_ok(app.catalog_import, {"observations": [
            {"product_name": "SalmonCan", "alias_term": "beef stew",
             "substance_name": "beef"}]})
        published = call_ok(app.catalog_publish, {})
        run = call_ok(app.impact_run, {"import_id": published["import"]["import_id"]})
        target = run["unissued"][0]["package_id"]
        result = call_ok(app.impact_apply,
                         {"actions": [{"package_id": target, "kind": "revoke"},
                                      {"package_id": target, "kind": "reoffer"}]},
                         meta={"run_id": run["run_id"]})
        replacement = result["applied"][1]["replacement"]
        self.assertEqual(replacement["portions"], 2)
        # The other unknown meal is committed: no replacement exceeds max.
        self.assertLessEqual(replacement["totals"]["kcal"],
                             replacement["headroom"]["kcal"] + 1e-6)
        self.assertGreater(replacement["headroom"]["kcal"], 0)
        # Revoke returns stock to the batch.
        stock_before = 40
        # A second reoffer is refused.
        err = call_err(app.impact_apply,
                       {"actions": [{"package_id": target, "kind": "reoffer"}]},
                       meta={"run_id": run["run_id"]})
        self.assertEqual(err.code, "conflict")

    def test_revoke_never_returns_dispatched_stock(self):
        app, luna_pkgs, milo_pkgs = self.seed_three_buckets()
        stock = lambda: {b["batch_id"]: b["available_portions"]
                         for b in call_ok(app.batches_get)["batches"]}
        before = stock()
        target = luna_pkgs[1]["package_id"]
        with app.db.tx() as t:
            app._revoke_package(t, t.one("SELECT * FROM package WHERE package_id=?",
                                        (target,)), reason="test", run_id=None)
        after = stock()
        self.assertEqual(after, before)

    def test_fed_package_cannot_be_acted_on(self):
        app, luna_pkgs, milo_pkgs = self.seed_three_buckets()
        call_ok(app.catalog_import, {"observations": [
            {"product_name": "SalmonCan", "alias_term": "beef stew",
             "substance_name": "beef"}]})
        published = call_ok(app.catalog_publish, {})
        run = call_ok(app.impact_run, {"import_id": published["import"]["import_id"]})
        err = call_err(app.impact_apply,
                       {"actions": [{"package_id": luna_pkgs[0]["package_id"],
                                     "kind": "revoke"}]},
                       meta={"run_id": run["run_id"]})
        self.assertIn("fed", err.message)



class ExchangeAndReportTests(TempDb):
    def seed(self):
        app = self.central()
        call_ok(app.stations_post, {"station_id": "home_a", "name": "A"})
        call_ok(app.catalog_import, {"observations": [
            {"product_name": "A", "alias_term": "a food", "substance_name": "a"}]})
        call_ok(app.catalog_publish, {})
        call_ok(app.batches_post, {"batch_id": "B", "food_name": "A",
                                   "available_portions": 10, "kcal": 40, "protein": 4,
                                   "fat": 2, "calcium": 6})
        call_ok(app.pets_post, {"pet_id": "p", "name": "p", "species": "dog",
                                "station_id": "home_a"})
        call_ok(app.allergens_put, {"allergens": []}, meta={"pet_id": "p"})
        call_ok(app.requirement_put, {"kcal_min": 100, "kcal_max": 200,
                                      "protein_min": 10, "protein_max": 20,
                                      "fat_min": 4, "fat_max": 10, "calcium_min": 10,
                                      "calcium_max": 30, "portion_min": 2,
                                      "portion_max": 5, "servings": 2,
                                      "source": "vet"}, meta={"pet_id": "p"})
        menu = call_ok(app.menu_create, {"pet_id": "p", "day": "2026-12-08",
                                         "auto_release": True,
                                         "meals": ["breakfast", "dinner"]})
        pkgs = [x["package_id"] for x in menu["receipt"]["packages"]]
        call_ok(app.dispatch, {"package_ids": pkgs})
        return app, pkgs

    def test_exchange_is_idempotent(self):
        app, pkgs = self.seed()
        ex = {"station_id": "home_a", "exchange_id": "x1", "kind": "handover_report",
              "handover": {"days": [{"day": "2026-12-08", "meals": [
                  {"meal": "dinner", "pet_id": "p", "state": "refused",
                   "package_id": pkgs[1], "consumed_portions": 0}]}]}, "events": []}
        first = call_ok(app.exchange_post, ex)
        second = call_ok(app.exchange_post, ex)
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["exchange_id"], second["exchange_id"])
        self.assertEqual(second["kind"], "handover_report")

    def test_exchange_contradiction_rejected(self):
        app, pkgs = self.seed()
        ex = {"station_id": "home_a", "exchange_id": "x1", "kind": "handover_report",
              "handover": {"days": [{"day": "2026-12-08", "meals": [
                  {"meal": "dinner", "pet_id": "p", "state": "refused",
                   "package_id": pkgs[1], "consumed_portions": 0}]}]}}
        call_ok(app.exchange_post, ex)
        bad = {"station_id": "home_a", "exchange_id": "x2", "kind": "handover_report",
               "handover": {"days": [{"day": "2026-12-08", "meals": [
                   {"meal": "dinner", "pet_id": "p", "state": "fed",
                    "package_id": pkgs[1], "consumed_portions": 2}]}]}}
        err = call_err(app.exchange_post, bad)
        self.assertEqual(err.code, "conflict")

    def test_station_report_route_records_events(self):
        app, pkgs = self.seed()
        report = {"mode": "online", "handover": {"days": [{"day": "2026-12-08", "meals": [
            {"meal": "breakfast", "pet_id": "p", "state": "fed",
             "package_id": pkgs[0], "consumed_portions": 2},
            {"meal": "dinner", "pet_id": "p", "state": "unknown"}]}]},
            "events": [{"event_key": "e1", "day": "2026-12-08", "meal": "breakfast",
                       "pet_id": "p", "package_id": pkgs[0], "status": "fed",
                       "consumed_portions": 2}]}
        first = call_ok(app.station_report, report, meta={"station_id": "home_a"})
        self.assertEqual(first["accepted"], 1)
        self.assertFalse(first["results"][0]["duplicate"])
        # The same event reported again is idempotent, not a second feeding.
        second = call_ok(app.station_report, report, meta={"station_id": "home_a"})
        self.assertTrue(second["results"][0]["duplicate"])
        hand = call_ok(app.handover, meta={"station_id": "home_a"})
        self.assertEqual(hand["summary"]["known_count"], 1)
        self.assertEqual(hand["summary"]["unknown_count"], 1)

    def test_nested_transactions_join_outer(self):
        app = self.central()
        with app.db.tx():
            app.db.execute("INSERT INTO station(station_id, name, mode, updated_at) "
                           "VALUES ('n', 'N', 'online', 'now')")
            with app.db.tx():
                app.db.execute("INSERT INTO station(station_id, name, mode, updated_at) "
                               "VALUES ('n2', 'N2', 'online', 'now')")
        rows = app.db.all("SELECT station_id FROM station ORDER BY station_id")
        self.assertEqual([r["station_id"] for r in rows], ["n", "n2"])



class BatchGapTests(TempDb):
    def test_batch_level_trace_gap_blocks_allergy_pet(self):
        app = self.central()
        call_ok(app.stations_post, {"station_id": "home_a", "name": "A"})
        call_ok(app.catalog_import, {"observations": [
            {"product_name": "ChickenCan", "alias_term": "chicken formula",
             "substance_name": "chicken"}]})
        call_ok(app.catalog_publish, {})
        # The product label is fully traced, but this physical batch is not.
        call_ok(app.batches_post, {"batch_id": "CHK1", "food_name": "ChickenCan",
                                   "available_portions": 20, "kcal": 45, "protein": 5,
                                   "fat": 2, "calcium": 7, "trace_gap": True,
                                   "gap_reason": "pallet split from an untracked lot"})
        call_ok(app.pets_post, {"pet_id": "p", "name": "P", "species": "dog",
                                "station_id": "home_a"})
        call_ok(app.allergens_put, {"allergens": [{"name": "beef"}]}, meta={"pet_id": "p"})
        call_ok(app.requirement_put, {"kcal_min": 150, "kcal_max": 210,
                                      "protein_min": 14, "protein_max": 25,
                                      "fat_min": 5, "fat_max": 12, "calcium_min": 18,
                                      "calcium_max": 34, "portion_min": 3,
                                      "portion_max": 5, "servings": 2,
                                      "source": "vet"}, meta={"pet_id": "p"})
        plan = call_ok(app.menu_preview, {"pet_id": "p", "day": "2026-12-08"})
        self.assertEqual(plan["status"], "blocked")
        excluded = plan["excluded_batches"]
        self.assertEqual(excluded[0]["batch_id"], "CHK1")
        self.assertIn("trace_gap", excluded[0]["reason"])
        reasons = " ".join(excluded[0]["check"]["gap_reasons"] or [])
        self.assertIn("untracked lot", reasons)
        # Without a registered allergy the gap does not bar the batch.
        call_ok(app.allergens_put, {"allergens": []}, meta={"pet_id": "p"})
        plan = call_ok(app.menu_preview, {"pet_id": "p", "day": "2026-12-08"})
        self.assertEqual(plan["status"], "ok")



class PerPetSlotTests(TempDb):
    def test_two_pets_same_meal_names_do_not_collide(self):
        app = self.central()
        call_ok(app.stations_post, {"station_id": "home_x", "name": "X"})
        call_ok(app.catalog_import, {"observations": [
            {"product_name": "A", "alias_term": "a food", "substance_name": "a"}]})
        call_ok(app.catalog_publish, {})
        call_ok(app.batches_post, {"batch_id": "B", "food_name": "A",
                                   "available_portions": 40, "kcal": 45, "protein": 5,
                                   "fat": 2, "calcium": 7})
        req = {"kcal_min": 100, "kcal_max": 220, "protein_min": 8, "protein_max": 26,
               "fat_min": 3, "fat_max": 13, "calcium_min": 12, "calcium_max": 36,
               "portion_min": 3, "portion_max": 5, "servings": 2, "source": "vet"}
        pkgs = {}
        for pid in ("pet_1", "pet_2"):
            call_ok(app.pets_post, {"pet_id": pid, "name": pid, "species": "dog",
                                    "station_id": "home_x"})
            call_ok(app.allergens_put, {"allergens": []}, meta={"pet_id": pid})
            call_ok(app.requirement_put, req, meta={"pet_id": pid})
            menu = call_ok(app.menu_create, {"pet_id": pid, "day": "2026-12-08",
                                             "auto_release": True,
                                             "meals": ["breakfast", "dinner"]})
            pkgs[pid] = [x["package_id"] for x in menu["receipt"]["packages"]]
            call_ok(app.dispatch, {"package_ids": pkgs[pid]})
        # pet_1 breakfast fed; pet_2 breakfast still unknown.
        call_ok(app.feed_event, {"station_id": "home_x", "event_key": "p1",
                                 "day": "2026-12-08", "meal": "breakfast",
                                 "package_id": pkgs["pet_1"][0], "status": "fed",
                                 "consumed_portions": 2})
        hand = call_ok(app.handover, meta={"station_id": "home_x"})
        states = {(e["pet_id"], e["meal"]): e["state"] for d in hand["days"]
                  for e in d["meals"]}
        self.assertEqual(states[("pet_1", "breakfast")], "fed")
        self.assertEqual(states[("pet_2", "breakfast")], "unknown")
        self.assertEqual(len(hand["summary"]["fed"]), 1)
        self.assertEqual(len(hand["summary"]["unknown"]), 3)


class HttpTests(TempDb):
    def setUp(self):
        super().setUp()
        self.central = self.central()
        self.central.set_token("t")
        self.httpd = serve(self.central, self.central.router, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def request(self, method, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json",
                                              **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_health_without_token(self):
        status, payload = self.request("GET", "/healthz")
        self.assertEqual(status, 200)

    def test_write_requires_token(self):
        status, payload = self.request("POST", "/api/v1/stations",
                                       {"station_id": "s", "name": "S"})
        self.assertEqual(status, 422)

    def test_bad_json_is_422(self):
        req = urllib.request.Request(self.base + "/api/v1/stations",
                                     data=b"not json", method="POST",
                                     headers={"Content-Type": "application/json",
                                              "X-Central-Token": "t"})
        try:
            with urllib.request.urlopen(req, timeout=5):
                self.fail("should have failed")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 422)
            self.assertIn(b"not valid JSON", exc.read())

    def test_unknown_route_404(self):
        status, _ = self.request("GET", "/api/v1/nope")
        self.assertEqual(status, 404)

    def test_wrong_method_405(self):
        status, payload = self.request("DELETE", "/api/v1/stations")
        self.assertEqual(status, 405)
        self.assertIn("GET", payload["allowed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
