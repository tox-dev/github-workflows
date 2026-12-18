import hashlib
import json
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest
from conftest import WORKFLOWS, JsonObject, at, load_yaml, mapping, run, run_workflow_step, step, steps, text

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Mapping

_WORKFLOW: Final[str] = "open-maintenance-pr.yaml"
_CHECK: Final[str] = "🔍 Check patch paths and modes"
_ALLOWED: Final[str] = "pylock.toml\npyproject.toml\ndiagrams/*.svg\n"


@pytest.fixture
def workflow() -> JsonObject:
    return load_yaml(WORKFLOWS / _WORKFLOW)


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    repo = tmp_path / "repository"
    repo.mkdir()
    run(repo, "git", "init", "-b", "main")
    run(repo, "git", "config", "user.name", "Release test")
    run(repo, "git", "config", "user.email", "release@example.org")
    (repo / "pylock.toml").write_text("lock-version = '1.0'\n")
    (repo / "pyproject.toml").write_text('[project]\nname = "example"\n')
    (repo / "docs").mkdir()
    (repo / "docs/readme.md").write_text("Docs.\n")
    (repo / "diagrams").mkdir()
    (repo / "diagrams/a.svg").write_text("<svg/>\n")
    (repo / "diagrams/a.txt").write_text("text\n")
    (repo / "pylockXtoml").write_text("not the lock\n")
    run(repo, "git", "add", ".")
    run(repo, "git", "commit", "-m", "Initial files")
    return repo


@pytest.mark.parametrize(
    ("change", "mode", "accepted"),
    [
        pytest.param({"pylock.toml": "changed\n"}, None, True, id="modify-allowed"),
        pytest.param({"diagrams/new.svg": "<svg/>\n"}, None, True, id="add-glob-match"),
        pytest.param({"pyproject.toml": None}, None, True, id="delete-allowed"),
        pytest.param({"docs/readme.md": "changed\n"}, None, False, id="modify-disallowed"),
        pytest.param({"diagrams/a.txt": "changed\n"}, None, False, id="glob-misses-other-suffix"),
        pytest.param({"pylock.toml": "x\n"}, 0o755, False, id="executable-mode"),
        pytest.param({"pylockXtoml": "changed\n"}, None, False, id="dot-is-literal"),
    ],
)
def test_check_accepts_only_allowed_regular_changes(
    repository: Path, tmp_path: Path, change: dict[str, str | None], mode: int | None, accepted: bool
) -> None:
    make_patch(repository, tmp_path, change, mode=mode)
    result = check_patch(repository, tmp_path)
    assert (result.returncode == 0) is accepted, result.stderr


def make_patch(repo: Path, tmp_path: Path, change: Mapping[str, str | None], *, mode: int | None = None) -> Path:
    for path, content in change.items():
        target = repo / path
        if content is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        if mode is not None:
            target.chmod(mode)
    return stage_patch(repo, tmp_path)


def stage_patch(repo: Path, tmp_path: Path) -> Path:
    run(repo, "git", "add", "-A")
    patch = tmp_path / "maintenance-patch" / "maintenance.patch"
    patch.parent.mkdir(exist_ok=True)
    patch.write_text(run(repo, "git", "diff", "--cached", "--binary", "--no-renames").stdout)
    run(repo, "git", "reset", "-q", "--hard", "HEAD")
    run(repo, "git", "clean", "-fdq")
    return patch


def check_patch(repo: Path, tmp_path: Path, allowed: str = _ALLOWED) -> subprocess.CompletedProcess[str]:
    for name in ("⚙️ Apply maintenance patch to a scratch index", _CHECK):
        result, _ = run_workflow_step(
            _WORKFLOW, "validate", name, cwd=repo, runner_temp=tmp_path, values=values(tmp_path, allowed), env={}
        )
        if result.returncode:
            return result
    return result


