"""Small shared helpers: errors, ids, date/time, canonical JSON hashing."""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import date, datetime, timedelta, timezone

UTC = timezone.utc


class PetMealError(Exception):
    """Base error.  ``code`` is stable and safe to show to operators."""

    code = "petmeal_error"
    status = 400

    def __init__(self, message: str, *, details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def payload(self) -> dict:
        return {"error": self.code, "message": self.message, "details": self.details}


class NotFound(PetMealError):
    code = "not_found"
    status = 404


class Conflict(PetMealError):
    code = "conflict"
    status = 409


class ValidationError(PetMealError):
    code = "validation"
    status = 422


class InsufficientStock(PetMealError):
    code = "insufficient_stock"
    status = 409


class UnknownMeal(PetMealError):
    """Raised when a caller would have us treat an unknown meal as zero."""

    code = "unknown_meal_state"
    status = 409


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def parse_day(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"invalid date {value!r}, expected YYYY-MM-DD") from exc


def day_range(start: str, end: str) -> list[str]:
    a, b = parse_day(start), parse_day(end)
    if b < a:
        raise ValidationError("end_date must not be before start_date")
    if (b - a).days > 366:
        raise ValidationError("date range is too large (maximum 366 days)")
    days = []
    d = a
    while d <= b:
        days.append(d.isoformat())
        d += timedelta(days=1)
    return days


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


def canonical_json(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(obj) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def jdump(obj) -> str:
    """JSON stored in SQLite: canonical so old rows stay byte-comparable."""
    return canonical_json(obj)
