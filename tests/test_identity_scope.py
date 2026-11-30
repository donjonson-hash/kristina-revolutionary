"""Two-level brain scoping contract (PR 2, Stage B)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from identity_scope import (  # noqa: E402
    ANON_SCOPE,
    SOMA_SCOPE,
    interaction_scope,
    is_person_scope,
    person_id_from_scope,
    person_scope,
    sleep_scope,
)


class StubMemory:
    def __init__(self, person_id):
        self.person_id = person_id
        self.seen = []

    def resolve_person_id(self, session_id):
        self.seen.append(session_id)
        return self.person_id


def test_person_scope_format():
    assert person_scope(7) == "person:7"
    for bad in (0, -1, True, "7", 7.0):
        try:
            person_scope(bad)
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for {bad!r}")


def test_soma_scope_constant():
    assert SOMA_SCOPE == "kristina:core"
    assert sleep_scope() == "kristina:core"


def test_resolved_interaction_routes_to_person():
    memory = StubMemory(42)
    scope = interaction_scope('["telegram", "1", "9"]', memory)
    assert scope == "person:42"
    assert is_person_scope(scope)


def test_anonymous_interaction_routes_to_shared_person_bucket():
    # инвариант ревью: аноним НЕ в kristina:core, а в person:anon —
    # чтобы флуд попадал под Leaky Bucket семейства person:*
    memory = StubMemory(None)
    scope = interaction_scope("garbage-session", memory)
    assert scope == ANON_SCOPE == "person:anon"
    assert is_person_scope(scope)
    assert scope != SOMA_SCOPE


def test_anon_scope_has_no_numeric_person():
    assert person_id_from_scope(ANON_SCOPE) is None
    assert person_id_from_scope("person:3") == 3
    assert person_id_from_scope("person:0") is None
    assert person_id_from_scope("person:x9") is None
    assert person_id_from_scope("kristina:core") is None
    assert person_id_from_scope("default") is None
