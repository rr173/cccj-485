"""Integer-portion meal planning against fixed daily ranges.

The search is exact for the question it answers: is there a day-sized
allocation of whole portions, drawn from eligible batches, whose daily
nutrient sums fall inside the registered ranges?  Meals share one batch pool
for the day, so a daily allocation can be split across any number of meals
without changing the daily totals.  A capable allocation is therefore split
into ``servings`` meal packs, each with at least one portion.

Allergy and trace-gap decisions are made per batch with safety.py before a
batch becomes eligible.  Stock is what remains after already-released and
dispatched packages have been deducted from the batch; issued packages are
never re-used.
"""

from __future__ import annotations

from .catalog import CatalogView
from .safety import MACROS, batch_allergen_check

EPS = 1e-6

REASON_TEXT = {
    "allergen": "registered allergen",
    "trace_gap": "ingredient trace gap",
    "stock": "no portions left",
    "no_batch": "no eligible batch",
}


def normalize_allergens(rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        out.append(
            {
                "substance_id": r.get("substance_id") or r.get("sub"),
                "name": (r.get("name") or r.get("substance_name") or "").strip(),
                "source": r.get("source"),
            }
        )
    return [a for a in out if a["name"]]


def available_by_batch(conn, batches: list[dict]) -> dict[str, int]:
    """Current stock is batch.available_portions.

    Release decrements the column, so packages already issued are already
    absent; there is no separate reservation ledger to get out of step.
    """
    return {b["batch_id"]: int(b["available_portions"]) for b in batches}


def eligible_batches(conn, view: CatalogView, allergens: list[dict], *,
                     policy: str = "strict", available: dict[str, int] | None = None,
                     min_stock: int = 1):
    """Return (eligible, excluded).  Excluded items carry an operator reason."""
    rows = [dict(r) for r in conn.all(
        "SELECT batch_id, food_name, supplier_lot, available_portions, kcal, protein, fat, "
        "calcium, trace_gap, gap_reason FROM ingredient_batch ORDER BY batch_id"
    )]
    avail = available if available is not None else available_by_batch(conn, rows)
    eligible, excluded = [], []
    for b in rows:
        assessment = view.trace_assessment(b["food_name"])
        if b.get("trace_gap"):
            assessment = dict(assessment)
            assessment["trace_gap"] = True
            reasons = list(assessment.get("gap_reasons") or [])
            if b.get("gap_reason"):
                reasons.append(b["gap_reason"])
            assessment["gap_reasons"] = reasons
        check = batch_allergen_check(assessment, allergens, policy=policy)
        stock = int(avail.get(b["batch_id"], b["available_portions"]))
        reason = None
        detail = None
        if not check["ok"]:
            reason = "allergen" if check["blocked_by"] == "allergen" else "trace_gap"
            detail = check
        elif stock < min_stock:
            reason = "stock"
            detail = {"available_portions": stock}
        if reason:
            excluded.append(
                {
                    "batch_id": b["batch_id"],
                    "food_name": b["food_name"],
                    "reason": reason,
                    "detail": detail,
                    "check": check,
                }
            )
        else:
            eligible.append({**b, "stock": stock, "assessment": assessment, "check": check})
    return eligible, excluded


def _zero_totals() -> dict[str, float]:
    return {m: 0.0 for m in MACROS}


def _macro_value(batch: dict, macro: str) -> float:
    return float(batch[macro])


def _score(totals: dict, portions: int, req: dict) -> float:
    score = 0.0
    for macro in MACROS:
        lo, hi = req[f"{macro}_min"], req[f"{macro}_max"]
        mid, half = (lo + hi) / 2, max((hi - lo) / 2, 1e-6)
        score += ((totals[macro] - mid) / half) ** 2
    p_lo, p_hi = req["portion_min"], req["portion_max"]
    p_mid, p_half = (p_lo + p_hi) / 2, max((p_hi - p_lo) / 2, 1e-6)
    score += (0.5 * ((portions - p_mid) / p_half) ** 2)
    return score


def enumerate_daily_allocations(batches: list[dict], req: dict, *,
                                solution_limit: int = 3000,
                                node_budget: int = 4_000_000) -> tuple[list[dict], dict]:
    """Exhaustive DFS with macro pruning.  Stops early only after finding plans.

    If the node budget is exhausted without finding a plan, ``exhausted`` is
    false and the infeasibility is *not* proven; callers must not present it
    as a proven constraint.
    """
    cap = min(int(req["portion_max"]), sum(int(b["stock"]) for b in batches))
    low = max(int(req["portion_min"]), int(req["servings"]))
    info = {
        "portion_low": low,
        "portion_high": cap,
        "stock_total": sum(int(b["stock"]) for b in batches),
        "eligible_batches": len(batches),
        "pruned_solution_limit": False,
        "exhausted": True,
        "search_truncated": False,
        "nodes": 0,
    }
    if low > cap:
        # Portion count itself makes the day impossible; this is a proof.
        return [], info
    if not batches:
        return [], info
    # Higher-energy portions first finds feasible plans sooner in valid cases.
    ordered = sorted(batches, key=lambda b: (-float(b["kcal"]), b["batch_id"]))
    n = len(ordered)
    suffix_max = [_zero_totals() for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        cap_i = min(int(ordered[i]["stock"]), cap)
        for m in MACROS:
            suffix_max[i][m] = suffix_max[i + 1][m] + cap_i * _macro_value(ordered[i], m)
    lo = {m: float(req[f"{m}_min"]) for m in MACROS}
    hi = {m: float(req[f"{m}_max"]) for m in MACROS}
    solutions: list[dict] = []
    counts = [0] * n
    totals = _zero_totals()

    def leaf():
        if low <= sum(counts) <= cap and all(lo[m] - EPS <= totals[m] <= hi[m] + EPS for m in MACROS):
            solutions.append(
                {
                    "counts": list(counts),
                    "portions": sum(counts),
                    "totals": dict(totals),
                    "score": _score(totals, sum(counts), req),
                }
            )

    def rec(i: int, portions: int):
        nonlocal info
        info["nodes"] += 1
        if info["nodes"] >= node_budget:
            info["search_truncated"] = True
            info["exhausted"] = False
            return
        if len(solutions) >= solution_limit:
            info["pruned_solution_limit"] = True
            info["exhausted"] = False
            return
        for m in MACROS:
            if totals[m] > hi[m] + EPS:
                return
            if totals[m] + suffix_max[i][m] < lo[m] - EPS:
                return
        if i == n:
            leaf()
            return
        b = ordered[i]
        room = cap - portions
        top = min(int(b["stock"]), room)
        # Iterate counts that keep the lower-bound opportunity: even all
        # remaining batches at maximum may not lift a macro into range.
        for c in range(top + 1):
            counts[i] = c
            ok = True
            for m in MACROS:
                totals[m] += c * _macro_value(b, m)
                if totals[m] > hi[m] + EPS:
                    ok = False
            if ok:
                rec(i + 1, portions + c)
            for m in MACROS:
                totals[m] -= c * _macro_value(b, m)
            counts[i] = 0
            if info["pruned_solution_limit"]:
                return

    rec(0, 0)
    for sol in solutions:
        sol["batches"] = [
            ordered[i]["batch_id"] for i, c in enumerate(sol["counts"]) if c
        ]
    solutions.sort(key=lambda s: (s["score"], s["portions"],
                                  [c for c in s["counts"]]))
    return solutions, info


def split_allocation(allocation: dict, ordered_batches: list[dict], servings: int) -> dict[str, list[dict]]:
    """Split a daily whole-portion allocation into ``servings`` meals.

    Portion units, not grams, are distributed one unit at a time to the
    currently lightest meal.  Every meal receives at least one unit because
    the plan requires total portions >= servings.
    """
    meals: list[dict[str, int]] = [{} for _ in range(servings)]
    totals = [0] * servings
    for batch in ordered_batches:
        n = allocation.get(batch["batch_id"], 0)
        for _ in range(int(n)):
            idx = min(range(servings), key=lambda j: (totals[j], j))
            meals[idx][batch["batch_id"]] = meals[idx].get(batch["batch_id"], 0) + 1
            totals[idx] += 1
    assert all(t >= 1 for t in totals), "allocation must cover every meal"
    return {f"meal_{i + 1}": meals[i] for i in range(servings)}


def achievable_range(batches: list[dict], req: dict, macro: str) -> dict:
    """Min/max that can be reached for one macro under stock/portion limits.

    Independent per-macro DP over total portion count.  Used for explaining
    why a day could not be placed; it is not used to accept a plan.
    """
    cap = min(int(req["portion_max"]), sum(int(b["stock"]) for b in batches))
    low = max(int(req["portion_min"]), int(req["servings"]))
    if not batches:
        return {"min": None, "max": None, "possible_portions": [low, cap]}
    INF = float("inf")
    dp_min = [INF] * (cap + 1)
    dp_max = [-INF] * (cap + 1)
    dp_min[0] = 0.0
    dp_max[0] = 0.0
    for b in batches:
        val = _macro_value(b, macro)
        stock = min(int(b["stock"]), cap)
        new_min = [INF] * (cap + 1)
        new_max = [-INF] * (cap + 1)
        for used in range(cap + 1):
            if dp_min[used] == INF:
                continue
            for c in range(0, min(stock, cap - used) + 1):
                new_min[used + c] = min(new_min[used + c], dp_min[used] + c * val)
                new_max[used + c] = max(new_max[used + c], dp_max[used] + c * val)
        dp_min, dp_max = new_min, new_max
    lows = [dp_min[p] for p in range(low, cap + 1) if dp_min[p] != INF]
    highs = [dp_max[p] for p in range(low, cap + 1) if dp_max[p] != -INF]
    if not lows:
        return {"min": None, "max": None, "possible_portions": [low, cap]}
    return {"min": round(min(lows), 4), "max": round(max(highs), 4),
            "possible_portions": [low, cap]}


def build_constraints(excluded: list[dict], eligible: list[dict], req: dict,
                      info: dict, extra: dict | None = None) -> list[dict]:
    """Explain every way the day could not be fully placed.

    ``info['exhausted']`` says whether the search was complete.  A truncated
    search is reported as "not proven", never as an unsatisfiable constraint.
    """
    out: list[dict] = []
    for i in range(1, int(req["servings"]) + 1):
        out.append(
            {
                "meal": f"meal_{i}",
                "code": "meal_unplaced",
                "ref": "day",
                "message": "no whole-portion meal combination could be placed within the day limits",
                "details": {},
            }
        )
    if info.get("search_truncated"):
        out.append({
            "meal": "day",
            "code": "search_budget_exhausted",
            "ref": "search",
            "message": "the plan search hit its node budget without finding a feasible day; "
                       "infeasibility is not proven",
            "details": {"nodes": info.get("nodes"), "portion_low": info.get("portion_low"),
                        "portion_high": info.get("portion_high")},
        })
        return out
    if not eligible:
        out.append(
            {
                "meal": "day",
                "code": "no_eligible_batch",
                "ref": "batch",
                "message": "no ingredient batch is eligible for this pet",
                "details": {"excluded": excluded},
            }
        )
        return out
    stock_total = sum(int(b["stock"]) for b in eligible)
    low = int(info["portion_low"])
    if stock_total < low:
        out.append(
            {
                "meal": "day",
                "code": "portion_range_unreachable",
                "ref": "portions",
                "message": (
                    f"at most {stock_total} portions are available but at least "
                    f"{low} whole portions are required for the day"
                ),
                "details": {"available_portions": stock_total, "required_min": low},
            }
        )
        return out
    # Portions are reachable, so the blocker is a nutrient range.
    for macro in MACROS:
        rng = achievable_range(eligible, req, macro)
        lo_req, hi_req = float(req[f"{macro}_min"]), float(req[f"{macro}_max"])
        reach_lo, reach_hi = rng["min"], rng["max"]
        if reach_lo is None:
            continue
        if reach_hi < lo_req - EPS or reach_lo > hi_req + EPS:
            out.append(
                {
                    "meal": "day",
                    "code": "nutrient_range_unreachable",
                    "ref": macro,
                    "message": (
                        f"{macro} can reach {reach_lo} to {reach_hi} per day from eligible "
                        f"stock, outside the registered {lo_req} to {hi_req}"
                    ),
                    "details": {
                        "achievable_min": reach_lo,
                        "achievable_max": reach_hi,
                        "required_min": lo_req,
                        "required_max": hi_req,
                    },
                }
            )
    nutrient_explained = any(c["code"] == "nutrient_range_unreachable" for c in out)
    if not nutrient_explained:
        # The ranges are individually reachable but not simultaneously; still
        # report the search result explicitly rather than silently failing.
        out.append(
            {
                "meal": "day",
                "code": "joint_constraints_unreachable",
                "ref": "day",
                "message": (
                    "individual nutrient ranges are reachable but no single whole-portion "
                    "combination satisfies all daily ranges at once"
                ),
                "details": {m: achievable_range(eligible, req, m) for m in MACROS},
            }
        )
    return out


def adjust_requirement(req: dict, committed: dict | None, servings: int) -> dict:
    """Remaining daily requirement after meals already issued/eaten.

    ``committed`` holds actual totals for known feedings and full planned
    totals for meals whose state is unknown.  The upper bounds subtract both,
    so a replacement can never be planned as if an unknown meal were zero.
    """
    if committed is None:
        adjusted = dict(req)
        adjusted["servings"] = servings
        return adjusted
    adjusted = dict(req)
    committed_totals = committed.get("totals", {})
    committed_portions = int(committed.get("portions", 0))
    for m in MACROS:
        adjusted[f"{m}_min"] = max(0.0, float(req[f"{m}_min"]) - float(committed_totals.get(m, 0.0)))
        adjusted[f"{m}_max"] = float(req[f"{m}_max"]) - float(committed_totals.get(m, 0.0))
    adjusted["portion_min"] = max(0, int(req["portion_min"]) - committed_portions)
    adjusted["portion_max"] = int(req["portion_max"]) - committed_portions
    adjusted["servings"] = servings
    return adjusted


def plan_day(conn, pet: dict, req: dict, day: str, view: CatalogView,
             allergens: list[dict], *, policy: str = "strict",
             committed: dict | None = None, servings: int | None = None,
             meal_labels: list[str] | None = None) -> dict:
    """Plan one day.  ``committed`` holds nutrient totals already fixed for the
    day (actual for fed meals, full planned value for unknown ones)."""
    servings = int(servings if servings is not None else req["servings"])
    adjusted = adjust_requirement(req, committed, servings)
    over_max = [m for m in MACROS if adjusted[f"{m}_max"] < -EPS]
    eligible, excluded = eligible_batches(conn, view, allergens, policy=policy)
    base = {
        "pet_id": pet["pet_id"],
        "day": day,
        "servings": servings,
        "catalog_version_id": view.version_id,
        "eligible_batches": [
            {k: b[k] for k in ("batch_id", "food_name", "stock", "kcal", "protein", "fat", "calcium")}
            for b in eligible
        ],
        "excluded_batches": excluded,
        "committed": committed,
        "policy": policy,
    }
    if over_max:
        constraints = [{
            "meal": "day", "code": "daily_upper_limit_exceeded", "ref": over_max[0],
            "message": "meals already issued or eaten leave no room within the daily upper limit",
            "details": {"over_max": over_max,
                        "committed": committed.get("totals", {}) if committed else {},
                        "limits": {m: float(req[f"{m}_max"]) for m in MACROS}},
        }]
        base.update({"status": "blocked", "meals": {}, "constraints": constraints,
                     "score": None, "search": {"committed": True, "exhausted": True},
                     "remaining_requirement": {m: [adjusted[f"{m}_min"], adjusted[f"{m}_max"]]
                                               for m in MACROS}})
        return base
    allocations, info = enumerate_daily_allocations(eligible, adjusted)
    base["search"] = info
    base["remaining_requirement"] = {
        m: [adjusted[f"{m}_min"], adjusted[f"{m}_max"]] for m in MACROS
    }
    if not allocations:
        base.update({"status": "blocked", "meals": {},
                     "constraints": build_constraints(excluded, eligible, adjusted, info),
                     "score": None})
        return base
    best = allocations[0]
    allocation_map = {eligible[i]["batch_id"]: c for i, c in enumerate(best["counts"])}
    ordered = [eligible[i] for i, c in enumerate(best["counts"]) if c]
    meal_split = split_allocation(allocation_map, ordered, servings)
    by_id = {b["batch_id"]: b for b in eligible}
    labels = meal_labels or list(meal_split.keys())
    out_meals = {}
    for idx, (meal, counts) in enumerate(meal_split.items()):
        label = labels[idx] if idx < len(labels) else meal
        items = []
        for batch_id in sorted(counts):
            b = by_id[batch_id]
            n = counts[batch_id]
            items.append(
                {
                    "batch_id": batch_id,
                    "food_name": b["food_name"],
                    "portions": n,
                    "kcal": round(n * float(b["kcal"]), 3),
                    "protein": round(n * float(b["protein"]), 3),
                    "fat": round(n * float(b["fat"]), 3),
                    "calcium": round(n * float(b["calcium"]), 3),
                    "per_portion": {m: float(b[m]) for m in MACROS},
                }
            )
        out_meals[label] = {
            "items": items,
            "portions": sum(i["portions"] for i in items),
            "totals": {m: round(sum(i[m] for i in items), 3) for m in MACROS},
        }
    day_totals = {m: round(sum(out_meals[x]["totals"][m] for x in out_meals), 3)
                  for m in MACROS}
    base.update(
        {
            "status": "ok",
            "meals": out_meals,
            "constraints": [],
            "score": round(best["score"], 6),
            "planned_portion_total": best["portions"],
            "planned_totals": day_totals,
        }
    )
    return base


def find_replacement(conn, view: CatalogView, allergens: list[dict], req: dict, *,
                     target_portions: int, committed_totals: dict,
                     committed_portions: int | float = 0,
                     original_totals: dict | None = None,
                     policy: str = "strict", max_solutions: int = 2000) -> dict:
    """Find ONE whole-portion meal pack to replace a package that cannot ship.

    ``committed_totals`` counts the day's known actuals plus the full planned
    value of every meal whose state is unknown.  The substitute itself is
    included on top, so an unknown meal is never treated as zero and the day
    can never exceed any registered maximum through a replacement.
    """
    eligible, excluded = eligible_batches(conn, view, allergens, policy=policy)
    if not eligible:
        return {"ok": False, "reason": "no_eligible_batch", "excluded": excluded}
    # Portions already fixed for the day (actual or unknown-at-full-value) count
    # towards the daily portion maximum, so the substitute cannot inflate the
    # day's portion total beyond the registered range.
    cap = int(req["portion_max"]) - int(committed_portions or 0)
    if cap < 1:
        return {"ok": False, "reason": "daily_portion_limit", "excluded": excluded,
                "committed_portions": committed_portions,
                "portion_max": int(req["portion_max"])}
    hi = {m: float(req[f"{m}_max"]) - float(committed_totals.get(m, 0.0)) for m in MACROS}
    if any(hi[m] < -EPS for m in MACROS):
        return {"ok": False, "reason": "daily_upper_limit", "excluded": excluded,
                "committed": {m: round(committed_totals.get(m, 0.0), 3) for m in MACROS},
                "limits": {m: float(req[f"{m}_max"]) for m in MACROS},
                "headroom": {m: round(hi[m], 3) for m in MACROS}}
    target = original_totals or {}
    solutions = []

    def rec(i, portions, totals, counts):
        if len(solutions) >= max_solutions:
            return
        for m in MACROS:
            if totals[m] > hi[m] + EPS:
                return
        if i == len(eligible):
            if portions < 1:
                return
            deviation = sum(
                ((totals[m] - target.get(m, totals[m])) / max(hi[m], 1e-6)) ** 2
                for m in MACROS
            )
            solutions.append({"counts": list(counts), "portions": portions,
                              "totals": dict(totals),
                              "portion_deviation": abs(portions - target_portions),
                              "nutrient_deviation": deviation})
            return
        b = eligible[i]
        room = cap - portions
        for c in range(0, min(int(b["stock"]), room) + 1):
            counts[i] = c
            for m in MACROS:
                totals[m] += c * float(b[m])
            rec(i + 1, portions + c, totals, counts)
            for m in MACROS:
                totals[m] -= c * float(b[m])
            counts[i] = 0
            if len(solutions) >= max_solutions:
                break

    rec(0, 0, _zero_totals(), [0] * len(eligible))
    if not solutions:
        return {"ok": False, "reason": "daily_upper_limit", "excluded": excluded,
                "committed": {m: round(committed_totals.get(m, 0.0), 3) for m in MACROS},
                "limits": {m: float(req[f"{m}_max"]) for m in MACROS},
                "headroom": {m: round(hi[m], 3) for m in MACROS}}
    solutions.sort(key=lambda s: (s["portion_deviation"], round(s["nutrient_deviation"], 6),
                                  [c for c in s["counts"]]))
    chosen = solutions[0]
    by_id = {b["batch_id"]: b for b in eligible}
    items = [
        {"batch_id": eligible[i]["batch_id"], "food_name": eligible[i]["food_name"],
         "portions": c,
         "kcal": round(c * float(eligible[i]["kcal"]), 3),
         "protein": round(c * float(eligible[i]["protein"]), 3),
         "fat": round(c * float(eligible[i]["fat"]), 3),
         "calcium": round(c * float(eligible[i]["calcium"]), 3),
         "per_portion": {m: float(eligible[i][m]) for m in MACROS}}
        for i, c in enumerate(chosen["counts"]) if c
    ]
    return {
        "ok": True,
        "items": items,
        "portions": chosen["portions"],
        "totals": {m: round(chosen["totals"][m], 3) for m in MACROS},
        "excluded": excluded,
        "committed": {m: round(committed_totals.get(m, 0.0), 3) for m in MACROS},
        "headroom": {m: round(hi[m], 3) for m in MACROS},
    }
