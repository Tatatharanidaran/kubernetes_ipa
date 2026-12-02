#!/usr/bin/env bash
# Integration test for the IPA controller on a throwaway kind cluster.
#
#   tests/integration/run.sh            # create cluster, test, delete cluster
#   KEEP=1 tests/integration/run.sh     # keep the cluster afterwards (faster reruns)
#   KIND=/path/to/kind ...              # if kind is not on PATH
#
# Uses a fake predictor, so it needs no Prometheus. It checks what unit tests cannot:
# CRD defaults, RBAC, status writes, the scale subresource, cooldown persistence
# across a controller restart, and safe behaviour when the predictor is down.
set -euo pipefail

CLUSTER=ipa-it
KIND="${KIND:-kind}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
pass=0
fail=0

ok()  { echo "  PASS: $1"; pass=$((pass + 1)); }
bad() { echo "  FAIL: $1"; fail=$((fail + 1)); }
step() { echo; echo "== $1"; }

wait_for() {  # description timeout_seconds command expected_output
  local desc="$1" timeout="$2" cmd="$3" expected="$4" got="" i
  for ((i = 0; i < timeout; i += 2)); do
    got="$(eval "$cmd" 2>/dev/null || true)"
    if [ "$got" = "$expected" ]; then ok "$desc"; return 0; fi
    sleep 2
  done
  bad "$desc (expected '$expected', last got '$got')"
  return 0
}

replicas()   { kubectl get deploy demo-app -o jsonpath='{.spec.replicas}'; }
ipa_status() { kubectl get ipa demo-ipa -o jsonpath="{.status.$1}"; }
set_prediction() {
  kubectl exec deploy/predictor -- python -c \
    "import urllib.request; urllib.request.urlopen('http://localhost:8000/set?v=$1')"
}

cleanup() {
  if [ "${KEEP:-0}" != "1" ]; then
    echo; echo "Deleting cluster $CLUSTER (set KEEP=1 to keep it)"
    "$KIND" delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

step "Cluster and images"
if ! "$KIND" get clusters 2>/dev/null | grep -qx "$CLUSTER"; then
  "$KIND" create cluster --name "$CLUSTER" --wait 180s
fi
kubectl config use-context "kind-$CLUSTER" >/dev/null
docker build -q -t ipa-controller:local "$ROOT/controller" >/dev/null
"$KIND" load docker-image ipa-controller:local --name "$CLUSTER"

step "Deploy controller, fake predictor and demo workload"
kubectl apply -f "$ROOT/crds/intelligentpodautoscaler.yaml"
kubectl apply -f "$ROOT/controller/k8s/serviceaccount.yaml"
kubectl apply -f "$ROOT/controller/k8s/deployment.yaml"
# Test settings: no LLM, fast polling.
kubectl set env deploy/ipa-controller IPA_LLM_ENABLED=false IPA_POLL_INTERVAL_SECONDS=5
kubectl apply -f "$ROOT/tests/integration/fake-predictor.yaml"
kubectl rollout status deploy/predictor --timeout=240s
kubectl rollout status deploy/ipa-controller --timeout=240s
kubectl apply -f "$ROOT/tests/integration/demo.yaml"
set_prediction 0

step "1. CRD defaults and RBAC"
wait_for "scaleStep defaults to 1" 20 "kubectl get ipa demo-ipa -o jsonpath='{.spec.scaleStep}'" "1"
wait_for "hysteresisBuffer defaults to 5" 10 "kubectl get ipa demo-ipa -o jsonpath='{.spec.hysteresisBuffer}'" "5"
SA="system:serviceaccount:default:ipa-controller"
[ "$(kubectl auth can-i patch deployments --subresource=scale --as=$SA)" = "yes" ] && ok "RBAC: can patch deployments/scale" || bad "RBAC: cannot patch deployments/scale"
[ "$(kubectl auth can-i patch deployments --as=$SA)" = "no" ] && ok "RBAC: cannot patch whole Deployments (least privilege)" || bad "RBAC: can patch whole Deployments"

step "2. Scale up through the scale subresource"
set_prediction 100   # 100 req/s at 20 per pod needs 5 pods; controller adds one step per cycle
wait_for "scaled up to at least 3 replicas" 90 '[ "$(replicas)" -ge 3 ] && echo yes' "yes"
wait_for "status.lastAction recorded" 30 '[ -n "$(ipa_status lastAction)" ] && echo yes' "yes"
wait_for "status.lastPrediction is 100" 30 'ipa_status lastPrediction' "100"
wait_for "never exceeds maxReplicas (6)" 60 '[ "$(replicas)" -le 6 ] && echo yes' "yes"

step "3. Scale down, then cooldown survives a controller restart"
wait_for "reaches the 5 replicas the load needs" 60 'replicas' "5"
set_prediction 0
wait_for "first scale-down (5 -> 4)" 60 'replicas' "4"
T1_ISO="$(ipa_status lastScaleDownTime)"
[ -n "$T1_ISO" ] && ok "status.lastScaleDownTime written ($T1_ISO)" || bad "status.lastScaleDownTime missing"
T1="$(date -d "$T1_ISO" +%s)"

kubectl rollout restart deploy/ipa-controller >/dev/null
kubectl rollout status deploy/ipa-controller --timeout=120s >/dev/null
echo "  (controller restarted; waiting for the next scale-down)"
for ((i = 0; i < 150; i++)); do
  [ "$(replicas)" = "3" ] && break
  sleep 1
done
T2="$(date +%s)"
GAP=$((T2 - T1))
if [ "$(replicas)" = "3" ] && [ "$GAP" -ge 38 ]; then
  ok "second scale-down came ${GAP}s after the first (cooldown 40s respected across restart)"
else
  bad "cooldown not respected after restart (replicas=$(replicas), gap=${GAP}s)"
fi

step "4. Predictor outage: do nothing"
kubectl scale deploy/predictor --replicas=0 >/dev/null
# Wait until the predictor pod is really gone: a terminating pod keeps answering requests,
# which would make this test pass without testing anything.
kubectl wait --for=delete pod -l app=predictor --timeout=90s >/dev/null
R_BEFORE="$(replicas)"
# With prediction 0 and a replica count above min, a working predictor would trigger a scale-down
# once the cooldown ends. Observe for longer than the cooldown (40s) so the test can actually fail.
[ "$R_BEFORE" -ge 2 ] && ok "precondition: $R_BEFORE replicas, so a scale-down would be visible" || bad "precondition: replicas already at minimum, test cannot detect scaling"
sleep 50
[ "$(replicas)" = "$R_BEFORE" ] && ok "replicas unchanged ($R_BEFORE) for 50s while predictor is down" || bad "replicas changed while predictor was down"
LOGS="$(kubectl logs deploy/ipa-controller --tail=200)"   # capture first: `grep -q` on a pipe + pipefail = false failures
case "$LOGS" in
  *"Predictor failed"*) ok "controller logged the predictor failure" ;;
  *) bad "no predictor-failure log line"; echo "$LOGS" | tail -15 | sed 's/^/    log: /' ;;
esac

echo
echo "Result: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
