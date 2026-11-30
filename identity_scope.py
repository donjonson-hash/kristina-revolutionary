"""Two-level brain scoping for the brain-core v1.5.x contract (Stage B).

Routing rule (PR 2):
- Resolved interactions route to a person scope ``person:{person_id}`` — the
  same identity key persistent memory uses (one person, one brain state; the
  «Крис/Иван» incident 2026-11-29).
- Interactive impulses from sessions without a resolved person (anonymous /
  guests) route to the shared ``person:anon`` scope — NOT to the soma — so
  anonymous flood is throttled by the v1.5.0 ``PersonEnergyBudget`` Leaky
  Bucket of the ``person:*`` family and cannot burn the somatic bus in
  bypass of the limiter.
- Sleep, REM/NREM and background organism ticks live in ``kristina:core``.

brain-core >= v1.5.0 reads these scope ids in homeostasis / subagent bus and
aliases person-scope energy to the soma. Its person detection is prefix-based
(``startswith("person:")``), so the ``person:anon`` scope gets its own
Leaky Bucket like any other person scope.
"""

from typing import Optional

SOMA_SCOPE = "kristina:core"
PERSON_PREFIX = "person:"
ANON_SCOPE = "person:anon"


def person_scope(person_id: int) -> str:
    """``person:{person_id}`` for a resolved person id."""
    if not isinstance(person_id, int) or isinstance(person_id, bool) or person_id <= 0:
        raise ValueError("person_id must be a positive integer")
    return f"{PERSON_PREFIX}{person_id}"


def is_person_scope(scope_id: str) -> bool:
    return isinstance(scope_id, str) and scope_id.startswith(PERSON_PREFIX)


def person_id_from_scope(scope_id: str) -> Optional[int]:
    """Numeric person id from a scope; ``person:anon`` (and garbage) -> None."""
    if not is_person_scope(scope_id):
        return None
    suffix = scope_id[len(PERSON_PREFIX):]
    if not suffix.isdigit():
        return None
    value = int(suffix)
    return value if value > 0 else None


def interaction_scope(session_id: str, memory=None) -> str:
    """Scope for one interactive turn.

    Resolves the session to its person (auto-registering the account exactly
    like persistent memory does) and returns ``person:{id}``. Sessions without
    a parseable identity get the shared ``person:anon`` bucket — the Leaky
    Bucket must see anonymous traffic too.
    """
    if memory is None:
        from persistent_memory import get_memory
        memory = get_memory()
    person_id = memory.resolve_person_id(session_id)
    if person_id is None:
        return ANON_SCOPE
    return person_scope(person_id)


def sleep_scope() -> str:
    """Sleep consolidation and global soma state are never person-scoped."""
    return SOMA_SCOPE
