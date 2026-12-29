"""Internal models used for durable workflow runs."""

from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from ..executor import JobInfo, SubmitResult
from ..schema.constants import MIN_PROSE_LENGTH
from ..schema.plan import Command, ResearchPlan


class Proposal(BaseModel):
    """Validated replacement files, a title, and a research rationale."""

    files: dict[str, str] = Field(min_length=1)
    title: str = Field(min_length=3, max_length=55)
    rationale: str = Field(min_length=MIN_PROSE_LENGTH)

    @field_validator("files")
    @classmethod
    def _files_have_content(cls, files: dict[str, str]) -> dict[str, str]:
        if any(not content for content in files.values()):
            raise ValueError("replacement file content must not be empty")
        return files


class ExperimentResult(BaseModel):
    """Outcome of one experiment: what was submitted, how it ended, the verdict."""

    judgment: str
    metric_value: float | None
    submitted: SubmitResult
    job_info: JobInfo


class ExperimentSetup(BaseModel):
    """Everything ``run_experiment`` needs for one job."""

    campaign_id: UUID
    command: Command
    submission_key: str = Field(min_length=1)
    metric: str = Field(min_length=1)
    repo_path: str = Field(min_length=1)
    baseline: float
    poll_interval_seconds: float = Field(gt=0)
    walltime: int = Field(gt=0)  # in minutes
    index: int = Field(ge=1)
    sha: str = Field(min_length=1)
    gpus: int = Field(default=1, ge=1)
    readonly_mounts: list[str] = Field(default_factory=list)


class CampaignSetup(BaseModel):
    """Everything ``run_campaign`` needs. Wraps the accepted plan."""

    campaign_id: UUID
    plan: ResearchPlan
    poll_interval_seconds: float = Field(default=30.0, gt=0)
    repo_path: str = Field(min_length=1, default=".")
    branch: str = Field(min_length=1)
