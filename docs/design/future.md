# Faberon: Future Improvements

**Status:** living backlog. Speculative ideas and deferred options. Not a commitment to build any of them. Near-term planned work lives in [roadmap.md](roadmap.md); stable architecture in [design.md](design.md).

Add an item when something is worth remembering and clearly not in the current roadmap. Promote an item into the roadmap (and a release doc) when it becomes real planned work.

## Execution backends beyond Slurm

Slurm is the primary path. The executor interface (`submit` / `status` / `cancel`) is the place other backends plug in. There is also a local executor for sequential experiments on a workstation.

Executors planned in future work:
- **Cloud batch**: adapters for cloud job APIs (for example AWS Batch, GCP Batch).
- **Kubernetes**: Jobs/CronJobs as the execution tier.

## Container runtimes beyond pyxis

The container is unconditional: a Slurm cluster without a container plugin cannot run campaigns, and there is no containerless opt-out by design. Two alternate drivers keep that rule while covering more sites:

- **Apptainer on sites that allow it.** The sbatch render lives in one function so another runtime is a small PR. The reference cluster forbids it (non-setuid Apptainer needs unprivileged user namespaces, which are restricted there).
- **enroot direct invocation in the batch script.** Pyxis is only a convenience wrapper. The same user-space enroot that builds the image can run the job: `enroot start` with the snapshot, scratch, and data mounts, `--root` for the network drop, the NVIDIA hook for GPUs. A cluster with enroot but no pyxis plugin gets the full container boundary with no site changes. Same runtime family as the pyxis path, so the render, the mount layout, and the integration tests largely transfer.

## Container images

The deployment image is one per Faberon server today (`container_image`), built from a Containerfile packaged with the brain (`Containerfile.python` by default; `Containerfile.python-cuda` adds the CUDA toolkit for mixed campaigns).

- **Per-campaign container images.** A plan field selecting from an operator allowlist of approved images, validated at campaign creation with the same shape as `readonly_root` and the planned `allowed_programs`. Promote when one union image stops scaling: many toolchains, gigabytes of image that most campaigns never use. The packaged Containerfiles are the seed for the allowlist. v0.4.0.md names this out of scope for the security release.
- **Image inspection and selection UX.** `faberon image show` could report the configured path, source Containerfile and hash, current/stale status, and CUDA capability. Init could report an existing image and offer an explicit CPU/CUDA build choice instead of only discussing the image when none exists.
- [ ] Infrastructure failure classification: interpreter, mount, image, and toolchain failures pause the campaign with an actionable error. They never count as discarded experiments, consume the experiment cap, or trigger another LLM proposal.

## Cluster-side guardrails

- **Slurm account QoS limits.** Document and, where possible, enforce limits on per-job and aggregate GPUs, walltime, and concurrent jobs. Faberon's application-side caps can be bypassed by a compromised control plane. Scheduler-enforced limits would bound consumption to an auditable slice of the allocation. This needs site-specific policy decisions and Slurm administrator access.

## Chat topology

Default is Pi on the login node next to the brain (see [design.md](design.md)).

- **Remote chat interface**: Pi on a laptop (or other machine) talking to Faberon off-host. Use SSH Unix socket forwarding, or design a separately authenticated network transport.

## CLI configuration

- **Swapping models without editing the config file.** The proposer's model comes from `model` in the config file. Users who swap models between campaigns could get a `faberon serve --model` flag that overrides it for that launch. The clean path threads the value as an explicit parameter through `create_app_slurm` / `create_app` into the proposer construction, not by mutating the config file from the CLI.

## Observability

- **Direct run-log access.** A CLI command could locate a job log by campaign and experiment. `show` and failure events could include the log path so debugging does not require searching `.faberon/*.out`.
- **LLM call tracing via Langfuse.** It could fit as an *addition* alongside Postgres once the agent chassis (Pydantic AI) is in the loop, for tracing the drafter's and judge's LLM calls (token cost, prompt versions, eval scores). Pydantic AI has Langfuse integration. Caveat: Langfuse is either SaaS (needs login-node egress, which is unverified, see [roadmap.md](roadmap.md)) or self-hosted (another service to operate), both of which cut against the minimal-infra, self-hosted-per-deployment stance in [design.md](design.md).

## Collaboration and tenancy

- Multi-user campaigns: per-user identity on events, per-user budgets, approval quorums.

## Durability and scale

- **JSONL mirror of the ledger.** v0.1.0 writes the ledger to Postgres only. A JSONL copy (the portable, human-readable export described in `design.md` §3) is deferred until there's a real consumer: an export job, an off-system reader, or a need to ship events somewhere Postgres doesn't reach. Adding it later is a `Ledger.append` change (write a line alongside the INSERT); the schema and `seq` ordering are unaffected.
- Migrate from DBOS to Temporal if multi-service scale or team-platform needs appear. Same Pydantic AI integration interface; bounded rearchitecture.
- Transient-failure retry policy for the campaign loop. v0.2.0 records the limitation: a submit exception halts the campaign, DBOS resumes on Faberon restart, and the human decides. A bounded retry policy (attempt counts, backoff, and what happens when the retry chain itself fails) needs design before implementation.
- **Snapshot-safe Slurm requeue.** A requeued job currently reuses the snapshot its first attempt modified. Support requeue only after restoring a pristine snapshot for each attempt.
- Retention policy for the ledger and run artifacts (what to keep, for how long, and who decides).

## Research loop extensions

