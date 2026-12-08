"""Meal-fee reimbursement and settlement against restricted donations.

Business rules (all amounts are integer cents):

* A claim anchors to one centre-received **positive-quantity fed record**.
  Station and feeding day are snapshotted from that record, so moving the
  pet to another station later never changes attribution.  A feeding record
  can back at most one claim.
* Finance approves a single amount within the registered requested amount.
* A donation carries received amount, the stations it may be used at and an
  inclusive feeding-day range.  A claim may be covered by several donations.
* After approving a claim or returning part of a donation, **every approved
  but unpaid amount** must still be coverable by remaining eligible funds.
  The solver may freely rearrange the *unpaid* plan; operations that become
  feasible only through such reallocation succeed.  If no feasible assignment
  exists the whole operation is rejected (the transaction rolls back).
* Paid amounts and their donation allocations are immutable.  A payment
  instruction has at most one open instance per claim; its amount equals the
  outstanding approved amount at creation.
* The simulated bank delivers per-flow details (globally unique serial,
  positive debit) and a closure manifest listing all serials; the two kinds
  of receipts may arrive out of order.  An instruction closes only when the
  manifest is complete, every listed flow matches the payment, there are no
  unlisted flows and the total does not exceed the instruction amount.
  Partial and zero payments are allowed; only after closure may a new
  instruction be opened for the remainder.  New flows for a closed payment
  are rejected.
* Numbered operations are idempotent: same number + same content returns the
  original result; same number + different content is a 409 conflict.

The module is transport-agnostic: ``ReimbursementApi`` handlers have the same
``(body, meta, query, headers)`` signature as the rest of the HTTP layer and
can also be called directly from tests.
"""

from __future__ import annotations

import json
import re
import sys
from collections import deque

from .errors import (Conflict, NotFound, PetMealError, ValidationError,
                     digest, jdump, new_id, parse_day, utc_now)

sys.setrecursionlimit(100_000)

_ID_RE = re.compile(r"^[\w][\w\-]{0,79}$")


class CoverageInsufficient(PetMealError):
    """The remaining unpaid promises cannot be covered by eligible funds."""

    code = "coverage_insufficient"
    status = 409


class IdempotencyConflict(PetMealError):
    """A retransmitted number carried different content."""

    code = "idempotency_conflict"
    status = 409


# --------------------------------------------------------------------- helpers

def _cents(value, field: str, *, lo: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{field} must be an integer number of cents",
                             details={"field": field})
    if value < lo:
        raise ValidationError(f"{field} must be at least {lo} cents",
                              details={"field": field, "min": lo})
    return value


def _id_value(value, field: str, *, required: bool = True) -> str | None:
    if value is None:
        if required:
            raise ValidationError(f"{field} is required", details={"field": field})
        return None
    if not isinstance(value, str) or not _ID_RE.match(value.strip()):
        raise ValidationError(
            f"{field} must be 1-80 characters of letters, digits, underscore or hyphen",
            details={"field": field})
    return value.strip()


def _number_value(value, field: str, *, max_len: int = 200) -> str:
    """A retransmission/bank number carried in a request body.

    Bank serials and closure numbers are issued by the simulated bank and may
    contain punctuation (dots, slashes, colons); they are stored and compared
    as opaque strings and never embedded in a URL path.
    """
    if not isinstance(value, str) or value == "":
        raise ValidationError(f"{field} must be a non-empty string",
                              details={"field": field})
    if len(value) > max_len:
        raise ValidationError(f"{field} is too long (max {max_len} characters)",
                              details={"field": field})
    return value


def _text(value, field: str, *, required: bool = True, max_len: int = 2000) -> str | None:
    if value is None:
        if required:
            raise ValidationError(f"{field} is required", details={"field": field})
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{field} must be a string", details={"field": field})
    value = value.strip()
    if required and not value:
        raise ValidationError(f"{field} must not be empty", details={"field": field})
    if len(value) > max_len:
        raise ValidationError(f"{field} is too long", details={"field": field})
    return value


def _date_pair(body: dict, *, prefix: str = "") -> tuple[str, str]:
    start = _text(body.get(f"{prefix}valid_from"), f"{prefix}valid_from")
    end = _text(body.get(f"{prefix}valid_to"), f"{prefix}valid_to")
    parse_day(start)
    parse_day(end)
    if end < start:
        raise ValidationError("valid_to must not be before valid_from",
                              details={"valid_from": start, "valid_to": end})
    return start, end


def _station_scope(body: dict, t) -> list[str]:
    raw = body.get("station_ids")
    if raw is None and body.get("station_id") is not None:
        raw = [body["station_id"]]
    if raw is None:
        raw = []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        raise ValidationError("station_ids must be a non-empty list of station ids "
                              "(or a single station_id)",
                              details={"field": "station_ids"})
    ids: list[str] = []
    for item in raw:
        sid = _id_value(item, "station_id")
        if sid not in ids:
            ids.append(sid)
        if t.one("SELECT 1 FROM station WHERE station_id=?", (sid,)) is None:
            raise NotFound(f"station {sid} not found")
    return ids


# ------------------------------------------------------------- idempotency

