# Faberon: Roadmap

**Status:** living document. Features planned for the near future, plus open questions that affect that work. Updated whenever plans or decisions change, by humans or by agents (see `AGENTS.md`). Stable architecture lives in [design.md](design.md). Speculative ideas and deferred options live in [future.md](future.md). This doc is not a history: git records what shipped and why.

**Current focus:**
* v0.4.0 (security): [v0.4.0.md](v0.4.0.md).

## Phases

A version is a milestone release, not the whole roadmap. Each phase becomes its own version with its own design doc when its design review happens.

- **v0.4.0: security.** Contain the three attack surfaces: LLM-written code (container sandboxing, static policy on proposals), API access (structured `command`, Unix socket auth), and local executor (resource limits, confined working directory, optional Docker container). See [v0.4.0.md](v0.4.0.md).
- **v0.5.0: parallel, multi-file experiments.** A per-campaign concurrency limit, rolling submissions, isolated git worktrees, and multi-file proposals with scoped commits. The proposer chooses the root or any finished experiment as each parent. The ledger records outcomes and metrics without a keep/discard judgment. The published branch tracks the lowest measured metric independently of parent selection. See [v0.5.0.md](v0.5.0.md).
- **v0.6.0: research strategy + quality.** Continuous speculative idea generation while jobs run, using a bounded durable candidate pool. Ideas may reference in-flight experiments. When capacity opens and admission allows it, the proposer selects an idea against the latest lineage and materializes its concrete code patch just in time; materialization still requires a finished parent. Also further tree-search policies, metric direction and richer definitions of best, free-text goals and LLM-as-judge, robust confidence measures, repeated-run aggregation, eval-suite non-regression, constraint-aware exploration, living notes, and free-text stop conditions.

## Open Questions

Questions that affect near-term work. Broader deferred ideas belong in [future.md](future.md).

- Compute-node to login-node HTTP egress: gates the epilog webhook planned for later operation work.
- Single-machine lifecycle mechanics: later operation work ships `faberon start` / `faberon stop` (background-by-default, foreground escape hatch) and Postgres bootstrap, one lifecycle for both processes. The open questions are mechanical: how `faberon start` detaches (double-fork vs. supervisor), where logs and pid records live (a state dir, following the local executor's on-disk pid pattern), and who restarts each process after a reboot (systemd units where the user controls them, `faberon start` ensuring Postgres otherwise). Until then the workstation runbook documents the manual `scripts/db/` scripts and the README's tmux/screen advice.
- Executor-interface pressure: scheduler-specific knobs (`--partition`, QoS) must stay behind the executor interface now that two executors exist. The later executor design review decides what, if anything, enters the shared `SubmitRequest` vs. stays adapter config. `--time` walltime is already pulled forward to v0.2.0.
- Constraint-aware exploration: constraint-driven search (e.g. edge models that must fit a size or memory budget) needs constraints distinct from the scored objective. Settles where the constraint lives in the plan and proposer context, and whether any constraint also needs a hard control-plane gate.
- Stochastic metrics and repeated runs: experiment results fluctuate with seed and data order, so one run per experiment can mislead exploration. Settles at the v0.6.0 design review: how repetitions are configured (a plan field, fixed per campaign vs. proposer-chosen per experiment), which aggregate the proposer sees (median or trimmed mean, and how it composes with the robust confidence measure), and how budget and `max_experiments` account for repetitions (one experiment costing N runs).
- Frontier search policies: v0.5.0 lets the proposer expand the root or any finished experiment. The v0.6.0 design review decides whether additional policies are needed for pruning, budget share, age, and exploitation vs. exploration. It also covers candidate-pool sizing, duplicate suppression, idea selection, and what `campaign.ended` reports when several branches survive.
