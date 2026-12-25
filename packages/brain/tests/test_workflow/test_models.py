"""Tests for faberon.workflow.models."""

import uuid

import pytest

from faberon.schema.plan import Command
from faberon.workflow.models import ExperimentSetup
from faberon.workflow.runtime import _normalize_setup


def _setup_dict(**overrides) -> dict:
    data = {
        "campaign_id": uuid.uuid4(),
        "command": "python3 train.py",
        "submission_key": "key",
        "metric": "val_bpb",
        "repo_path": "/tmp/repo",
        "baseline": 1.0,
        "poll_interval_seconds": 1.0,
        "walltime": 10,
        "index": 1,
        "sha": "0" * 40,
        "gpus": 1,
    }
    data.update(overrides)
    return data


def test_legacy_string_command():
    """Checkpoints from before the structured command hold a bare string."""
    setup = ExperimentSetup.model_validate(_setup_dict())
    assert setup.command == Command(program="python3", args=["train.py"])


def test_pickled_legacy_instance():
    """The run_experiment recovery guard normalizes an unpickled old setup."""
    setup = ExperimentSetup.model_validate(_setup_dict())
    # model_copy skips validation, like pickle's restore of the old model.
    legacy = setup.model_copy(update={"command": "uv run train.py"})
    restored = _normalize_setup(legacy)
    assert restored.command == Command(program="uv", args=["run", "train.py"])
    # An already-structured setup passes through untouched.
    assert _normalize_setup(setup) is setup


def test_experiment_setup_zero_gpus():
    """CPU-only experiment checkpoints are valid; negative counts are not."""
    setup = ExperimentSetup.model_validate(_setup_dict(gpus=0))
    assert setup.gpus == 0
    with pytest.raises(ValueError):
        ExperimentSetup.model_validate(_setup_dict(gpus=-1))
