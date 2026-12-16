"""
Shared helpers for the ACR -> AMR migration scripts.

Azure environment generation from a subscription NAME (case-insensitive):
    starts with "az3-"  -> AZ3.0
    starts with "fws-"  -> AZ2.0
    anything else       -> AZ1.0
A subscription whose name we can't see (no access) -> UNKNOWN.
"""
from __future__ import annotations

AZ3, AZ2, AZ1, UNKNOWN = "AZ3.0", "AZ2.0", "AZ1.0", "UNKNOWN"
AZ_ORDER = [AZ1, AZ2, AZ3, UNKNOWN]          # display order in joined lists

PREFIX_RULES = [("az3-", AZ3), ("fws-", AZ2)]


def az_type(subscription_name) -> str:
    """AZ generation for a subscription name; UNKNOWN when the name is missing."""
    if subscription_name is None:
        return UNKNOWN
    name = str(subscription_name).strip().lower()
    if not name or name == "nan":
        return UNKNOWN
    for prefix, kind in PREFIX_RULES:
        if name.startswith(prefix):
            return kind
    # a bare subscription id (GUID) means we couldn't read its name
    if len(name) == 36 and name.count("-") == 4:
        return UNKNOWN
    return AZ1


def join_types(types) -> str:
    """Distinct AZ types in a stable order, e.g. 'AZ1.0;AZ2.0'."""
    found = {t for t in types if t}
    return ";".join(t for t in AZ_ORDER if t in found)


def split_types(value) -> set[str]:
    """'AZ1.0;AZ2.0' -> {'AZ1.0', 'AZ2.0'} (tolerates blanks, NaN, any case)."""
    if value is None:
        return set()
    text = str(value).strip()
    if not text or text.lower() == "nan":
        return set()
    return {t.strip().upper() for t in text.split(";") if t.strip()}


def split_list(value) -> list[str]:
    """'a; b;c' -> ['a', 'b', 'c'] (keeps position, '' for empty slots)."""
    if value is None:
        return []
    text = str(value)
    if not text.strip() or text.strip().lower() == "nan":
        return []
    return [p.strip() for p in text.split(";")]
