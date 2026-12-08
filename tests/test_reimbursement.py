"""Tests for meal reimbursement, restricted-donation coverage and bank settlement.

These tests call the ReimbursementApi handlers directly (the same functions the
HTTP router dispatches to) and additionally exercise the real HTTP server for
routing, auth and cross-thread concurrency.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from petmeal.central_app import CentralApp
from petmeal.errors import PetMealError
from petmeal.http import serve
from petmeal.reimbursement import (CoverageInsufficient,
                                   IdempotencyConflict, ReimbursementApi,
                                   compute_coverage_plan)


def call(fn, body=None, meta=None, query=None):
    return fn(body or {}, meta or {}, query or {}, {})


def ok(fn, body=None, meta=None, query=None):
    status, payload = call(fn, body, meta, query)
    assert status < 400, (getattr(fn, "__name__", fn), status, payload)
    return payload


def err(fn, body=None, meta=None, query=None):
    try:
        status, payload = call(fn, body, meta, query)
    except PetMealError as exc:
        return exc
    raise AssertionError(f"expected a PetMealError, got {status}: {payload}")


class ReimBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="petmeal-reim-test-"))
        self.app = CentralApp(str(self.tmp / "central.db"))
        self.api = ReimbursementApi(self.app)
        self.addCleanup(self.app.close)
        self._kit()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------- seed kit
    def _kit(self):
        a = self.app
        ok(a.stations_post, {"station_id": "home_a", "name": "Home A"})
        ok(a.stations_post, {"station_id": "home_b", "name": "Home B"})
        ok(a.catalog_import, {"observations": [
            {"product_name": "ChickenCan", "alias_term": "chicken formula",
             "substance_name": "chicken"}]})
        ok(a.catalog_publish, {})
        ok(a.batches_post, {"batch_id": "CHK1", "food_name": "ChickenCan",
                            "available_portions": 200, "kcal": 45, "protein": 5,
                            "fat": 2, "calcium": 7})
        ok(a.pets_post, {"pet_id": "p1", "name": "Mu", "species": "dog",
                         "station_id": "home_a"})
        ok(a.allergens_put, {"allergens": []}, {"pet_id": "p1"})
        ok(a.requirement_put, {
            "kcal_min": 100, "kcal_max": 200, "protein_min": 10, "protein_max": 20,
            "fat_min": 4, "fat_max": 10, "calcium_min": 10, "calcium_max": 30,
            "portion_min": 2, "portion_max": 5, "servings": 2, "source": "vet"},
            {"pet_id": "p1"})

    def fed_record(self, day: str, *, station: str = "home_a", key: str | None = None,
                   consumed: int | float | None = None, meal: str = "breakfast",
                   status: str = "fed") -> dict:
        """Create a released menu for p1 on ``day`` and record one meal.

        Returns the feed event row payload plus package ids.
        """
        key = key or f"feed:{day}:{meal}:{status}"
        menu = ok(self.app.menu_create,
                  {"pet_id": "p1", "day": day, "auto_release": True,
                   "meals": ["breakfast", "dinner"]})
        self.assertEqual(menu["status"], "released", menu)
        pkgs = menu["receipt"]["packages"]
        pkg = next(p for p in pkgs if p["meal"] == meal)
        event = ok(self.app.feed_event, {
            "station_id": station, "event_key": key, "day": day, "meal": meal,
            "package_id": pkg["package_id"], "status": status,
            "consumed_portions": consumed if consumed is not None else pkg["portions"]})
        dinner = next(p for p in pkgs if p["meal"] == "dinner")
        return {"event_id": event["event_id"], "pkg": pkg, "dinner_pkg": dinner,
                "day": day, "station": station}

    def donation(self, did: str, amount: int, *, stations=("home_a",),
                 valid_from: str = "2026-12-01", valid_to: str = "2026-12-31"):
        return ok(self.api.donation_create, {
            "donation_id": did, "amount_cents": amount, "station_ids": list(stations),
            "valid_from": valid_from, "valid_to": valid_to})["donation"]

    def claim(self, cid: str, record: dict, requested: int = 10000):
        return ok(self.api.claim_create, {
            "claim_id": cid, "feeding_event_id": record["event_id"],
            "requested_amount_cents": requested})["claim"]

    def approve(self, cid: str, amount: int, approval_id: str | None = None):
        return ok(self.api.claim_approve, {
            "approval_id": approval_id or f"APR-{cid}",
            "approved_amount_cents": amount}, {"claim_id": cid})

    def open_payment(self, cid: str, pid: str):
        return ok(self.api.payment_open, {"payment_id": pid}, {"claim_id": cid})["payment"]

    def flow(self, pid: str, serial: str, amount: int, **extra):
        body = {"payment_id": pid, "serial_no": serial, "amount_cents": amount}
        body.update(extra)
        return ok(self.api.bank_flow, body)

    def closure(self, pid: str, closure_id: str, serials: list[str]):
        return ok(self.api.bank_closure,
                  {"payment_id": pid, "closure_id": closure_id,
                   "serial_numbers": serials})

    def claim_view(self, cid: str):
        return ok(self.api.claim_get, meta={"claim_id": cid})["claim"]

    def donation_view(self, did: str):
        return ok(self.api.donation_get, meta={"donation_id": did})["donation"]


class ClaimRegistrationTests(ReimBase):
    def test_claim_anchors_positive_fed_record_and_snapshots_attribution(self):
        rec = self.fed_record("2026-12-01")
        claim = self.claim("C1", rec, requested=9000)
        self.assertEqual(claim["station_id"], "home_a")
        self.assertEqual(claim["feeding_day"], "2026-12-01")
        self.assertEqual(claim["status"], "registered")
        self.assertEqual(claim["requested_amount_cents"], 9000)
        self.assertEqual(claim["approved_amount_cents"], 0)
        self.assertEqual(claim["outstanding_amount_cents"], 0)  # not approved yet
        self.assertEqual(claim["feeding_record"]["event_id"], rec["event_id"])

        # The pet later moves to home_b; the claim keeps the record's attribution.
        ok(self.app.pet_patch, {"station_id": "home_b"}, {"pet_id": "p1"})
        again = self.claim_view("C1")
        self.assertEqual(again["station_id"], "home_a")
        self.assertEqual(again["feeding_day"], "2026-12-01")

    def test_one_claim_per_feeding_record(self):
        rec = self.fed_record("2026-12-01")
        self.claim("C1", rec)
        exc = err(self.api.claim_create,
                  {"claim_id": "C2", "feeding_event_id": rec["event_id"],
                   "requested_amount_cents": 100})
        self.assertEqual(exc.status, 409)
        self.assertEqual(exc.details["reason"], "feeding_record_already_claimed")

    def test_zero_quantity_refused_record_is_rejected(self):
        rec = self.fed_record("2026-12-01", meal="dinner", status="refused", consumed=0,
                              key="refused-1")
        exc = err(self.api.claim_create,
                  {"claim_id": "C1", "feeding_event_id": rec["event_id"],
                   "requested_amount_cents": 100})
        self.assertEqual(exc.status, 422)
        self.assertEqual(exc.details["reason"], "not_positive_fed_record")

    def test_missing_feeding_record_is_404(self):
        exc = err(self.api.claim_create,
                  {"claim_id": "C1", "feeding_event_id": "evt_nope",
                   "requested_amount_cents": 100})
        self.assertEqual(exc.status, 404)

    def test_amounts_must_be_positive_integer_cents(self):
        rec = self.fed_record("2026-12-01")
        for bad in (0, -5, 1.5, "100", True):
            exc = err(self.api.claim_create,
                      {"claim_id": f"C-{bad!r}", "feeding_event_id": rec["event_id"],
                       "requested_amount_cents": bad})
            self.assertEqual(exc.status, 422, (bad, exc))

    def test_claim_id_replay_and_content_conflict(self):
        rec = self.fed_record("2026-12-01")
        body = {"claim_id": "CLM-X", "feeding_event_id": rec["event_id"],
                "requested_amount_cents": 5000}
        first = ok(self.api.claim_create, body)
        self.assertFalse(first["duplicate"])
        replay = ok(self.api.claim_create, dict(body))
        self.assertTrue(replay["duplicate"])
        changed = dict(body, requested_amount_cents=5001)
        exc = err(self.api.claim_create, changed)
        self.assertIsInstance(exc, IdempotencyConflict)
        self.assertEqual(exc.status, 409)


class ApprovalCoverageTests(ReimBase):
    def test_approval_within_request_and_plan_persisted(self):
        rec = self.fed_record("2026-12-01")
        self.claim("C1", rec, requested=9000)
        self.donation("D1", 8000, valid_from="2026-12-01", valid_to="2026-12-01")
        result = self.approve("C1", 8000)
        self.assertFalse(result["duplicate"])
        claim = result["claim"]
        self.assertEqual(claim["status"], "approved")
        self.assertEqual(claim["approved_amount_cents"], 8000)
        self.assertEqual(claim["outstanding_amount_cents"], 8000)
        self.assertEqual(claim["settlement_state"], "approved_unpaid")
        self.assertEqual([(p["donation_id"], p["amount_cents"])
                          for p in claim["coverage_plan"]], [("D1", 8000)])

    def test_approval_above_request_rejected(self):
        rec = self.fed_record("2026-12-01")
        self.claim("C1", rec, requested=9000)
        self.donation("D1", 20000)
        exc = err(self.api.claim_approve,
                  {"approval_id": "A1", "approved_amount_cents": 9001},
                  {"claim_id": "C1"})
        self.assertEqual(exc.status, 422)
        # Still registered, no approval and no plan.
        claim = self.claim_view("C1")
        self.assertEqual(claim["status"], "registered")
        self.assertEqual(claim["approved_amount_cents"], 0)
        self.assertEqual(claim["coverage_plan"], [])

    def test_second_approval_rejected(self):
        rec = self.fed_record("2026-12-01")
        self.claim("C1", rec)
        self.donation("D1", 10000)
        self.approve("C1", 10000)
        exc = err(self.api.claim_approve,
                  {"approval_id": "A2", "approved_amount_cents": 10000},
                  {"claim_id": "C1"})
        self.assertEqual(exc.status, 409)
        self.assertEqual(exc.details["reason"], "claim_already_approved")

    def test_approval_fails_when_no_eligible_funds_and_rolls_back(self):
        rec = self.fed_record("2026-12-01")
        self.claim("C1", rec, requested=10000)
        # Donation exists but is restricted to a different station and day range.
        self.donation("D-BAD-STATION", 50000, stations=("home_b",),
                      valid_from="2026-12-01", valid_to="2026-12-01")
        self.donation("D-BAD-DATE", 50000, stations=("home_a",),
                      valid_from="2026-12-02", valid_to="2026-12-08")
        exc = err(self.api.claim_approve,
                  {"approval_id": "A1", "approved_amount_cents": 10000},
                  {"claim_id": "C1"})
        self.assertIsInstance(exc, CoverageInsufficient)
        self.assertEqual(exc.status, 409)
        self.assertEqual(exc.details["shortfall_cents"], 10000)
        # Whole operation rejected: claim stays registered.
        claim = self.claim_view("C1")
        self.assertEqual(claim["status"], "registered")
        self.assertEqual(claim["approved_amount_cents"], 0)
        # A direct solver run on the committed state is still trivially consistent.
        with self.app.db.tx() as t:
            plan = compute_coverage_plan(t)
        self.assertEqual(plan["outstanding_total_cents"], 0)

    def test_approval_uses_reallocation_of_existing_unpaid_plan(self):
        """Approving C2 reshuffles C1's cover onto a narrower donation."""
        r1 = self.fed_record("2026-12-01", key="k1")
        r2 = self.fed_record("2026-12-08", key="k2")
        self.claim("C1", r1, requested=8000)
        self.claim("C2", r2, requested=10000)
        self.donation("D-BROAD", 18000, valid_from="2026-12-01", valid_to="2026-12-08")
        self.donation("D-D08", 10000, valid_from="2026-12-08", valid_to="2026-12-08")
        self.approve("C1", 8000)
        # Before C2: C1 sits on D-BROAD.
        self.assertEqual(
            {(p["donation_id"], p["amount_cents"]) for p in self.claim_view("C1")["coverage_plan"]},
            {("D-BROAD", 8000)})
        self.approve("C2", 10000)
        c1 = self.claim_view("C1")
        c2 = self.claim_view("C2")
        # Global solver keeps the state feasible; totals match obligations.
        self.assertEqual(sum(p["amount_cents"] for p in c1["coverage_plan"]), 8000)
        self.assertEqual(sum(p["amount_cents"] for p in c2["coverage_plan"]), 10000)
        with self.app.db.tx() as t:
            recomputed = compute_coverage_plan(t)
        self.assertTrue(recomputed["feasible"])
        self.assertEqual(recomputed["outstanding_total_cents"], 18000)

    def test_multi_donation_shares_one_claim(self):
        rec = self.fed_record("2026-12-08")
        self.claim("C1", rec, requested=10000)
        self.donation("D-A", 6000, valid_from="2026-12-08", valid_to="2026-12-08")
        self.donation("D-B", 4000, valid_from="2026-12-08", valid_to="2026-12-08")
        self.approve("C1", 10000)
        plan = self.claim_view("C1")["coverage_plan"]
        self.assertEqual({(p["donation_id"], p["amount_cents"]) for p in plan},
                         {("D-A", 6000), ("D-B", 4000)})