def _op_lookup(t, kind: str, key: str, request: dict):
    """Return (digest, stored_result_or_None, is_replay)."""
    key = _number_value(key, "op_key")
    req_digest = digest(request)
    row = t.one(
        "SELECT request_digest, result_json FROM op_receipt "
        "WHERE op_kind=? AND op_key=?", (kind, key))
    if row is not None:
        if row["request_digest"] != req_digest:
            raise IdempotencyConflict(
                f"{kind} number {key!r} was already submitted with different content",
                details={"op_kind": kind, "op_key": key})
        return req_digest, json.loads(row["result_json"]), True
    return req_digest, None, False


def _op_store(t, kind: str, key: str, req_digest: str, result: dict) -> None:
    t.execute(
        "INSERT INTO op_receipt(op_kind, op_key, request_digest, result_json, created_at) "
        "VALUES (?,?,?,?,?)",
        (kind, _number_value(key, "op_key"), req_digest, jdump(result), utc_now()))


# ------------------------------------------------------- coverage feasibility

class _Dinic:
    """Small integer-capacity max flow over the bipartite cover graph."""

    def __init__(self, n: int):
        self.n = n
        self.graph: list[list[list]] = [[] for _ in range(n)]

    def add_edge(self, u: int, v: int, cap: int) -> list:
        forward = [v, len(self.graph[v]), cap, cap]
        backward = [u, len(self.graph[u]), 0, 0]
        self.graph[u].append(forward)
        self.graph[v].append(backward)
        return forward

    def _bfs(self, s: int, t: int) -> list[int]:
        level = [-1] * self.n
        level[s] = 0
        q = deque([s])
        while q:
            u = q.popleft()
            for edge in self.graph[u]:
                v, _rev, cap, _init = edge
                if cap > 0 and level[v] < 0:
                    level[v] = level[u] + 1
                    q.append(v)
        return level

    def max_flow(self, s: int, t: int) -> int:
        total = 0
        INF = 10**30
        while True:
            level = self._bfs(s, t)
            if level[t] < 0:
                return total
            ptr = [0] * self.n

            def dfs(u: int, pushed: int) -> int:
                if u == t:
                    return pushed
                while ptr[u] < len(self.graph[u]):
                    edge = self.graph[u][ptr[u]]
                    v, rev_index, cap, _init = edge
                    if cap > 0 and level[v] == level[u] + 1:
                        sent = dfs(v, min(pushed, cap))
                        if sent:
                            edge[2] -= sent
                            self.graph[v][rev_index][2] += sent
                            return sent
                    ptr[u] += 1
                return 0

            while True:
                sent = dfs(s, INF)
                if not sent:
                    break
                total += sent


def compute_coverage_plan(t) -> dict:
    """Solve the unpaid-cover assignment and persist the current plan.

    Raises ``CoverageInsufficient`` (rolling back the caller's transaction)
    when the approved-unpaid obligations cannot all be covered by the free
    balances of eligible donations.  On success replaces
    ``claim_donation_plan`` with a concrete feasible assignment.
    """
    claims = t.all(
        "SELECT claim_id, approved_cents, paid_cents, station_id, feeding_day "
        "FROM reimbursement_claim WHERE status='approved' ORDER BY claim_id")
    donations = t.all(
        "SELECT donation_id, received_cents, refunded_cents, paid_cents, "
        "station_ids_json, valid_from, valid_to FROM donation ORDER BY donation_id")

    obligations: list[tuple[str, int, str, str]] = []
    for c in claims:
        need = int(c["approved_cents"]) - int(c["paid_cents"])
        if need > 0:
            obligations.append(
                (c["claim_id"], need, c["station_id"], c["feeding_day"]))

    caps: dict[str, int] = {}
    scope: dict[str, tuple[list[str], str, str]] = {}
    for d in donations:
        cap = int(d["received_cents"]) - int(d["refunded_cents"]) - int(d["paid_cents"])
        if cap < 0:
            raise CoverageInsufficient(
                "a donation's paid and refunded amounts exceed its received amount",
                details={"donation_id": d["donation_id"], "free_cents": cap})
        caps[d["donation_id"]] = cap
        scope[d["donation_id"]] = (
            json.loads(d["station_ids_json"]), d["valid_from"], d["valid_to"])

    t.execute("DELETE FROM claim_donation_plan")
    if not obligations:
        return {"feasible": True, "outstanding_total_cents": 0, "plan": []}

    cids = [o[0] for o in obligations]
    dids = [d["donation_id"] for d in donations]
    c_index = {cid: 1 + i for i, cid in enumerate(cids)}
    d_index = {did: 1 + len(cids) + i for i, did in enumerate(dids)}
    source = 0
    sink = 1 + len(cids) + len(dids)
    dinic = _Dinic(sink + 1)

    source_edges: dict[str, list] = {}
    for cid, need, _station, _day in obligations:
        source_edges[cid] = dinic.add_edge(source, c_index[cid], need)

    links: list[tuple[str, str, list]] = []
    for cid, need, station, day in obligations:
        for did in dids:
            stations, valid_from, valid_to = scope[did]
            if station in stations and valid_from <= day <= valid_to and caps[did] > 0:
                edge = dinic.add_edge(c_index[cid], d_index[did], min(need, caps[did]))
                links.append((cid, did, edge))
    for did in dids:
        if caps[did] > 0:
            dinic.add_edge(d_index[did], sink, caps[did])

    flow = dinic.max_flow(source, sink)
    need_total = sum(o[1] for o in obligations)
    if flow < need_total:
        uncovered = []
        for cid, need, _st, _day in obligations:
            src_edge = source_edges[cid]
            covered = int(src_edge[3]) - int(src_edge[2])
            if covered < need:
                uncovered.append({"claim_id": cid, "required_cents": need,
                                  "coverable_cents": covered,
                                  "shortfall_cents": need - covered})
        raise CoverageInsufficient(
            "the approved unpaid commitments cannot be fully covered by eligible "
            "donation funds; the operation is rejected as a whole",
            details={
                "required_cents": need_total,
                "coverable_cents": flow,
                "shortfall_cents": need_total - flow,
                "uncovered_claims": uncovered,
                "rule": "unpaid allocations may be reallocated; already-paid "
                        "allocations are fixed and preserved",
            })

    now = utc_now()
    plan: list[dict] = []
    for cid, did, edge in links:
        amount = int(edge[3]) - int(edge[2])
        if amount > 0:
            t.execute(
                "INSERT INTO claim_donation_plan(claim_id, donation_id, amount_cents, updated_at) "
                "VALUES (?,?,?,?)", (cid, did, amount, now))
            plan.append({"claim_id": cid, "donation_id": did, "amount_cents": amount})
    return {"feasible": True, "outstanding_total_cents": need_total, "plan": plan}