def values(tmp_path: Path, allowed: str = _ALLOWED, **extra: str) -> dict[str, str]:
    return {
        "inputs.allowed-paths": allowed,
        "inputs.artifact-id": "1",
        "inputs.base": "main",
        "inputs.body": "Body.",
        "inputs.branch": "automation/maintenance",
        "inputs.labels": "",
        "inputs.title": "Maintain things",
        "needs.validate.outputs.patch-sha256": "",
        "runner.temp": str(tmp_path),
        "steps.token.outputs.token": "token",
    } | extra


def test_check_reports_a_disallowed_change_as_an_error(repository: Path, tmp_path: Path) -> None:
    make_patch(repository, tmp_path, {"docs/readme.md": "changed\n"})
    result = check_patch(repository, tmp_path)
    assert "::error::" in result.stderr


def test_check_rejects_symlink_replacing_a_regular_file(repository: Path, tmp_path: Path) -> None:
    (repository / "pylock.toml").unlink()
    (repository / "pylock.toml").symlink_to("pyproject.toml")
    stage_patch(repository, tmp_path)
    result = check_patch(repository, tmp_path)
    assert result.returncode != 0
    assert "unexpected maintenance path status T for pylock.toml" in result.stderr


def test_check_rejects_empty_patch(repository: Path, tmp_path: Path) -> None:
    patch = tmp_path / "maintenance-patch" / "maintenance.patch"
    patch.parent.mkdir()
    patch.write_text("")
    result = check_patch(repository, tmp_path)
    assert result.returncode != 0


def test_check_rejects_empty_allowed_paths(repository: Path, tmp_path: Path) -> None:
    make_patch(repository, tmp_path, {"pylock.toml": "x\n"})
    result = check_patch(repository, tmp_path, allowed="\n")
    assert result.returncode != 0
    assert "allowed-paths lists no pattern" in result.stderr


def test_writer_trusts_the_validated_digest(workflow: JsonObject) -> None:
    assert _CHECK not in [item.get("name") for item in steps(workflow, "open")]


def test_digest_step_records_sha256(repository: Path, tmp_path: Path) -> None:
    patch = make_patch(repository, tmp_path, {"pylock.toml": "x\n"})
    result, outputs = run_workflow_step(
        _WORKFLOW,
        "validate",
        "⚙️ Record the validated patch digest",
        cwd=repository,
        runner_temp=tmp_path,
        values=values(tmp_path),
        env={},
    )
    assert result.returncode == 0, result.stderr
    assert outputs == {"sha256": hashlib.sha256(patch.read_bytes()).hexdigest()}


def test_writer_rejects_patch_that_differs_from_validated_digest(repository: Path, tmp_path: Path) -> None:
    make_patch(repository, tmp_path, {"pylock.toml": "x\n"})
    result, _ = run_workflow_step(
        _WORKFLOW,
        "open",
        "🔍 Verify the validated patch digest",
        cwd=repository,
        runner_temp=tmp_path,
        values=values(tmp_path, **{"needs.validate.outputs.patch-sha256": "0" * 64}),
        env={},
    )
    assert result.returncode != 0


@pytest.mark.parametrize(
    ("checkout", "returncode", "diagnostic", "output_keys"),
    [
        pytest.param(("-b", "next"), 0, "", ("sha",), id="advanced"),
        pytest.param(("--orphan", "replacement"), 1, "no longer in the target branch", (), id="rewritten"),
    ],
)
def test_validate_selects_the_current_target(
    repository: Path,
    tmp_path: Path,
    checkout: tuple[str, str],
    returncode: int,
    diagnostic: str,
    output_keys: tuple[str, ...],
) -> None:
    source = run(repository, "git", "rev-parse", "HEAD").stdout.strip()
    run(repository, "git", "checkout", *checkout)
    run(repository, "git", "commit", "--allow-empty", "-m", "Advance base")
    result, outputs = run_workflow_step(
        _WORKFLOW,
        "validate",
        "🔍 Verify the patch source is in the target branch",
        cwd=repository,
        runner_temp=tmp_path,
        values={"github.sha": source},
        env={},
    )
    assert result.returncode == returncode, result.stderr
    assert diagnostic in result.stderr
    assert outputs == dict.fromkeys(output_keys, run(repository, "git", "rev-parse", "HEAD").stdout.strip())


