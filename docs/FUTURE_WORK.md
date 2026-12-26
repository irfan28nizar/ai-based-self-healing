# Future Work

What this project deliberately does not do, and why. Each item was out of scope for a final-year demonstration on one machine (decisions D19, D25 and D26 in [MASTER_ROADMAP.md](../MASTER_ROADMAP.md) section 5A).

| Area | Today | Future work |
| --- | --- | --- |
| Users and roles | One admin token for approve, kill switch, hold release and the recovery agent. The approver name on a proposal is a claim, not an identity. | Multiple users with roles (viewer, operator, admin), signed-in identities, per-user audit, approval by two people for risky actions. The code paths that need the token are already isolated in `services/shared/auth.py`, so adding identities replaces one dependency. |
| Database | SQLite on a volume for the incident recorder. | PostgreSQL with migrations, retention jobs, backup and restore, and queries across incidents. |
| API gateway | Services are called directly on their own ports. | A gateway for authentication, rate limiting and a single entry point. |
| Front end | Grafana only. | A purpose-built console for approving proposals and reviewing incidents. |
| Transport security | Plain HTTP on a private Compose network and `127.0.0.1` for the agent. | TLS everywhere, secret management instead of an environment variable. |
| Orchestration | Docker Compose, restart by a host-side agent. | Kubernetes (rollout restart, pod disruption budgets, horizontal scaling as a strategy), service mesh for fail-fast and load shedding. |
| Scale | Three services, one incident at a time. | More services and dependency graphs, concurrent incidents, correlation across incidents. |
| Learned detection | Isolation Forest per service, trained once on an hour of demo traffic, new model by manual retraining. | Scheduled retraining on rolling healthy data with drift checks, per-feature explanations, additional models (for example sequence models) compared in the same harness, a combined score across detectors. |
| Strategy simulation | Calibrated action models from a few live runs per fault and strategy; a fixed weighted score. | Calibration from every real incident, richer fault models (partial failures, retries), learning the score weights from operator choices. |
| Faults | Six injected fault classes. | Network partitions, disk and file-descriptor exhaustion, bad deployments and rollbacks, noisy neighbours. |
| Evaluation | Synthetic twin set and a small live set. | A large reviewed set of real incidents, with confidence intervals. |
| Hardening | Dry-run, approval, caps, holds, kill switches, audit. | Supply-chain scanning, container hardening, backup and restore drills, chaos testing in a staging environment, formal safety proofs for the action registry. |

None of the above is claimed. The project makes no statement about production readiness.