# ------------------------------------------------------------- settlement

def _allocate_settlement(t, pay_row, claim_row, total: int, now: str) -> list[dict]:
    """Split a closed payment's debit across the claim's current unpaid plan.

    The plan is a feasible assignment for the claim's whole outstanding, so
    shaving ``total`` off its edges yields immutable paid allocations that
    leave the remainder feasible.  Allocation rows are never mutated later.
    """
    remaining = total
    allocated: list[dict] = []
    plan_rows = t.all(
        "SELECT donation_id, amount_cents FROM claim_donation_plan "
        "WHERE claim_id=? AND amount_cents > 0 ORDER BY donation_id",
        (claim_row["claim_id"],))
    for pr in plan_rows:
        if remaining <= 0:
            break
        take = min(int(pr["amount_cents"]), remaining)
        if take <= 0:
            continue
        t.execute(
            "INSERT INTO payment_donation_allocation"
            "(allocation_id, payment_id, claim_id, donation_id, amount_cents, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (new_id("pda"), pay_row["payment_id"], claim_row["claim_id"],
             pr["donation_id"], take, now))
        t.execute("UPDATE donation SET paid_cents=paid_cents+? WHERE donation_id=?",
                  (take, pr["donation_id"]))
        allocated.append({"donation_id": pr["donation_id"], "amount_cents": take})
        remaining -= take
    if remaining != 0:
        # Defensive: the persisted plan must sum to the claim's outstanding,
        # which equals the instruction amount and hence >= total.
        raise CoverageInsufficient(
            "settled amount exceeds the claim's current cover plan",
            details={"payment_id": pay_row["payment_id"], "unallocated_cents": remaining})
    return allocated


def finalize_payment(t, payment_id: str) -> dict:
    """Evaluate bank receipts for one payment and close it when valid.

    Called after every flow/closure receipt is stored.  Returns the current
    closure state; raises ``Conflict`` when a complete receipt set is
    definitively invalid (the caller's transaction rolls the receipt back).
    """
    pay = t.one("SELECT * FROM payment_order WHERE payment_id=?", (payment_id,))
    if pay is None:
        raise NotFound(f"payment {payment_id} not found")
    if pay["status"] == "closed":
        return {"closure_state": "closed", "payment_id": payment_id,
                "settled_cents": pay["settled_cents"],
                "instruction_amount_cents": pay["amount_cents"],
                "duplicate_finalization": True}

    closure = t.one("SELECT * FROM bank_closure WHERE payment_id=?", (payment_id,))
    flows = t.all("SELECT * FROM bank_flow WHERE payment_id=? ORDER BY serial_no",
                  (payment_id,))
    if closure is None:
        return {
            "closure_state": "awaiting_closure",
            "payment_id": payment_id,
            "received_flow_serials": [f["serial_no"] for f in flows],
            "received_total_cents": sum(int(f["amount_cents"]) for f in flows),
        }

    listed = json.loads(closure["serial_numbers_json"])
    all_flows = {r["serial_no"]: r for r in t.all("SELECT * FROM bank_flow")}
    missing = [s for s in listed if s not in all_flows]
    if missing:
        return {
            "closure_state": "awaiting_flows",
            "payment_id": payment_id,
            "listed_serials": listed,
            "missing_serials": missing,
            "received_flow_serials": [f["serial_no"] for f in flows],
        }

    mismatched = [s for s in listed if all_flows[s]["payment_id"] != payment_id]
    if mismatched:
        raise Conflict(
            "closure receipt lists flow serials belonging to a different payment number",
            details={"payment_id": payment_id, "mismatched_serials": mismatched})

    listed_set = set(listed)
    extra = [f["serial_no"] for f in flows if f["serial_no"] not in listed_set]
    if extra:
        raise Conflict(
            "closure manifest is not the complete flow set: unlisted flows were "
            "received for this payment",
            details={"payment_id": payment_id, "extra_serials": extra,
                     "listed_serials": listed})

    total = sum(int(f["amount_cents"]) for f in flows)
    if total > int(pay["amount_cents"]):
        raise Conflict(
            "the sum of debits on the closure manifest exceeds the instruction amount",
            details={"payment_id": payment_id, "total_cents": total,
                     "instruction_amount_cents": pay["amount_cents"]})

    claim = t.one("SELECT * FROM reimbursement_claim WHERE claim_id=?",
                  (pay["claim_id"],))
    now = utc_now()
    allocated = _allocate_settlement(t, pay, claim, total, now)
    t.execute("UPDATE reimbursement_claim SET paid_cents=paid_cents+? WHERE claim_id=?",
               (total, claim["claim_id"]))
    t.execute(
        "UPDATE payment_order SET status='closed', closed_at=?, settled_cents=? "
        "WHERE payment_id=?", (now, total, payment_id))
    coverage = compute_coverage_plan(t)
    return {
        "closure_state": "closed",
        "payment_id": payment_id,
        "claim_id": claim["claim_id"],
        "settled_cents": total,
        "instruction_amount_cents": int(pay["amount_cents"]),
        "zero_payment": total == 0,
        "paid_allocations": allocated,
        "coverage": coverage,
    }