class RefundReallocationTests(ReimBase):
    def _move_scenario(self):
        r1 = self.fed_record("2026-12-01", key="k1")
        r2 = self.fed_record("2026-12-08", key="k2")
        self.claim("C1", r1, requested=9000)
        self.claim("C2", r2, requested=10000)
        self.donation("D-BROAD", 18000, valid_from="2026-12-01", valid_to="2026-12-08")
        self.donation("D-D08", 10000, valid_from="2026-12-08", valid_to="2026-12-08")
        self.approve("C1", 8000)
        self.approve("C2", 10000)
        return r1, r2

    def test_partial_refund_succeeds_by_moving_unpaid_cover(self):
        self._move_scenario()
        before_c2 = {(p["donation_id"], p["amount_cents"])
                     for p in self.claim_view("C2")["coverage_plan"]}
        self.assertEqual(before_c2, {("D-BROAD", 10000)})
        result = ok(self.api.donation_refund,
                    {"refund_id": "R1", "amount_cents": 10000, "reason": "partial return"},
                    {"donation_id": "D-BROAD"})
        plan = {(p["claim_id"], p["donation_id"], p["amount_cents"])
                for p in result["coverage"]["plan"]}
        # C1 stays on BROAD (its only eligible donation) at 8000; C2 moves to D08.
        self.assertIn(("C1", "D-BROAD", 8000), plan)
        self.assertIn(("C2", "D-D08", 10000), plan)
        self.assertNotIn(("C2", "D-BROAD", 10000), plan)
        d = self.donation_view("D-BROAD")
        self.assertEqual(d["refunded_amount_cents"], 10000)
        self.assertEqual(d["balance_cents"], 8000)
        self.assertEqual(d["planned_unpaid_cents"], 8000)

    def test_refund_that_breaks_commitment_is_rejected_wholesale(self):
        self._move_scenario()
        # First the big moving refund: BROAD drops to 8000 and C2 moves to D08.
        ok(self.api.donation_refund,
           {"refund_id": "R1", "amount_cents": 10000}, {"donation_id": "D-BROAD"})
        self.assertEqual(self.donation_view("D-BROAD")["refunded_amount_cents"], 10000)
        # Now even a 100-cent further refund leaves BROAD (7900) below C1's
        # forced 8000 (C1's day is only eligible for BROAD): reject whole tx.
        exc = err(self.api.donation_refund,
                   {"refund_id": "R2", "amount_cents": 100},
                   {"donation_id": "D-BROAD"})
        self.assertIsInstance(exc, CoverageInsufficient)
        self.assertEqual(exc.status, 409)
        # Rolled back: no R2 refund row, refunded total stays 10000, plan unchanged.
        d = self.donation_view("D-BROAD")
        self.assertEqual(d["refunded_amount_cents"], 10000)
        self.assertEqual([r["refund_id"] for r in d["refunds"]], ["R1"])
        c1 = self.claim_view("C1")
        c2 = self.claim_view("C2")
        self.assertEqual({(p["donation_id"], p["amount_cents"])
                          for p in c1["coverage_plan"]}, {("D-BROAD", 8000)})
        self.assertEqual({(p["donation_id"], p["amount_cents"])
                          for p in c2["coverage_plan"]}, {("D-D08", 10000)})
        # The rejected operation stored no idempotency receipt: replaying the
        # same rejected request is evaluated again and rejected again, rather
        # than returning a success result.
        exc_again = err(self.api.donation_refund,
                        {"refund_id": "R2", "amount_cents": 100},
                        {"donation_id": "D-BROAD"})
        self.assertIsInstance(exc_again, CoverageInsufficient)

    def test_refund_cannot_exceed_balance(self):
        self._move_scenario()
        exc = err(self.api.donation_refund,
                  {"refund_id": "RBIG", "amount_cents": 18001},
                  {"donation_id": "D-BROAD"})
        self.assertEqual(exc.status, 409)
        self.assertEqual(exc.details["reason"], "refund_exceeds_balance")

    def test_refund_idempotent_replay_and_content_conflict(self):
        self._move_scenario()
        body = {"refund_id": "R1", "amount_cents": 10000}
        first = ok(self.api.donation_refund, body, {"donation_id": "D-BROAD"})
        self.assertFalse(first["duplicate"])
        replay = ok(self.api.donation_refund, dict(body), {"donation_id": "D-BROAD"})
        self.assertTrue(replay["duplicate"])
        self.assertEqual(self.donation_view("D-BROAD")["refunded_amount_cents"], 10000)
        exc = err(self.api.donation_refund,
                  {"refund_id": "R1", "amount_cents": 9999},
                  {"donation_id": "D-BROAD"})
        self.assertIsInstance(exc, IdempotencyConflict)
        # Same number under a different donation path is also a content conflict.
        exc2 = err(self.api.donation_refund,
                   {"refund_id": "R1", "amount_cents": 10000},
                   {"donation_id": "D-D08"})
        self.assertIsInstance(exc2, IdempotencyConflict)


