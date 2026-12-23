"""Campaign workflow tests: loop, hard caps, budget, cancel."""

import subprocess
import uuid
from collections.abc import Iterator

import pytest
from dbos import DBOS, DBOSConfig
from pydantic import ValidationError
from pydantic_ai.exceptions import ModelHTTPError, UnexpectedModelBehavior, UserError

from faberon import config
from faberon.ledger import Ledger
from faberon.schema import EventType, ResearchPlan, StopReason
from faberon.workflow import CampaignRunner, CampaignSetup, Runtime
from faberon.workflow.campaign import MAX_PROP_FAILS
from faberon.workflow.models import Proposal

from .._fakes import FakeExecutor, FakeProposer
from ..conftest import make_plan

pytestmark = pytest.mark.postgres


@pytest.fixture
def dbos() -> Iterator[None]:
    DBOS.destroy()
    dbos_config: DBOSConfig = {
        "name": "faberon-campaign-test",
        "system_database_url": config.database_url(),
        "application_database_url": config.database_url(),
        "run_admin_server": False,
        "log_level": "WARNING",
    }
    DBOS(config=dbos_config)
    DBOS.reset_system_database(truncate=True)
    connection = Ledger(config.database_url())._conn
    connection.execute("TRUNCATE events RESTART IDENTITY")
    connection.execute("TRUNCATE campaigns")
    yield
    DBOS.destroy()


def test_write_steps_refuse_wrong_branch(dbos, repo):
    """Commit and discard refuse to write off the campaign branch."""
    runtime = Runtime(
        FakeExecutor(),
        Ledger(config.database_url()),
        config_name=f"campaign-{uuid.uuid4().hex}",
    )
    DBOS.register_instance(runtime)
    runner = CampaignRunner(runtime, proposer=FakeProposer())
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "-C", str(repo), "checkout", "-b", "other"],
        check=True,
        capture_output=True,
    )
    (repo / "train.py").write_text("experiment\n")
    DBOS.launch()

    with pytest.raises(RuntimeError, match="not the campaign branch main"):
        runner.commit_step(repo, "main", "train.py", "exp 1: x")
    with pytest.raises(RuntimeError, match="not the campaign branch main"):
        runner.discard_step(repo, "main", head)


def test_campaign_stops_on_max_experiments(dbos, repo):
    """The loop stops at max_experiments and records each experiment's events."""
    # Create runtime with fake executor
    runtime = Runtime(
        FakeExecutor(elapsed_seconds=3600.0),
        Ledger(config.database_url()),
        config_name=f"campaign-{uuid.uuid4().hex}",
    )
    DBOS.register_instance(runtime)
    runner = CampaignRunner(
        runtime,
        proposer=FakeProposer(),
    )
    plan = make_plan()
    setup = CampaignSetup(
        campaign_id=uuid.uuid4(),
        plan=plan,
        poll_interval_seconds=0.05,
        repo_path=str(repo),
        branch="main",
    )
    DBOS.launch()

    stop_reason = runner.run_campaign(setup)

    assert stop_reason == StopReason.MAX_EXPERIMENTS.value
    ledger = Ledger(config.database_url())
    events = list(ledger.tail(setup.campaign_id))
    ledger.close()
    types = [e.type for e in events]
    assert types.count(EventType.EXPERIMENT_PROPOSED) == plan.max_experiments
    assert types.count(EventType.EXPERIMENT_SUBMITTED) == plan.max_experiments
    assert types.count(EventType.EXPERIMENT_JUDGED) == plan.max_experiments
    assert types.count(EventType.EXPERIMENT_DESIGNING) == plan.max_experiments
    assert types.count(EventType.CAMPAIGN_ENDED) == 1
    proposed = next(e for e in events if e.type == EventType.EXPERIMENT_PROPOSED)
    assert proposed.reason == "test proposal 1"
    assert proposed.payload["rationale"] == "rationale for test proposal 1"
    # completed/judged carry the same index and sha as their proposal.
    proposed_by_index = {
        e.payload["index"]: e.payload["sha"]
        for e in events
        if e.type == EventType.EXPERIMENT_PROPOSED
    }
    judged = [e for e in events if e.type == EventType.EXPERIMENT_JUDGED]
    assert [e.payload["index"] for e in judged] == sorted(proposed_by_index)
    assert all(
        e.payload["sha"] == proposed_by_index[e.payload["index"]] for e in judged
    )
    ended = next(e for e in events if e.type == EventType.CAMPAIGN_ENDED)
    assert ended.payload["stop_reason"] == "max_experiments"


