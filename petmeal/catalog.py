"""Supply catalogue: alias resolution, trace gaps, immutable versions.

The catalogue never decides which pets may eat a batch; it turns label
aliases into substances.  Safety decisions live in safety.py, and references
the exact catalogue version frozen when the menu was planned.
"""

from __future__ import annotations

import re
import unicodedata

from .errors import NotFound, ValidationError, digest, new_id, utc_now


def normalize_term(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("catalogue terms must be non-empty strings")
    text = unicodedata.normalize("NFKC", value).casefold().strip()
    return re.sub(r"\s+", " ", text)


def _require_text(obj: dict, field: str) -> str:
    if not isinstance(obj, dict):
        raise ValidationError("each catalogue observation must be an object")
    value = obj.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"catalogue observation is missing {field}", details={"field": field})
    return value


class Catalog:
    def __init__(self, db):
        self.db = db

    # --------------------------------------------------------------- lookups
    def label_by_name(self, name: str, conn=None) -> str | None:
        c = conn or self.db.conn
        row = c.execute(
            "SELECT label_id FROM product_label WHERE normalized_name=?", (normalize_term(name),)
        ).fetchone()
        return row["label_id"] if row else None

    def _labels_using_term(self, normalized: str, conn=None) -> list[str]:
        """Labels that own an active observation for this term (or term==name)."""
        c = conn or self.db.conn
        rows = c.execute(
            "SELECT DISTINCT label_id FROM catalog_observation "
            "WHERE normalized_term=? AND active=1 AND label_id IS NOT NULL",
            (normalized,),
        ).fetchall()
        ids = {r["label_id"] for r in rows}
        row = c.execute(
            "SELECT label_id FROM product_label WHERE normalized_name=?", (normalized,)
        ).fetchone()
        if row:
            ids.add(row["label_id"])
        return sorted(ids)

    def current_view(self, version_id: str | None = None):
        if version_id is None:
            head = self.db.one("SELECT version_id FROM catalog_version ORDER BY seq DESC LIMIT 1")
            if head is None:
                return CatalogView("unfrozen", [], {}, {})
            version_id = head["version_id"]
        row = self.db.one("SELECT * FROM catalog_version WHERE version_id=?", (version_id,))
        if row is None:
            raise NotFound(f"catalogue version {version_id} not found")
        entries = [dict(r) for r in self.db.all(
            "SELECT e.label_id, l.name AS label_name, l.normalized_name, e.raw_term, "
            "e.normalized_term, e.substance_id, s.name AS substance_name, s.kind "
            "FROM catalog_version_entry e JOIN product_label l ON l.label_id=e.label_id "
            "JOIN substance s ON s.substance_id=e.substance_id "
            "WHERE e.version_id=? ORDER BY e.entry_id",
            (version_id,),
        )]
        gaps = {r["label_id"]: r["reason"] for r in self.db.all(
            "SELECT label_id, reason FROM catalog_version_gap WHERE version_id=?", (version_id,)
        )}
        labels = {r["label_id"]: r["name"] for r in self.db.all(
            "SELECT label_id, name FROM product_label"
        )}
        return CatalogView(version_id, entries, gaps, labels)

    def label_view(self, label_id: str) -> dict:
        label = self.db.one("SELECT * FROM product_label WHERE label_id=?", (label_id,))
        if label is None:
            raise NotFound(f"label {label_id} not found")
        obs = [dict(r) for r in self.db.all(
            "SELECT obs_id, product_name, alias_term, normalized_term, substance_name, "
            "substance_id, resolution, source_name, source_ref, received_at, active, note, import_id "
            "FROM catalog_observation WHERE label_id=? ORDER BY received_at, obs_id",
            (label_id,),
        )]
        gap = self.db.one("SELECT * FROM supply_gap WHERE label_id=?", (label_id,))
        return {**dict(label), "observations": obs, "gap": dict(gap) if gap else None}

    def labels(self) -> list[dict]:
        rows = self.db.all(
            "SELECT l.label_id, l.name, l.normalized_name, g.reason AS gap_reason, g.created_at AS gap_since, "
            "(SELECT COUNT(*) FROM catalog_observation o WHERE o.label_id=l.label_id AND o.active=1) AS active_aliases "
            "FROM product_label l LEFT JOIN supply_gap g ON g.label_id=l.label_id ORDER BY l.normalized_name"
        )
        return [dict(r) for r in rows]

    def observations(self) -> list[dict]:
        rows = self.db.all(
            "SELECT obs_id, product_name, alias_term, substance_name, substance_id, resolution, "
            "active, received_at, label_id FROM catalog_observation ORDER BY received_at DESC"
        )
        return [dict(r) for r in rows]

    # -------------------------------------------------------------- ingestion
    def import_observations(self, observations: list[dict], *, source_file=None,
                            source_sha=None, import_id=None, note=None) -> dict:
        if not isinstance(observations, list) or not observations:
            raise ValidationError("observations must be a non-empty list")
        prepared = []
        for obs in observations:
            product_name = _require_text(obs, "product_name")
            alias_term = _require_text(obs, "alias_term")
            substance_name = _require_text(obs, "substance_name")
            kind = obs.get("substance_kind", "ingredient")
            if kind not in ("ingredient", "additive", "other"):
                raise ValidationError("substance_kind must be ingredient, additive or other")
            prepared.append(
                {
                    "product_name": product_name.strip(),
                    "alias_term": alias_term.strip(),
                    "normalized_term": normalize_term(alias_term),
                    "substance_name": substance_name.strip(),
                    "normalized_substance": normalize_term(substance_name),
                    "substance_kind": kind,
                    "source_name": obs.get("source_name"),
                    "source_ref": obs.get("source_ref"),
                    "note": obs.get("note"),
                }
            )
        prepared_digests = [
            digest([p["product_name"].casefold(), p["normalized_term"], p["normalized_substance"],
                    p["substance_kind"], p["source_name"]])
            for p in prepared
        ]
        import_id = import_id or new_id("imp")
        now = utc_now()
        new_count = 0
        with self.db.tx() as t:
            for p, obs_digest in zip(prepared, prepared_digests):
                product_norm = normalize_term(p["product_name"])
                label = t.execute(
                    "SELECT label_id FROM product_label WHERE normalized_name=?", (product_norm,)
                ).fetchone()
                if label is None:
                    label_id = new_id("lbl")
                    t.execute(
                        "INSERT INTO product_label(label_id, name, normalized_name) VALUES (?,?,?)",
                        (label_id, p["product_name"], product_norm),
                    )
                else:
                    label_id = label["label_id"]
                sub = t.execute(
                    "SELECT substance_id, name FROM substance WHERE name=?", (p["normalized_substance"],)
                ).fetchone()
                if sub is None:
                    substance_id = new_id("sub")
                    t.execute(
                        "INSERT INTO substance(substance_id, name, kind) VALUES (?,?,?)",
                        (substance_id, p["normalized_substance"], p["substance_kind"]),
                    )
                else:
                    substance_id = sub["substance_id"]
                prior = t.execute(
                    "SELECT label_id FROM catalog_observation WHERE digest=?", (obs_digest,)
                ).fetchone()
                if prior is not None:
                    if prior["label_id"] is None:
                        t.execute(
                            "UPDATE catalog_observation SET label_id=? WHERE digest=?",
                            (label_id, obs_digest),
                        )
                    continue
                new_count += 1
                # Is the term already used by another label?  Then it is a
                # catalogue-wide alias, not merely product-scoped.
                others = t.execute(
                    "SELECT DISTINCT label_id FROM catalog_observation "
                    "WHERE normalized_term=? AND active=1 AND label_id IS NOT NULL AND label_id<>?",
                    (p["normalized_term"], label_id),
                ).fetchall()
                resolution = "shared_alias" if others else "product_scope"
                t.execute(
                    "INSERT INTO catalog_observation(obs_id, digest, source_name, source_ref, "
                    "product_name, alias_term, normalized_term, raw_term, substance_name, "
                    "substance_kind, note, received_at, import_id, label_id, substance_id, "
                    "resolution, active) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
                    (
                        new_id("obs"), obs_digest, p["source_name"], p["source_ref"],
                        p["product_name"], p["alias_term"], p["normalized_term"],
                        p["alias_term"], p["substance_name"], p["substance_kind"], p["note"], now,
                        import_id, label_id, substance_id, resolution,
                    ),
                )
            # Terms shared across labels: every label that uses a term shares
            # the same substance identity for lookup purposes.  A disagreement
            # is a catalogue conflict the operator must resolve.
            conflicts = t.execute(
                "SELECT normalized_term, COUNT(DISTINCT substance_name) AS n FROM catalog_observation "
                "WHERE active=1 GROUP BY normalized_term HAVING n > 1"
            ).fetchall()
            if conflicts:
                raise ValidationError(
                    "the same alias term is mapped to different substances",
                    details={"terms": [c["normalized_term"] for c in conflicts]},
                )
            t.execute(
                "INSERT OR IGNORE INTO catalog_import(import_id, imported_at, source_file, source_sha, "
                "observation_count, new_observations) VALUES (?,?,?,?,?,?)",
                (import_id, now, source_file, source_sha, len(prepared), new_count),
            )
        return {"import_id": import_id, "received": len(prepared),
                "new_observations": new_count, "duplicates": len(prepared) - new_count}

    def withdraw_term(self, alias_term: str, *, reason: str) -> dict:
        """Deactivate every active observation for a term (correction input)."""
        norm = normalize_term(alias_term)
        with self.db.tx() as t:
            cur = t.execute(
                "UPDATE catalog_observation SET active=0, note=COALESCE(note,'') || ? "
                "WHERE normalized_term=? AND active=1",
                (f" [withdrawn: {reason}]", norm),
            )
        if cur.rowcount == 0:
            raise NotFound(f"no active alias {alias_term!r}")
        return {"withdrawn": cur.rowcount, "alias_term": alias_term, "reason": reason}

    def set_gap(self, label_id: str, *, reason: str | None) -> dict:
        """Add or clear a trace gap, then freeze it as a new catalogue version.

        Gaps are part of the versioned catalogue, so a gap only takes effect
        once it is frozen; existing packages keep the version they were
        planned under and are inspected by the correction impact run.
        """
        with self.db.tx() as t:
            label = t.execute("SELECT label_id FROM product_label WHERE label_id=?", (label_id,)).fetchone()
            if label is None:
                raise NotFound(f"label {label_id} not found")
            if reason is None:
                t.execute("DELETE FROM supply_gap WHERE label_id=?", (label_id,))
            else:
                t.execute(
                    "INSERT INTO supply_gap(label_id, reason, created_at) VALUES (?,?,?) "
                    "ON CONFLICT(label_id) DO UPDATE SET reason=excluded.reason",
                    (label_id, reason, utc_now()),
                )
        version = self.freeze_version(
            note=f"trace gap {'set' if reason else 'cleared'}: {label_id}")
        return {"label_id": label_id, "gap": reason, "catalog_version_id": version["version_id"]}

    # --------------------------------------------------------------- versions
    def freeze_version(self, *, source_file=None, source_sha=None, note=None) -> dict:
        """Snapshot the working alias table as a new immutable version.

        One entry per (label, alias term); the most recent active observation
        wins.  Label names are not entries: a lookup for a product name also
        matches the label itself.
        """
        now = utc_now()
        with self.db.tx() as t:
            rows = t.execute(
                "SELECT o.label_id, o.raw_term, o.normalized_term, o.substance_id "
                "FROM catalog_observation o WHERE o.active=1 AND o.substance_id IS NOT NULL "
                "AND o.label_id IS NOT NULL ORDER BY o.received_at DESC, o.obs_id DESC"
            ).fetchall()
            chosen: dict[tuple[str, str], dict] = {}
            for r in rows:
                key = (r["label_id"], r["normalized_term"])
                chosen.setdefault(key, dict(r))
            entries = [
                {"label_id": k[0], "raw_term": v["raw_term"], "normalized_term": k[1],
                 "substance_id": v["substance_id"]}
                for k, v in sorted(chosen.items())
            ]
            gaps = [dict(g) for g in t.execute(
                "SELECT label_id, reason FROM supply_gap ORDER BY label_id"
            ).fetchall()]
            content_digest = digest({
                "entries": sorted(
                    [[e["label_id"], e["normalized_term"], e["substance_id"]] for e in entries]
                ),
                "gaps": [[g["label_id"], g["reason"]] for g in gaps],
            })
            head = t.execute("SELECT seq FROM catalog_version ORDER BY seq DESC LIMIT 1").fetchone()
            seq = (head["seq"] + 1) if head else 1
            version_id = f"cv_{seq:06d}"
            t.execute(
                "INSERT INTO catalog_version(version_id, seq, created_at, content_digest, "
                "source_file, source_sha, note) VALUES (?,?,?,?,?,?,?)",
                (version_id, seq, now, content_digest, source_file, source_sha, note),
            )
            for idx, e in enumerate(entries, start=1):
                t.execute(
                    "INSERT INTO catalog_version_entry(version_id, entry_id, label_id, raw_term, "
                    "normalized_term, substance_id) VALUES (?,?,?,?,?,?)",
                    (version_id, idx, e["label_id"], e["raw_term"], e["normalized_term"], e["substance_id"]),
                )
            for g in gaps:
                t.execute(
                    "INSERT INTO catalog_version_gap(version_id, label_id, reason) VALUES (?,?,?)",
                    (version_id, g["label_id"], g["reason"]),
                )
        return self.get_version(version_id)

    def get_version(self, version_id: str) -> dict:
        row = self.db.one("SELECT * FROM catalog_version WHERE version_id=?", (version_id,))
        if row is None:
            raise NotFound(f"catalogue version {version_id} not found")
        entries = [dict(r) for r in self.db.all(
            "SELECT e.entry_id, e.label_id, l.name AS label_name, e.raw_term, e.normalized_term, "
            "e.substance_id, s.name AS substance_name, s.kind "
            "FROM catalog_version_entry e JOIN product_label l ON l.label_id=e.label_id "
            "JOIN substance s ON s.substance_id=e.substance_id "
            "WHERE e.version_id=? ORDER BY e.entry_id", (version_id,)
        )]
        gaps = [dict(r) for r in self.db.all(
            "SELECT g.label_id, l.name AS label_name, g.reason FROM catalog_version_gap g "
            "JOIN product_label l ON l.label_id=g.label_id WHERE g.version_id=? ORDER BY g.label_id",
            (version_id,)
        )]
        return {**dict(row), "entries": entries, "gaps": gaps}

    def versions(self) -> list[dict]:
        rows = self.db.all(
            "SELECT v.version_id, v.seq, v.created_at, v.content_digest, v.source_file, v.note, "
            "(SELECT COUNT(*) FROM catalog_version_entry e WHERE e.version_id=v.version_id) AS entries "
            "FROM catalog_version v ORDER BY v.seq DESC"
        )
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ import flow
    def latest_import(self) -> dict:
        row = self.db.one("SELECT * FROM catalog_import ORDER BY imported_at DESC, rowid DESC")
        if row is None:
            raise NotFound("no catalogue import exists")
        return dict(row)

    def publish_latest_import(self, *, note=None) -> dict:
        """Freeze the alias table and mark the latest import as applied.

        A new version is always produced so packages that reference the old
        version stay auditable after a correction.
        """
        imp = self.latest_import()
        if imp.get("action") is not None:
            raise ValidationError("the latest import has already been published",
                                  details={"import_id": imp["import_id"], "action": imp["action"]})
        version = self.freeze_version(source_file=imp["source_file"],
                                      source_sha=imp["source_sha"], note=note)
        with self.db.tx() as t:
            t.execute(
                "UPDATE catalog_import SET resulting_version_id=?, action='correction', "
                "note=COALESCE(?, note) WHERE import_id=?",
                (version["version_id"], note, imp["import_id"]),
            )
        return {"import": {**imp, "resulting_version_id": version["version_id"], "action": "correction"},
                "version": version}

    def imports(self) -> list[dict]:
        return [dict(r) for r in self.db.all(
            "SELECT * FROM catalog_import ORDER BY imported_at DESC, rowid DESC"
        )]