- **Drafter cache and mount discovery.** The drafter could inspect the experiment repo, identify required external caches, propose campaign-specific `readonly_mounts`, and validate required files and Hugging Face revisions before campaign creation.
- **Frontier exploration: several live branches per campaign.** The v0.2.0 loop keeps a single best: after every round there is one head to build on. The alternative is to keep several branch tips alive and continue experimenting on each reasonable branch, rather than picking a single winner every round. Each run is then judged against its own branch's parent, not against one global best. The ledger's sha and parent sha per experiment already record a tree, and the worktrees planned for v0.5.0 supply the checkout mechanics. Promotion point: the v0.5.0 design review; its open questions are in [roadmap.md](roadmap.md).
- Containerized code-writing worker (for example OpenHands SDK) once the agent authors enough experiment code to need containment.
- **Speculative proposal during the wait.** The campaign loop is sequential: propose, submit, poll until the job finishes, judge, propose again. While experiment N runs, the proposer could already design N+1 from N's in-flight commit and cache it. A keep verdict makes the cached proposal the next candidate; a discard throws it away. The ledger only records a proposal once it is committed and run, so speculation itself stays invisible. Promotion point: the v0.5.0 design review, alongside frontier exploration, since both depend on worktrees and both answer what the proposer does while the cluster is busy. Concurrent experiments may absorb most of the win, which argues for settling this after the queue lands.
- In-run probes and actuators (live intervention during training) once post-hoc judgment stops sufficing. Two concrete forms: reading intermediate metric values from the run's output files while it trains, and pulling training curves from an experiment tracker (for example a wandb integration) so the agent can analyze loss curves, not just final scores.
- **Early kill of losing runs.** Once intermediate values or curves are visible (see the probes item), a run that is clearly losing can be cancelled before its walltime, returning the GPU hours to the budget. Matters most for large runs. Needs a judgment rule that acts mid-run (who decides, at what cadence, against which baseline) and executor support: `cancel` already exists in the interface, the open part is the decision policy.
- **Run-length scheduling: cheap probes vs. verification runs.** The plan fixes one walltime for every experiment. The agent could instead choose per experiment: short runs to screen ideas quickly, long runs to verify promising directions. Needs the walltime to become a proposer output (bounded by the plan), budget accounting that reflects the choice, and judgment that does not compare a short probe's metric against a long run's on equal terms.
- **CPU-only jobs (`gpus: 0`).** The plan schema requires at least one GPU per job and the Slurm executor always renders `--gres=gpu:N`, so a CPU-only experiment still allocates a cluster GPU for its whole walltime. Experiments whose command calls remote LLMs (for example agentic evals) need no GPU. Local dry runs need none either: the local executor already ignores `gpus`, though budget accounting still multiplies elapsed time by it. Allowing zero touches the plan schema and the sbatch render (omit `--gres`), and it changes budget semantics: GPU-hour accounting then burns nothing, so such a campaign is bounded only by `max_experiments` and walltime unless the budget gains a wall-clock component. CPU-only jobs may also want a different partition, which ties into the scheduler-knobs open question. Promotion point: the v0.5.0 design review, alongside the executor-interface items.
- **Opt-in job network.** Every Slurm job drops its network with `unshare -n`: the exfiltration barrier that does not trust LLM-written code. Some experiments may need remote services (agentic evals calling LLM inference providers, API-driven benchmarks). Shape: a `network` plan field, default off, shown at creation confirmation, gated by an operator config key (`allow_network_jobs`; unset rejects plans that ask, same shape as `readonly_root`), and the executor skipping the `unshare -n` wrap when granted. Two prerequisites are easy to miss. Slurm submit already scrubs the config `[env]` credentials from the job environment. A job that calls an LLM still needs a dedicated, budget-limited key, never the brain's. And compute-node egress must exist at all: the egress probe that gates the epilog webhook answers that too. Until this lands, such jobs run on the local executor with network and full user privileges, so the gated Slurm option is the safer home, not a relaxation. Pairs with CPU-only jobs: agentic evals want egress and no GPU. Later hardening: host-allowlisted egress through a per-job forward proxy on the login node. We'll consider this only if/when we have a need for it.
- **Metric direction beyond lower-is-better.** The judge (`judge_step` in `runtime.py`) and the proposer prompt (`proposer.py`) hardcode "lower is better", matching `val_bpb`. Campaigns that maximize a metric (accuracy, throughput) have no way to say so. Options: a plan field such as `metric_direction: lower | higher` (default lower), or folding direction into the per-experiment expected metric movement the full judgment design records up front (design.md §3). Touches the plan schema, the judge, the proposer prompt, and the chat tool schema. Promotion point: the v0.6.0 design review, alongside the judgment-quality work.
- Adaptive `sacct` poll interval based on queue-wait estimates.
- Digest cadence and channel for campaign progress.
- Advisory vs. imperative default for injected ideas (imperative mode exists as a config flag; the default is still open).

## Testing

- **Parallel ledger tests.** The ledger tests share one `events` table, cleared per test with `TRUNCATE events RESTART IDENTITY`. That is safe for sequential execution but not for `pytest-xdist`: parallel workers would truncate each other's data. If we adopt xdist, switch the `ledger` fixture to per-test database isolation (each fixture creates and drops a unique `faberon_test_<uuid>` database, so the `Ledger` creates a fresh `events` table and no `TRUNCATE` is needed). Test-only change, no production-code impact.