# ----------------------------------------------------------------- views

def donation_view(db, donation_id: str) -> dict:
    row = db.one("SELECT * FROM donation WHERE donation_id=?", (donation_id,))
    if row is None:
        raise NotFound(f"donation {donation_id} not found")
    d = dict(row)
    d["station_ids"] = json.loads(d.pop("station_ids_json"))
    d["received_amount_cents"] = row["received_cents"]
    d["refunded_amount_cents"] = row["refunded_cents"]
    d["paid_amount_cents"] = row["paid_cents"]
    d["balance_cents"] = int(row["received_cents"]) - int(row["refunded_cents"]) \
        - int(row["paid_cents"])
    d["planned_unpaid_cents"] = db.one(
        "SELECT COALESCE(SUM(amount_cents),0) AS n FROM claim_donation_plan "
        "WHERE donation_id=?", (donation_id,))["n"]
    d["refunds"] = [dict(r) for r in db.all(
        "SELECT refund_id, donation_id, amount_cents, reason, created_at "
        "FROM donation_refund WHERE donation_id=? ORDER BY created_at, refund_id",
        (donation_id,))]
    supported = db.all(
        "SELECT a.claim_id AS claim_id, SUM(a.amount_cents) AS paid_cents, "
        "GROUP_CONCAT(DISTINCT a.payment_id) AS payment_ids "
        "FROM payment_donation_allocation a WHERE a.donation_id=? "
        "GROUP BY a.claim_id ORDER BY a.claim_id", (donation_id,))
    d["supported_claims"] = [
        {"claim_id": r["claim_id"], "paid_cents": int(r["paid_cents"]),
         "payment_ids": sorted((r["payment_ids"] or "").split(",")) if r["payment_ids"] else []}
        for r in supported]
    d["planned_claims"] = [
        {"claim_id": r["claim_id"], "amount_cents": int(r["amount_cents"])}
        for r in db.all(
            "SELECT claim_id, amount_cents FROM claim_donation_plan "
            "WHERE donation_id=? ORDER BY claim_id", (donation_id,))]
    return d


def payment_view(db, payment_id: str) -> dict:
    row = db.one("SELECT * FROM payment_order WHERE payment_id=?", (payment_id,))
    if row is None:
        raise NotFound(f"payment {payment_id} not found")
    p = dict(row)
    p["instruction_amount_cents"] = row["amount_cents"]
    p["settled_amount_cents"] = row["settled_cents"]
    p["flows"] = [dict(r) for r in db.all(
        "SELECT serial_no, payment_id, amount_cents, occurred_at, received_at "
        "FROM bank_flow WHERE payment_id=? ORDER BY received_at, serial_no",
        (payment_id,))]
    p["flow_total_cents"] = sum(int(f["amount_cents"]) for f in p["flows"])
    closure_row = db.one(
        "SELECT closure_id, payment_id, serial_numbers_json, received_at "
        "FROM bank_closure WHERE payment_id=?", (payment_id,))
    missing: list[str] = []
    if closure_row is not None:
        serials = json.loads(closure_row["serial_numbers_json"])
        p["closure"] = {
            "closure_id": closure_row["closure_id"],
            "serial_numbers": serials,
            "received_at": closure_row["received_at"],
        }
        have = {f["serial_no"] for f in p["flows"]}
        missing = [s for s in serials if s not in have]
    else:
        p["closure"] = None
    if row["status"] == "closed":
        p["closure_state"] = "closed"
    elif closure_row is None:
        p["closure_state"] = "awaiting_closure"
    elif missing:
        p["closure_state"] = "awaiting_flows"
    else:
        p["closure_state"] = "ready_to_close"
    p["missing_serials"] = missing
    p["paid_allocations"] = [dict(r) for r in db.all(
        "SELECT allocation_id, payment_id, claim_id, donation_id, amount_cents, created_at "
        "FROM payment_donation_allocation WHERE payment_id=? ORDER BY donation_id",
        (payment_id,))]
    return p


