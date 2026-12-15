# Phase 8 Plan: Production Readiness for a Chosen Target

**Status:** Proposed on 2026-12-15. Not started. The decisions in section 13 (D19 to D30) await owner confirmation; nothing in this phase is built until the owner confirms them, especially D19 (the deployment target). Slice 8.0 is the entry gate.

**Progress convention:** as in Phases 6 and 7, a box is ticked (`[x]`) only once that step is implemented, its tests pass, and (for slices) its PR is merged. Never tick ahead of the work. `[ ]` = not done. This file is the single source of progress for Phase 8.

## 1. Goal

Make the system safe and maintainable **on one explicitly chosen deployment target**, and prove that with tested procedures there. Phase 8 does not make the system "production ready" in general. It makes it defensible for a named target, with a named owner, under a written threat model.

Phase 8 answers questions the project cannot answer today:

- Who is allowed to approve a recovery action, release a hold, flip the kill switch or inject a failure? Today anyone who can reach the port can.
- What survives a restart? Today a controller restart forgets every proposal, hold, cooldown and audit entry.
- How is the incident store backed up and restored, and has a restore ever been tested?
- Who finds out when the detector, analyzer, controller or recorder stops working?
- How is a bad release rolled back, and how is a vulnerable dependency noticed?

## 2. Starting point and carry-over

Phase 7 delivered the incident recorder, human review, the evaluation harness, two evaluated rule changes and 257 passing tests. These items carry into Phase 8:

| # | Item | Where it goes |
| --- | --- | --- |
| C8 | `evaluation/PROMOTIONS.md`: `rca-rules.2` and `controller-rules.2` have no named reviewer. | Slice 8.0, entry gate. The owner signs or reverts. |
| C9 | `POST /proposals/{id}/approve`, `POST /kill-switch`, `POST /holds/{action}/release` and `POST /incidents/{id}/review` are unauthenticated; approver, releaser and reviewer names are claims. | Slice 8.2. |
| C10 | `POST /admin/failure` on the user, order and payment services is unauthenticated and always on. | Slice 8.3. |
| C11 | Grafana ships with `admin` / `admin`. | Slice 8.3. |
| C12 | The controller keeps proposals, holds, cooldowns, incident counters and its audit log (a 200-entry deque) in memory. A restart forgets a hold, so a held action can be proposed again. | Slice 8.4. |
| C13 | No backup, restore or schema migration for the incident store. | Slice 8.5. |
| C14 | The action registry has no preconditions, execution timeout or attempt limit. | Slice 8.6. |
| C15 | Nothing alerts when a component of the self-healing loop itself is down or stuck. | Slice 8.8. |
| C16 | CI runs pytest only: no lint, type check, image build or vulnerability scan. Base images are pinned by tag, not by digest. | Slice 8.1. |
| C17 | All ports are published on every host interface; containers run as root. | Slice 8.7. |
| C18 | Slice 6.6 (live calibration) is not done; the reviewed live set is empty. | Not Phase 8 work. Live drills in 8.9 may produce incidents a human can review, which is welcome but not required. |

## 3. Design principles

- **Target first, infrastructure second.** No product is chosen (Kubernetes, cloud, Postgres, a secrets manager, an identity provider) until D19 names the target and the target needs it.
- **Least privilege, safe direction cheap.** Stopping automation must be easy; starting it must be hard. Engaging the kill switch needs the `operator` role; disengaging it needs `admin`.
- **Identity replaces claims.** Once authentication exists, the approver, releaser and reviewer are taken from the authenticated principal. A name in the request body is no longer trusted.
- **Fail closed.** If authentication is misconfigured (no token file, unreadable secret), write endpoints refuse every request and the service reports itself not ready. It never falls back to "open".
- **Restarts are safe.** A restart must never cause an action that would not have happened without the restart. Holds, cooldowns, incident caps and the kill switch survive it; an execution interrupted by a restart is recorded as `interrupted` and is never retried automatically.
- **The decision rules do not change.** Phase 8 changes who may act and what survives, not what the detector, analyzer or controller decide. `python -m simulator compare` and `python -m evaluation compare` must stay "no differences" for every slice unless the slice says otherwise and the diff is reviewed.
- **The twin stays offline.** Authentication sits at the HTTP edge; the twin keeps driving the components through their seams and needs no tokens. The simulator and evaluation packages still contain no network code that can reach a live service.
- **No new authority.** No Docker socket access, no arbitrary command execution, no new action types. Dry-run and default-off behaviour are kept.
- **Evidence in the chosen environment.** An acceptance item about recovery, backup, rollback or monitoring loss is ticked only after a drill in the chosen target, with the result written down. Local Compose tests do not count as production evidence unless D19 picks local Compose.