class PaymentSettlementTests(ReimBase):
    def _funded_claim(self, cid="C1", day="2026-12-08", amount=10000, did="D1",
                      donation_amount=10000, **dscope):
        rec = self.fed_record(day, key=f"k-{cid}")
        self.claim(cid, rec, requested=amount)
        scope = dict(valid_from=day, valid_to=day)
        scope.update(dscope)
        self.donation(did, donation_amount, **scope)
        self.approve(cid, amount)
        return rec

    def test_open_amount_equals_outstanding_and_one_open_rule(self):
        self._funded_claim()
        p = self.open_payment("C1", "P1")
        self.assertEqual(p["amount_cents"], 10000)
        self.assertEqual(p["status"], "open")
        exc = err(self.api.payment_open, {"payment_id": "P2"}, {"claim_id": "C1"})
        self.assertEqual(exc.status, 409)
        self.assertEqual(exc.details["reason"], "open_payment_exists")
        # Declared amount must match the server-derived outstanding.
        exc2 = err(self.api.payment_open,
                   {"payment_id": "P3", "amount_cents": 9999}, {"claim_id": "C1"})
        self.assertEqual(exc2.status, 422)

    def test_partial_payment_then_remainder_new_instruction(self):
        self._funded_claim()
        self.open_payment("C1", "P1")
        self.flow("P1", "SN1", 4000)
        clo = self.closure("P1", "CL1", ["SN1"])
        state = clo["payment"]
        self.assertEqual(state["closure_state"], "closed")
        self.assertEqual(state["settled_cents"], 4000)
        self.assertEqual(state["paid_allocations"],
                         [{"donation_id": "D1", "amount_cents": 4000}])
        claim = self.claim_view("C1")
        self.assertEqual((claim["approved_amount_cents"], claim["paid_amount_cents"],
                           claim["outstanding_amount_cents"]), (10000, 4000, 6000))
        d = self.donation_view("D1")
        self.assertEqual((d["paid_amount_cents"], d["balance_cents"]), (4000, 6000))
        self.assertEqual(d["supported_claims"],
                         [{"claim_id": "C1", "paid_cents": 4000, "payment_ids": ["P1"]}])
        # Paid allocation is immutable history.
        allocs = self.app.db.all(
            "SELECT amount_cents FROM payment_donation_allocation WHERE payment_id='P1'")
        self.assertEqual([r["amount_cents"] for r in allocs], [4000])

        # Remainder needs a new instruction (the old one is closed).
        p2 = self.open_payment("C1", "P2")
        self.assertEqual(p2["amount_cents"], 6000)
        self.flow("P2", "SN2", 6000)
        self.closure("P2", "CL2", ["SN2"])
        claim = self.claim_view("C1")
        self.assertEqual(claim["settlement_state"], "fully_paid")
        self.assertEqual(claim["paid_amount_cents"], 10000)
        d = self.donation_view("D1")
        self.assertEqual((d["paid_amount_cents"], d["balance_cents"]), (10000, 0))
        self.assertEqual({c["claim_id"]: c["paid_cents"] for c in d["supported_claims"]},
                         {"C1": 10000})
        self.assertEqual(sorted(d["supported_claims"][0]["payment_ids"]), ["P1", "P2"])

    def test_zero_payment_closure_allows_new_instruction(self):
        self._funded_claim(amount=5000, donation_amount=5000)
        self.open_payment("C1", "P0")
        result = self.closure("P0", "CL0", [])
        self.assertEqual(result["payment"]["closure_state"], "closed")
        self.assertEqual(result["payment"]["settled_cents"], 0)
        self.assertTrue(result["payment"]["zero_payment"])
        claim = self.claim_view("C1")
        self.assertEqual(claim["outstanding_amount_cents"], 5000)
        self.assertEqual(claim["settlement_state"], "approved_unpaid")
        p2 = self.open_payment("C1", "P1")
        self.assertEqual(p2["amount_cents"], 5000)

    def test_out_of_order_closure_before_flows(self):
        self._funded_claim()
        self.open_payment("C1", "P1")
        first = self.closure("P1", "CL1", ["SN1"])
        self.assertEqual(first["payment"]["closure_state"], "awaiting_flows")
        self.assertEqual(first["payment"]["missing_serials"], ["SN1"])
        # The full instruction commitment is still present while unfinished.
        pview = ok(self.api.payment_get, meta={"payment_id": "P1"})["payment"]
        self.assertEqual(pview["status"], "open")
        self.flow("P1", "SN1", 10000)
        # The last missing flow triggers closure.
        pview = ok(self.api.payment_get, meta={"payment_id": "P1"})["payment"]
        self.assertEqual(pview["status"], "closed")
        self.assertEqual(pview["closure_state"], "closed")
        self.assertEqual(pview["settled_cents"], 10000)

    def test_flow_before_closure_waits(self):
        self._funded_claim()
        self.open_payment("C1", "P1")
        f = self.flow("P1", "SN1", 3000)
        self.assertEqual(f["payment"]["closure_state"], "awaiting_closure")
        self.assertEqual(f["payment"]["received_total_cents"], 3000)
        self.closure("P1", "CL1", ["SN1"])
        p = ok(self.api.payment_get, meta={"payment_id": "P1"})["payment"]
        self.assertEqual(p["status"], "closed")
        self.assertEqual(p["settled_cents"], 3000)

    def test_closure_over_total_is_rejected_and_keeps_instruction_open(self):
        self._funded_claim(amount=5000)
        self.open_payment("C1", "P1")
        self.flow("P1", "SN1", 6000)
        exc = err(self.api.bank_closure,
                  {"payment_id": "P1", "closure_id": "CL1", "serial_numbers": ["SN1"]})
        self.assertEqual(exc.status, 409)
        self.assertIn("exceed", exc.message)
        p = ok(self.api.payment_get, meta={"payment_id": "P1"})["payment"]
        self.assertEqual(p["status"], "open")
        self.assertIsNone(p["closure"])

    def test_closure_with_unlisted_extra_flow_rejected(self):
        self._funded_claim()
        self.open_payment("C1", "P1")
        self.flow("P1", "SN1", 1000)
        self.flow("P1", "SN2", 2000)
        exc = err(self.api.bank_closure,
                  {"payment_id": "P1", "closure_id": "CL1", "serial_numbers": ["SN1"]})
        self.assertEqual(exc.status, 409)
        self.assertEqual(exc.details["extra_serials"], ["SN2"])
        p = ok(self.api.payment_get, meta={"payment_id": "P1"})["payment"]
        self.assertEqual(p["status"], "open")

    def test_closure_listing_serial_of_other_payment_rejected(self):
        r1 = self.fed_record("2026-12-01", key="k1")
        r2 = self.fed_record("2026-12-08", key="k2")
        self.claim("C1", r1, 1000)
        self.claim("C2", r2, 1000)
        self.donation("D1", 2000, valid_from="2026-12-01", valid_to="2026-12-08")
        self.approve("C1", 1000)
        self.approve("C2", 1000)
        self.open_payment("C1", "P1")
        self.open_payment("C2", "P2")
        self.flow("P1", "SN-X", 1000)
        exc = err(self.api.bank_closure,
                  {"payment_id": "P2", "closure_id": "CL2", "serial_numbers": ["SN-X"]})
        self.assertEqual(exc.status, 409)
        self.assertEqual(exc.details["mismatched_serials"], ["SN-X"])

    def test_new_flow_after_closure_rejected_but_replay_returns_original(self):
        self._funded_claim(amount=1000)
        self.open_payment("C1", "P1")
        self.flow("P1", "SN1", 1000)
        self.closure("P1", "CL1", ["SN1"])
        # A genuinely new serial after closure is refused.
        exc = err(self.api.bank_flow,
                  {"payment_id": "P1", "serial_no": "SN-EXTRA", "amount_cents": 1})
        self.assertEqual(exc.status, 409)
        self.assertEqual(exc.details["reason"], "payment_closed_extra_flow")
        # The already-known serial replays the original acknowledgement.
        replay = ok(self.api.bank_flow,
                    {"payment_id": "P1", "serial_no": "SN1", "amount_cents": 1000})
        self.assertTrue(replay["duplicate"])
        # Same serial with changed amount is a conflict.
        exc2 = err(self.api.bank_flow,
                   {"payment_id": "P1", "serial_no": "SN1", "amount_cents": 999})
        self.assertIsInstance(exc2, IdempotencyConflict)

    def test_closure_replay_and_content_conflict(self):
        self._funded_claim()
        self.open_payment("C1", "P1")
        self.flow("P1", "SN1", 10000)
        body = {"payment_id": "P1", "closure_id": "CL1", "serial_numbers": ["SN1"]}
        first = ok(self.api.bank_closure, body)
        self.assertFalse(first["duplicate"])
        replay = ok(self.api.bank_closure, dict(body))
        self.assertTrue(replay["duplicate"])
        exc = err(self.api.bank_closure,
                  {"payment_id": "P1", "closure_id": "CL1", "serial_numbers": []})
        self.assertIsInstance(exc, IdempotencyConflict)

    def test_payment_open_replay_returns_original_amount(self):
        self._funded_claim()
        body = {"payment_id": "P1"}
        first = ok(self.api.payment_open, body, {"claim_id": "C1"})
        self.assertEqual(first["payment"]["amount_cents"], 10000)
        # After the instruction closes and the claim is fully paid, replaying the
        # original open request still returns the original instruction result.
        self.flow("P1", "SN1", 10000)
        self.closure("P1", "CL1", ["SN1"])
        replay = ok(self.api.payment_open, dict(body), {"claim_id": "C1"})
        self.assertTrue(replay["duplicate"])
        self.assertEqual(replay["payment"]["payment_id"], "P1")
        self.assertEqual(replay["payment"]["amount_cents"], 10000)
        # Same payment number with different content conflicts.
        exc = err(self.api.payment_open, {"payment_id": "P1", "note": "changed"},
                  {"claim_id": "C1"})
        self.assertIsInstance(exc, IdempotencyConflict)

    def test_bank_serial_and_closure_numbers_may_contain_punctuation(self):
        self._funded_claim(amount=1000)
        self.open_payment("C1", "P1")
        serial = "BANK/TXN.2026-12-08#0001"
        self.flow("P1", serial, 1000)
        clo = self.closure("P1", "CLOSURE/2026-12-08/01", [serial])
        self.assertEqual(clo["payment"]["closure_state"], "closed")
        p = ok(self.api.payment_get, meta={"payment_id": "P1"})["payment"]
        self.assertEqual([f["serial_no"] for f in p["flows"]], [serial])
        self.assertEqual(p["closure"]["closure_id"], "CLOSURE/2026-12-08/01")
        # Same opaque number retransmits idempotently.
        replay = ok(self.api.bank_flow,
                    {"payment_id": "P1", "serial_no": serial, "amount_cents": 1000})
        self.assertTrue(replay["duplicate"])

    def test_bank_flow_requires_positive_integer_and_existing_payment(self):
        self._funded_claim()
        self.open_payment("C1", "P1")
        for bad in (0, -10, 1.5, "10"):
            exc = err(self.api.bank_flow,
                      {"payment_id": "P1", "serial_no": f"SN-{bad!r}",
                       "amount_cents": bad})
            self.assertEqual(exc.status, 422, bad)
        exc = err(self.api.bank_flow,
                  {"payment_id": "P-NOPE", "serial_no": "SN1", "amount_cents": 10})
        self.assertEqual(exc.status, 404)