def _settlement_state(db, claim_row) -> str:
    if claim_row["status"] == "registered":
        return "registered"
    outstanding = int(claim_row["approved_cents"]) - int(claim_row["paid_cents"])
    if outstanding <= 0:
        return "fully_paid"
    open_order = db.one(
        "SELECT payment_id FROM payment_order WHERE claim_id=? AND status='open' LIMIT 1",
        (claim_row["claim_id"],))
    return "payment_in_progress" if open_order is not None else "approved_unpaid"


def claim_view(db, claim_id: str, *, detail: bool = True) -> dict:
    row = db.one("SELECT * FROM reimbursement_claim WHERE claim_id=?", (claim_id,))
    if row is None:
        raise NotFound(f"reimbursement claim {claim_id} not found")
    c = {k: row[k] for k in row.keys()}
    c["requested_amount_cents"] = int(row["requested_cents"])
    c["approved_amount_cents"] = int(row["approved_cents"])
    c["paid_amount_cents"] = int(row["paid_cents"])
    c["outstanding_amount_cents"] = int(row["approved_cents"]) - int(row["paid_cents"])
    c["settlement_state"] = _settlement_state(db, row)
    event = db.one(
        "SELECT event_id, station_id, day AS feeding_day, meal, pet_id, status, "
        "consumed_portions, recorded_at, received_at FROM feed_event "
        "WHERE event_id=?", (row["feeding_event_id"],))
    c["feeding_record"] = dict(event) if event is not None else None
    plan = []
    for r in db.all(
            "SELECT p.claim_id, p.donation_id, p.amount_cents, d.received_cents, "
            "d.refunded_cents, d.paid_cents, d.station_ids_json, d.valid_from, "
            "d.valid_to FROM claim_donation_plan p JOIN donation d "
            "ON d.donation_id=p.donation_id WHERE p.claim_id=? ORDER BY p.donation_id",
            (claim_id,)):
        item = dict(r)
        item["amount_cents"] = int(item["amount_cents"])
        item["station_ids"] = json.loads(item.pop("station_ids_json"))
        plan.append(item)
    c["coverage_plan"] = plan
    if detail:
        c["payment_orders"] = [
            payment_view(db, r["payment_id"]) for r in db.all(
                "SELECT payment_id FROM payment_order WHERE claim_id=? "
                "ORDER BY created_at, payment_id", (claim_id,))]
    else:
        c["payment_order_ids"] = [r["payment_id"] for r in db.all(
            "SELECT payment_id FROM payment_order WHERE claim_id=? "
            "ORDER BY created_at, payment_id", (claim_id,))]
        open_row = db.one(
            "SELECT payment_id FROM payment_order WHERE claim_id=? AND status='open' LIMIT 1",
            (claim_id,))
        c["open_payment_id"] = open_row["payment_id"] if open_row is not None else None
    return c


# ----------------------------------------------------------------- controller