def test_campaign_commits(dbos, repo, tmp_path):
    """The loop checks out the campaign's branch and commits there."""
    # One job log per experiment, each better than the last, so both
    # experiments keep and their commits stay on the branch.
    campaign_id = uuid.uuid4()
    log_dir = repo / ".faberon"
    log_dir.mkdir()
    (log_dir / f"{campaign_id}:1.out").write_text("val_bpb: 1.10\n")
    (log_dir / f"{campaign_id}:2.out").write_text("val_bpb: 1.00\n")
    main_sha = subprocess.run(
        ["git", "rev-parse", "main"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(["git", "branch", "work"], cwd=repo, check=True, capture_output=True)
    runtime = Runtime(
        FakeExecutor(),
        Ledger(config.database_url()),
        config_name=f"campaign-{uuid.uuid4().hex}",
    )
    DBOS.register_instance(runtime)
    runner = CampaignRunner(
        runtime,
        proposer=FakeProposer(),
    )
    setup = CampaignSetup(
        campaign_id=campaign_id,
        plan=make_plan(max_experiments=2),
        poll_interval_seconds=0.05,
        repo_path=str(repo),
        branch="work",
    )
    DBOS.launch()

    stop_reason = runner.run_campaign(setup)

    assert stop_reason == StopReason.MAX_EXPERIMENTS.value

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    # Newest first; both experiments keep, so nothing is reset away.
    log = git("log", "--format=%s", "work").splitlines()
    assert log[0] == "exp 2: test proposal 2"
    assert log[1] == "exp 1: test proposal 1"
    assert git("symbolic-ref", "--short", "HEAD") == "work"
    # The kept experiment commits are on the working branch; main did not move.
    assert git("rev-parse", "main") == main_sha
    assert git("rev-parse", "work~2") == main_sha


def test_experiment_tags(dbos, repo):
    """Every experiment commit is tagged, kept or discarded."""
    campaign_id = uuid.uuid4()
    log_dir = repo / ".faberon"
    log_dir.mkdir()
    # Experiment 1 does not beat the baseline and is discarded; 2 is kept.
    (log_dir / f"{campaign_id}:1.out").write_text("val_bpb: 1.50\n")
    (log_dir / f"{campaign_id}:2.out").write_text("val_bpb: 1.10\n")
    runtime = Runtime(
        FakeExecutor(),
        Ledger(config.database_url()),
        config_name=f"campaign-{uuid.uuid4().hex}",
    )
    DBOS.register_instance(runtime)
    runner = CampaignRunner(
        runtime,
        proposer=FakeProposer(),
    )
    setup = CampaignSetup(
        campaign_id=campaign_id,
        plan=make_plan(max_experiments=2),
        poll_interval_seconds=0.05,
        repo_path=str(repo),
        branch="main",
    )
    DBOS.launch()

    stop_reason = runner.run_campaign(setup)

    assert stop_reason == StopReason.MAX_EXPERIMENTS.value
    ledger = Ledger(config.database_url())
    events = list(ledger.tail(campaign_id))
    ledger.close()
    proposed = {
        e.payload["index"]: e.payload["sha"]
        for e in events
        if e.type == EventType.EXPERIMENT_PROPOSED
    }
    assert sorted(proposed) == [1, 2]

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    # Both tags resolve to the commits the ledger recorded.
    for index, sha in proposed.items():
        assert git("rev-parse", f"faberon/{campaign_id}/exp-{index}") == sha
    # The discarded commit left the branch but stays reachable through its tag.
    log = git("log", "--format=%H")
    assert proposed[1] not in log
    assert proposed[2] in log


def test_proposal_title_max_length():
    """A title over 55 characters is rejected at the model boundary."""
    with pytest.raises(ValidationError):
        Proposal(content="print('x')\n", title="x" * 56, rationale="a rationale")


def test_campaign_survives_failed_proposer(dbos, repo, tmp_path):
    """A failed propose step is recorded and skipped, not fatal and not counted."""
    campaign_id = uuid.uuid4()
    log_dir = repo / ".faberon"
    log_dir.mkdir()
    (log_dir / f"{campaign_id}:1.out").write_text("val_bpb: 1.10\n")
    (log_dir / f"{campaign_id}:2.out").write_text("val_bpb: 1.00\n")

    class FlakyProposer(FakeProposer):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def propose(
            self,
            campaign_id: uuid.UUID,
            plan: ResearchPlan,
            current_content: str,
        ) -> Proposal:
            self.calls += 1
            if self.calls == 1:
                raise TimeoutError("proposer call exceeded 600 seconds")
            if self.calls == 3:
                raise UnexpectedModelBehavior("maximum output retries")
            if self.calls == 4:
                raise ModelHTTPError(503, "test-model", body="overloaded")
            return super().propose(campaign_id, plan, current_content)

    runtime = Runtime(
        FakeExecutor(),
        Ledger(config.database_url()),
        config_name=f"campaign-{uuid.uuid4().hex}",
    )
    DBOS.register_instance(runtime)
    proposer = FlakyProposer()
    runner = CampaignRunner(runtime, proposer=proposer)
    setup = CampaignSetup(
        campaign_id=campaign_id,
        plan=make_plan(max_experiments=2),
        poll_interval_seconds=0.05,
        repo_path=str(repo),
        branch="main",
    )
    DBOS.launch()

    stop_reason = runner.run_campaign(setup)

    assert stop_reason == StopReason.MAX_EXPERIMENTS.value
    ledger = Ledger(config.database_url())
    events = list(ledger.tail(setup.campaign_id))
    ledger.close()
    # started designing 5 times, 3 of which failed
    assert proposer.calls == 5
    designed = [e for e in events if e.type == EventType.EXPERIMENT_DESIGNING]
    assert len(designed) == 5
    failed = [e for e in events if e.type == EventType.EXPERIMENT_PROPOSE_FAILED]
    assert [e.payload["error"] for e in failed] == [
        "TimeoutError",
        "UnexpectedModelBehavior",
        "ModelHTTPError",
    ]
    # proposed and ran 2 experiments succesfully
    proposed = [e for e in events if e.type == EventType.EXPERIMENT_PROPOSED]
    assert [e.payload["index"] for e in proposed] == [1, 2]
    ended = next(e for e in events if e.type == EventType.CAMPAIGN_ENDED)
    assert ended.payload["experiments_done"] == 2


def test_campaign_ends_max_propose_failure(dbos, repo, tmp_path):
    """A proposer that fails on every call ends the campaign with 'error'."""

    class AlwaysFailProposer(FakeProposer):
        def propose(
            self,
            campaign_id: uuid.UUID,
            plan: ResearchPlan,
            current_content: str,
        ) -> Proposal:
            raise TimeoutError("proposer call exceeded 600 seconds")

    runtime = Runtime(
        FakeExecutor(),
        Ledger(config.database_url()),
        config_name=f"campaign-{uuid.uuid4().hex}",
    )
    DBOS.register_instance(runtime)
    runner = CampaignRunner(runtime, proposer=AlwaysFailProposer())
    campaign_id = uuid.uuid4()
    setup = CampaignSetup(
        campaign_id=campaign_id,
        plan=make_plan(),
        poll_interval_seconds=0.05,
        repo_path=str(repo),
        branch="main",
    )
    DBOS.launch()

    stop_reason = runner.run_campaign(setup)

    assert stop_reason == StopReason.ERROR.value
    ledger = Ledger(config.database_url())
    events = list(ledger.tail(campaign_id))
    ledger.close()
    ended = next(e for e in events if e.type == EventType.CAMPAIGN_ENDED)
    assert ended.payload["stop_reason"] == "error"
    assert ended.payload["experiments_done"] == 0
    failed = [e for e in events if e.type == EventType.EXPERIMENT_PROPOSE_FAILED]
    assert len(failed) == MAX_PROP_FAILS
    # No experiment ever ran: no proposals, no submissions.
    assert not [e for e in events if e.type == EventType.EXPERIMENT_PROPOSED]
    assert not [e for e in events if e.type == EventType.EXPERIMENT_SUBMITTED]


def test_campaign_dies_on_misconfiguration(dbos, repo, tmp_path):
    """A UserError kills the campaign and records a terminal 'error' event."""

    class BrokenProposer(FakeProposer):
        def propose(
            self,
            campaign_id: uuid.UUID,
            plan: ResearchPlan,
            current_content: str,
        ) -> Proposal:
            raise UserError("bad model string")

    runtime = Runtime(
        FakeExecutor(),
        Ledger(config.database_url()),
        config_name=f"campaign-{uuid.uuid4().hex}",
    )
    DBOS.register_instance(runtime)
    runner = CampaignRunner(runtime, proposer=BrokenProposer())
    campaign_id = uuid.uuid4()
    setup = CampaignSetup(
        campaign_id=campaign_id,
        plan=make_plan(max_experiments=1),
        poll_interval_seconds=0.05,
        repo_path=str(repo),
        branch="main",
    )
    DBOS.launch()

    with pytest.raises(UserError):
        runner.run_campaign(setup)

    ledger = Ledger(config.database_url())
    events = list(ledger.tail(campaign_id))
    ledger.close()
    crashed = next(e for e in events if e.type == EventType.CAMPAIGN_CRASHED)
    assert crashed.payload["error"] == "UserError"
    assert "bad model string" in crashed.reason
    ended = next(e for e in events if e.type == EventType.CAMPAIGN_ENDED)
    assert ended.payload["stop_reason"] == "error"


def test_campaign_dies_on_binary_target(dbos, repo):
    """A target that is not text ends the campaign with a clear crash event."""
    (repo / "weights.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00")
    runtime = Runtime(
        FakeExecutor(),
        Ledger(config.database_url()),
        config_name=f"campaign-{uuid.uuid4().hex}",
    )
    DBOS.register_instance(runtime)
    runner = CampaignRunner(runtime, proposer=FakeProposer())
    campaign_id = uuid.uuid4()
    setup = CampaignSetup(
        campaign_id=campaign_id,
        plan=make_plan(max_experiments=1, target_file="weights.bin"),
        poll_interval_seconds=0.05,
        repo_path=str(repo),
        branch="main",
    )
    DBOS.launch()

    with pytest.raises(ValueError, match="not a UTF-8 text file"):
        runner.run_campaign(setup)

    ledger = Ledger(config.database_url())
    events = list(ledger.tail(campaign_id))
    ledger.close()
    crashed = next(e for e in events if e.type == EventType.CAMPAIGN_CRASHED)
    assert crashed.payload["error"] == "ValueError"
    assert "weights.bin" in crashed.reason
    ended = next(e for e in events if e.type == EventType.CAMPAIGN_ENDED)
    assert ended.payload["stop_reason"] == "error"


def test_campaign_stops_on_budget(dbos, repo, tmp_path):
    """The loop stops once burned GPU-hours reach the budget."""
    runtime = Runtime(
        FakeExecutor(elapsed_seconds=7200.0),  # 2 GPU-hours per job
        Ledger(config.database_url()),
        config_name=f"campaign-{uuid.uuid4().hex}",
    )
    DBOS.register_instance(runtime)
    runner = CampaignRunner(
        runtime,
        proposer=FakeProposer(),
    )
    setup = CampaignSetup(
        campaign_id=uuid.uuid4(),
        plan=make_plan(budget_gpu_hours=7.0, max_experiments=10),
        poll_interval_seconds=0.05,
        repo_path=str(repo),
        branch="main",
    )
    DBOS.launch()

    stop_reason = runner.run_campaign(setup)

    assert stop_reason == StopReason.BUDGET_EXHAUSTED.value
    ledger = Ledger(config.database_url())
    events = list(ledger.tail(setup.campaign_id))
    ledger.close()
    ended = next(e for e in events if e.type == EventType.CAMPAIGN_ENDED)
    assert ended.payload["stop_reason"] == "budget_exhausted"
    # Each job burns 2 GPU-hours (7200 s x 1 GPU). After experiment 4 the
    # total is 8 >= budget 7, so the loop ends the campaign before the 5th.
    assert ended.payload["experiments_done"] == 4


def test_campaign_zero_gpu_budget(dbos, repo):
    """A disabled GPU budget leaves max_experiments as the campaign cap."""
    runtime = Runtime(
        FakeExecutor(elapsed_seconds=3600.0),
        Ledger(config.database_url()),
        config_name=f"campaign-{uuid.uuid4().hex}",
    )
    DBOS.register_instance(runtime)
    runner = CampaignRunner(runtime, proposer=FakeProposer())
    setup = CampaignSetup(
        campaign_id=uuid.uuid4(),
        plan=make_plan(budget_gpu_hours=0, max_experiments=2, gpus=0),
        poll_interval_seconds=0.05,
        repo_path=str(repo),
        branch="main",
    )
    DBOS.launch()

    stop_reason = runner.run_campaign(setup)

    assert stop_reason == StopReason.MAX_EXPERIMENTS.value
    ledger = Ledger(config.database_url())
    events = list(ledger.tail(setup.campaign_id))
    ledger.close()
    ended = next(e for e in events if e.type == EventType.CAMPAIGN_ENDED)
    assert ended.payload["experiments_done"] == 2
    assert ended.payload["gpu_hours_burned"] == 0
    completed = [e for e in events if e.type == EventType.EXPERIMENT_COMPLETED]
    assert [e.payload["gpus"] for e in completed] == [0, 0]


def test_campaign_gpu_budget(dbos, repo):
    runtime = Runtime(
        FakeExecutor(elapsed_seconds=3600.0),  # 1 wall-clock hour per job
        Ledger(config.database_url()),
        config_name=f"campaign-{uuid.uuid4().hex}",
    )
    DBOS.register_instance(runtime)
    runner = CampaignRunner(runtime, proposer=FakeProposer())
    setup = CampaignSetup(
        campaign_id=uuid.uuid4(),
        plan=make_plan(budget_gpu_hours=10.0, max_experiments=10, gpus=4),
        poll_interval_seconds=0.05,
        repo_path=str(repo),
        branch="main",
    )
    DBOS.launch()

    stop_reason = runner.run_campaign(setup)

    assert stop_reason == StopReason.BUDGET_EXHAUSTED.value
    ledger = Ledger(config.database_url())
    events = list(ledger.tail(setup.campaign_id))
    ledger.close()
    ended = next(e for e in events if e.type == EventType.CAMPAIGN_ENDED)
    # Each job burns 4 GPU-hours (3600 s x 4 GPUs). After experiment 3 the
    # total is 12 >= budget 10, so the loop ends the campaign before the 4th.
    assert ended.payload["experiments_done"] == 3
    assert ended.payload["gpu_hours_burned"] == pytest.approx(12.0)
    completed = [e for e in events if e.type == EventType.EXPERIMENT_COMPLETED]
    assert [e.payload["gpus"] for e in completed] == [4, 4, 4]


def test_ledger_clamped_gpu(dbos, repo):
    """When the executor clamps the GPU count, the ledger records the
    effective count and the budget uses it."""
    runtime = Runtime(
        FakeExecutor(elapsed_seconds=3600.0, max_gpus=2),  # clamps 4 -> 2
        Ledger(config.database_url()),
        config_name=f"campaign-{uuid.uuid4().hex}",
    )
    DBOS.register_instance(runtime)
    runner = CampaignRunner(runtime, proposer=FakeProposer())
    setup = CampaignSetup(
        campaign_id=uuid.uuid4(),
        plan=make_plan(budget_gpu_hours=10.0, max_experiments=10, gpus=4),
        poll_interval_seconds=0.05,
        repo_path=str(repo),
        branch="main",
    )
    DBOS.launch()

    stop_reason = runner.run_campaign(setup)

    assert stop_reason == StopReason.BUDGET_EXHAUSTED.value
    ledger = Ledger(config.database_url())
    events = list(ledger.tail(setup.campaign_id))
    ledger.close()
    ended = next(e for e in events if e.type == EventType.CAMPAIGN_ENDED)
    # Each job burns 2 GPU-hours (3600 s x 2 GPUs after clamping). After
    # experiment 5 the total is 10 >= budget 10, so the loop ends the
    # campaign before the 6th. Unclamped accounting would stop after 3.
    assert ended.payload["experiments_done"] == 5
    assert ended.payload["gpu_hours_burned"] == pytest.approx(10.0)
    completed = [e for e in events if e.type == EventType.EXPERIMENT_COMPLETED]
    assert [e.payload["gpus"] for e in completed] == [2, 2, 2, 2, 2]
    assert [e.payload["walltime"] for e in completed] == [10, 10, 10, 10, 10]


def test_campaign_reads_metric_from_job_log(dbos, repo, tmp_path):
    """The judgment parses the metric from the job log the executor wrote."""
    # The metric is parsed from the job log the executor writes:
    # {repo}/.faberon/{submission_key}.out.
    campaign_id = uuid.uuid4()
    log_dir = repo / ".faberon"
    log_dir.mkdir()
    (log_dir / f"{campaign_id}:1.out").write_text("val_bpb: 1.10\n")
    runtime = Runtime(
        FakeExecutor(),
        Ledger(config.database_url()),
        config_name=f"campaign-{uuid.uuid4().hex}",
    )
    DBOS.register_instance(runtime)
    runner = CampaignRunner(
        runtime,
        proposer=FakeProposer(),
    )
    setup = CampaignSetup(
        campaign_id=campaign_id,
        plan=make_plan(max_experiments=1),
        poll_interval_seconds=0.05,
        repo_path=str(repo),
        branch="main",
    )
    DBOS.launch()

    stop_reason = runner.run_campaign(setup)

    assert stop_reason == StopReason.MAX_EXPERIMENTS.value
    ledger = Ledger(config.database_url())
    events = list(ledger.tail(setup.campaign_id))
    ledger.close()
    judged = next(e for e in events if e.type == EventType.EXPERIMENT_JUDGED)
    assert judged.payload["judgment"] == "keep"
    assert judged.payload["metric_value"] == 1.10
    assert judged.payload["index"] == 1

    # Assert that the ledger records the exact command that ran
    completed = next(e for e in events if e.type == EventType.EXPERIMENT_COMPLETED)
    assert completed.payload["command"] == setup.plan.command.argv


def test_campaign_ends_on_cancel(dbos, repo):
    """A cancelled campaign ends with stop_reason ``cancelled`` by the human."""
    runtime = Runtime(
        FakeExecutor(),
        Ledger(config.database_url()),
        config_name=f"campaign-{uuid.uuid4().hex}",
    )
    DBOS.register_instance(runtime)
    runner = CampaignRunner(
        runtime,
        proposer=FakeProposer(),
    )
    campaign_id = uuid.uuid4()
    setup = CampaignSetup(
        campaign_id=campaign_id,
        plan=make_plan(),
        poll_interval_seconds=0.05,
        repo_path=str(repo),
        branch="main",
    )
    DBOS.launch()

    # Start with the real workflow id (what the API layer does), then
    # signal it: send requires the workflow to exist.
    from dbos import SetWorkflowID

    with SetWorkflowID(str(campaign_id)):
        handle = DBOS.start_workflow(runner.run_campaign, setup)
    DBOS.send(str(campaign_id), "cancel", "cancel")
    stop_reason = handle.get_result()

    assert stop_reason == StopReason.CANCELLED.value
    ledger = Ledger(config.database_url())
    events = list(ledger.tail(campaign_id))
    ledger.close()
    ended = events[-1]
    assert ended.type == EventType.CAMPAIGN_ENDED
    assert ended.payload["stop_reason"] == "cancelled"
    assert ended.actor.value == "human"