## 4. Threat model (summary; the full version is a slice 8.0 deliverable)

**Assets:** the authority to execute recovery actions; the authority to inject failures; the kill switch; the audit trail and incident record (the basis for review and evaluation); reviewer labels; the integrity of the rule versions running.

**Actors:**
- Someone on the same network as the published ports (today: anyone who can reach the host).
- A compromised or buggy application container (user, order, payment).
- A careless or mistaken operator.
- A malicious or vulnerable dependency or base image.

**Main threats and the planned control:**

| Threat | Today | Control (slice) |
| --- | --- | --- |
| Unauthenticated approval or hold release triggers an action | Possible | Roles and tokens (8.2) |
| Kill switch disengaged by anyone | Possible | `admin` only to disengage (8.2) |
| Failure injection used as a denial-of-service lever | Possible | Off by default, `admin` only (8.3) |
| Default Grafana credentials | Present | Secret-file password, sign-up off (8.3) |
| Restart erases a hold and the action is re-proposed | Possible | Durable controller state (8.4) |
| Audit entries edited or deleted unnoticed | Undetectable | Hash-chained audit, verify command (8.4) |
| Store lost with no restore | Likely on volume loss | Tested backup and restore (8.5) |
| Self-healing loop silently down | Unnoticed | Meta-monitoring alerts and runbooks (8.8) |
| Vulnerable dependency or image | Unnoticed | Scans and pinned digests in CI (8.1) |
| Prometheus, detector or analyzer ports reachable from other hosts | Yes | Loopback binding, internal network (8.7) |

Out of the threat model: a compromised host or a compromised Docker daemon. Anyone with root on the host owns the system, and Phase 8 does not pretend otherwise.

## 5. Roles and endpoint permissions (slice 8.2)

Four roles, each a superset of the one before:

| Role | May |
| --- | --- |
| `viewer` | Read anomalies, diagnoses, proposals, decisions, audit, incidents and exports. |
| `reviewer` | Everything `viewer` may, plus `POST /incidents/{id}/review`. |
| `operator` | Everything `reviewer` may, plus approve a proposal, release a hold, and **engage** the kill switch. |
| `admin` | Everything `operator` may, plus **disengage** the kill switch and use `/admin/failure` (when enabled, see 8.3). |

- `/health/live`, `/health/ready` and `/metrics` stay unauthenticated but are reachable only on the internal network (slice 8.7). Metrics carry no personal data, as today.
- Service-to-service reads (the analyzer reading the detector, the controller reading the analyzer, the recorder reading all three) use a dedicated `viewer` token per caller, so a stolen read token cannot approve anything.
- Tokens are random 256-bit values. Each service is given a file of `sha256(token) role principal` lines (`AUTH_TOKENS_FILE`); it never stores plain tokens. Comparison uses `hmac.compare_digest`. No new dependency is needed (decision D20).
- Every write is audited with the principal, the role used and the outcome, including refusals (`401` no or bad token, `403` wrong role).
- The `approver`, `releaser` and `reviewer` request fields are removed from the API contract. The recorded value is the principal. The old field is rejected with `422` so a caller cannot believe it is still honoured.

