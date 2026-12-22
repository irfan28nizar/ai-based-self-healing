# Live Demo Script

Written for: the person presenting the project. It runs one scripted demo per fault in the owner's priority order (crash, error, latency, dependency failure, CPU, memory), with the expected result and what to do if a step fails. Allow about 25 minutes. Rehearse it once end to end before presenting.

## 0. One-time setup

```bash
cd p5
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
export ADMIN_TOKEN="$(openssl rand -hex 16)"       # at least 16 characters; never commit it
export GRAFANA_ADMIN_PASSWORD="choose-a-password"   # Grafana has no default password; user name is admin
```

## 1. Start everything

```bash
# Live mode with the demo's medium-confidence allowlist. Dry-run stays the safe default if you omit RC_DRY_RUN.
RC_DRY_RUN=false RC_ALLOWED_CONFIDENCE=high,medium docker compose up -d --build
ADMIN_TOKEN=$ADMIN_TOKEN .venv/bin/python -m recovery_agent &      # host-side restart agent on 127.0.0.1:8009
```

Open Grafana at `http://localhost:3000` (dashboard "Self-Healing Demo Overview"; user `admin`, the password you exported). Check that every service is healthy:

```bash
for p in 8001 8002 8003 8004 8005 8006 8007 8008; do curl -s localhost:$p/health | head -c 100; echo; done
```

If a service is unhealthy: `docker compose logs <service> | tail`; `docker compose up -d --build <service>` rebuilds it.

Steady traffic for every scenario (leave it running in a second terminal):

```bash
while true; do for i in 1 2 3 4; do curl -s -o /dev/null -X POST localhost:8002/orders -H 'content-type: application/json' -d '{"user_id":"user-1","item":"book","amount":10}' & done; wait; sleep 1; done
```

Helper used below:

```bash
approve() { curl -s -X POST "localhost:8006/proposals/$1/approve" -H "Authorization: Bearer $ADMIN_TOKEN" -H 'content-type: application/json' -d '{"approver":"demo"}'; }
latest() { curl -s localhost:8006/proposals | .venv/bin/python -c "import sys,json; p=json.load(sys.stdin)['proposals']; print(json.dumps(p[-1],indent=1)) if p else print('no proposal yet')"; }
```

## 2. The demonstrations

For each: inject, wait, show detection, show the twin's ranking, approve, show verification. The ranked table is under `strategy` on the proposal and in Grafana's "Strategy scores" panel.

### 2.1 Crash (priority 1)

```bash
curl -s -X POST localhost:8003/admin/failure -H 'content-type: application/json' -d '{"enabled":true,"mode":"crash"}'
```

- After about 25 s: `curl -s localhost:8004/anomalies` shows the rule detector's anomaly; `curl -s localhost:8008/anomalies` the learned detector's.
- After about 40 s: `latest` shows `restart_payment_service` with `strategy.winner = restart` and `wait` ranked last.
- `approve <proposal_id>`; the agent audit line appears in `recovery_agent_audit.log`; within about 30 s the proposal is `succeeded` and `up{job="payment-service"}` is 1 in Grafana.
- If the proposal never appears: check the diagnosis `curl -s localhost:8005/diagnoses`; if confidence is not `high`, the allowlist excludes it. If approval returns 401/503, the token is wrong or unset. If the agent returns 429, wait 30 s. Fallback: `docker compose restart payment-service`.

### 2.2 Error burst (priority 2)

```bash
curl -s -X POST localhost:8003/admin/failure -H 'content-type: application/json' -d '{"enabled":true,"mode":"error"}'
```

- Rule detector fires (5xx ratio); the learned detector usually does not (a single-feature fault). Say so: this is why both detectors run.
- Proposal winner: `clear_payment_failure` (`clear` ranks first, `restart` second, `wait` last). Approve; verification is "5xx ratio is 0".
- If it does not clear: `curl -s -X POST localhost:8003/admin/failure -d '{"enabled":false}' -H 'content-type: application/json'`.