class CatalogView:
    """Immutable alias table for one version, safe to snapshot into a package."""

    def __init__(self, version_id: str, entries: list[dict], gaps: dict, labels: dict):
        self.version_id = version_id
        self.entries = entries
        self.gaps = gaps
        self.labels = labels
        self.by_label: dict[str, list[dict]] = {}
        for e in entries:
            self.by_label.setdefault(e["label_id"], []).append(e)
        self.by_term: dict[str, list[dict]] = {}
        for e in entries:
            self.by_term.setdefault(e["normalized_term"], []).append(e)

    def labels_for_term(self, term: str) -> set[str]:
        """Labels whose name or an alias equals the term."""
        norm = normalize_term(term)
        found = {e["label_id"] for e in self.by_term.get(norm, [])}
        for lid, name in self.labels.items():
            if normalize_term(name) == norm:
                found.add(lid)
        return found

    def trace_assessment(self, food_name: str) -> dict:
        """What the version knows about a batch's food name."""
        norm = normalize_term(food_name)
        label_ids = self.labels_for_term(norm)
        entries: list[dict] = []
        seen_terms = set()
        for lid in label_ids:
            for e in self.by_label.get(lid, []):
                if e["normalized_term"] in seen_terms:
                    continue
                seen_terms.add(e["normalized_term"])
                entries.append(e)
        gaps = {lid: self.gaps[lid] for lid in label_ids if lid in self.gaps}
        trace_gap = bool(gaps) or not label_ids
        gap_label_names = [self.labels.get(lid, lid) for lid in gaps]
        return {
            "food_name": food_name,
            "label_ids": sorted(label_ids),
            "label_names": [self.labels.get(lid, lid) for lid in sorted(label_ids)],
            "substances": [
                {"substance_id": e["substance_id"], "substance_name": e["substance_name"],
                 "kind": e["kind"], "via_term": e["normalized_term"]}
                for e in entries
            ],
            "trace_gap": trace_gap,
            "gap_labels": gap_label_names,
            "gap_reasons": list(gaps.values()),
        }

    def label_entries(self, label_id: str) -> list[dict]:
        return self.by_label.get(label_id, [])

    def substances_for_label(self, label_id: str) -> list[dict]:
        return [
            {"substance_id": e["substance_id"], "substance_name": e["substance_name"],
             "kind": e["kind"], "via_term": e["normalized_term"]}
            for e in self.by_label.get(label_id, [])
        ]
