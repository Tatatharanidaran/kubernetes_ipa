"""Scaling decision logic for the IPA controller.

Pure functions only: no Kubernetes, no network, no clock. The caller passes `now`
and the time of the last scale-down, so every case can be unit-tested.

Behaviour (unchanged from the original controller):
  * Replica capacity is `replicas * target_per_pod` requests/sec.
  * Scale UP one `scale_step` when the prediction exceeds capacity + hysteresis.
  * Scale DOWN one `scale_step` when the prediction is below the capacity of
    (replicas - step) minus hysteresis.
  * Scale-down is blocked during the cooldown after the last scale-down.
  * The result is always clamped to [min_replicas, max_replicas].
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

SCALE_UP = "scale_up"
SCALE_DOWN = "scale_down"
STABLE = "stable"


@dataclass(frozen=True)
class Decision:
    action: str
    desired: int
    reason: str


def decide(
    *,
    prediction: float,
    current: int,
    target_per_pod: float,
    min_replicas: int = 1,
    max_replicas: int = 20,
    scale_step: int = 1,
    hysteresis: float = 5.0,
    cooldown_seconds: int = 120,
    last_scale_down: datetime | None = None,
    now: datetime,
) -> Decision:
    prediction = max(0.0, float(prediction))
    scale_step = max(1, int(scale_step))
    hysteresis = max(0.0, float(hysteresis))

    # Replica count outside the allowed range (for example minReplicas was raised):
    # correct it first, without waiting for a prediction and without the cooldown.
    if current < min_replicas:
        reason = f"Scaling up: {current} replicas is below minReplicas={min_replicas}."
        return Decision(SCALE_UP, min_replicas, reason)
    if current > max_replicas:
        reason = f"Scaling down: {current} replicas is above maxReplicas={max_replicas}."
        return Decision(SCALE_DOWN, max_replicas, reason)

    # Scale-down threshold uses the capacity of the replica count we would move TO.
    # (The original used `current - step` without the min_replicas floor, so with
    # step >= current the threshold became 0 and the autoscaler could never scale down.)
    down_to = max(current - scale_step, min_replicas)
    upper = float(current * target_per_pod) + hysteresis
    lower = max(0.0, float(down_to * target_per_pod) - hysteresis)

    action, desired = STABLE, current
    if prediction > upper:
        action, desired = SCALE_UP, min(current + scale_step, max_replicas)
    elif prediction < lower:
        action, desired = SCALE_DOWN, down_to

    # Already at a limit: nothing changes, so do not report a misleading scale action.
    if desired == current:
        action = STABLE

    blocked_by_cooldown = False
    if action == SCALE_DOWN and last_scale_down is not None:
        if now - last_scale_down < timedelta(seconds=cooldown_seconds):
            desired, action, blocked_by_cooldown = current, STABLE, True

    if action == SCALE_UP:
        reason = f"Scaling up: prediction {prediction:.2f} > upper threshold {upper:.2f}."
    elif action == SCALE_DOWN:
        reason = f"Scaling down: prediction {prediction:.2f} < lower threshold {lower:.2f}."
    elif blocked_by_cooldown:
        reason = (
            f"Stable: scale-down wanted (prediction {prediction:.2f} < {lower:.2f}) "
            f"but blocked by the {cooldown_seconds}s cooldown."
        )
    else:
        reason = (
            f"Stable: prediction {prediction:.2f} within hysteresis band "
            f"[{lower:.2f}, {upper:.2f}] or bounded by replica limits."
        )
    return Decision(action, desired, reason)
