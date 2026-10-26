from datetime import timedelta

import pytest

from argus.safety.limits import check_limits
from argus.shared.models import Decision
from argus.shared.settings import Settings

from .conftest import NOW, FakeConn, FakeExecutions


async def test_under_both_limits_passes(settings):
    result = await check_limits(
        FakeExecutions(recent=2, last=None), FakeConn(), target="orders", now=NOW, settings=settings
    )
    assert result is None


async def test_rate_limit_boundary(settings):
    at_limit = await check_limits(FakeExecutions(recent=3), FakeConn(), target="orders", now=NOW, settings=settings)
    assert at_limit is not None
    assert at_limit.decision is Decision.needs_human
    assert at_limit.code == "rate_limit"
    below = await check_limits(FakeExecutions(recent=2), FakeConn(), target="orders", now=NOW, settings=settings)
    assert below is None


async def test_rate_limit_zero_means_no_actions():
    settings = Settings(_env_file=None, safety_max_actions_per_hour=0)
    result = await check_limits(FakeExecutions(recent=0), FakeConn(), target="orders", now=NOW, settings=settings)
    assert result is not None
    assert result.code == "rate_limit"


async def test_cooldown_boundary(settings):
    inside = await check_limits(
        FakeExecutions(last=NOW - timedelta(seconds=899)), FakeConn(), target="orders", now=NOW, settings=settings
    )
    assert inside is not None
    assert inside.code == "cooldown"
    outside = await check_limits(
        FakeExecutions(last=NOW - timedelta(seconds=900)), FakeConn(), target="orders", now=NOW, settings=settings
    )
    assert outside is None


@pytest.mark.parametrize(("max_actions", "cooldown"), [(10000, 0), (50, 5)])
async def test_limits_are_configurable(max_actions, cooldown):
    settings = Settings(_env_file=None, safety_max_actions_per_hour=max_actions, safety_cooldown_sec=cooldown)
    result = await check_limits(
        FakeExecutions(recent=49, last=NOW - timedelta(seconds=cooldown)),
        FakeConn(),
        target="orders",
        now=NOW,
        settings=settings,
    )
    assert result is None
