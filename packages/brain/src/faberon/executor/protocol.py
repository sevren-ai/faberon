"""Job executor contract: submit, poll status, cancel."""

import re
from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, Field, model_validator

_JOB_ID_SAFE = re.compile(r"[^A-Za-z0-9._-]")


def _sanitize_job_id(job_id: str) -> str:
    return _JOB_ID_SAFE.sub("_", job_id)


class JobState(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self in _TERMINAL_STATES


_TERMINAL_STATES = frozenset((JobState.COMPLETED, JobState.FAILED, JobState.CANCELLED))


class SubmitRequest(BaseModel):
    """Request to start a job."""

    argv: list[str] = Field(min_length=1)
    submission_key: str = Field(min_length=1)
    walltime: int = Field(gt=0)  # in minutes
    gpus: int = Field(default=1, ge=1)
    output_path: str = Field(min_length=1)
    cwd: str = Field(min_length=1)
    sha: str = Field(min_length=1)
    readonly_mounts: list[str] = Field(default_factory=list)


class SubmitResult(BaseModel):
    """What a submit actually started: the job id and the values in effect
    (after potential clamping)."""

    job_id: str = Field(min_length=1)
    gpus: int = Field(ge=1)
    walltime: int = Field(gt=0)  # in minutes


class JobInfo(BaseModel):
    """All current info of a certain job."""

    job_id: str
    state: JobState
    exit_code: int | None = None
    elapsed_seconds: float | None = None

    @model_validator(mode="after")
    def _terminal_implies_elapsed(self) -> JobInfo:
        # terminal state should have elapsed_seconds set
        if self.state.is_terminal and self.elapsed_seconds is None:
            raise ValueError("elapsed_seconds is required on terminal jobs")
        return self


class Executor(Protocol):
    def submit(self, request: SubmitRequest) -> SubmitResult:
        """Start a job. Same submission_key returns the same result."""

    def get_status(self, job_id: str) -> JobInfo:
        """Return the current status of a job."""

    def cancel(self, job_id: str) -> None:
        """Cancel a job if it is still running."""

    def cleanup(self, *, cwd: str, submission_key: str) -> None:
        """Release per-job resources (the repo snapshot) after a terminal state."""
