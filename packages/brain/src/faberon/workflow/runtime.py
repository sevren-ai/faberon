"""Durable experiment workflow: submit, poll, parse, judge, record."""

import logging
import os
import re
from pathlib import Path

from dbos import DBOS

from ..executor import Executor, JobInfo, JobState, SubmitRequest, SubmitResult
from ..ledger import Ledger
from ..schema.events import Actor, Event, EventType
from ..schema.plan import Command
from .models import ExperimentResult, ExperimentSetup
from .tree import ensure_exclude

logger = logging.getLogger(__name__)


def _normalize_setup(setup: ExperimentSetup) -> ExperimentSetup:
    """Replace a bare-string command with its validated structured form."""
    if isinstance(setup.command, str):
        return setup.model_copy(
            update={"command": Command.model_validate(setup.command)}
        )
    return setup


@DBOS.dbos_class()
class Runtime:
    """Owns the executor, the ledger, and the durable experiment workflow.

    Construct one at process startup, register it with
    `DBOS.register_instance`, then `DBOS.launch()`.
    `config_name` uniquely identifies the instance for workflow recovery.
    """

    def __init__(self, executor: Executor, ledger: Ledger, config_name: str) -> None:
        self.executor = executor
        self.ledger = ledger
        self.config_name = config_name

    @DBOS.step()
    def submit_step(
        self,
        argv: list[str],
        submission_key: str,
        walltime: int,
        repo_path: str,
        sha: str,
        gpus: int,
        readonly_mounts: list[str],
    ) -> SubmitResult:
        """Start the job on the cluster. Idempotent on submission_key."""
        output_path = _get_job_log_path(repo_path, submission_key)
        _private_dir(output_path.parent)
        ensure_exclude(Path(repo_path), ".faberon/")
        request = SubmitRequest(
            argv=argv,
            submission_key=submission_key,
            walltime=walltime,
            gpus=gpus,
            output_path=str(output_path),
            cwd=repo_path,
            sha=sha,
            readonly_mounts=readonly_mounts,
        )
        return self.executor.submit(request)

    @DBOS.step()
    def cleanup_snapshot_step(self, repo_path: str, submission_key: str) -> None:
        """Drop the job's disposable snapshot and uv cache."""
        self.executor.cleanup(cwd=repo_path, submission_key=submission_key)

    @DBOS.step()
    def status_step(self, job_id: str) -> JobInfo:
        """Read the current status of the job from the cluster."""
        return self.executor.get_status(job_id)

    @DBOS.step()
    def parse_metric_step(
        self, repo_path: str, submission_key: str, metric_name: str
    ) -> float | None:
        """Read the job's log and parse the metric value.

        Returns None if the log is missing or no float could be parsed. The
        log is expected to print a line containing the metric name followed
        by a float, for example `val_bpb: 1.10`.
        """
        log = _get_job_log_path(repo_path, submission_key)
        try:
            stdout = log.read_text()
        except OSError:
            return None
        return _parse_metric(stdout, metric_name)

    @DBOS.step()
    def judge_step(
        self, metric_value: float | None, baseline: float, info: JobInfo
    ) -> tuple[str, str]:
        """Apply a simple keep/discard rule: lower is better (keep)."""
        if info.state != JobState.COMPLETED:
            return "discard", f"job {info.state.value}"
        if info.exit_code != 0:
            return "discard", f"job exit {info.exit_code}"
        if metric_value is None:
            return "discard", "metric unparseable"
        if metric_value < baseline:
            return "keep", f"metric {metric_value} beats best {baseline}"
        return "discard", f"metric {metric_value} does not beat best {baseline}"

    @DBOS.transaction()
    def record_event_step(self, event: Event) -> int:
        """Append one event to the ledger. Exactly-once via DBOS transaction."""
        return self.ledger.append_with_session(DBOS.sql_session, event)

    @DBOS.workflow()
    def run_experiment(self, setup: ExperimentSetup) -> ExperimentResult:
        """Run one experiment durably: submit, poll, parse, judge, record."""
        setup = _normalize_setup(setup)
        submitted = self.submit_step(
            setup.command.argv,
            setup.submission_key,
            setup.walltime,
            setup.repo_path,
            setup.sha,
            setup.gpus,
            setup.readonly_mounts,
        )
        job_id = submitted.job_id
        try:
            return self._run_after_submit(setup, submitted)
        except Exception:
            self._cleanup_if_terminal(job_id, setup.repo_path, setup.submission_key)
            raise

    def _cleanup_if_terminal(
        self, job_id: str, repo_path: str, submission_key: str
    ) -> None:
        """Best-effort cleanup on the error path; only when the job is terminal."""
        try:
            if self.executor.get_status(job_id).state.is_terminal:
                self.executor.cleanup(cwd=repo_path, submission_key=submission_key)
        except Exception:  # cleanup must never mask the original error
            logger.warning("snapshot cleanup for %s skipped", submission_key)

    def _run_after_submit(
        self, setup: ExperimentSetup, submitted: SubmitResult
    ) -> ExperimentResult:
        """Record, poll, clean up, parse, judge, record: everything post-submit."""
        job_id = submitted.job_id
        self.record_event_step(
            Event(
                campaign_id=setup.campaign_id,
                actor=Actor.AGENT,
                type=EventType.EXPERIMENT_SUBMITTED,
                reason=f"job {job_id} submitted",
                payload={
                    "job_id": job_id,
                    "index": setup.index,
                    "sha": setup.sha,
                    "command": setup.command.argv,
                },
            )
        )

        info = self.status_step(job_id)
        while not info.state.is_terminal:
            DBOS.sleep(setup.poll_interval_seconds)
            info = self.status_step(job_id)

        # The job is now terminal: clean up
        self.cleanup_snapshot_step(setup.repo_path, setup.submission_key)

        metric_value: float | None = None
        if info.state == JobState.COMPLETED and info.exit_code == 0:
            metric_value = self.parse_metric_step(
                setup.repo_path, setup.submission_key, setup.metric
            )

        judgment, reason = self.judge_step(metric_value, setup.baseline, info)
        exit_code_str = str(info.exit_code) if info.exit_code is not None else "n/a"
        metric_value_str = str(metric_value) if metric_value is not None else "n/a"

        self.record_event_step(
            Event(
                campaign_id=setup.campaign_id,
                actor=Actor.AGENT,
                type=EventType.EXPERIMENT_COMPLETED,
                reason=f"job {job_id} {info.state.value} exit={exit_code_str}",
                payload={
                    "job_id": job_id,
                    "index": setup.index,
                    "sha": setup.sha,
                    "command": setup.command.argv,
                    "state": info.state.value,
                    "exit_code": info.exit_code,
                    "elapsed_seconds": info.elapsed_seconds,
                    "gpus": submitted.gpus,
                    "walltime": submitted.walltime,
                },
            )
        )
        self.record_event_step(
            Event(
                campaign_id=setup.campaign_id,
                actor=Actor.AGENT,
                type=EventType.EXPERIMENT_JUDGED,
                reason=(
                    f"metric={metric_value_str} baseline={setup.baseline} "
                    f"judgment={judgment}"
                ),
                payload={
                    "job_id": job_id,
                    "index": setup.index,
                    "sha": setup.sha,
                    "metric_value": metric_value,
                    "baseline": setup.baseline,
                    "judgment": judgment,
                    "reason": reason,
                },
            )
        )
        return ExperimentResult(
            judgment=judgment,
            metric_value=metric_value,
            submitted=submitted,
            job_info=info,
        )


def _get_job_log_path(repo_path: str, submission_key: str) -> Path:
    """The job's log file: ``{repo}/.faberon/{submission_key}.out``.

    The metric command reads this file, so the path is stable and derived
    from the target repo, not from global config.
    """
    return Path(repo_path) / ".faberon" / f"{submission_key}.out"


def _private_dir(path: Path) -> None:
    """Create a directory readable only by its owner."""
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


# -XXX.YYe-Z
_FLOAT_RE = re.compile(r"-?\d+\.?\d*(?:[eE][-+]?\d+)?")


def _parse_metric(stdout: str, metric_name: str) -> float | None:
    """Return the last float on the last line that names the metric.

    Returns None if no line names the metric or no float is on it.
    """
    for line in reversed(stdout.splitlines()):
        if metric_name in line:
            nums = _FLOAT_RE.findall(line)
            if nums:
                return float(nums[-1])
    return None
