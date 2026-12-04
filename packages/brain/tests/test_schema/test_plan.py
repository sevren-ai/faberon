"""Tests for faberon.schema.plan."""

import pytest
from pydantic import ValidationError

from faberon.schema import (
    MIN_PROSE_LENGTH,
    Command,
    ResearchPlan,
    resolve_target_in_repo,
)
from faberon.schema.plan import check_command_script


def _minimal_plan(**overrides) -> ResearchPlan:
    data = {
        "goal": "Beat the measured val_bpb baseline on autoresearch.",
        "command": {"program": "uv", "args": ["run", "train.py"]},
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


def test_command_string_split():
    """A bare string command is split shell-style into program and args."""
    plan = _minimal_plan(command="uv run train.py")
    assert plan.command.program == "uv"
    assert plan.command.args == ["run", "train.py"]
    assert plan.command.argv == ["uv", "run", "train.py"]


def test_command_string_quoting():
    """Quoted segments survive as single args."""
    plan = _minimal_plan(command='bash train.sh "a b"')
    assert plan.command.argv == ["bash", "train.sh", "a b"]


def test_command_string_unbalanced_quote():
    """An unbalanced quote is rejected as unsplittable."""
    with pytest.raises(ValidationError, match="splittable"):
        _minimal_plan(command="echo 'oops")


def test_command_empty_string_rejected():
    """A blank command string is rejected."""
    with pytest.raises(ValidationError, match="empty"):
        _minimal_plan(command="  ")


def test_command_program_bare_name():
    """A program path would name an executable directly, bypassing the allowlist."""
    with pytest.raises(ValidationError, match="bare name"):
        _minimal_plan(command={"program": "/usr/bin/python", "args": ["train.py"]})


def test_command_args_default_empty():
    """Args default to empty: argv is the program alone."""
    plan = _minimal_plan(command={"program": "make"})
    assert plan.command.argv == ["make"]


def _repo_with_scripts(tmp_path):
    (tmp_path / "train.py").write_text("print('val_bpb: 1.0')\n")
    (tmp_path / "train.sh").write_text("echo val_bpb: 1.0\n")
    (tmp_path / "train.js").write_text("console.log('val_bpb: 1.0')\n")
    (tmp_path / "train.R").write_text("cat('val_bpb: 1.0')\n")
    (tmp_path / "config.yaml").write_text("epochs: 3\n")
    return str(tmp_path)


def test_command_with_repo_script(tmp_path):
    """A script runner may carry flags before and after the repo script."""
    repo = _repo_with_scripts(tmp_path)
    check_command_script(
        repo,
        Command(program="python", args=["-X", "utf8", "train.py", "-c", "config.yaml"]),
    )
    check_command_script(repo, Command(program="bash", args=["-x", "train.sh"]))
    check_command_script(repo, Command(program="uv", args=["run", "train.py"]))
    check_command_script(repo, Command(program="node", args=["train.js"]))
    check_command_script(repo, Command(program="Rscript", args=["train.R"]))


def test_command_inline_code(tmp_path):
    """Inline code evocations are rejected."""
    repo = _repo_with_scripts(tmp_path)
    with pytest.raises(ValueError, match="exists in the repo"):
        check_command_script(repo, Command(program="python", args=["-c", "print(1)"]))
    with pytest.raises(ValueError, match="exists in the repo"):
        check_command_script(
            repo, Command(program="python", args=["-c", "print(1)", "config.yaml"])
        )
    with pytest.raises(ValueError, match="exists in the repo"):
        check_command_script(
            repo, Command(program="uv", args=["run", "python", "-c", "1"])
        )
    with pytest.raises(ValueError, match="exists in the repo"):
        check_command_script(
            repo, Command(program="node", args=["-e", "console.log(1)"])
        )
    with pytest.raises(ValueError, match="exists in the repo"):
        check_command_script(repo, Command(program="ruby", args=["-e", "puts 1"]))
    with pytest.raises(ValueError, match="exists in the repo"):
        check_command_script(repo, Command(program="perl", args=["-e", "print 1"]))
    with pytest.raises(ValueError, match="exists in the repo"):
        check_command_script(repo, Command(program="julia", args=["-e", "println(1)"]))


def test_command_outside_and_missing(tmp_path):
    """A script outside the repo, or a missing one, is not a repo script."""
    repo = _repo_with_scripts(tmp_path)
    with pytest.raises(ValueError, match="exists in the repo"):
        check_command_script(repo, Command(program="python", args=["/etc/evil.py"]))
    with pytest.raises(ValueError, match="exists in the repo"):
        check_command_script(repo, Command(program="python", args=["missing.py"]))


def test_command_carveout_programs(tmp_path):
    """Non-script-runners pass unchecked: make, and operator additions."""
    repo = _repo_with_scripts(tmp_path)
    check_command_script(repo, Command(program="make", args=["-j4", "train"]))
    check_command_script(repo, Command(program="cargo", args=["run", "--release"]))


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
    """gpus defaults to 1."""
    assert _minimal_plan().gpus == 1


def test_plan_rejects_non_positive_gpus():
    """Zero gpus is rejected."""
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


def test_resolve_target_in_repo_allows_inner_dotdot(tmp_path):
    """``..`` that stays inside the repo is fine."""
    resolved = resolve_target_in_repo(str(tmp_path), "sub/../train.py")
    assert resolved == (tmp_path / "train.py").resolve()
