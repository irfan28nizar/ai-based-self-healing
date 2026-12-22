#!/usr/bin/env bash
# One-command helper for the live demo. Usage: scripts/demo.sh <command>
#   start        start the stack, the recovery agent and steady traffic
#   status       show health of every service and any proposals
#   fault <kind> inject a fault on payment-service: crash | error | latency | cpu | memory
#   clear        switch the injected fault off (not needed after a crash)
#   proposals    list the latest proposals
#   approve      approve the newest pending proposal (you are the human in the loop)
#   stop         stop the traffic, the agent and the containers (data volumes are kept)
set -euo pipefail

# Resolve the project folder with its real capitalisation (Docker rejects /users/... on macOS).
ROOT="$(cd "$(dirname "$0")/.." && pwd -P)"
ROOT="${ROOT/#\/users\//\/Users\/}"
cd "$ROOT"

RUN="$ROOT/.demo"; mkdir -p "$RUN"
TOKEN_FILE="$ROOT/.admin_token"
PY="$ROOT/.venv/bin/python"

load_env() {
  if [ ! -s "$TOKEN_FILE" ]; then openssl rand -hex 16 > "$TOKEN_FILE"; chmod 600 "$TOKEN_FILE"; fi
  export ADMIN_TOKEN="$(cat "$TOKEN_FILE")"
  export GRAFANA_ADMIN_PASSWORD="${GRAFANA_ADMIN_PASSWORD:-test1}"
}

alive() { [ -f "$1" ] && kill -0 "$(cat "$1")" 2>/dev/null; }

cmd_start() {
  load_env
  docker info >/dev/null 2>&1 || { echo "Docker is not running. Open Docker Desktop and retry."; exit 1; }
  echo "Starting containers (live mode, medium-confidence proposals allowed)..."
  RC_DRY_RUN=false RC_ALLOWED_CONFIDENCE=high,medium docker compose up -d --build
  if alive "$RUN/agent.pid"; then echo "Recovery agent already running."; else
    nohup "$PY" -m recovery_agent > "$RUN/agent.log" 2>&1 & echo $! > "$RUN/agent.pid"; echo "Recovery agent started."
  fi
  if alive "$RUN/traffic.pid"; then echo "Traffic already running."; else
    nohup bash -c 'while true; do for i in 1 2 3 4; do curl -s -o /dev/null -X POST localhost:8002/orders -H "content-type: application/json" -d "{\"user_id\":\"user-1\",\"item\":\"book\",\"amount\":10}" & done; wait; sleep 1; done' >/dev/null 2>&1 & echo $! > "$RUN/traffic.pid"; echo "Traffic started."
  fi
  echo "Waiting for services..."; sleep 20; cmd_status
  echo; echo "Dashboard: http://localhost:3000/d/self-healing-overview  (user admin, password $GRAFANA_ADMIN_PASSWORD)"
}

cmd_status() {
  for p in 8001 8002 8003 8004 8005 8006 8007 8008 8009; do
    printf "%s  " "$p"; curl -s -m 5 "localhost:$p/health" | head -c 70 || true; echo
  done
  printf "prometheus  "; curl -s -m 5 localhost:9090/-/ready || echo "not ready"
  cmd_proposals
}

cmd_fault() {
  local body
  case "${1:-}" in
    crash)   body='{"enabled":true,"mode":"crash"}' ;;
    error)   body='{"enabled":true,"mode":"error"}' ;;
    latency) body='{"enabled":true,"mode":"slow","delay_seconds":3}' ;;
    cpu)     body='{"enabled":true,"mode":"cpu","cpu_intensity":0.8,"max_duration_seconds":180}' ;;
    memory)  body='{"enabled":true,"mode":"memory","memory_mb":250,"max_duration_seconds":180}' ;;
    *) echo "Usage: scripts/demo.sh fault crash|error|latency|cpu|memory"; exit 1 ;;
  esac
  curl -s -X POST localhost:8003/admin/failure -H 'content-type: application/json' -d "$body"; echo
  echo "Injected '$1' on payment-service at $(date +%H:%M:%S). Watch the dashboard; a proposal appears in about 40 s."
}

cmd_clear() { curl -s -X POST localhost:8003/admin/failure -H 'content-type: application/json' -d '{"enabled":false}'; echo; }

cmd_proposals() {
  echo "Latest proposals:"
  curl -s -m 5 localhost:8006/proposals | "$PY" -c "
import sys, json
ps = json.load(sys.stdin)['proposals'][-5:]
if not ps: print('  none yet')
for p in ps: print('  ', p['proposal_id'], p['action_id'], p['status'], 'created', p['created_at'][11:19], 'expires', p['expires_at'][11:19])"
}

cmd_approve() {
  load_env
  local id
  id=$(curl -s -m 5 localhost:8006/proposals | "$PY" -c "
import sys, json
p = [x for x in json.load(sys.stdin)['proposals'] if x['status'] == 'pending']
print(p[-1]['proposal_id'] if p else '')")
  [ -n "$id" ] || { echo "No pending proposal (it may have expired; wait for a new one)."; exit 1; }
  echo "Approving $id ..."
  curl -s -X POST "localhost:8006/proposals/$id/approve" -H "Authorization: Bearer $ADMIN_TOKEN" -H 'content-type: application/json' -d '{"approver":"demo"}' | "$PY" -c "import sys,json; p=json.load(sys.stdin); print('  ', p.get('proposal_id'), p.get('action_id'), p.get('status') or p.get('detail'))"
  echo "Check the result in about 30 s with: scripts/demo.sh proposals"
}

cmd_stop() {
  load_env
  for n in traffic agent; do
    if alive "$RUN/$n.pid"; then kill "$(cat "$RUN/$n.pid")" 2>/dev/null || true; echo "Stopped $n."; fi
    rm -f "$RUN/$n.pid"
  done
  pkill -f "localhost:8002/orders" 2>/dev/null || true
  docker compose stop
  echo "Stopped. Containers and data volumes are kept; run 'scripts/demo.sh start' to resume."
}

case "${1:-}" in
  start) cmd_start ;; status) cmd_status ;; fault) shift; cmd_fault "${1:-}" ;; clear) cmd_clear ;;
  proposals) cmd_proposals ;; approve) cmd_approve ;; stop) cmd_stop ;;
  *) sed -n '2,11p' "$0"; exit 1 ;;
esac
