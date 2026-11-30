"""IPA controller: reconciles IntelligentPodAutoscaler resources.

Every POLL_INTERVAL seconds, for each IPA resource:
  1. read the target's current replica count,
  2. ask the predictor for the expected load,
  3. decide (pure logic in decision.py),
  4. scale through the Deployment's scale subresource,
  5. record the outcome in the resource's .status (this also stores the
     scale-down cooldown, so it survives controller restarts).
"""

import os
from datetime import datetime, timezone

import kopf
import requests
from kubernetes import client, config

from decision import SCALE_DOWN, Decision, decide

PREDICTOR_URL = os.getenv("IPA_PREDICTOR_URL", "http://predictor.default.svc:8000/predict")
LLM_URL = os.getenv("IPA_LLM_URL", "http://llm-decision-service.default.svc:5000/decide")
LLM_ENABLED = os.getenv("IPA_LLM_ENABLED", "true").lower() == "true"

POLL_INTERVAL = int(os.getenv("IPA_POLL_INTERVAL_SECONDS", "30"))
PREDICTOR_TIMEOUT = (3, 20)
LLM_TIMEOUT = (3, 15)

config.load_incluster_config()
apps_api = client.AppsV1Api()


def _parse_time(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _explain(prediction: float, current: int, decision: Decision, target: str, logger) -> str:
    """Optional human-readable note from the LLM service. Never affects the decision."""
    if not LLM_ENABLED:
        return decision.reason
    try:
        resp = requests.post(
            LLM_URL,
            json={
                "action": decision.action,
                "prediction": prediction,
                "current": current,
                "desired": decision.desired,
            },
            timeout=LLM_TIMEOUT,
        )
        resp.raise_for_status()
        note = resp.json().get("reason")
        return f"{decision.reason} | LLM note: {note}" if note else decision.reason
    except Exception as e:  # noqa: BLE001 - the LLM is optional, never critical
        logger.warning(f"[{target}] LLM unavailable: {e}")
        return decision.reason


@kopf.timer(
    group="autoscaling.example.com",
    version="v1",
    plural="intelligentpodautoscalers",
    interval=POLL_INTERVAL,
)
def reconcile(spec, status, namespace, patch, logger, **_):
    target = spec["targetRef"]["name"]
    now = datetime.now(timezone.utc)

    scale = apps_api.read_namespaced_deployment_scale(target, namespace)
    current = scale.spec.replicas or 0

    # ------------------ Prediction ------------------
    try:
        r = requests.get(
            PREDICTOR_URL,
            params={
                "metric": spec["metric"],
                "lookback": spec["lookbackSeconds"],
                "horizon": spec["horizonSeconds"],
            },
            timeout=PREDICTOR_TIMEOUT,
        )
        r.raise_for_status()
        prediction = max(0.0, float(r.json()["prediction"]))
    except Exception as e:  # noqa: BLE001
        logger.error(f"[{target}] Predictor failed: {e}")
        return  # keep the current replica count; never scale on missing data

    # ------------------ Decision (pure, unit-tested) ------------------
    last_scale_down = _parse_time(status.get("lastScaleDownTime"))
    decision = decide(
        prediction=prediction,
        current=current,
        target_per_pod=spec["targetPerPod"],
        min_replicas=spec.get("minReplicas", 1),
        max_replicas=spec.get("maxReplicas", 20),
        scale_step=spec.get("scaleStep", 1),
        hysteresis=spec.get("hysteresisBuffer", 5),
        cooldown_seconds=spec.get("cooldownSeconds", 120),
        last_scale_down=last_scale_down,
        now=now,
    )
    reason = _explain(prediction, current, decision, target, logger)

    logger.info(
        f"[{target}] action={decision.action} prediction={prediction:.2f} "
        f"current={current} desired={decision.desired} reason={reason}"
    )

    # ------------------ Apply through the scale subresource ------------------
    if decision.desired != current:
        apps_api.patch_namespaced_deployment_scale(
            target, namespace, {"spec": {"replicas": decision.desired}}
        )
        logger.info(f"[{target}] Scaled {current} -> {decision.desired}")
        if decision.action == SCALE_DOWN:
            patch.status["lastScaleDownTime"] = now.isoformat()

    # ------------------ Record state in .status ------------------
    patch.status["currentReplicas"] = current
    patch.status["desiredReplicas"] = decision.desired
    patch.status["lastPrediction"] = round(prediction, 2)
    patch.status["lastAction"] = decision.action
    patch.status["lastReason"] = reason