@pytest.mark.parametrize(
    ("target", "returncode", "diagnostic", "published", "rejection"),
    [
        pytest.param(
            "HEAD^",
            0,
            "Pushing automation/maintenance",
            "{commit}\trefs/heads/automation/maintenance\n",
            "",
            id="current",
        ),
        pytest.param("HEAD", 1, "target branch advanced", "", "", id="advanced"),
        pytest.param(
            "HEAD^",
            0,
            "Retrying in 1s",
            "{commit}\trefs/heads/automation/maintenance\n",
            "Internal Server Error",
            id="server-error",
        ),
        pytest.param("HEAD^", 1, "Permission denied", "", "Permission denied", id="permission-denied"),
    ],
)
def test_push_requires_the_validated_target(
    repository: Path, tmp_path: Path, target: str, returncode: int, diagnostic: str, published: str, rejection: str
) -> None:
    remote = tmp_path / "remote.git"
    run(repository, "git", "clone", "--bare", ".", str(remote))
    run(repository, "git", "remote", "add", "origin", str(remote))
    run(repository, "git", "switch", "-c", "maintenance")
    (repository / "pylock.toml").write_text("lock-version = '2.0'\n")
    run(repository, "git", "commit", "-am", "Update lock")
    run(repository, "git", "push", "origin", f"{target}:refs/heads/main")
    if rejection:
        hook = remote / "hooks" / "pre-receive"
        hook.write_text(f"#!/bin/sh\nif [ ! -e tried ]; then\n  touch tried\n  echo '{rejection}' >&2\n  exit 1\nfi\n")
        hook.chmod(stat.S_IRWXU)
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\nexit 0\n")
    gh.chmod(stat.S_IRWXU)
    result, _ = run_workflow_step(
        _WORKFLOW,
        "open",
        "⬆️ Push maintenance branch",
        cwd=repository,
        runner_temp=tmp_path,
        values={"inputs.base": "main", "inputs.branch": "automation/maintenance", "inputs.dependabot-group": ""},
        env={"GH_TOKEN": "", "PATH": f"{tmp_path}:{os.environ['PATH']}"},
    )
    remote_branch = run(repository, "git", "ls-remote", "origin", "refs/heads/automation/maintenance").stdout
    assert result.returncode == returncode, result.stderr
    assert diagnostic in result.stdout + result.stderr
    commit = run(repository, "git", "rev-parse", "HEAD").stdout.strip()
    assert remote_branch == published.format(commit=commit)


def test_existing_pull_request_is_updated(repository: Path, tmp_path: Path) -> None:
    result, outputs, calls = open_pull_request(
        repository, tmp_path, [pull(17, repo="attacker/fork"), pull(18)], "skip news\n\ndependencies\n"
    )
    assert result.returncode == 0, result.stderr
    assert outputs == {"number": "18"}
    body = str(tmp_path / "pull-request.md")
    assert calls == [
        (
            f"pr\tedit\t18\t--title\tMaintain things\t--body-file\t{body}"
            "\t--add-label\tskip news\t--add-label\tdependencies"
        )
    ]


def open_pull_request(
    repository: Path, tmp_path: Path, pulls: list[JsonObject], labels: str
) -> tuple[subprocess.CompletedProcess[str], dict[str, str], list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = fake_gh(bin_dir)
    pulls_file = tmp_path / "pulls.json"
    pulls_file.write_text(json.dumps(pulls))
    (tmp_path / "pull-request.md").write_text("Body.\n")
    result, outputs = run_workflow_step(
        _WORKFLOW,
        "open",
        "🔀 Write maintenance pull request",
        cwd=repository,
        runner_temp=tmp_path,
        values=values(tmp_path, **{"inputs.labels": labels}),
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GH_LOG": str(log),
            "FAKE_PULLS": str(pulls_file),
        },
    )
    calls = [line for line in log.read_text().splitlines() if line.startswith("pr\t")] if log.exists() else []
    return result, outputs, calls