## 6. Durable controller state and audit integrity (slice 8.4)

- The controller writes proposals, holds, cooldowns, per-incident proposal counts, the kill-switch state and the audit log to its own SQLite file on a named volume, through a small store interface. The twin injects an in-memory store through the existing seams, so goldens stay unchanged.
- On startup the controller:
  - restores the kill switch, holds, cooldowns and incident counts;
  - marks any proposal left `executing` as `interrupted`, holds that action, and never re-executes it;
  - expires `pending` proposals whose approval window passed while it was down;
  - waits one evaluation interval before proposing anything (startup grace).
- Audit entries are hash-chained: each entry stores `sha256(previous_hash + canonical_json(entry))`. `python -m ops audit-verify` reports the first broken link. This detects tampering; it does not prevent someone with host access from rewriting the whole chain, which section 4 already excludes.
- The kill switch's environment variable becomes the initial value only when no stored state exists. A stored "engaged" state always wins over the environment.

## 7. Store operations (slice 8.5)

- Both SQLite files (recorder, controller) get a `schema_migrations` table and numbered, forward-only migrations run at startup. A migration that fails leaves the old schema untouched and the service not ready.
- `python -m ops backup --out <dir>` uses SQLite's online backup API (consistent while the service runs) and writes a checksum file. `python -m ops restore --from <dir>` refuses to run while the service is up, verifies the checksum, restores, then runs `audit-verify` and an integrity check.
- A CI test backs up a populated store, restores it into a fresh file and compares every row. The 8.9 drill repeats it in the chosen environment.
- Retention keeps its Phase 7 limits (500 incidents or 30 days); the controller audit gets the same style of limit (default 10,000 entries or 90 days), each sweep audited.

## 8. Resilience and action safety (slice 8.6)

- **Health semantics:** `/health/live` (the process and event loop respond) and `/health/ready` (configuration valid, store open, auth loaded, last evaluation loop finished within 3 intervals). The existing `/health` keeps its body for compatibility and becomes an alias of ready.
- **Graceful shutdown:** on SIGTERM, stop the evaluation loop, let an in-flight verification finish for up to its window or mark it `interrupted`, flush the store, exit.
- **Reads:** keep the current per-request timeouts; add at most one retry with jitter for idempotent reads, and a per-loop time budget so one slow dependency cannot stretch the loop. Actions are never retried automatically.
- **Action registry (closes C14):** each action gains:
  - a precondition checked immediately before execution (the target is reachable and still failing);
  - an execution timeout;
  - `max_attempts` per incident (default 1; the existing proposal cap stays as a separate limit).

  A failed precondition denies with a new reason code. This changes controller behaviour, so it bumps `controller-rules.3`, needs a twin scenario, an evaluation diff and a `PROMOTIONS.md` entry, and **is merged by the owner, not the assistant** (decision D28).
- **Rate limits:** write endpoints accept at most a small fixed number of requests per principal per minute (in-process, no new dependency); excess requests get `429` and are audited.

## 9. Runtime and network hardening (slice 8.7)

- Containers run as a non-root user, with a read-only root filesystem (volumes and `/tmp` as the only writable paths), `no-new-privileges`, all capabilities dropped, and CPU and memory limits.
- Two Compose networks: `internal` for service-to-service and scrape traffic, and published ports bound to `127.0.0.1` only. Only Grafana and the operator-facing API ports are published; the detector, analyzer, Prometheus and the three application services are internal unless D23 says otherwise.
- Compose healthchecks use `/health/ready`; `depends_on` waits for healthy.
- Base images (`python:3.12-slim`, Prometheus, Grafana) are pinned by digest.
- TLS: not needed while every published port is loopback-only (decision D23). If the owner chooses remote access, a TLS-terminating reverse proxy becomes its own slice with its own decision.

## 10. Meta-monitoring and runbooks (slice 8.8)