class ConcurrencyTests(ReimBase):
    def test_concurrent_approvals_cannot_exceed_funds(self):
        day = "2026-12-01"
        self.donation("D1", 5000, valid_from="2026-12-01", valid_to="2026-12-31")
        claims = []
        for i in range(10):
            d = f"2026-12-{i + 1:02d}" if i < 31 else day
            rec = self.fed_record(d, key=f"k{i}")
            cid = f"C{i:02d}"
            self.claim(cid, rec, requested=1000)
            claims.append(cid)
        # Widen the donation range to cover every created day.
        self.app.db.execute(
            "UPDATE donation SET valid_from='2026-12-01', valid_to='2026-12-31' "
            "WHERE donation_id='D1'")

        outcomes = []
        barrier = threading.Barrier(10)

        def approve(cid):
            barrier.wait()
            try:
                self.api.claim_approve(
                    {"approval_id": f"APR-{cid}", "approved_amount_cents": 1000},
                    {"claim_id": cid}, {}, {})
                outcomes.append(("ok", cid))
            except PetMealError as exc:
                outcomes.append((exc.code, cid))

        threads = [threading.Thread(target=approve, args=(cid,)) for cid in claims]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(len(outcomes), 10)
        successes = [c for code, c in outcomes if code == "ok"]
        failures = [c for code, c in outcomes if code == "coverage_insufficient"]
        self.assertEqual(len(successes), 5, outcomes)
        self.assertEqual(len(failures), 5, outcomes)
        approved_total = self.app.db.one(
            "SELECT COALESCE(SUM(approved_cents),0) AS n FROM reimbursement_claim "
            "WHERE status='approved'")["n"]
        self.assertEqual(approved_total, 5000)
        with self.app.db.tx() as t:
            plan = compute_coverage_plan(t)
        self.assertTrue(plan["feasible"])
        self.assertEqual(plan["outstanding_total_cents"], 5000)
        planned = self.app.db.one("SELECT COALESCE(SUM(amount_cents),0) AS n "
                                  "FROM claim_donation_plan")["n"]
        self.assertEqual(planned, 5000)

    def test_concurrent_open_same_claim_only_one_instruction(self):
        rec = self.fed_record("2026-12-08")
        self.claim("C1", rec, 1000)
        self.donation("D1", 1000, valid_from="2026-12-08", valid_to="2026-12-08")
        self.approve("C1", 1000)
        results = []
        barrier = threading.Barrier(4)

        def open_pid(pid):
            barrier.wait()
            try:
                self.api.payment_open({"payment_id": pid}, {"claim_id": "C1"}, {}, {})
                results.append(("ok", pid))
            except PetMealError as exc:
                results.append((exc.code, pid))

        threads = [threading.Thread(target=open_pid, args=(f"P{i}",)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        success_pids = [pid for code, pid in results if code == "ok"]
        conflict_pids = [(code, pid) for code, pid in results if code != "ok"]
        self.assertEqual(len(success_pids), 1, results)
        self.assertEqual(len(conflict_pids), 3, results)
        self.assertTrue(all(code == "conflict" for code, _ in conflict_pids), results)
        open_count = self.app.db.one(
            "SELECT COUNT(*) AS n FROM payment_order WHERE claim_id='C1' AND status='open'")["n"]
        self.assertEqual(open_count, 1)


class RestartTests(ReimBase):
    def test_state_and_idempotency_survive_restart(self):
        rec = self.fed_record("2026-12-08")
        self.claim("C1", rec, 10000)
        # Donation is larger than the claim so a partial refund stays coverable.
        self.donation("D1", 12000, valid_from="2026-12-08", valid_to="2026-12-08")
        self.approve("C1", 10000)
        ok(self.api.donation_refund, {"refund_id": "R1", "amount_cents": 1000},
           {"donation_id": "D1"})
        self.open_payment("C1", "P1")
        self.flow("P1", "SN1", 4000)
        self.closure("P1", "CL1", ["SN1"])
        db_path = str(self.tmp / "central.db")
        self.app.close()

        app2 = CentralApp(db_path)
        self.addCleanup(app2.close)
        api2 = ReimbursementApi(app2)
        claim = ok(api2.claim_get, meta={"claim_id": "C1"})["claim"]
        self.assertEqual((claim["approved_amount_cents"], claim["paid_amount_cents"],
                          claim["outstanding_amount_cents"]), (10000, 4000, 6000))
        donation = ok(api2.donation_get, meta={"donation_id": "D1"})["donation"]
        self.assertEqual((donation["received_amount_cents"],
                           donation["refunded_amount_cents"],
                           donation["paid_amount_cents"], donation["balance_cents"]),
                         (12000, 1000, 4000, 7000))
        # Retransmitted refund number returns the original result, no double refund.
        replay = ok(api2.donation_refund, {"refund_id": "R1", "amount_cents": 1000},
                    {"donation_id": "D1"})
        self.assertTrue(replay["duplicate"])
        self.assertEqual(
            ok(api2.donation_get, meta={"donation_id": "D1"})["donation"]
            ["refunded_amount_cents"], 1000)
        # Retransmitted bank flow also returns the original acknowledgement.
        flow_replay = ok(api2.bank_flow,
                         {"payment_id": "P1", "serial_no": "SN1", "amount_cents": 4000})
        self.assertTrue(flow_replay["duplicate"])
        # The remainder can be paid through the restarted process.
        p2 = ok(api2.payment_open, {"payment_id": "P2"}, {"claim_id": "C1"})["payment"]
        self.assertEqual(p2["amount_cents"], 6000)
        ok(api2.bank_flow, {"payment_id": "P2", "serial_no": "SN2",
                            "amount_cents": 6000})
        ok(api2.bank_closure, {"payment_id": "P2", "closure_id": "CL2",
                               "serial_numbers": ["SN2"]})
        final = ok(api2.claim_get, meta={"claim_id": "C1"})["claim"]
        self.assertEqual(final["settlement_state"], "fully_paid")
        self.assertEqual(final["paid_amount_cents"], 10000)
        final_d = ok(api2.donation_get, meta={"donation_id": "D1"})["donation"]
        self.assertEqual((final_d["paid_amount_cents"], final_d["balance_cents"]),
                         (10000, 1000))


class HttpReimbursementTests(ReimBase):
    def setUp(self):
        super().setUp()
        self.app.set_token("t")
        self.httpd = serve(self.app, self.app.router, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def request(self, method, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_full_http_happy_path_and_token(self):
        rec = self.fed_record("2026-12-08")
        # Write endpoints require the central token when configured.
        status, _ = self.request("POST", "/api/v1/donations",
                                 {"donation_id": "D1", "amount_cents": 10000,
                                  "station_ids": ["home_a"],
                                  "valid_from": "2026-12-08", "valid_to": "2026-12-08"})
        self.assertEqual(status, 422)
        H = {"X-Central-Token": "t"}
        status, payload = self.request("POST", "/api/v1/donations",
                                      {"donation_id": "D1", "amount_cents": 10000,
                                       "station_ids": ["home_a"],
                                       "valid_from": "2026-12-08",
                                       "valid_to": "2026-12-08"}, H)
        self.assertEqual(status, 201, payload)
        status, payload = self.request("POST", "/api/v1/meal-reimbursements",
                                      {"claim_id": "C1",
                                       "feeding_event_id": rec["event_id"],
                                       "requested_amount_cents": 10000}, H)
        self.assertEqual(status, 201, payload)
        status, payload = self.request("POST",
                                      "/api/v1/meal-reimbursements/C1/approve",
                                      {"approval_id": "A1",
                                       "approved_amount_cents": 10000}, H)
        self.assertEqual(status, 201, payload)
        status, payload = self.request("POST",
                                      "/api/v1/meal-reimbursements/C1/payments",
                                      {"payment_id": "P1"}, H)
        self.assertEqual(status, 201, payload)
        self.assertEqual(payload["payment"]["amount_cents"], 10000)
        status, payload = self.request("POST", "/api/v1/bank/flows",
                                       {"payment_id": "P1", "serial_no": "SN1",
                                        "amount_cents": 10000}, H)
        self.assertEqual(status, 200, payload)
        status, payload = self.request("POST", "/api/v1/bank/closures",
                                       {"payment_id": "P1", "closure_id": "CL1",
                                        "serial_numbers": ["SN1"]}, H)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["payment"]["closure_state"], "closed")
        status, payload = self.request("GET", "/api/v1/meal-reimbursements/C1",
                                      headers=H)
        self.assertEqual(status, 200)
        self.assertEqual(payload["claim"]["settlement_state"], "fully_paid")
        status, payload = self.request("GET", "/api/v1/donations/D1", headers=H)
        self.assertEqual(status, 200)
        self.assertEqual(payload["donation"]["balance_cents"], 0)
        # Unknown route still 404 through the same router.
        status, _ = self.request("GET", "/api/v1/nope", headers=H)
        self.assertEqual(status, 404)

    def test_alias_reimbursements_prefix_routes(self):
        rec = self.fed_record("2026-12-08")
        self.claim("C1", rec, 1000)
        H = {"X-Central-Token": "t"}
        status, payload = self.request("GET", "/api/v1/reimbursements", headers=H)
        self.assertEqual(status, 200, payload)
        self.assertEqual([c["claim_id"] for c in payload["claims"]], ["C1"])
        status, payload = self.request("GET", "/api/v1/reimbursements/C1", headers=H)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["claim"]["claim_id"], "C1")

    def test_concurrent_http_approvals_serialized_by_database(self):
        self.donation("D1", 3000, valid_from="2026-12-01", valid_to="2026-12-31")
        cids = []
        for i in range(6):
            rec = self.fed_record(f"2026-12-{i + 1:02d}", key=f"http-k{i}")
            cid = f"HC{i}"
            self.claim(cid, rec, 1000)
            cids.append(cid)
        self.app.db.execute(
            "UPDATE donation SET valid_from='2026-12-01', valid_to='2026-12-31' "
            "WHERE donation_id='D1'")
        H = {"X-Central-Token": "t"}
        results = []
        barrier = threading.Barrier(6)

        def approve(cid):
            barrier.wait()
            status, payload = self.request(
                "POST", f"/api/v1/meal-reimbursements/{cid}/approve",
                {"approval_id": f"HA-{cid}", "approved_amount_cents": 1000}, H)
            results.append((status, payload.get("error")))

        threads = [threading.Thread(target=approve, args=(c,)) for c in cids]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(len(results), 6)
        self.assertEqual(sum(1 for s, _ in results if s == 201), 3, results)
        self.assertEqual(sum(1 for s, code in results if code == "coverage_insufficient"),
                         3, results)


class EdgeCaseTests(ReimBase):
    def test_unknown_resources_are_404(self):
        for fn, meta in [
            (self.api.claim_get, {"claim_id": "nope"}),
            (self.api.donation_get, {"donation_id": "nope"}),
            (self.api.payment_get, {"payment_id": "nope"}),
        ]:
            exc = err(fn, meta=meta)
            self.assertEqual(exc.status, 404, (fn.__name__, exc))

    def test_refund_after_partial_payment_is_judged_against_remaining_promise(self):
        rec = self.fed_record("2026-12-08")
        self.claim("C1", rec, 10000)
        self.donation("D1", 10000, valid_from="2026-12-08", valid_to="2026-12-08")
        self.approve("C1", 10000)
        self.open_payment("C1", "P1")
        self.flow("P1", "SN1", 4000)
        self.closure("P1", "CL1", ["SN1"])
        # 4000 paid and immutably allocated; 6000 remains the only cover for C1.
        d = self.donation_view("D1")
        self.assertEqual((d["paid_amount_cents"], d["balance_cents"]), (4000, 6000))
        # Returning the full remaining balance would leave the 6000 promise uncovered.
        exc = err(self.api.donation_refund,
                  {"refund_id": "R1", "amount_cents": 6000}, {"donation_id": "D1"})
        self.assertIsInstance(exc, CoverageInsufficient)
        # Even one cent breaks the forced cover.
        exc2 = err(self.api.donation_refund,
                   {"refund_id": "R2", "amount_cents": 1}, {"donation_id": "D1"})
        self.assertIsInstance(exc2, CoverageInsufficient)
        d = self.donation_view("D1")
        self.assertEqual(d["refunded_amount_cents"], 0)
        self.assertEqual(d["balance_cents"], 6000)
        # The remainder instruction is still openable for exactly 6000.
        p2 = self.open_payment("C1", "P2")
        self.assertEqual(p2["amount_cents"], 6000)

    def test_refund_can_move_remaining_promise_to_another_donation(self):
        rec = self.fed_record("2026-12-08")
        self.claim("C1", rec, 10000)
        self.donation("D1", 10000, valid_from="2026-12-08", valid_to="2026-12-08")
        self.donation("D2", 10000, valid_from="2026-12-08", valid_to="2026-12-08")
        self.approve("C1", 10000)
        self.open_payment("C1", "P1")
        self.flow("P1", "SN1", 4000)
        self.closure("P1", "CL1", ["SN1"])
        # D1 has 6000 free and is the current plan edge for the remainder;
        # refund 6000 of D1 forces the 6000 remainder onto D2 and succeeds.
        result = ok(self.api.donation_refund,
                    {"refund_id": "R1", "amount_cents": 6000}, {"donation_id": "D1"})
        plan = {(p["donation_id"], p["amount_cents"]) for p in result["coverage"]["plan"]}
        self.assertIn(("D2", 6000), plan)
        self.assertNotIn(("D1", 6000), plan)
        d1 = self.donation_view("D1")
        self.assertEqual((d1["refunded_amount_cents"], d1["paid_amount_cents"],
                          d1["balance_cents"]), (6000, 4000, 0))
        # Settle the remainder from D2; its paid allocation is 6000.
        self.open_payment("C1", "P2")
        self.flow("P2", "SN2", 6000)
        self.closure("P2", "CL2", ["SN2"])
        c = self.claim_view("C1")
        self.assertEqual(c["settlement_state"], "fully_paid")
        d2 = self.donation_view("D2")
        self.assertEqual(d2["paid_amount_cents"], 6000)
        self.assertEqual(d2["balance_cents"], 4000)

    def test_list_filters(self):
        r1 = self.fed_record("2026-12-01", key="k1")
        r2 = self.fed_record("2026-12-08", key="k2")
        self.claim("C1", r1, 1000)
        self.claim("C2", r2, 1000)
        self.donation("D1", 2000, valid_from="2026-12-01", valid_to="2026-12-08")
        self.approve("C1", 1000)
        reg = ok(self.api.claims_list, query={"status": "registered"})
        self.assertEqual([c["claim_id"] for c in reg["claims"]], ["C2"])
        appr = ok(self.api.claims_list, query={"status": "approved"})
        self.assertEqual([c["claim_id"] for c in appr["claims"]], ["C1"])
        by_station = ok(self.api.claims_list, query={"station_id": "home_a"})
        self.assertEqual({c["claim_id"] for c in by_station["claims"]}, {"C1", "C2"})
        self.open_payment("C1", "P1")
        plist = ok(self.api.payments_list, query={"claim_id": "C1"})
        self.assertEqual([p["payment_id"] for p in plist["payments"]], ["P1"])
        self.assertEqual(len(ok(self.api.payments_list)["payments"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
