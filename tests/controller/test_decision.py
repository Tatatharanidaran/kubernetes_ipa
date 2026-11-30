from datetime import datetime, timedelta, timezone

import pytest

from decision import SCALE_DOWN, SCALE_UP, STABLE, decide

NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def run(prediction, current, **kw):
    kw.setdefault("target_per_pod", 20)
    kw.setdefault("hysteresis", 5)
    return decide(prediction=prediction, current=current, now=NOW, **kw)


# ---- scale up -------------------------------------------------------------


def test_scale_up_when_prediction_exceeds_capacity_plus_hysteresis():
    d = run(prediction=26, current=1)  # capacity 20 + 5 = 25
    assert (d.action, d.desired) == (SCALE_UP, 2)


def test_no_scale_up_exactly_at_upper_threshold():
    d = run(prediction=25, current=1)  # strictly greater is required
    assert (d.action, d.desired) == (STABLE, 1)


def test_scale_up_moves_one_step_even_if_much_more_is_needed():
    # Documents CURRENT behaviour: a huge spike only adds one step per cycle.
    # Candidate improvement for the benchmark: jump straight to ceil(prediction / target).
    d = run(prediction=500, current=1)
    assert (d.action, d.desired) == (SCALE_UP, 2)


def test_scale_up_respects_custom_step():
    d = run(prediction=500, current=1, scale_step=3)
    assert d.desired == 4


def test_scale_up_clamped_to_max_replicas():
    d = run(prediction=500, current=19, scale_step=5, max_replicas=20)
    assert (d.action, d.desired) == (SCALE_UP, 20)


def test_stable_at_max_replicas_even_with_huge_prediction():
    d = run(prediction=500, current=20, max_replicas=20)
    assert (d.action, d.desired) == (STABLE, 20)


# ---- scale down -----------------------------------------------------------


def test_scale_down_when_prediction_below_lower_threshold():
    d = run(prediction=10, current=3)  # lower = (3-1)*20 - 5 = 35, and 10 < 35
    assert (d.action, d.desired) == (SCALE_DOWN, 2)


def test_no_scale_down_exactly_at_lower_threshold():
    d = run(prediction=35, current=3)
    assert (d.action, d.desired) == (STABLE, 3)


def test_scale_down_clamped_to_min_replicas():
    d = run(prediction=0, current=2, scale_step=5, min_replicas=1)
    assert (d.action, d.desired) == (SCALE_DOWN, 1)


def test_large_step_can_still_scale_down_regression():
    # Regression: with scale_step >= current, the lower threshold used to become 0,
    # so a prediction (never below 0) could never trigger a scale-down.
    d = run(prediction=0, current=5, scale_step=5, min_replicas=1)
    assert (d.action, d.desired) == (SCALE_DOWN, 1)


def test_current_below_min_is_raised_to_min():
    d = run(prediction=0, current=1, min_replicas=3)
    assert (d.action, d.desired) == (SCALE_UP, 3)


def test_current_above_max_is_lowered_even_during_cooldown():
    last = NOW - timedelta(seconds=1)
    d = run(prediction=500, current=30, max_replicas=20, cooldown_seconds=120, last_scale_down=last)
    assert (d.action, d.desired) == (SCALE_DOWN, 20)


def test_stable_at_min_replicas_with_zero_load():
    d = run(prediction=0, current=1, min_replicas=1)
    assert (d.action, d.desired) == (STABLE, 1)


# ---- hysteresis band ------------------------------------------------------


@pytest.mark.parametrize("prediction", [36, 40, 45, 50, 59, 64])
def test_inside_band_is_stable(prediction):
    # current=3: lower = (3-1)*20-5 = 35, upper = 3*20+5 = 65
    d = run(prediction=prediction, current=3)
    assert (d.action, d.desired) == (STABLE, 3)


def test_zero_hysteresis_scales_on_any_crossing():
    d = run(prediction=20.5, current=1, hysteresis=0)
    assert d.action == SCALE_UP


# ---- cooldown -------------------------------------------------------------


def test_scale_down_blocked_during_cooldown():
    last = NOW - timedelta(seconds=30)
    d = run(prediction=0, current=3, cooldown_seconds=120, last_scale_down=last)
    assert (d.action, d.desired) == (STABLE, 3)
    assert "cooldown" in d.reason


def test_scale_down_allowed_after_cooldown():
    last = NOW - timedelta(seconds=121)
    d = run(prediction=0, current=3, cooldown_seconds=120, last_scale_down=last)
    assert (d.action, d.desired) == (SCALE_DOWN, 2)


def test_cooldown_does_not_block_scale_up():
    last = NOW - timedelta(seconds=1)
    d = run(prediction=500, current=1, cooldown_seconds=120, last_scale_down=last)
    assert (d.action, d.desired) == (SCALE_UP, 2)


# ---- robustness -----------------------------------------------------------


def test_negative_prediction_is_treated_as_zero():
    d = run(prediction=-50, current=1)
    assert (d.action, d.desired) == (STABLE, 1)


def test_scale_step_below_one_is_coerced_to_one():
    d = run(prediction=500, current=1, scale_step=0)
    assert d.desired == 2