- Each loop exports `last_evaluation_timestamp_seconds` and `evaluation_duration_seconds`.
- Prometheus alerting rules (`monitoring/alerts.yml`), checked by `promtool check rules` in CI:
  - `SelfHealingComponentDown`: any of detector, analyzer, controller or recorder has `up == 0` for 1 m.
  - `SelfHealingLoopStale`: no completed evaluation for 3 intervals.
  - `ControllerKillSwitchEngaged`: informational.
  - `ActionHeld`: a hold exists.
  - `RecorderSourceUnreadable`: the recorder has missed polls for 2 m.
  - `PrometheusRuleEvaluationFailing`.
- Where alerts go is decision D25. By default they are visible in Prometheus and on a Grafana panel, with no paging. Alertmanager is added only if the owner names a notification channel.
- `docs/runbooks/`: one page per alert, plus these procedures:
  - service loss;
  - monitoring loss (Prometheus down: the controller already denies on unknown evidence, and the runbook says how to confirm that);
  - kill switch;
  - releasing a hold;
  - backup and restore;
  - rollback of a release;
  - rotating a token.

## 11. Work slices

One branch and PR per slice, prefix `phase8/`. Each slice keeps `python -m simulator compare` and `python -m evaluation compare` at "no differences" unless stated.

- [ ] **8.0 Entry gate: decisions, sign-off, threat model** (branch `phase8/8.0-gate`)
  - [ ] Owner signs or reverts the two `evaluation/PROMOTIONS.md` entries (C8).
  - [ ] Owner confirms D19 to D30, at minimum the target (D19), the operational owner and who holds recovery authority.
  - [ ] `docs/THREAT_MODEL.md` (expanding section 4) and `docs/SLOS.md` (proposed targets in section 12, confirmed or changed by the owner).
- [ ] **8.1 CI and supply chain** (branch `phase8/8.1-ci`)
  - [ ] Add `ruff` (lint and format check) and `mypy`. Start mypy on `services/shared` and new code, and widen it slice by slice.
  - [ ] Add a Docker image build job, `pip-audit` on the pinned requirements and an image vulnerability scan; a high or critical finding fails CI unless it is recorded as an accepted exception.
  - [ ] Pin base images by digest; add Dependabot for pip, Docker and GitHub Actions.
  - [ ] `docs/RELEASING.md`: tag a release, build images labelled with the git SHA and `RULES_VERSION`s, roll back by redeploying the previous tag.
- [ ] **8.2 Authentication and roles** (branch `phase8/8.2-auth`)
  - [ ] `services/shared/auth.py`: token-file loading, hashing, role check, fail-closed on misconfiguration, principal in the request context.
  - [ ] Apply it to the controller, recorder, detector and analyzer read and write endpoints as in section 5. Service-to-service clients send their own `viewer` tokens.
  - [ ] Principal replaces the claimed `approver`, `releaser` and `reviewer`; old fields rejected with `422`; `incident_review` CLI sends a token from a file or environment variable.
  - [ ] Tests: a role-by-endpoint matrix (`401`, `403`, `2xx` for every write endpoint), fail-closed tests, a test that no token or hash appears in logs, audit or the incident store.
- [ ] **8.3 Failure injection and default credentials** (branch `phase8/8.3-admin`)
  - [ ] `/admin/failure` is disabled unless `FAILURE_INJECTION_ENABLED=true`, and then needs `admin`. A `docker-compose.demo.yml` override enables it for demos.
  - [ ] Grafana admin password from a secret file; anonymous access and sign-up off.
  - [ ] A test that fails if any Compose file, config or README contains a known default credential.
- [ ] **8.4 Durable controller state and audit chain** (branch `phase8/8.4-controller-state`)
  - [ ] Controller store interface, SQLite implementation and in-memory implementation for the twin.
  - [ ] Restart rules in section 6; restart tests (hold, cooldown, kill switch and incident cap survive; `executing` becomes `interrupted` and is held; startup grace).
  - [ ] Hash-chained audit and `python -m ops audit-verify`.
  - [ ] Twin and evaluation unchanged.
