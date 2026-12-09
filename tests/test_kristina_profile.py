"""Kristina's profile is owned by the bot and must not drift from what she runs on today."""

from __future__ import annotations

import dataclasses
import inspect

import pytest

import brain_adapter
import live_synaptic_bridge
import self_learning
from kristina_profile import KRISTINA_PROFILE


def test_equals_the_core_profile_she_runs_on_until_the_upgrade() -> None:
    core = pytest.importorskip("kristina_brain.profile")
    if not hasattr(core, "DEFAULT_KRISTINA_PROFILE"):
        pytest.skip("brain-core >= 1.9.0 no longer ships Kristina's profile")
    assert KRISTINA_PROFILE == core.DEFAULT_KRISTINA_PROFILE


def test_engine_profile_is_built_from_the_bots_own_profile() -> None:
    engine_profile = brain_adapter.kristina_engine_profile()
    assert engine_profile.persona_id == "kristina"
    assert engine_profile.traits == KRISTINA_PROFILE.traits
    assert engine_profile.persona_system_prompt == KRISTINA_PROFILE.persona_system_prompt
    assert dataclasses.replace(engine_profile, **{
        f: getattr(KRISTINA_PROFILE, f) for f in (
            "night_hours", "counterparty_night_hours", "proactive_threshold", "proactive_cooldown_seconds",
            "enable_slow_modes_in_decisions", "adaptive_learning", "neural_gates_in_decisions",
            "homeostasis_in_decisions",
        )
    }) == KRISTINA_PROFILE


@pytest.mark.parametrize("module", [self_learning, live_synaptic_bridge])
def test_no_engine_falls_back_to_the_core_default_profile(module: object) -> None:
    src = inspect.getsource(module)  # type: ignore[arg-type]
    assert "BrainEngine(store)" not in src
    assert "DEFAULT_KRISTINA_PROFILE" not in inspect.getsource(brain_adapter)