def fake_gh(bin_dir: Path) -> Path:
    script = bin_dir / "gh"
    script.write_text(
        "#!/usr/bin/env bash\n"
        '(IFS=$\'\\t\'; echo "$*") >>"$GH_LOG"\n'
        'case "$1" in\n'
        'api) cat "$FAKE_PULLS" ;;\n'
        'pr) if [[ "$2" == create ]]; then echo https://github.com/tox-dev/fixture/pull/21; fi ;;\n'
        "esac\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return bin_dir / "gh.log"


def pull(number: int, *, branch: str = "automation/maintenance", repo: str = "tox-dev/fixture") -> JsonObject:
    return {"number": number, "head": {"repo": {"full_name": repo}, "ref": branch}, "base": {"ref": "main"}}


def test_missing_pull_request_is_opened(repository: Path, tmp_path: Path) -> None:
    result, outputs, calls = open_pull_request(repository, tmp_path, [], "skip news\n")
    assert result.returncode == 0, result.stderr
    assert outputs == {"number": "21"}
    body = str(tmp_path / "pull-request.md")
    assert calls == [
        (
            f"pr\tcreate\t--base\tmain\t--head\tautomation/maintenance\t--title\tMaintain things"
            f"\t--body-file\t{body}\t--label\tskip news"
        )
    ]


def test_multiple_open_pull_requests_fail(repository: Path, tmp_path: Path) -> None:
    result, _, calls = open_pull_request(repository, tmp_path, [pull(18), pull(19)], "")
    assert result.returncode != 0
    assert "multiple maintenance pull requests" in result.stderr
    assert calls == []


def test_only_the_writer_holds_the_app_token(workflow: JsonObject) -> None:
    assert {
        name
        for name in mapping(at(workflow, "jobs"))
        for item in steps(workflow, name)
        if text(item.get("uses", "")).startswith("actions/create-github-app-token@")
    } == {"open"}


def test_validate_job_is_read_only(workflow: JsonObject) -> None:
    assert at(workflow, "jobs", "validate", "permissions") == {"contents": "read"}


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        pytest.param("environment", "release-auth", id="environment"),
        pytest.param("needs", "validate", id="needs"),
        pytest.param("if", "needs.validate.result == 'success'", id="if"),
    ],
)
def test_open_job_is_gated_on_a_clean_validation(workflow: JsonObject, key: str, expected: str) -> None:
    assert at(workflow, "jobs", "open", key) == expected


def test_app_token_is_minted_after_the_digest_is_verified(workflow: JsonObject) -> None:
    names = [item.get("name") for item in steps(workflow, "open")]
    assert names.index("🔑 Create release App token") > names.index("🔍 Verify the validated patch digest")
    assert names.index("🔒 Apply maintenance patch") > names.index("🔍 Verify the validated patch digest")


def test_body_step_writes_the_requested_pull_request_body(repository: Path, tmp_path: Path) -> None:
    result, _ = run_workflow_step(
        _WORKFLOW,
        "open",
        "📝 Write maintenance pull request body",
        cwd=repository,
        runner_temp=tmp_path,
        values=values(tmp_path, **{"inputs.body": "Refresh release tools."}),
        env={},
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "pull-request.md").read_text() == "Refresh release tools.\n"


def test_only_one_writer_runs(workflow: JsonObject) -> None:
    assert at(workflow, "on", "workflow_call", "inputs", "dependabot-group", "default") == ""
    assert step(workflow, "open", "🔀 Write maintenance pull request")["if"] == "steps.push.outputs.number == ''"


@pytest.fixture
def dependabot(repository: Path, tmp_path: Path) -> JsonObject:
    branch = "dependabot/dependencies-29c98072ef"
    run(repository, "git", "switch", "-c", branch)
    (repository / "hook.yaml").write_text("rev: v2\n")
    run(repository, "git", "add", "hook.yaml")
    run(repository, "git", "commit", "-m", "Update hook")
    remote = tmp_path / "remote.git"
    run(repository, "git", "clone", "--bare", ".", str(remote))
    run(repository, "git", "remote", "add", "origin", str(remote))
    head = run(repository, "git", "rev-parse", "HEAD").stdout.strip()
    run(repository, "git", "switch", "main")
    (repository / "pylock.toml").write_text("lock-version = '2.0'\ncreated-at = 2026-12-01T00:00:00Z\n")
    run(repository, "git", "commit", "-am", "Refresh lock")
    return {
        "number": 18,
        "user": {"login": "dependabot[bot]"},
        "head": {"repo": {"full_name": "tox-dev/fixture"}, "ref": branch, "sha": head},
        "base": {"ref": "main"},
    }