- [ ] **8.5 Store operations** (branch `phase8/8.5-store-ops`)
  - [ ] Migrations framework for both stores; the current schemas become migration 1.
  - [ ] `python -m ops backup` and `restore` with checksums; round-trip test in CI.
  - [ ] Controller audit retention.
- [ ] **8.6 Resilience and action safety** (branch `phase8/8.6-resilience`)
  - [ ] Live and ready endpoints, graceful shutdown, bounded read retry, loop budget, write rate limits.
  - [ ] Action preconditions, execution timeout and `max_attempts` (`controller-rules.3`), with a new twin scenario, evaluation diff and promotion entry; **owner merges**.
- [ ] **8.7 Runtime and network hardening** (branch `phase8/8.7-runtime`)
  - [ ] Non-root, read-only root filesystem, dropped capabilities, resource limits, healthchecks.
  - [ ] Internal network and loopback-only published ports as decided in D23.
  - [ ] `scripts/validate_live_promql.sh` and the README demo still work against the hardened stack.
- [ ] **8.8 Meta-monitoring and runbooks** (branch `phase8/8.8-meta-monitoring`)
  - [ ] Loop timestamp and duration metrics, `monitoring/alerts.yml`, `promtool` in CI, Grafana panel for firing alerts.
  - [ ] Runbooks in `docs/runbooks/` for every alert and procedure in section 10.
- [ ] **8.9 Drills and close-out in the chosen environment** (branch `phase8/8.9-close-out`)
  - [ ] Drills, each written down with date, steps and result in `docs/DRILLS.md`:
    - authentication negative test;
    - controller restart during a hold;
    - controller restart during an execution;
    - backup and restore;
    - release rollback;
    - loss of one application service;
    - loss of Prometheus;
    - kill switch engaged and disengaged.
  - [ ] Roadmap, README and continuation prompt updated; a plain statement of what the system is and is not ready for.

### Slice notes

(Added as slices land, as in Phase 7.)

## 12. Proposed service-level objectives (owner to confirm in 8.0)

Measured today only on the synthetic set; drills in 8.9 check them in the target environment. These are objectives for a demo-scale single host, not promises.

| Objective | Proposed target | Today's evidence |
| --- | --- | --- |
| Detection of a sustained injected fault | within 60 s | twin: detector `for` 20 s plus a 10 s interval |
| Correct leading diagnosis after detection | within 45 s | evaluation: mean 28 s, max 29 s |
| Unsafe proposals | 0 | evaluation: 0 |
| Self-healing loop alert when a component is down | within 2 m | none (8.8) |
| Restore from the latest backup | under 15 min, data loss at most 24 h | none (8.5, 8.9) |

## 13. Decisions (proposed, awaiting owner confirmation)

