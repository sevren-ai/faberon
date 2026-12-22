# Faberon: Future Improvements

**Status:** living backlog. Speculative ideas and deferred options. Not a commitment to build any of them. Near-term planned work lives in [roadmap.md](roadmap.md); stable architecture in [design.md](design.md).

Add an item when something is worth remembering and clearly not in the current roadmap. Promote an item into the roadmap (and a release doc) when it becomes real planned work.

## Execution backends beyond Slurm

Slurm is the primary path. The executor interface (`submit` / `status` / `cancel`) is the place other backends plug in. There is also a local executor for sequential experiments on a workstation.

Executors planned in future work:
- **Cloud batch**: adapters for cloud job APIs (for example AWS Batch, GCP Batch).
- **Kubernetes**: Jobs/CronJobs as the execution tier.

## Chat topology

Default is Pi on the login node next to the brain (see [design.md](design.md)).

- **Remote chat interface**: Pi on a laptop (or other machine) talking to Faberon over the network. Needs the API reachable off-host and the optional bearer token.

## CLI configuration

- **Swapping models without editing the config file.** The proposer's model comes from `model` in the config file. Users who swap models between campaigns could get a `faberon serve --model` flag that overrides it for that launch. The clean path threads the value as an explicit parameter through `create_app_slurm` / `create_app` into the proposer construction, not by mutating the config file from the CLI.

## Observability

- **LLM call tracing via Langfuse.** It could fit as an *addition* alongside Postgres once the agent chassis (Pydantic AI) is in the loop, for tracing the drafter's and judge's LLM calls (token cost, prompt versions, eval scores). Pydantic AI has Langfuse integration. Caveat: Langfuse is either SaaS (needs login-node egress, which is unverified, see [roadmap.md](roadmap.md)) or self-hosted (another service to operate), both of which cut against the minimal-infra, self-hosted-per-deployment stance in [design.md](design.md).

## Collaboration and tenancy

- Multi-user campaigns: per-user identity on events, per-user budgets, approval quorums.

## Durability and scale

- **JSONL mirror of the ledger.** v0.1.0 writes the ledger to Postgres only. A JSONL copy (the portable, human-readable export described in `design.md` §3) is deferred until there's a real consumer: an export job, an off-system reader, or a need to ship events somewhere Postgres doesn't reach. Adding it later is a `Ledger.append` change (write a line alongside the INSERT); the schema and `seq` ordering are unaffected.
- Migrate from DBOS to Temporal if multi-service scale or team-platform needs appear. Same Pydantic AI integration interface; bounded rearchitecture.
- Transient-failure retry policy for the campaign loop. v0.2.0 records the limitation: a submit exception halts the campaign, DBOS resumes on Faberon restart, and the human decides. A bounded retry policy (attempt counts, backoff, and what happens when the retry chain itself fails) needs design before implementation.
- Retention policy for the ledger and run artifacts (what to keep, for how long, and who decides).

## Research loop extensions

- **Frontier search policies.** The v0.5.0 proposer can expand the root or any finished experiment, including older and worse branches. Later research-strategy work can add explicit policies for pruning, budget share, age, and exploitation vs. exploration if proposer freedom alone is insufficient. The v0.5.0 ledger and worktrees already supply the lineage and checkout mechanics.
- Sandboxed code-writing worker (for example OpenHands SDK) once the agent authors enough experiment code to need containment.
- **Speculative idea generation during the wait.** Separate `ExperimentIdea` generation from concrete `ExperimentPatch` materialization. While jobs occupy every slot, the researcher can continuously generate a bounded durable pool of ideas with a parent, hypothesis, rationale, and expected effect, but no file contents. Ideas may reference in-flight experiments. When capacity opens, the proposer selects an idea using the latest lineage and generates its patch just in time. Materialization requires a finished parent, so stale implementations are not cached. Unselected ideas stay in workflow state; only selected, committed experiments enter the ledger. The remaining latency tradeoff is that code generation happens after a slot opens. Promotion point: the v0.6.0 design review, alongside other tree-search policies.
- In-run probes and actuators (live intervention during training) once post-hoc judgment stops sufficing. Two concrete forms: reading intermediate metric values from the run's output files while it trains, and pulling training curves from an experiment tracker (for example a wandb integration) so the agent can analyze loss curves, not just final scores.
- **Early kill of losing runs.** Once intermediate values or curves are visible (see the probes item), a run that is clearly losing can be cancelled before its walltime, returning the GPU hours to the budget. Matters most for large runs. Needs a judgment rule that acts mid-run (who decides, at what cadence, against which baseline) and executor support: `cancel` already exists in the interface, the open part is the decision policy.
- **Run-length scheduling: cheap probes vs. verification runs.** The plan fixes one walltime for every experiment. The agent could instead choose per experiment: short runs to screen ideas quickly, long runs to verify promising directions. Needs the walltime to become a proposer output (bounded by the plan), budget accounting that reflects the choice, and judgment that does not compare a short probe's metric against a long run's on equal terms.
- **CPU-only jobs (`gpus: 0`).** The plan schema requires at least one GPU per job and the Slurm executor always renders `--gres=gpu:N`, so a CPU-only experiment still allocates a cluster GPU for its whole walltime. Experiments whose command calls remote LLMs (for example agentic evals) need no GPU. Local dry runs need none either: the local executor already ignores `gpus`, though budget accounting still multiplies elapsed time by it. Allowing zero touches the plan schema and the sbatch render (omit `--gres`), and it changes budget semantics: GPU-hour accounting then burns nothing, so such a campaign is bounded only by `max_experiments` and walltime unless the budget gains a wall-clock component. CPU-only jobs may also want a different partition, which ties into the scheduler-knobs open question. Promotion point: a later executor design review.
- **Metric direction and definitions of best.** The v0.5.0 published head remains lower-is-better. The v0.6.0 design review covers `metric_direction: lower | higher` or a similar field, multi-metric and constraint-weighted rankings, free-text goals, and LLM-as-judge. The proposer can already use richer reasoning when choosing parents, but a richer published-head policy needs design.
- Adaptive `sacct` poll interval based on queue-wait estimates.
- Digest cadence and channel for campaign progress.
- Advisory vs. imperative default for injected ideas (imperative mode exists as a config flag; the default is still open).

## Testing

- **Parallel ledger tests.** The ledger tests share one `events` table, cleared per test with `TRUNCATE events RESTART IDENTITY`. That is safe for sequential execution but not for `pytest-xdist`: parallel workers would truncate each other's data. If we adopt xdist, switch the `ledger` fixture to per-test database isolation (each fixture creates and drops a unique `faberon_test_<uuid>` database, so the `Ledger` creates a fresh `events` table and no `TRUNCATE` is needed). Test-only change, no production-code impact.