### 2.3 Latency (priority 3)

```bash
curl -s -X POST localhost:8003/admin/failure -H 'content-type: application/json' -d '{"enabled":true,"mode":"slow","delay_seconds":3}'
```

- Both detectors fire. Then try the mild drift the rules cannot see: `"delay_seconds":0.4`. Only the learned detector fires (compare the two panels). Clear it with `{"enabled":false}`.
- The proposal winner for the severe case is `clear`; `shed_load` is ranked below it because it refuses users and does not restore health.

### 2.4 Dependency failure (priority 4)

```bash
curl -s -X POST localhost:8003/admin/failure -H 'content-type: application/json' -d '{"enabled":true,"mode":"unavailable"}'
```

- The anomaly appears on order-service; the analyzer attributes it to payment-service (`curl -s localhost:8005/diagnoses`), which is the point of the analyzer. Candidates: `clear`, `restart`, `fail_fast`, `wait`. Approve the winner.

### 2.5 CPU saturation (priority 5)

```bash
curl -s -X POST localhost:8003/admin/failure -H 'content-type: application/json' -d '{"enabled":true,"mode":"cpu","cpu_intensity":0.8,"max_duration_seconds":180}'
```

- Only the learned detector fires; the rules do not look at CPU. The "CPU use by service" panel shows the burn and the "Isolation Forest score" panel crosses its threshold.
- The analyzer reports `cpu_saturation:payment-service` (medium). The twin ranks `restart` first and `throttle` second. Approve the winner; or demonstrate the cheaper mitigation: `curl -s -X POST localhost:8003/admin/mitigation -H 'content-type: application/json' -d '{"kind":"throttle"}'`. The fault ends by itself after `max_duration_seconds` if you do nothing.

### 2.6 Memory pressure (priority 6, optional)

```bash
curl -s -X POST localhost:8003/admin/failure -H 'content-type: application/json' -d '{"enabled":true,"mode":"memory","memory_mb":250,"max_duration_seconds":180}'
```

- The memory panel climbs by about 10 MB per 0.5 s. The learned detector should open an anomaly after about 30 s (3 of 3 live runs; memory is caught by the envelope check described in the final report, not by the forest alone). A proposal should then appear and the winner is `restart` on the payment service; approve it with the admin token and the memory panel drops back after the restart. If nothing appears within 90 s, say so and show the comparison report rather than hiding it.
- Clear: `{"enabled":false}`.

## 3. Show the safety features

- Dry-run: `RC_DRY_RUN=true docker compose up -d recovery-controller` and repeat 2.1: a proposal appears and approval does nothing.
- No token: `curl -s -X POST localhost:8006/proposals/<id>/approve` returns 401.
- Kill switch: `curl -s -X POST localhost:8006/kill-switch -H "Authorization: Bearer $ADMIN_TOKEN" -H 'content-type: application/json' -d '{"enabled":true}'`; new proposals are denied (`kill_switch_active`). Turn it off the same way.
- Agent limits: a second restart within 30 s returns 429; an unknown service returns 404.

## 4. Show the evidence

- Incident record: `curl -s localhost:8007/incidents` (anomalies, diagnoses, ranked strategies, action, verification, prediction versus measurement).
- Strategy table without an incident: `curl -s localhost:8006/strategies/cpu`.
- Reports: [FINAL_REPORT.md](FINAL_REPORT.md), `ml/reports/live_comparison.md`, `calibration/report.md`.
- Twin: `.venv/bin/python -m simulator compare` and `.venv/bin/python -m evaluation compare` print "no differences".

## 5. Stop

```bash
docker compose down            # keep the incident database volume; add -v to delete it
kill %1                        # the recovery agent, if started from this shell
```

## 6. Fallback if the live demo fails

Open `calibration/report.md` and `ml/reports/live_comparison.md` (recorded live runs), run `python -m simulator run crash_restart` (the same loop in the twin, clearly labelled simulated) and walk through the incident record of an earlier run.
