"""Tests for faberon.schema.plan."""

import pytest
from pydantic import ValidationError

from faberon.schema import (
    MIN_PROSE_LENGTH,
    ResearchPlan,
    resolve_readonly_mounts,
    resolve_target_in_repo,
)


def _minimal_plan(**overrides) -> ResearchPlan:
    data = {
        "goal": "Beat the measured val_bpb baseline on autoresearch.",
        "command": "uv run train.py",
        "target_file": "train.py",
        "metric": "val_bpb",
        "baseline": 1.23,
        "budget_gpu_hours": 10.0,
        "max_experiments": 6,
        "max_concurrency": 1,
        "walltime": 10,
    }
    data.update(overrides)
    return ResearchPlan.model_validate(data)


def test_plan_round_trip():
    """A plan is unchanged after a JSON round trip."""
    plan = _minimal_plan()
    restored = ResearchPlan.model_validate_json(plan.model_dump_json())
    assert restored == plan


def test_plan_rejects_blank_goal():
    """An empty goal is rejected."""
    with pytest.raises(ValidationError):
        _minimal_plan(goal="")


def test_plan_goal_min_length():
    """A goal below the prose floor is rejected; one at the floor passes."""
    with pytest.raises(ValidationError):
        _minimal_plan(goal="x" * (MIN_PROSE_LENGTH - 1))
    plan = _minimal_plan(goal="x" * MIN_PROSE_LENGTH)
    assert len(plan.goal) == MIN_PROSE_LENGTH


def test_plan_rejects_non_positive_budget():
    """A zero budget is rejected."""
    with pytest.raises(ValidationError):
        _minimal_plan(budget_gpu_hours=0)


def test_plan_rejects_non_positive_max_experiments():
    """Zero max_experiments is rejected."""
    with pytest.raises(ValidationError):
        _minimal_plan(max_experiments=0)


def test_plan_gpus_defaults_to_one():
    assert _minimal_plan().gpus == 1


def test_plan_rejects_non_positive_gpus():
    with pytest.raises(ValidationError):
        _minimal_plan(gpus=0)


def test_plan_requires_target_file():
    """The plan names the file the proposer edits; there is no hidden default."""
    data = _minimal_plan().model_dump(mode="json")
    del data["target_file"]
    with pytest.raises(ValidationError):
        ResearchPlan.model_validate(data)
    with pytest.raises(ValidationError):
        _minimal_plan(target_file="")


def test_plan_target_file_any_type():
    """The target may be any single file"""
    plan = _minimal_plan(target_file="train.sh")
    assert plan.target_file == "train.sh"


def test_plan_metric_bare_name():
    """Metric names should be atomic and not include comments or spaces."""
    with pytest.raises(ValidationError):
        _minimal_plan(metric="val_bpb (lower = better)")
    with pytest.raises(ValidationError):
        _minimal_plan(metric="val_bpb(lower=better)")
    plan = _minimal_plan(metric="train/val_bpb")
    assert plan.metric == "train/val_bpb"


def test_resolve_target_in_repo_accepts_nested(tmp_path):
    """A relative path that stays inside the repo resolves under it."""
    resolved = resolve_target_in_repo(str(tmp_path), "src/train.py")
    assert resolved == (tmp_path / "src/train.py").resolve()


def test_resolve_target_in_repo_rejects_absolute(tmp_path):
    """An absolute target path is rejected."""
    with pytest.raises(ValueError, match="relative path"):
        resolve_target_in_repo(str(tmp_path), "/etc/passwd")


def test_resolve_target_in_repo_rejects_traversal(tmp_path):
    """``..`` that escapes the repo root is rejected."""
    with pytest.raises(ValueError, match="inside the repo"):
        resolve_target_in_repo(str(tmp_path), "../outside.py")


def test_resolve_readonly_mounts_empty():
    """No mounts is always valid, with or without a configured root."""
    assert resolve_readonly_mounts(None, []) == []
    assert resolve_readonly_mounts("/data", []) == []


def test_resolve_no_readonly_root(tmp_path):
    """Without a configured root, any mount is rejected."""
    with pytest.raises(ValueError, match="no Faberon readonly_root"):
        resolve_readonly_mounts(None, [str(tmp_path)])


def test_resolve_readonly_mounts(tmp_path):
    """A directory under the root resolves, including through inner dotdot."""
    data = tmp_path / "data" / "imagenet"
    data.mkdir(parents=True)
    assert resolve_readonly_mounts(
        str(tmp_path / "data"), [str(data / ".." / "imagenet")]
    ) == [str(data)]


def test_resolve_readonly_mounts_relative(tmp_path):
    """Mounts must be absolute paths."""
    with pytest.raises(ValueError, match="must be absolute"):
        resolve_readonly_mounts(str(tmp_path), ["data/imagenet"])


def test_resolve_readonly_mounts_escape(tmp_path):
    """A mount outside the root is rejected, including via symlink."""
    root = tmp_path / "data"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(ValueError, match="escapes readonly_root"):
        resolve_readonly_mounts(str(root), [str(outside)])
    link = root / "link"
    link.symlink_to(outside)
    with pytest.raises(ValueError, match="escapes readonly_root"):
        resolve_readonly_mounts(str(root), [str(link)])


def test_resolve_readonly_mounts_directory(tmp_path):
    """A mount must exist as a directory at creation time."""
    with pytest.raises(ValueError, match="not a directory"):
        resolve_readonly_mounts(str(tmp_path), [str(tmp_path / "missing")])


def test_resolve_target_in_repo_allows_inner_dotdot(tmp_path):
    """``..`` that stays inside the repo is fine."""
    resolved = resolve_target_in_repo(str(tmp_path), "sub/../train.py")
    assert resolved == (tmp_path / "train.py").resolve()