def test_append_preserves_the_dependency_commit(repository: Path, tmp_path: Path, dependabot: JsonObject) -> None:
    result, outputs = append_patch(repository, tmp_path, [dependabot])
    assert result.returncode == 0, result.stderr
    assert outputs == {"number": "18"}
    remote = tmp_path / "remote.git"
    assert run(remote, "git", "rev-parse", "HEAD^").stdout.strip() == at(dependabot, "head", "sha")
    assert run(remote, "git", "show", "HEAD:pylock.toml").stdout == (repository / "pylock.toml").read_text()
    assert run(remote, "git", "show", "HEAD:hook.yaml").stdout == "rev: v2\n"
    assert not (repository / "hook.yaml").exists()
    head = run(remote, "git", "rev-parse", "HEAD").stdout.strip()
    mapping(dependabot["head"])["sha"] = head
    result, outputs = append_patch(repository, tmp_path, [dependabot])
    assert result.returncode == 0, result.stderr
    assert outputs == {"number": "18"}
    assert run(remote, "git", "rev-parse", "HEAD").stdout.strip() == head


def append_patch(
    repository: Path, tmp_path: Path, pulls: list[JsonObject]
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    log = fake_gh(tmp_path)
    pulls_file = tmp_path / "pulls.json"
    pulls_file.write_text(json.dumps(pulls))
    return run_workflow_step(
        _WORKFLOW,
        "open",
        "⬆️ Push maintenance branch",
        cwd=repository,
        runner_temp=tmp_path,
        values=values(tmp_path, **{"inputs.dependabot-group": "dependencies"}),
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "GH_LOG": str(log), "FAKE_PULLS": str(pulls_file)},
    )


@pytest.mark.parametrize(
    ("key", "field", "value"),
    [
        pytest.param("head", "repo", {"full_name": "someone/fork"}, id="fork"),
        pytest.param("user", "login", "other[bot]", id="wrong-author"),
        pytest.param("base", "ref", "other", id="other-base"),
        pytest.param("head", "ref", "dependabot/dependencies-extra-1234567890", id="other-group"),
        pytest.param("head", "ref", "dependabot/pip/requests-1", id="individual"),
    ],
)
def test_unrelated_pr_uses_regular_branch(
    repository: Path, tmp_path: Path, dependabot: JsonObject, key: str, field: str, value: str | JsonObject
) -> None:
    mapping(dependabot[key])[field] = value
    result, outputs = append_patch(repository, tmp_path, [dependabot])
    assert result.returncode == 0, result.stderr
    assert outputs == {}
    assert (
        run(tmp_path / "remote.git", "git", "rev-parse", "automation/maintenance").stdout
        == run(repository, "git", "rev-parse", "HEAD").stdout
    )
    assert run(tmp_path / "remote.git", "git", "rev-parse", "HEAD").stdout.strip() == at(dependabot, "head", "sha")


def test_reject_ambiguous_group(repository: Path, tmp_path: Path, dependabot: JsonObject) -> None:
    result, _ = append_patch(repository, tmp_path, [dependabot, dependabot | {"number": 19}])
    assert result.returncode != 0
    assert "multiple Dependabot pull requests" in result.stderr


