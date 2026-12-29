"""Tests for the executor's data contract."""

import pytest

from faberon.executor import SubmitRequest, SubmitResult


def _request(gpus: int) -> SubmitRequest:
    return SubmitRequest(
        argv=["python3", "train.py"],
        submission_key="campaign:1",
        walltime=10,
        gpus=gpus,
        output_path="/tmp/job.out",
        cwd="/tmp/repo",
        sha="0" * 40,
    )


def test_submit_models_accept_zero_gpus():
    """SubmitRequest and SubmitResult both accept zero GPUs."""
    assert _request(0).gpus == 0
    result = SubmitResult(job_id="job", gpus=0, walltime=10)
    assert result.gpus == 0


def test_submit_request_rejects_negative_gpus():
    with pytest.raises(ValueError):
        _request(-1)


def test_submit_result_rejects_negative_gpus():
    with pytest.raises(ValueError):
        SubmitResult(job_id="job", gpus=-1, walltime=10)