class ReimbursementApi:
    """HTTP handlers for the central reimbursement domain."""

    def __init__(self, app):
        self.app = app
        self.db = app.db

    def register(self, router) -> None:
        r = router
        r.add("GET", r"/api/v1/donations", self.donations_list)
        r.add("POST", r"/api/v1/donations", self.donation_create)
        r.add("GET", r"/api/v1/donations/(?P<donation_id>[\w\-]+)", self.donation_get)
        r.add("POST", r"/api/v1/donations/(?P<donation_id>[\w\-]+)/refunds",
              self.donation_refund)
        r.add("GET", r"/api/v1/meal-reimbursements", self.claims_list)
        r.add("POST", r"/api/v1/meal-reimbursements", self.claim_create)
        r.add("GET", r"/api/v1/meal-reimbursements/(?P<claim_id>[\w\-]+)", self.claim_get)
        r.add("POST", r"/api/v1/meal-reimbursements/(?P<claim_id>[\w\-]+)/approve",
              self.claim_approve)
        r.add("POST", r"/api/v1/meal-reimbursements/(?P<claim_id>[\w\-]+)/payments",
              self.payment_open)
        r.add("GET", r"/api/v1/payments", self.payments_list)
        r.add("GET", r"/api/v1/payments/(?P<payment_id>[\w\-]+)", self.payment_get)
        r.add("POST", r"/api/v1/bank/flows", self.bank_flow)
        r.add("POST", r"/api/v1/bank/closures", self.bank_closure)
        # Short alias prefix for the same claim resources.
        r.add("GET", r"/api/v1/reimbursements", self.claims_list)
        r.add("POST", r"/api/v1/reimbursements", self.claim_create)
        r.add("GET", r"/api/v1/reimbursements/(?P<claim_id>[\w\-]+)", self.claim_get)
        r.add("POST", r"/api/v1/reimbursements/(?P<claim_id>[\w\-]+)/approve",
              self.claim_approve)
        r.add("POST", r"/api/v1/reimbursements/(?P<claim_id>[\w\-]+)/payments",
              self.payment_open)

    # ------------------------------------------------------------- donations
    def donations_list(self, body, meta, query, headers):
        rows = self.db.all("SELECT donation_id FROM donation ORDER BY created_at, donation_id")
        return 200, {"donations": [donation_view(self.db, r["donation_id"]) for r in rows]}

    def donation_create(self, body, meta, query, headers):
        body = body or {}
        did = _id_value(body.get("donation_id") or new_id("don"), "donation_id")
        amount = _cents(body.get("amount_cents"), "amount_cents")
        valid_from, valid_to = _date_pair(body)
        note = _text(body.get("note"), "note", required=False)
        now = utc_now()
        with self.db.tx() as t:
            request = {"donation_id": did, "amount_cents": amount,
                       "station_ids": body.get("station_ids") or body.get("station_id"),
                       "valid_from": valid_from, "valid_to": valid_to, "note": note}
            req_digest, replay, is_replay = _op_lookup(t, "donation_create", did, request)
            if is_replay:
                return 200, {**replay, "duplicate": True}
            station_ids = _station_scope(
                {**body, "station_ids": request["station_ids"]}, t)
            if t.one("SELECT 1 FROM donation WHERE donation_id=?", (did,)) is not None:
                raise Conflict(f"donation {did} already exists")
            t.execute(
                "INSERT INTO donation(donation_id, received_cents, refunded_cents, paid_cents, "
                "station_ids_json, valid_from, valid_to, note, created_at) "
                "VALUES (?,?,0,0,?,?,?,?,?)",
                (did, amount, json.dumps(station_ids), valid_from, valid_to, note, now))
            result = {"duplicate": False, "donation": donation_view(t, did)}
            _op_store(t, "donation_create", did, req_digest, result)
        return 201, result

    def donation_get(self, body, meta, query, headers):
        return 200, {"donation": donation_view(self.db, meta["donation_id"])}

    def donation_refund(self, body, meta, query, headers):
        did = meta["donation_id"]
        body = body or {}
        refund_id = _id_value(body.get("refund_id"), "refund_id")
        amount = _cents(body.get("amount_cents"), "amount_cents")
        reason = _text(body.get("reason", "donor partial return"), "reason", required=False)
        with self.db.tx() as t:
            donation = t.one("SELECT * FROM donation WHERE donation_id=?", (did,))
            if donation is None:
                raise NotFound(f"donation {did} not found")
            request = {"donation_id": did, "refund_id": refund_id,
                       "amount_cents": amount, "reason": reason}
            req_digest, replay, is_replay = _op_lookup(
                t, "donation_refund", refund_id, request)
            if is_replay:
                return 200, {**replay, "duplicate": True}
            balance = (int(donation["received_cents"]) - int(donation["refunded_cents"])
                       - int(donation["paid_cents"]))
            if amount > balance:
                raise Conflict(
                    "refund exceeds the donation's current balance "
                    "(received minus paid allocations and refunds)",
                    details={"reason": "refund_exceeds_balance", "donation_id": did,
                             "requested_cents": amount, "balance_cents": balance})
            t.execute(
                "UPDATE donation SET refunded_cents=refunded_cents+? WHERE donation_id=?",
                (amount, did))
            now = utc_now()
            t.execute(
                "INSERT INTO donation_refund(refund_id, donation_id, amount_cents, reason, "
                "created_at) VALUES (?,?,?,?,?)",
                (refund_id, did, amount, reason, now))
            # The global feasibility check runs on the new refunded total;
            # failure rolls back the refund and every plan change.
            coverage = compute_coverage_plan(t)
            result = {
                "duplicate": False,
                "refund": {"refund_id": refund_id, "donation_id": did,
                           "amount_cents": amount, "reason": reason, "created_at": now},
                "donation": donation_view(t, did),
                "coverage": coverage,
                "message": "refund accepted; unpaid cover plan reallocated as needed",
            }
            _op_store(t, "donation_refund", refund_id, req_digest, result)
        return 201, result

    # --------------------------------------------------------------- claims
    def claims_list(self, body, meta, query, headers):
        where, params = [], []
        if query.get("station_id"):
            where.append("station_id=?")
            params.append(query["station_id"])
        if query.get("status") in ("registered", "approved"):
            where.append("status=?")
            params.append(query["status"])
        sql = "SELECT claim_id FROM reimbursement_claim"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at, claim_id"
        ids = [r["claim_id"] for r in self.db.all(sql, tuple(params))]
        return 200, {"claims": [claim_view(self.db, cid, detail=False) for cid in ids]}

    def claim_create(self, body, meta, query, headers):
        body = body or {}
        cid = _id_value(body.get("claim_id") or new_id("clm"), "claim_id")
        event_id = _text(body.get("feeding_event_id"), "feeding_event_id")
        requested = _cents(body.get("requested_amount_cents"), "requested_amount_cents")
        note = _text(body.get("note"), "note", required=False)
        now = utc_now()
        with self.db.tx() as t:
            req_digest, replay, is_replay = _op_lookup(t, "meal_claim", cid, body)
            if is_replay:
                return 200, {**replay, "duplicate": True}
            event = t.one("SELECT * FROM feed_event WHERE event_id=?", (event_id,))
            if event is None:
                raise NotFound(f"feeding record {event_id} not found")
            if event["status"] != "fed" or float(event["consumed_portions"]) <= 0:
                raise ValidationError(
                    "a claim must reference a centre-received positive-quantity fed record",
                    details={"reason": "not_positive_fed_record",
                             "feeding_event_id": event_id, "status": event["status"],
                             "consumed_portions": event["consumed_portions"]})
            linked = t.one(
                "SELECT claim_id FROM reimbursement_claim WHERE feeding_event_id=?",
                (event_id,))
            if linked is not None:
                raise Conflict(
                    "this feeding record is already linked to a reimbursement claim",
                    details={"reason": "feeding_record_already_claimed",
                             "feeding_event_id": event_id, "claim_id": linked["claim_id"]})
            if t.one("SELECT 1 FROM reimbursement_claim WHERE claim_id=?", (cid,)) is not None:
                raise Conflict(f"claim {cid} already exists")
            t.execute(
                "INSERT INTO reimbursement_claim(claim_id, feeding_event_id, station_id, "
                "feeding_day, meal, pet_id, requested_cents, approved_cents, paid_cents, "
                "status, note, created_at) VALUES (?,?,?,?,?,?,?,0,0,'registered',?,?)",
                (cid, event_id, event["station_id"], event["day"], event["meal"],
                 event["pet_id"], requested, note, now))
            result = {"duplicate": False, "claim": claim_view(t, cid)}
            _op_store(t, "meal_claim", cid, req_digest, result)
        return 201, result

    def claim_get(self, body, meta, query, headers):
        return 200, {"claim": claim_view(self.db, meta["claim_id"], detail=True)}

    def claim_approve(self, body, meta, query, headers):
        cid = meta["claim_id"]
        body = body or {}
        amount = _cents(body.get("approved_amount_cents"), "approved_amount_cents")
        approval_id = _id_value(body.get("approval_id") or f"apr-{cid}", "approval_id")
        with self.db.tx() as t:
            claim = t.one("SELECT * FROM reimbursement_claim WHERE claim_id=?", (cid,))
            if claim is None:
                raise NotFound(f"reimbursement claim {cid} not found")
            request = {"claim_id": cid, "approval_id": approval_id,
                       "approved_amount_cents": amount}
            req_digest, replay, is_replay = _op_lookup(t, "claim_approve", approval_id, request)
            if is_replay:
                return 200, {**replay, "duplicate": True}
            if claim["status"] != "registered":
                raise Conflict(
                    f"claim {cid} has already been approved in one finance action",
                    details={"reason": "claim_already_approved",
                             "approval_id": claim["approval_id"],
                             "approved_amount_cents": claim["approved_cents"]})
            if amount > int(claim["requested_cents"]):
                raise ValidationError(
                    "approved amount must be within the registered requested amount",
                    details={"requested_cents": claim["requested_cents"],
                             "approved_amount_cents": amount})
            now = utc_now()
            t.execute(
                "UPDATE reimbursement_claim SET approved_cents=?, status='approved', "
                "approved_at=?, approval_id=? WHERE claim_id=?",
                (amount, now, approval_id, cid))
            coverage = compute_coverage_plan(t)
            result = {"duplicate": False, "claim": claim_view(t, cid),
                      "coverage": coverage,
                      "message": "approval committed; all unpaid promises are covered"}
            _op_store(t, "claim_approve", approval_id, req_digest, result)
        return 201, result

    # ------------------------------------------------------------- payments
    def payment_open(self, body, meta, query, headers):
        cid = meta["claim_id"]
        body = body or {}
        pid = _id_value(body.get("payment_id"), "payment_id")
        note = _text(body.get("note"), "note", required=False)
        with self.db.tx() as t:
            claim = t.one("SELECT * FROM reimbursement_claim WHERE claim_id=?", (cid,))
            if claim is None:
                raise NotFound(f"reimbursement claim {cid} not found")
            request = {"claim_id": cid, "payment_id": pid, "note": note}
            req_digest, replay, is_replay = _op_lookup(t, "payment_open", pid, request)
            if is_replay:
                return 200, {**replay, "duplicate": True}
            if claim["status"] != "approved":
                raise Conflict("only an approved claim can have a payment instruction",
                                details={"status": claim["status"]})
            outstanding = int(claim["approved_cents"]) - int(claim["paid_cents"])
            if outstanding <= 0:
                raise Conflict("claim has no outstanding approved amount; nothing to pay",
                               details={"reason": "nothing_outstanding",
                                        "approved_cents": claim["approved_cents"],
                                        "paid_cents": claim["paid_cents"]})
            if body.get("amount_cents") is not None:
                declared = _cents(body["amount_cents"], "amount_cents")
                if declared != outstanding:
                    raise ValidationError(
                        "payment instruction amount must equal the outstanding approved amount",
                        details={"outstanding_cents": outstanding, "declared_cents": declared})
            open_order = t.one(
                "SELECT payment_id FROM payment_order WHERE claim_id=? AND status='open' LIMIT 1",
                (cid,))
            if open_order is not None:
                raise Conflict(
                    "this claim already has an unclosed payment instruction",
                    details={"reason": "open_payment_exists",
                             "open_payment_id": open_order["payment_id"]})
            if t.one("SELECT 1 FROM payment_order WHERE payment_id=?", (pid,)) is not None:
                raise Conflict(f"payment number {pid} already exists")
            t.execute(
                "INSERT INTO payment_order(payment_id, claim_id, amount_cents, status, note, "
                "created_at) VALUES (?,?,?,'open',?,?)",
                (pid, cid, outstanding, note, utc_now()))
            result = {"duplicate": False, "payment": payment_view(t, pid),
                      "message": "payment instruction opened for the full outstanding amount"}
            _op_store(t, "payment_open", pid, req_digest, result)
        return 201, result

    def payments_list(self, body, meta, query, headers):
        sql = "SELECT payment_id FROM payment_order"
        params: tuple = ()
        if query.get("claim_id"):
            sql += " WHERE claim_id=?"
            params = (query["claim_id"],)
        sql += " ORDER BY created_at, payment_id"
        ids = [r["payment_id"] for r in self.db.all(sql, params)]
        return 200, {"payments": [payment_view(self.db, pid) for pid in ids]}

    def payment_get(self, body, meta, query, headers):
        return 200, {"payment": payment_view(self.db, meta["payment_id"])}

    # ------------------------------------------------------- simulated bank
    def bank_flow(self, body, meta, query, headers):
        body = body or {}
        pid = _text(body.get("payment_id"), "payment_id")
        serial = _number_value(body.get("serial_no"), "serial_no")
        amount = _cents(body.get("amount_cents"), "amount_cents")
        occurred_at = _text(body.get("occurred_at"), "occurred_at", required=False)
        with self.db.tx() as t:
            pay = t.one("SELECT * FROM payment_order WHERE payment_id=?", (pid,))
            if pay is None:
                raise NotFound(f"payment {pid} not found")
            request = {"payment_id": pid, "serial_no": serial,
                       "amount_cents": amount, "occurred_at": occurred_at}
            req_digest, replay, is_replay = _op_lookup(t, "bank_flow", serial, request)
            if is_replay:
                return 200, {**replay, "duplicate": True}
            if pay["status"] == "closed":
                raise Conflict(
                    "payment instruction is closed; flows outside its closure list are rejected",
                    details={"reason": "payment_closed_extra_flow", "payment_id": pid,
                             "serial_no": serial})
            if t.one("SELECT 1 FROM bank_flow WHERE serial_no=?", (serial,)) is not None:
                raise IdempotencyConflict(
                    f"serial number {serial!r} already exists with different processing",
                    details={"serial_no": serial})
            t.execute(
                "INSERT INTO bank_flow(serial_no, payment_id, amount_cents, occurred_at, "
                "received_at) VALUES (?,?,?,?,?)",
                (serial, pid, amount, occurred_at, utc_now()))
            state = finalize_payment(t, pid)
            result = {"duplicate": False, "accepted": True, "serial_no": serial,
                      "payment_id": pid, "amount_cents": amount, "payment": state}
            _op_store(t, "bank_flow", serial, req_digest, result)
        return 200, result

    def bank_closure(self, body, meta, query, headers):
        body = body or {}
        pid = _text(body.get("payment_id"), "payment_id")
        serials = body.get("serial_numbers")
        if not isinstance(serials, list):
            raise ValidationError("serial_numbers must be a list (empty list means zero payment)")
        normalized_serials: list[str] = []
        for s in serials:
            sn = _number_value(s, "serial_no")
            if sn in normalized_serials:
                raise ValidationError("serial_numbers must not contain duplicates",
                                      details={"serial_no": sn})
            normalized_serials.append(sn)
        closure_id = _number_value(body.get("closure_id") or f"clo-{pid}", "closure_id")
        with self.db.tx() as t:
            pay = t.one("SELECT * FROM payment_order WHERE payment_id=?", (pid,))
            if pay is None:
                raise NotFound(f"payment {pid} not found")
            request = {"payment_id": pid, "closure_id": closure_id,
                       "serial_numbers": normalized_serials}
            req_digest, replay, is_replay = _op_lookup(t, "bank_closure", closure_id, request)
            if is_replay:
                return 200, {**replay, "duplicate": True}
            prior = t.one("SELECT closure_id FROM bank_closure WHERE payment_id=?", (pid,))
            if prior is not None:
                raise Conflict(
                    "this payment already has a closure receipt",
                    details={"reason": "closure_already_received",
                             "closure_id": prior["closure_id"]})
            t.execute(
                "INSERT INTO bank_closure(closure_id, payment_id, serial_numbers_json, "
                "received_at) VALUES (?,?,?,?)",
                (closure_id, pid, jdump(normalized_serials), utc_now()))
            state = finalize_payment(t, pid)
            result = {"duplicate": False, "accepted": True, "closure_id": closure_id,
                      "payment_id": pid, "payment": state}
            _op_store(t, "bank_closure", closure_id, req_digest, result)
        return 200, result


def register_reimbursement_routes(app, router) -> None:
    ReimbursementApi(app).register(router)