def test_reject_changed_dependabot_head(repository: Path, tmp_path: Path, dependabot: JsonObject) -> None:
    head = mapping(dependabot["head"])
    before = head["sha"]
    head["sha"] = "0" * 40
    result, _ = append_patch(repository, tmp_path, [dependabot])
    assert result.returncode != 0
    assert "branch changed during maintenance" in result.stderr
    assert run(tmp_path / "remote.git", "git", "rev-parse", "HEAD").stdout.strip() == before


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(("update-index", "--chmod=+x", "pylock.toml"), id="executable"),
        pytest.param(("rm", "pylock.toml"), id="deleted"),
    ],
)
def test_conflicting_patch_leaves_the_branch_intact(
    repository: Path, tmp_path: Path, dependabot: JsonObject, change: tuple[str, ...]
) -> None:
    remote = tmp_path / "remote.git"
    run(repository, "git", "switch", text(at(dependabot, "head", "ref")))
    run(repository, "git", *change)
    run(repository, "git", "commit", "-m", "Different lock")
    run(repository, "git", "push", "origin", "HEAD")
    head = run(repository, "git", "rev-parse", "HEAD").stdout.strip()
    mapping(dependabot["head"])["sha"] = head
    run(repository, "git", "switch", "--discard-changes", "main")
    result, _ = append_patch(repository, tmp_path, [dependabot])
    assert result.returncode != 0
    assert "conflicts with the Dependabot branch" in result.stderr
    assert run(remote, "git", "rev-parse", "HEAD").stdout.strip() == head


def test_clean_deletion_is_published(repository: Path, tmp_path: Path, dependabot: JsonObject) -> None:
    run(repository, "git", "rm", "docs/readme.md")
    run(repository, "git", "commit", "--amend", "--no-edit")
    result, outputs = append_patch(repository, tmp_path, [dependabot])
    assert result.returncode == 0, result.stderr
    assert outputs == {"number": "18"}
    assert run(tmp_path / "remote.git", "git", "ls-tree", "HEAD", "docs/readme.md").stdout == ""


@pytest.mark.parametrize(
    ("project", "expected_status"),
    [
        pytest.param('[project]\nname = "example"\n', 0, id="only-stamp"),
        pytest.param('[project]\nname = "example"\n[tool.nab]\nuploaded-prior-to = "P7D"\n', 1, id="new-cutoff"),
    ],
)
def test_refresh_ignores_only_stamp_changes(
    repository: Path, tmp_path: Path, dependabot: JsonObject, project: str, expected_status: int
) -> None:
    result, _ = append_patch(repository, tmp_path, [dependabot])
    assert result.returncode == 0, result.stderr
    remote = tmp_path / "remote.git"
    head = run(remote, "git", "rev-parse", "HEAD").stdout.strip()
    mapping(dependabot["head"])["sha"] = head
    (repository / "pylock.toml").write_text("lock-version = '2.0'\ncreated-at = 2026-12-15T00:00:00Z\n")
    (repository / "pyproject.toml").write_text(project)
    run(repository, "git", "commit", "--amend", "-a", "--no-edit")
    result, outputs = append_patch(repository, tmp_path, [dependabot])
    assert result.returncode == expected_status, result.stderr
    assert outputs == {"number": "18"}
    assert run(remote, "git", "rev-parse", "HEAD").stdout.strip() == head


def test_repeated_context_updates_the_correct_section(repository: Path, tmp_path: Path) -> None:
    versions = repository / "versions.md"
    versions.write_text("a\nb\nc\n1.0\nd\ne\nf\n\na\nb\nc\n2.0\nd\ne\nf\n")
    run(repository, "git", "add", "versions.md")
    run(repository, "git", "commit", "-m", "Add sections")
    remote = tmp_path / "remote.git"
    branch = "dependabot/dependencies-29c98072ef"
    run(repository, "git", "branch", branch)
    run(repository, "git", "clone", "--bare", ".", str(remote))
    run(repository, "git", "remote", "add", "origin", str(remote))
    pr = pull(18, branch=branch)
    pr["user"] = {"login": "dependabot[bot]"}
    mapping(pr["head"])["sha"] = run(repository, "git", "rev-parse", "HEAD").stdout.strip()
    versions.write_text(versions.read_text().replace("1.0", "2.0"))
    run(repository, "git", "commit", "-am", "Update first version")
    result, outputs = append_patch(repository, tmp_path, [pr])
    assert result.returncode == 0, result.stderr
    assert outputs == {"number": "18"}
    assert run(remote, "git", "show", f"{branch}:versions.md").stdout == versions.read_text()
