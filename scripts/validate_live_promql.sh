#!/bin/bash
# Read-only check of the controller's postcondition and liveness queries against
# a running Compose stack (Prometheus on localhost:9090). Prints one line per
# service. Healthy with traffic: ratio 0, up 1. See PHASE7_PLAN.md slice 7.0.
set -e
PROM=${PROM:-http://localhost:9090}
q() { curl -s --get "$PROM/api/v1/query" --data-urlencode "query=$1" |
  python3 -c 'import sys,json;r=json.load(sys.stdin)["data"]["result"];print(r[0]["value"][1] if r else "no-sample")'; }
for svc in user-service order-service payment-service; do
  ratio=$(q "(sum(increase(http_requests_total{service=\"$svc\",status_code=~\"5..\"}[30s])) or vector(0)) / sum(increase(http_requests_total{service=\"$svc\"}[30s])) and on() (up{job=\"$svc\"} == 1)")
  up=$(q "up{job=\"$svc\"}")
  echo "$svc postcondition_ratio=$ratio up=$up"
done
