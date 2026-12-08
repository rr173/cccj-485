"""Allergen and trace-gap decisions, shared by station and kitchen.

The same functions run in the central kitchen (planning) and in a care
station (offline pre-check) so that the two cannot disagree about a package
that was already released.
"""

from __future__ import annotations

import re

from .catalog import normalize_term

MACROS = ("kcal", "protein", "fat", "calcium")


def name_matches(corpus: list[str], allergen_name: str) -> bool:
    """Does an allergen name occur in a catalogue corpus?

    CJK terms are matched as substrings; Latin terms need token boundaries so
    that e.g. "beef" does not match "beet".
    """
    needle = normalize_term(allergen_name)
    if not needle:
        return False
    for item in corpus:
        if not item:
            continue
        hay = normalize_term(item)
        if needle in hay and not _is_latin_word(needle):
            return True
        if _is_latin_word(needle):
            if re.search(r"\b" + re.escape(needle) + r"\b", hay):
                return True
    return False


def _is_latin_word(value: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9 \-_']*", value))


def batch_allergen_check(assessment: dict, allergens: list[dict], *,
                         policy: str = "strict") -> dict:
    """Decide whether a batch may be used for a pet.

    ``assessment`` is a catalogue trace assessment (see CatalogView) for the
    batch's food name.  ``allergens`` are the pet's registered substances,
    each with a normalized name and optional substance id.

    A batch with a trace gap is never used when the gap could hide a
    registered allergen.  With policy ``strict`` (the default) any trace gap
    bars any pet with any registered allergen; with policy ``related`` only
    allergens known to belong to the product -- or an entirely unknown
    product -- bar the batch.
    """
    if policy not in ("strict", "related"):
        policy = "strict"
    matches = []
    sub_ids = {s["substance_id"] for s in assessment.get("substances", [])}
    corpus: list[str] = [assessment.get("food_name", "")]
    corpus.extend(assessment.get("label_names", []))
    for s in assessment.get("substances", []):
        corpus.append(s.get("substance_name", ""))
        corpus.append(s.get("via_term", ""))
    for a in allergens:
        if a.get("substance_id") and a["substance_id"] in sub_ids:
            matches.append({"allergen": a["name"], "reason": "substance_id"})
        elif name_matches(corpus, a.get("name", "")):
            matches.append({"allergen": a["name"], "reason": "catalogue_text"})
    trace_gap = bool(assessment.get("trace_gap"))
    gap_unknown_product = trace_gap and not assessment.get("label_ids")
    gap_related = False
    if trace_gap and allergens and not matches:
        if policy == "strict" or gap_unknown_product:
            gap_related = True
    blocked = bool(matches) or gap_related
    return {
        "ok": not blocked,
        "policy": policy,
        "matches": _dedupe(matches),
        "trace_gap": trace_gap,
        "gap_unknown_product": gap_unknown_product,
        "gap_related_block": gap_related,
        "gap_reasons": list(assessment.get("gap_reasons", [])),
        "blocked_by": (
            "allergen" if matches else ("trace_gap" if gap_related else None)
        ),
    }


def _dedupe(items: list[dict]) -> list[dict]:
    seen = set()
    out = []
    for item in items:
        key = (item.get("allergen"), item.get("reason"))
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def catalogue_text_for_label(view, label_id: str, label_name: str = "") -> list[str]:
    corpus = [label_name] if label_name else []
    for e in view.label_entries(label_id):
        corpus.append(e.get("label_name", ""))
        corpus.append(e.get("raw_term", ""))
        corpus.append(e.get("normalized_term", ""))
        corpus.append(e.get("substance_name", ""))
    return corpus


def new_version_allergy_hit(view, snapshot: dict, allergens: list[dict]) -> dict:
    """Check a package snapshot against a new catalogue version.

    Used by the correction impact run.  A package is affected when a new
    version maps any label it used to a registered allergen -- or, with a
    trace gap, to a gap that could hide one.
    """
    sub_ids = set()
    corpora: list[str] = []
    label_names: list[str] = []
    food_names: list[str] = []
    for batch in snapshot.get("batches", []):
        food_names.append(batch.get("food_name", ""))
        for lid in batch.get("label_ids", []):
            for e in view.label_entries(lid):
                sub_ids.add(e["substance_id"])
                corpora.extend([e.get("raw_term", ""), e.get("normalized_term", ""),
                                e.get("substance_name", ""), e.get("label_name", "")])
            label_names.append(view.labels.get(lid, lid))
    for label in snapshot.get("labels", []):
        lid = label.get("label_id")
        if not lid:
            continue
        # The snapshot's label_id was taken from the *old* version.  In the
        # new version a label name may be shared with a different label row
        # (a correction), so resolve by the label's name first and only fall
        # back to the id.
        lname = label.get("label_name", "")
        new_lids = view.labels_for_term(lname) if lname else set()
        if not new_lids:
            new_lids = {lid}
        for new_lid in new_lids:
            for e in view.label_entries(new_lid):
                sub_ids.add(e["substance_id"])
                corpora.extend([e.get("raw_term", ""), e.get("normalized_term", ""),
                                e.get("substance_name", ""), e.get("label_name", "")])
        label_names.append(label.get("label_name", ""))
        corpora.extend(label.get("aliases", []))
        corpora.extend(food_names)
    # Labels that the old snapshot did not know at all may now be resolvable
    # by food name under the new version.
    for food in food_names:
        for lid in view.labels_for_term(food):
            for e in view.label_entries(lid):
                sub_ids.add(e["substance_id"])
                corpora.extend([e.get("raw_term", ""), e.get("normalized_term", ""),
                                e.get("substance_name", "")])
            label_names.append(view.labels.get(lid, lid))
    hits = []
    for a in allergens:
        if a.get("substance_id") and a["substance_id"] in sub_ids:
            hits.append({"allergen": a["name"], "reason": "new_catalogue_substance"})
        elif name_matches(corpora + label_names + food_names, a.get("name", "")):
            hits.append({"allergen": a["name"], "reason": "new_catalogue_text"})
        else:
            # Re-resolve the batch's own food name under the new version.
            # This is how a newly-added alias (e.g. "beef stew" on TunaCan)
            # is discovered even though the old snapshot knew only TunaCan.
            found_alias = False
            for food in food_names:
                for lid in view.labels_for_term(food):
                    for e in view.label_entries(lid):
                        if not found_alias and (
                                (a.get("substance_id") and a["substance_id"] == e["substance_id"])
                                or name_matches([e.get("substance_name", ""),
                                                 e.get("raw_term", ""),
                                                 e.get("normalized_term", "")],
                                                a.get("name", ""))):
                            hits.append({"allergen": a["name"],
                                         "reason": "new_catalogue_alias",
                                         "via_label": view.labels.get(lid, lid)})
                            found_alias = True
                            break
                    if found_alias:
                        break
    # New gaps on labels this package used are also a hazard for allergy pets.
    gap_hit = False
    gap_labels = []
    for batch in snapshot.get("batches", []):
        for lid in batch.get("label_ids", []):
            if lid in view.gaps:
                gap_hit = True
                gap_labels.append(view.labels.get(lid, lid))
    for label in snapshot.get("labels", []):
        lid = label.get("label_id")
        if lid and lid in view.gaps:
            gap_hit = True
            gap_labels.append(view.labels.get(lid, lid))
    for food in food_names:
        for lid in view.labels_for_term(food):
            if lid in view.gaps:
                gap_hit = True
                gap_labels.append(view.labels.get(lid, lid))
    affected = bool(hits) or (gap_hit and bool(allergens))
    return {
        "affected": affected,
        "hits": _dedupe(hits),
        "new_gap_labels": sorted(set(gap_labels)),
        "new_gap_related": bool(gap_hit and allergens),
    }


def snapshot_allergy_check(snapshot: dict) -> dict:
    """Re-evaluate a released package's snapshot with the shared checker."""
    allergens = snapshot.get("pet", {}).get("allergens", [])
    results = []
    for batch in snapshot.get("batches", []):
        assessment = {
            "food_name": batch.get("food_name", ""),
            "label_ids": batch.get("label_ids", []),
            "label_names": batch.get("label_names", []),
            "substances": batch.get("substances", []),
            "trace_gap": batch.get("trace_gap", False),
            "gap_reasons": batch.get("gap_reasons", []),
        }
        check = batch_allergen_check(
            assessment, allergens, policy=snapshot.get("trace_gap_policy", "strict")
        )
        results.append({"batch_id": batch.get("batch_id"), **check})
    return {
        "ok": all(r["ok"] for r in results),
        "batches": results,
    }