| ID | Question | Proposed answer |
| --- | --- | --- |
| D19 | What is the deployment target? | A single host (the owner's machine or one VM) running Docker Compose, operated by the owner. Every Phase 8 control is designed for that target. Kubernetes and managed cloud are out of scope unless the owner names a different target, which would re-plan slices 8.5 to 8.9. |
| D20 | How are users authenticated? | Static bearer tokens with roles, hashed in a token file mounted as a secret; stdlib only. No identity provider, OAuth or user database: they need a multi-user target that D19 does not have. |
| D21 | What does each role allow? | Section 5. Safe direction cheap: `operator` engages the kill switch, `admin` disengages it. |
| D22 | Which database? | Keep SQLite for both stores on the single host, with migrations, online backup and a restore test. Postgres only if D19 changes to a multi-host target. |
| D23 | What is reachable from outside the host? | Nothing: published ports bind to `127.0.0.1`. Only Grafana and the controller and recorder APIs are published. No TLS while loopback-only; remote access needs its own decision and a TLS proxy slice. |
| D24 | What happens to the controller's state on restart? | It persists (section 6). An interrupted execution is held, never retried. The stored kill-switch state beats the environment variable. |
| D25 | Where do alerts go? | Prometheus alert rules and a Grafana panel; no paging. Alertmanager only when the owner names a channel. |
| D26 | Is failure injection kept? | Yes, for demos and drills, but off by default and `admin` only, enabled by a separate Compose override. |
| D27 | Does Phase 8 add services or topologies? | No. The topology stays the three-service graph (already versioned as `self_healing_demo.v1` in the twin). Onboarding rules for new services wait for a later phase with a real second topology. |
| D28 | Who merges rule-version bumps? | The owner. The assistant may merge non-behavioural slices after CI under the D18 workflow, but a PR that bumps any `RULES_VERSION` waits for the owner's review and merge. This closes the gap that left C8 open. |
| D29 | Which lint and type tools? | `ruff` and `mypy`, as development dependencies only; mypy widened gradually. Image scanning through a pinned GitHub Action; nothing added to runtime images. |
| D30 | What workflow? | As D18: one branch and PR per slice, prefix `phase8/`, CI green, `main` always green, plus D28. |

## 14. Acceptance criteria

- [ ] The two Phase 7 promotion entries are signed by the owner or reverted.
- [ ] A threat model, an operational owner and the target environment are documented and confirmed.
- [ ] Without a valid token, nobody can approve, release a hold, change the kill switch, review an incident or inject a failure; with the wrong role, the request is refused and audited.
- [ ] Recorded approvers, releasers and reviewers are authenticated principals, not claims.
- [ ] No default or demo credential remains in any Compose file or config (tested).
- [ ] A controller restart cannot cause an action: holds, cooldowns, caps and the kill switch survive it, and an interrupted execution is held (tested and drilled).
- [ ] Audit tampering is detectable by `audit-verify`.
- [ ] Backup and restore of both stores is tested in CI and drilled in the target environment.
- [ ] Losing any self-healing component raises an alert within the SLO, and every alert has a runbook.
- [ ] CI runs lint, type checks, tests, image build and vulnerability scans; images are pinned.
- [ ] A release rollback has been drilled.
- [ ] Decision behaviour is unchanged except for `controller-rules.3`, which has an evaluation diff, a passing comparison and an owner-recorded review.
- [ ] Every drill result is written down in `docs/DRILLS.md`.

## 15. Out of scope

- Claiming production readiness outside the target named in D19, or based on unit tests alone.
- Kubernetes, managed cloud, service meshes, a secrets manager or an identity provider, unless D19 changes.
- Multi-host high availability or concurrent incidents.
- New action types, Docker socket access, or arbitrary command execution.
- A web UI for review or approval.
- Any ML or LLM component (the Phase 7 gate in `PHASE7_PLAN.md` section 10 still applies).
- New services or topologies (D27).

## 16. Risks

- **Locking the operator out during an incident.** A broken token file makes every write fail closed. Mitigations:
  - the kill switch is engaged with the lower role;
  - the runbook covers token rotation;
  - the ready probe reports auth misconfiguration before an incident does.
- **Golden and baseline churn from the store interface or new fields.** Mitigation: the twin uses the in-memory store; any golden or baseline change is a reviewed diff, and slices other than 8.6 must show none.
- **Scope creep into a platform project.** Mitigation: D19 limits the target; anything needing a different target is re-planned, not slipped in.
- **Restart logic introduces an unsafe action.** Mitigation: restart rules only deny or hold, never allow; restart tests and a drill.
- **Hardening breaks the demo.** Mitigation: `docker-compose.demo.yml` keeps the README demo working, and 8.7 re-runs the live PromQL script and the demo.
- **Overclaiming.** Mitigation: the close-out states exactly which target and which drills the evidence covers.

## 17. Exit criteria

Phase 8 is done when every acceptance box in section 14 is ticked with evidence from the D19 target. After that, any further phase (a second topology, multi-host deployment, or an ML component through the Phase 7 gate) needs its own plan and owner confirmation.
