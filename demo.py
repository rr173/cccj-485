"""End-to-end demonstration with three genuinely independent processes.

Processes launched by this script (each its own OS process + its own SQLite
file):

  1. central kitchen  (port A)
  2. care station home_a (port B)
  3. care station home_b (port C)

The demonstration walks through the whole operating model and prints each
API exchange, including the negative cases (unknown meals, replays, revoked
packages, blocked catalogue corrections).  It is deterministic and can be
run repeatedly; every run starts from fresh database files.

Usage:
    python demo.py [--workdir DIR] [--access-log]
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOKEN = "demo-central-token"
STATION_TOKEN = "demo-station-token"


def free_port(start: int) -> int:
    port = start
    while port < start + 200:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                port += 1
    raise RuntimeError("no free port")


def wait_ready(url: str, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url + "/healthz", timeout=1) as r:
                if r.status == 200:
                    return
        except (urllib.error.URLError, ConnectionError, OSError):
            time.sleep(0.15)
    raise RuntimeError(f"service did not start: {url}")


class Client:
    def __init__(self):
        self.calls = 0

    def call(self, base: str, method: str, path: str, body=None, headers=None,
             expect=None):
        self.calls += 1
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            base + path, data=data, method=method,
            headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                status, payload = r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            status = exc.code
            try:
                payload = json.loads(exc.read())
            except Exception:
                payload = {"raw": exc.read().decode(errors="replace")}
        if expect is not None and isinstance(expect, int):
            assert status == expect, f"{method} {path}: expected {expect}, got {status}: {payload}"
        elif expect == ">=400":
            assert status >= 400, f"{method} {path}: expected an error, got {status}: {payload}"
        elif expect == "<400":
            assert status < 400, f"{method} {path}: expected success, got {status}: {payload}"
        return status, payload

    def ok(self, base, method, path, body=None, headers=None):
        return self.call(base, method, path, body, headers, expect="<400")[1]

    def fails(self, base, method, path, body=None, headers=None):
        return self.call(base, method, path, body, headers, expect=">=400")


def section(title: str) -> None:
    print()
    print("=" * 78)
    print(title)
    print("=" * 78)


def show(obj, label: str = "") -> None:
    print(label)
    print(json.dumps(obj, indent=2, ensure_ascii=False))


class Demo:
    def __init__(self, workdir: Path, access_log: bool = False):
        self.workdir = workdir
        self.access_log = access_log
        self.procs = []
        self.client = Client()
        self.c_port = free_port(8800)
        self.a_port = free_port(self.c_port + 1)
        self.b_port = free_port(self.a_port + 1)
        self.CENTRAL = f"http://127.0.0.1:{self.c_port}"
        self.HOME_A = f"http://127.0.0.1:{self.a_port}"
        self.HOME_B = f"http://127.0.0.1:{self.b_port}"
        self.HA = {"X-Station-Id": "home_a", "X-Station-Token": STATION_TOKEN}
        self.HB = {"X-Station-Id": "home_b", "X-Station-Token": STATION_TOKEN}
        self.CT = {"X-Central-Token": TOKEN}
        self.ids: dict = {}

    # ------------------------------------------------------------- processes
    def start(self) -> None:
        base_env = dict(os.environ)
        base_env["PYTHONPATH"] = str(HERE)
        common = subprocess.DEVNULL
        args = ["--access-log"] if self.access_log else []
        log = open(self.workdir / "central.access.log", "w") if self.access_log else common
        self.procs.append(subprocess.Popen(
            [sys.executable, "-m", "petmeal", "central", "--db", str(self.workdir / "central.db"),
             "--port", str(self.c_port), "--token", TOKEN, *args],
            cwd=str(self.workdir), env=base_env, stdout=log, stderr=subprocess.STDOUT))
        loga = open(self.workdir / "home_a.access.log", "w") if self.access_log else common
        self.procs.append(subprocess.Popen(
            [sys.executable, "-m", "petmeal", "station", "--db", str(self.workdir / "home_a.db"),
             "--station-id", "home_a", "--port", str(self.a_port), "--token", STATION_TOKEN, *args],
            cwd=str(self.workdir), env=base_env, stdout=loga, stderr=subprocess.STDOUT))
        logb = open(self.workdir / "home_b.access.log", "w") if self.access_log else common
        self.procs.append(subprocess.Popen(
            [sys.executable, "-m", "petmeal", "station", "--db", str(self.workdir / "home_b.db"),
             "--station-id", "home_b", "--port", str(self.b_port), "--token", STATION_TOKEN, *args],
            cwd=str(self.workdir), env=base_env, stdout=logb, stderr=subprocess.STDOUT))
        wait_ready(self.CENTRAL)
        wait_ready(self.HOME_A)
        wait_ready(self.HOME_B)

    def stop(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
        for proc in self.procs:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        self.procs.clear()

    # ------------------------------------------------------------- scenario
    def run(self) -> None:
        c = self.client
        C, A, B = self.CENTRAL, self.HOME_A, self.HOME_B

        section("0. Three independent processes, three independent databases")
        show({"central": c.ok(C, "GET", "/api/v1/info", headers=self.CT),
              "home_a": c.ok(A, "GET", "/api/v1/info", headers=self.HA),
              "home_b": c.ok(B, "GET", "/api/v1/info", headers=self.HB)})

        self.step_catalog()
        self.step_households()
        self.step_plan_dispatch()
        self.step_offline_home_a()
        self.step_handover()
        self.step_correction()
        self.step_correction_apply()
        self.step_traceability()

        section("FINAL STATE")
        show({"central": c.ok(C, "GET", "/api/v1/info", headers=self.CT),
              "home_a": c.ok(A, "GET", "/api/v1/info", headers=self.HA),
              "home_b": c.ok(B, "GET", "/api/v1/info", headers=self.HB)},
             "All records are still on disk in the databases named above.")

    # ------------------------------------------------------------------ steps
    def step_catalog(self) -> None:
        c = self.client
        C = self.CENTRAL
        section("1. Households and the supplier catalogue")
        for sid, name in [("home_a", "Home A"), ("home_b", "Home B")]:
            c.ok(C, "POST", "/api/v1/stations", {"station_id": sid, "name": name}, self.CT)
        observations = [
            {"product_name": "ChickenCan", "alias_term": "chicken formula",
             "substance_name": "chicken", "source_name": "OurPet Nutrition",
             "source_ref": "chicken-can-2026"},
            {"product_name": "BeefCan", "alias_term": "beef stew",
             "substance_name": "beef", "source_name": "OurPet Nutrition",
             "source_ref": "beef-can-2026"},
            {"product_name": "SalmonCan", "alias_term": "ocean salmon",
             "substance_name": "salmon", "source_name": "OurPet Nutrition",
             "source_ref": "salmon-can-2026"},
            {"product_name": "DuckCan", "alias_term": "duck dinner",
             "substance_name": "duck", "source_name": "OurPet Nutrition",
             "source_ref": "duck-can-2026"},
            {"product_name": "TunaCan", "alias_term": "tuna delight",
             "substance_name": "tuna", "source_name": "Ocean Brand",
             "source_ref": "tuna-can-2026"},
        ]
        imported = c.ok(C, "POST", "/api/v1/catalog/imports",
                        {"observations": observations, "source_file": "supplier-2026-12.csv"},
                        self.CT)
        published = c.ok(C, "POST", "/api/v1/catalog/imports/publish",
                         {"note": "initial catalogue"}, self.CT)
        self.ids["v1"] = published["version"]["version_id"]
        show({"imported": imported["received"],
              "immutable_version": {"id": self.ids["v1"],
                                    "entries": len(published["version"]["entries"]),
                                    "checksum": published["version"]["content_digest"][:32]}}
             , "Aliases arrived from the supplier catalogue; nothing was inferred from names.")

    def _label_id(self, base: str, name: str) -> str:
        labels = self.client.ok(base, "GET", "/api/v1/catalog/labels", headers=self.CT)["labels"]
        for label in labels:
            if label["name"] == name:
                return label["label_id"]
        raise AssertionError(name)

    def step_households(self) -> None:
        c = self.client
        C = self.CENTRAL
        section("2. Ingredient batches, pets, fixed veterinary ranges, trace gap")
        batches = [
            ("CHK1", "ChickenCan", 40, 45, 5, 2, 7),
            ("BEF1", "BeefCan", 40, 50, 4.5, 2.5, 6),
            ("SAL1", "SalmonCan", 40, 42, 4, 1.5, 6),
            ("TUN1", "TunaCan", 20, 40, 5, 1.5, 5),
            ("DUK1", "DuckCan", 30, 46, 4.2, 2.2, 6),
            ("MYST1", "Supplier Lot 77", 10, 44, 4.8, 2, 6.5),
        ]
        for bid, food, portions, kcal, protein, fat, calcium in batches:
            c.ok(C, "POST", "/api/v1/batches",
                 {"batch_id": bid, "food_name": food, "available_portions": portions,
                  "kcal": kcal, "protein": protein, "fat": fat, "calcium": calcium,
                  "supplier_lot": f"LOT-{bid}"}, self.CT)
        gap = c.ok(C, "POST", "/api/v1/catalog/labels/%s/gap" % self._label_id(C, "DuckCan"),
                   {"reason": "Supplier Lot 77 lacks component-lot tracing"}, self.CT)
        self.ids["v1"] = gap["catalog_version_id"]
        show(c.ok(C, "GET", "/api/v1/catalog/labels", headers=self.CT)["labels"][:6],
             "DuckCan now carries a trace gap. The gap is a catalogue fact, not a guess.")

        for pid, station, allergies in [
            ("pet_luna", "home_a", ["beef"]),
            ("pet_milo", "home_b", ["beef"]),
        ]:
            c.ok(C, "POST", "/api/v1/pets",
                 {"pet_id": pid, "name": pid, "species": "dog", "station_id": station}, self.CT)
            c.ok(C, "PUT", f"/api/v1/pets/{pid}/allergens",
                 {"allergens": [{"name": a, "source": "veterinarian"} for a in allergies]}, self.CT)
            c.ok(C, "PUT", f"/api/v1/pets/{pid}/requirement",
                 {"kcal_min": 170, "kcal_max": 185, "protein_min": 17, "protein_max": 21,
                  "fat_min": 6, "fat_max": 9, "calcium_min": 24, "calcium_max": 29,
                  "portion_min": 4, "portion_max": 5, "servings": 2,
                  "source": "veterinarian 2026-11-30"}, self.CT)
        show(c.ok(C, "GET", "/api/v1/pets", headers=self.CT)["pets"],
             "The system stores the ranges; it does not compute or advise medical targets.")

    def step_plan_dispatch(self) -> None:
        c = self.client
        C = self.CENTRAL
        section("3. Whole-portion daily plan, allergy filter, release, dispatch")
        preview = c.ok(C, "POST", "/api/v1/menus/preview",
                       {"pet_id": "pet_luna", "day": "2026-12-08",
                        "meals": ["breakfast", "dinner"]}, self.CT)
        show({"status": preview["status"],
              "meals": {meal: [(i["batch_id"], i["portions"]) for i in m["items"]]
                        for meal, m in preview["meals"].items()},
              "planned_totals": preview.get("planned_totals"),
              "excluded_batches": [(b["batch_id"], b["reason"])
                                   for b in preview["excluded_batches"]]},
             "BEEF1 is excluded by the registered allergy; DUK1/MYST1 by the trace gap.")
        assert preview["status"] == "ok", preview.get("constraints")

        # Home A: two days.  Home B: a released plan (unissued) and a plan
        # that gets dispatched then partially fed.  Pip's plan uses TunaCan.
        c.ok(C, "POST", "/api/v1/pets", {"pet_id": "pet_pip", "name": "Pip",
                                         "species": "cat", "station_id": "home_b"}, self.CT)
        c.ok(C, "PUT", "/api/v1/pets/pet_pip/allergens",
             {"allergens": [{"name": "beef", "source": "veterinarian"}]}, self.CT)
        c.ok(C, "PUT", "/api/v1/pets/pet_pip/requirement",
             {"kcal_min": 100, "kcal_max": 185, "protein_min": 10, "protein_max": 21,
              "fat_min": 4, "fat_max": 9, "calcium_min": 10, "calcium_max": 29,
              "portion_min": 4, "portion_max": 5, "servings": 2,
              "source": "veterinarian 2026-11-30"}, self.CT)
        plans = [
            ("pet_luna", "2026-12-08", True, "luna_08"),
            ("pet_luna", "2026-12-01", True, "luna_01"),
            ("pet_milo", "2026-12-08", True, "milo_08"),
            ("pet_pip", "2026-12-08", False, "pip_08"),
        ]
        self.ids["packages"] = {}
        for pid, day, dispatch, key in plans:
            created = c.ok(C, "POST", "/api/v1/menus",
                           {"pet_id": pid, "day": day, "auto_release": True,
                            "meals": ["breakfast", "dinner"]}, self.CT)
            pkgs = created["receipt"]["packages"]
            self.ids["packages"][key] = {p["meal"]: p["package_id"] for p in pkgs}
            if dispatch:
                c.ok(C, "POST", "/api/v1/dispatches", {"package_ids": [p["package_id"] for p in pkgs]},
                     self.CT)
        show({k: v for k, v in self.ids["packages"].items()},
             "Four day plans across the two households; one for Pip uses TunaCan.")
        stock = {b["batch_id"]: b["available_portions"]
                 for b in c.ok(C, "GET", "/api/v1/batches", headers=self.CT)["batches"]}
        show({"stock_after_release": stock},
             "Release deducts stock atomically and freezes a safety snapshot into each pack.")

    def step_offline_home_a(self) -> None:
        c = self.client
        C, A = self.CENTRAL, self.HOME_A
        section("4. Home A offline: import, partial feeding, idempotent retransmission, unknown meal")
        c.ok(C, "PATCH", "/api/v1/stations/home_a", {"mode": "offline"}, self.CT)
        c.ok(C, "PATCH", "/api/v1/stations/home_b", {"mode": "offline"}, self.CT)
        inter = c.ok(C, "GET", "/api/v1/stations/home_a/interchange", headers=self.CT)
        show({"packages": [(p["package_id"], p["day"], p["meal"]) for p in inter["packages"]],
              "digest": inter["digest"][:32]},
             "The interchange carries plan-time safety snapshots, so the station can "
             "pre-check without the live catalogue.")
        c.ok(A, "POST", "/api/v1/interchange/import", {"interchange": inter}, headers=self.HA)
        for pkg in inter["packages"]:
            c.ok(A, "POST", f"/api/v1/packages/{pkg['package_id']}/deliver", {}, headers=self.HA)

        p08 = self.ids["packages"]["luna_08"]
        p01 = self.ids["packages"]["luna_01"]
        # 2026-12-08 breakfast fully fed
        first = c.ok(A, "POST", "/api/v1/feedings",
                     {"day": "2026-12-08", "meal": "breakfast", "pet_id": "pet_luna",
                      "package_id": p08["breakfast"], "status": "fed", "consumed_portions": 2,
                      "event_key": "home_a:luna:2026-12-08:breakfast"}, headers=self.HA)
        replay = c.ok(A, "POST", "/api/v1/feedings",
                      {"day": "2026-12-08", "meal": "breakfast", "pet_id": "pet_luna",
                       "package_id": p08["breakfast"], "status": "fed", "consumed_portions": 2,
                       "event_key": "home_a:luna:2026-12-08:breakfast"}, headers=self.HA)
        show({"first_record": {"event_key": first["event_key"],
                               "actual_totals": first["actual_totals"]},
              "retransmission": {"duplicate": replay["duplicate"],
                                 "state": replay["meal_state"],
                                 "note": "same meal, same key: original record kept"}})
        mismatch = c.ok(A, "POST", "/api/v1/feedings",
                       {"day": "2026-12-08", "meal": "breakfast", "pet_id": "pet_luna",
                        "package_id": p08["breakfast"], "status": "refused", "consumed_portions": 0,
                        "event_key": "home_a:luna:2026-12-08:breakfast"}, headers=self.HA)
        print("  replay claiming zero intake still returns the original fed record:",
              mismatch["meal_state"]["state"], mismatch["meal_state"]["consumed_portions"])
        conflicting = c.fails(A, "POST", "/api/v1/feedings",
                              {"day": "2026-12-08", "meal": "breakfast", "pet_id": "pet_luna",
                               "package_id": p08["breakfast"], "status": "fed",
                               "consumed_portions": 2,
                               "event_key": "home_a:luna:2026-12-08:breakfast:retry2"},
                              headers=self.HA)
        print("  a new key cannot overwrite a recorded meal:", conflicting[0])

        # 2026-12-01 dinner partially fed (1 of 2 portions)
        partial = c.ok(A, "POST", "/api/v1/feedings",
                       {"day": "2026-12-01", "meal": "dinner", "pet_id": "pet_luna",
                        "package_id": p01["dinner"], "status": "fed", "consumed_portions": 1,
                        "event_key": "home_a:luna:2026-12-01:dinner"}, headers=self.HA)
        show({"partial_dinner_2026_12_01": {"consumed_portions": partial["consumed_portions"],
                                           "actual_totals": partial["actual_totals"]}},
             "Half the pack was eaten, so half its nutrients count towards the day.")
        # 2026-12-08 dinner has arrived but is not recorded -> unknown
        ledger = c.ok(A, "GET", "/api/v1/pets/pet_luna/ledger?day=2026-12-01", headers=self.HA)
        show({"day": ledger["day"], "slots": ledger["slots"],
              "committed_for_planning": ledger["committed_for_planning"],
              "headroom_to_max": ledger["headroom_to_max"]},
             "The unfed slot stays 'unknown' at full planned value in the day ledger.")
        unknown = c.ok(A, "GET", "/api/v1/pets/pet_luna/ledger?day=2026-12-08", headers=self.HA)
        print("  2026-12-08 states:", [(s["meal"], s["state"]) for s in unknown["slots"]])
        done = c.ok(A, "POST", "/api/v1/plan",
                    {"pet_id": "pet_luna", "day": "2026-12-01"}, headers=self.HA)
        show({"status": done["status"], "constraints": done["constraints"],
              "kitchen_request": done["kitchen_request"]},
             "If the unknown meal leaves too little headroom, the station refuses to "
             "request a substitute; it never releases one itself.")

    def step_handover(self) -> None:
        c = self.client
        C, A, B = self.CENTRAL, self.HOME_A, self.HOME_B
        section("5. Shift handover: fed vs unknown; offline records reach the kitchen")
        handover = c.ok(A, "GET", "/api/v1/handover", headers=self.HA)
        show({"summary": handover["summary"],
              "states": [(d["day"], m["pet_id"], m["meal"], m["state"])
                         for d in handover["days"] for m in d["meals"]],
              "rule": handover["rule"]}, "Unknown meals are explicit, never counted as zero.")
        outbox = c.ok(A, "GET", "/api/v1/outbox", headers=self.HA)
        show({"pending": outbox["pending"],
              "events": [(e["event_key"], e["kcal"], e["consumed_portions"])
                         for e in outbox["events"]]})
        first_sync = c.ok(A, "POST", "/api/v1/sync",
                          {"central_url": C, "central_token": TOKEN,
                           "station_token": STATION_TOKEN}, headers=self.HA)
        show({"pending_sent": first_sync["pending_sent"],
              "confirmed": first_sync["pending_confirmed"],
              "unknown_meals_reported": first_sync["unknown_meals_reported"]})
        twice = c.ok(A, "POST", "/api/v1/sync",
                    {"central_url": C, "central_token": TOKEN,
                     "station_token": STATION_TOKEN}, headers=self.HA)
        show({"pending_sent_on_retry": twice["pending_sent"]},
             "Retransmission is idempotent: no duplicate feeding event is created.")
        # Home B independently works offline as well: one partial feed, one
        # meal left unknown, then a handover that separates the two.
        inter_b = c.ok(C, "GET", "/api/v1/stations/home_b/interchange", headers=self.CT)
        c.ok(B, "POST", "/api/v1/interchange/import", {"interchange": inter_b}, headers=self.HB)
        p_milo = self.ids["packages"]["milo_08"]
        for pid in p_milo.values():
            c.ok(B, "POST", f"/api/v1/packages/{pid}/deliver", {}, headers=self.HB)
        c.ok(B, "POST", "/api/v1/feedings",
             {"day": "2026-12-08", "meal": "breakfast", "pet_id": "pet_milo",
              "package_id": p_milo["breakfast"], "status": "fed",
              "consumed_portions": 1, "event_key": "home_b:milo:2026-12-08:breakfast"},
             headers=self.HB)
        hb = c.ok(B, "GET", "/api/v1/handover", headers=self.HB)
        show({"summary": hb["summary"],
              "states": [(d["day"], m["pet_id"], m["meal"], m["state"])
                         for d in hb["days"] for m in d["meals"]]},
             "Home B houses two pets; each meal slot is keyed by pet as well as day "
             "and meal, so fed and unknown never collide.")
        sync_b = c.ok(B, "POST", "/api/v1/sync",
                      {"central_url": C, "central_token": TOKEN,
                       "station_token": STATION_TOKEN}, headers=self.HB)
        show({"pending_sent": sync_b["pending_sent"],
              "confirmed": sync_b["pending_confirmed"],
              "unknown_meals_reported": sync_b["unknown_meals_reported"]},
             "Both stations' offline notes reach the kitchen idempotently.")
        central_view = c.ok(C, "GET", "/api/v1/stations/home_a/handover", headers=self.CT)
        show({"known": central_view["summary"]["known_count"],
              "unknown": central_view["summary"]["unknown_count"],
              "states": [(d["day"], e["pet_id"], e["meal"], e["state"])
                         for d in central_view["days"] for e in d["meals"]]},
             "The kitchen now distinguishes fed from unknown for Home A.")

    def step_correction(self) -> None:
        c = self.client
        C, B = self.CENTRAL, self.HOME_B
        section("6. Catalogue correction: a label becomes a forbidden ingredient")
        # TunaCan appears in luna_08 breakfast (fed), luna_08 dinner (dispatched),
        # and milo_08 (never dispatched) -> fed / in_transit / unissued.
        correction = [
            {"product_name": "SalmonCan", "alias_term": "beef stew", "substance_name": "beef",
             "source_name": "OurPet corrected book", "source_ref": "correction-01",
             "note": "salmon line shared packing with beef"},
        ]
        c.ok(C, "POST", "/api/v1/catalog/imports",
             {"observations": correction, "source_file": "correction-01.csv"}, self.CT)
        published = c.ok(C, "POST", "/api/v1/catalog/imports/publish",
                         {"note": "wrong label corrected by supplier"}, self.CT)
        version = published["version"]["version_id"]
        show({"new_version": version,
              "new_entries_for_SalmonCan": [(e["label_name"], e["normalized_term"],
                                           e["substance_name"])
                                          for e in published["version"]["entries"]
                                          if e["label_name"] == "SalmonCan"]},
             "The correction adds SalmonCan as a second label for 'beef stew'; "
             "every pack that used SalmonCan is now affected.")
        run = c.ok(C, "POST", "/api/v1/impacts",
                   {"import_id": published["import"]["import_id"]}, self.CT)
        self.ids["impact_run"] = run["run_id"]
        self.ids["affected"] = {b: [x["package_id"] for x in run[b]
                                    if x["allergen_hit"]["affected"]]
                                for b in ("fed", "in_transit", "unissued")}
        show({"summary": run["summary"],
              "fed": [(x["package_id"], x["action_status"], x["allergen_hit"]["affected"])
                      for x in run["fed"]],
              "in_transit": [(x["package_id"], x["action_status"],
                              x["allergen_hit"]["affected"]) for x in run["in_transit"]],
              "unissued": [(x["package_id"], x["action_status"],
                            x["allergen_hit"]["affected"]) for x in run["unissued"]]},
             "Fed keeps its actual record; in-transit is intercepted; unissued is re-scheduled.")
        hit = self.ids["affected"]["unissued"][0]
        luna_dinner = self.ids["packages"]["luna_08"]["dinner"]
        preview = c.ok(C, "POST", f"/api/v1/packages/{luna_dinner}/replacement-preview",
                       {}, self.CT)
        show({"package": luna_dinner,
              "committed_from_other_meals": preview["committed_from_other_meals"],
              "would_release": preview["would_release"],
              "blocked": preview["blocked"],
              "rule": preview["rule"]},
             "Luna's dinner was dispatched but its state is unknown; the preview still "
             "counts the full planned value of that meal, so a substitute cannot "
             "pretend the day has free headroom.")
        # A no-op preview for the corrected (unissued) pack shows how it would be re-planned.
        show(c.ok(C, "POST", f"/api/v1/packages/{hit}/replacement-preview", {}, self.CT)
             ["replacement"],
             "Preview of the replacement for the corrected unissued pack.")
        show(c.ok(B, "GET", "/api/v1/info", headers=self.HB),
             "Home B still reports the old catalogue version; nothing local is rewritten.")

    def step_correction_apply(self) -> None:
        c = self.client
        C = self.CENTRAL
        section("7. Applying explicit actions for the correction")
        affected = self.ids["affected"]
        unissued = affected["unissued"][:1]
        in_transit = affected["in_transit"][:1]
        actions = [{"package_id": pid, "kind": "revoke"} for pid in unissued]
        if in_transit:
            actions += [{"package_id": pid, "kind": "hold"} for pid in in_transit]
        applied = c.ok(C, "POST", f"/api/v1/impacts/{self.ids['impact_run']}/apply",
                       {"actions": actions}, self.CT)
        show(applied, "Unissued packs are revoked; in-transit packs are held (no silent swap).")
        if in_transit:
            held = in_transit[0]
            c.fails(C, "POST", "/api/v1/feed-events",
                    {"station_id": "home_a", "event_key": "held-1", "day": "2026-12-08",
                     "meal": "dinner", "package_id": held, "status": "fed",
                     "consumed_portions": 2}, self.CT)
            print("  feeding a held package was rejected, as it should be")
        if unissued:
            reoffer = c.ok(C, "POST", f"/api/v1/impacts/{self.ids['impact_run']}/apply",
                           {"actions": [{"package_id": unissued[0], "kind": "reoffer",
                                         "note": "safe substitute after correction"}]}, self.CT)
            show({k: v for k, v in reoffer["applied"][0]["replacement"].items()
                  if k in ("package_id", "portions", "totals", "committed", "headroom")},
                 "Replacement released against the committed day; stock deducted.")
        summary = c.ok(C, "GET", f"/api/v1/impacts/{self.ids['impact_run']}", headers=self.CT)
        show({"run": summary["run_id"], "summary": summary["summary"],
              "actions": summary["actions"]},
             "The impact run keeps its historical entries even after actions are applied.")

    def step_traceability(self) -> None:
        c = self.client
        C = self.CENTRAL
        section("8. Traceability: old catalogue, old packages, known feedings")
        p08 = self.ids["packages"]["luna_08"]
        raw = c.ok(C, "GET", "/api/v1/packages/" + p08["breakfast"], headers=self.CT)
        label_id = None
        for batch in raw["safety_snapshot"]["batches"]:
            if batch["label_ids"]:
                label_id = batch["label_ids"][0]
                break
        trace = c.ok(C, "GET", "/api/v1/traceability?label_id=" + label_id, headers=self.CT)
        show({
            "label_names": trace["label_names"],
            "aliases": trace["aliases"],
            "catalog_versions_that_knew_it": sorted(
                {v["version_id"] for v in trace["catalog_versions"] if v["entries_for_label"]}),
            "current_catalog_version": trace["current_catalog_version"],
            "packages": [(p["package_id"], p["status"], p["catalog_version_id"])
                         for p in trace["packages"]],
            "feed_records": [(e["event_id"], e["status"], e["consumed_portions"])
                             for p in trace["packages"] for e in p.get("feed_events", [])],
            "catalog_observations": [(o["product_name"], o["substance_name"], o["received_at"])
                                     for o in trace["catalog_observations"]],
        }, "Every pack keeps the catalogue version and snapshot it was released under; "
           "corrections add versions, never rewrite history.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", help="where demo databases are written")
    parser.add_argument("--access-log", action="store_true")
    args = parser.parse_args(argv)
    workdir = Path(args.workdir) if args.workdir else Path(tempfile.mkdtemp(prefix="petmeal-demo-"))
    workdir.mkdir(parents=True, exist_ok=True)
    d = Demo(workdir, access_log=args.access_log)
    try:
        d.start()
        d.run()
    finally:
        d.stop()
    print("\nDemo complete. Databases remain in", workdir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
