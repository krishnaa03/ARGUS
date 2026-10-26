from dataclasses import dataclass

from argus.shared.models import Outcome, State

OWNER: dict[State, str] = {
    State.detected: "orchestrator",
    State.triaged: "orchestrator",
    State.diagnosing: "diagnoser",
    State.proposed: "safety",
    State.remediating: "remediator",
    State.verifying: "remediator",
    State.closed: "orchestrator",
}

TRANSITIONS: frozenset[tuple[State, State]] = frozenset(
    {
        (State.detected, State.triaged),
        (State.detected, State.closed),
        (State.triaged, State.diagnosing),
        (State.triaged, State.closed),
        (State.diagnosing, State.proposed),
        (State.diagnosing, State.closed),
        (State.proposed, State.remediating),
        (State.proposed, State.closed),
        (State.remediating, State.verifying),
        (State.remediating, State.closed),
        (State.verifying, State.closed),
    }
)

TIMEOUT_SEC: dict[State, float] = {
    State.detected: 10.0,
    State.triaged: 10.0,
    State.diagnosing: 30.0,
    State.proposed: 20.0,
    State.remediating: 30.0,
    State.verifying: 25.0,
}

TIMEOUT_OUTCOME: dict[State, Outcome] = {
    State.detected: Outcome.escalated,
    State.triaged: Outcome.escalated,
    State.diagnosing: Outcome.escalated,
    State.proposed: Outcome.escalated,
    State.remediating: Outcome.escalated,
    State.verifying: Outcome.rolled_back,
}

ALLOWED_OUTCOMES_FROM: dict[State, frozenset[Outcome]] = {
    State.detected: frozenset({Outcome.escalated}),
    State.triaged: frozenset({Outcome.escalated}),
    State.diagnosing: frozenset({Outcome.escalated, Outcome.false_positive}),
    State.proposed: frozenset({Outcome.escalated}),
    State.remediating: frozenset({Outcome.escalated, Outcome.rolled_back}),
    State.verifying: frozenset({Outcome.resolved, Outcome.rolled_back, Outcome.escalated}),
}


class IllegalTransitionError(Exception):
    def __init__(self, from_state: State, to_state: State, outcome: Outcome | None = None) -> None:
        self.from_state = from_state
        self.to_state = to_state
        self.outcome = outcome
        detail = f" with outcome {outcome}" if outcome else ""
        super().__init__(f"illegal transition {from_state} -> {to_state}{detail}")


def is_terminal(state: State) -> bool:
    return state is State.closed


def can_transition(from_state: State, to_state: State, outcome: Outcome | None = None) -> bool:
    if (from_state, to_state) not in TRANSITIONS:
        return False
    if to_state is State.closed:
        return outcome is not None and outcome in ALLOWED_OUTCOMES_FROM[from_state]
    return outcome is None


def assert_transition(from_state: State, to_state: State, outcome: Outcome | None = None) -> None:
    if not can_transition(from_state, to_state, outcome):
        raise IllegalTransitionError(from_state, to_state, outcome)


def timeout_for(state: State, *, needs_human: bool = False, human_timeout_sec: float = 600.0) -> float | None:
    if state is State.closed:
        return None
    if state is State.proposed and needs_human:
        return human_timeout_sec
    return TIMEOUT_SEC[state]


@dataclass(frozen=True)
class TimeoutAction:
    to_state: State
    outcome: Outcome


def on_timeout(state: State) -> TimeoutAction | None:
    if state is State.closed:
        return None
    return TimeoutAction(State.closed, TIMEOUT_OUTCOME[state])
