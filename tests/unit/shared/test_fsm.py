import itertools

import pytest
from hypothesis import given
from hypothesis import strategies as st

from argus.shared import fsm
from argus.shared.models import Outcome, State

ALL_STATES = list(State)
ALL_OUTCOMES = list(Outcome)


def test_exactly_seven_states() -> None:
    assert len(ALL_STATES) == 7


def test_happy_path_is_legal() -> None:
    path = [
        State.detected,
        State.triaged,
        State.diagnosing,
        State.proposed,
        State.remediating,
        State.verifying,
    ]
    for a, b in itertools.pairwise(path):
        fsm.assert_transition(a, b)
    fsm.assert_transition(State.verifying, State.closed, Outcome.resolved)


@pytest.mark.parametrize(
    ("from_state", "to_state"),
    [
        (State.detected, State.diagnosing),
        (State.detected, State.proposed),
        (State.triaged, State.proposed),
        (State.diagnosing, State.remediating),
        (State.proposed, State.verifying),
        (State.remediating, State.proposed),
        (State.verifying, State.remediating),
        (State.closed, State.detected),
        (State.closed, State.closed),
        (State.diagnosing, State.diagnosing),
    ],
)
def test_illegal_transitions_rejected(from_state: State, to_state: State) -> None:
    assert not fsm.can_transition(from_state, to_state)
    with pytest.raises(fsm.IllegalTransitionError):
        fsm.assert_transition(from_state, to_state, Outcome.escalated if to_state is State.closed else None)


def test_close_requires_outcome() -> None:
    assert not fsm.can_transition(State.verifying, State.closed)
    assert fsm.can_transition(State.verifying, State.closed, Outcome.resolved)


def test_non_close_rejects_outcome() -> None:
    assert not fsm.can_transition(State.detected, State.triaged, Outcome.resolved)


@pytest.mark.parametrize(
    ("state", "outcome", "legal"),
    [
        (State.diagnosing, Outcome.false_positive, True),
        (State.diagnosing, Outcome.resolved, False),
        (State.proposed, Outcome.escalated, True),
        (State.proposed, Outcome.resolved, False),
        (State.verifying, Outcome.rolled_back, True),
        (State.remediating, Outcome.rolled_back, True),
        (State.detected, Outcome.false_positive, False),
    ],
)
def test_outcomes_per_state(state: State, outcome: Outcome, legal: bool) -> None:
    assert fsm.can_transition(state, State.closed, outcome) is legal


def test_every_non_terminal_state_has_timeout_and_timeout_action() -> None:
    for state in ALL_STATES:
        if state is State.closed:
            assert fsm.timeout_for(state) is None
            assert fsm.on_timeout(state) is None
            continue
        assert fsm.timeout_for(state) == fsm.TIMEOUT_SEC[state]
        action = fsm.on_timeout(state)
        assert action is not None
        assert action.to_state is State.closed
        assert fsm.can_transition(state, State.closed, action.outcome)


def test_human_timeout_only_applies_to_proposed() -> None:
    assert fsm.timeout_for(State.proposed, needs_human=True, human_timeout_sec=600) == 600
    assert fsm.timeout_for(State.diagnosing, needs_human=True) == fsm.TIMEOUT_SEC[State.diagnosing]


def test_owner_table_covers_every_state() -> None:
    assert set(fsm.OWNER) == set(ALL_STATES)


@given(st.sampled_from(ALL_STATES), st.sampled_from(ALL_STATES), st.sampled_from([*ALL_OUTCOMES, None]))
def test_can_transition_matches_assert(a: State, b: State, outcome: Outcome | None) -> None:
    if fsm.can_transition(a, b, outcome):
        fsm.assert_transition(a, b, outcome)
    else:
        with pytest.raises(fsm.IllegalTransitionError):
            fsm.assert_transition(a, b, outcome)


@given(st.lists(st.sampled_from(ALL_STATES), min_size=1, max_size=20))
def test_random_walks_never_leave_closed(states: list[State]) -> None:
    current = State.detected
    for nxt in states:
        outcome = Outcome.escalated if nxt is State.closed else None
        if fsm.can_transition(current, nxt, outcome):
            current = nxt
        if current is State.closed:
            assert not any(fsm.can_transition(State.closed, s, o) for s in ALL_STATES for o in [*ALL_OUTCOMES, None])
