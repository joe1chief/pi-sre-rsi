import base64
import io
import json
import subprocess
from types import SimpleNamespace

import pytest

from sre_evo import github

BASE = "a" * 40
HEAD = "b" * 40
MERGE = "c" * 40
TREE = "d" * 40
OTHER = "e" * 40
BRANCH = "rsi/round_001"
TOKEN = "noncredential-in-test"


@pytest.fixture
def remote(tmp_path, monkeypatch):
    token = tmp_path / "fake"
    token.write_text(TOKEN + "\n")
    token.chmod(0o600)
    monkeypatch.setattr(github, "TOKEN_FILE", token)
    monkeypatch.setenv("GIT_TRACE", "1")
    auth = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    state = SimpleNamespace(
        repo={
            "id": 42,
            "private": False,
            "visibility": "public",
            "default_branch": "main",
            "full_name": "joe1chief/pi-sre-rsi",
        },
        branch={"name": "main", "protected": True},
        required={
            "strict": True,
            "contexts": ["rsi/paired-gate"],
            "checks": [{"context": "rsi/paired-gate", "app_id": None}],
        },
        pre_merge_tree=TREE,
        pr=None,
        writes=[],
        commands=[],
        main=BASE,
        branches={},
        api_failure=None,
        git_failure=None,
        after_status=None,
        merge_tree=TREE,
        merge_base=BASE,
        worker=github.GitHub(tmp_path),
    )

    def git(argv, **options):
        env = options["env"]
        assert options["cwd"] == tmp_path and options["capture_output"] and options["timeout"] > 0
        assert "GIT_TRACE" not in env and TOKEN not in str(argv) and auth not in str(argv)
        args = argv[argv.index("http.followRedirects=false") + 1 :]
        op = args[0]
        state.commands.append(op)
        if op in {"fetch", "ls-remote", "push"}:
            assert "https://github.com/joe1chief/pi-sre-rsi.git" in args
            assert env["GIT_CONFIG_VALUE_0"] == "Authorization: Basic " + auth
        if op == state.git_failure:
            return subprocess.CompletedProcess(argv, 1, TOKEN, TOKEN)
        if op == "rev-list":
            result = f"{MERGE} {state.merge_base} {HEAD}" if args[-1] == MERGE else f"{HEAD} {BASE}"
        elif op == "rev-parse":
            if args[-1] == BASE + "^1^{tree}":
                result = state.pre_merge_tree
            elif args[-1].endswith("^{tree}"):
                result = state.merge_tree if args[-1] == MERGE + "^{tree}" else TREE
            else:
                assert args[-1] == "refs/remotes/rsi-github/main^{commit}"
                result = state.main
        elif op == "fetch":
            assert args[-1] == "refs/heads/main:refs/remotes/rsi-github/main"
            result = ""
        elif op == "ls-remote":
            result = state.branches.get(args[-1], "")
        elif op == "push":
            commit, ref = args[-1].split(":")
            assert (
                commit == HEAD
                and ref not in state.branches
                and "--force-with-lease=" + ref + ":" in args
            )
            assert ref not in {"refs/heads/main", "main"}
            state.branches[ref] = commit
            result = f"To github\n*\t{commit}:{ref}\t[new branch]\nDone"
        else:
            pytest.fail("unexpected command")
        return subprocess.CompletedProcess(argv, 0, result + "\n", "")

    def respond(request, timeout):
        assert request.full_url.startswith("https://api.github.com/repos/joe1chief/pi-sre-rsi")
        assert request.get_header("Authorization") == "Bearer " + TOKEN and timeout > 0
        method = request.get_method()
        path = request.full_url.removeprefix(github.API)
        data = json.loads(request.data or b"{}")
        if method != "GET":
            state.writes.append((method, path, data))
        if path == state.api_failure:
            raise TimeoutError(TOKEN)
        if (method, path) == ("GET", ""):
            result = state.repo
        elif (method, path) == ("GET", "/branches/main"):
            result = state.branch
        elif (method, path) == ("GET", "/branches/main/protection"):
            result = {"required_status_checks": state.required}
        elif (method, path) == ("POST", "/pulls"):
            assert data["base"] == "main" and data["body"] == "candidate summary"
            assert state.branches["refs/heads/" + data["head"]] == HEAD
            state.pr = {
                "number": 7,
                "html_url": github.URL + "/pull/7",
                "state": "open",
                "merged": False,
                "head": {"repo": dict(state.repo), "sha": HEAD, "ref": data["head"]},
                "base": {"repo": dict(state.repo), "sha": BASE, "ref": "main"},
            }
            result = state.pr
        elif (method, path) == ("GET", "/pulls/7"):
            result = state.pr
        elif (method, path) == ("POST", "/issues/7/comments"):
            assert data["body"] == "gate evidence"
            result = {"id": 77}
        elif (method, path) == ("POST", f"/statuses/{HEAD}"):
            assert data["context"] == "rsi/paired-gate"
            if state.after_status:
                state.after_status()
            result = {"id": 78, **data}
        elif (method, path) == ("PATCH", "/pulls/7"):
            assert data == {"state": "closed"}
            state.pr.update(data)
            result = state.pr
        elif (method, path) == ("PUT", "/pulls/7/merge"):
            assert data == {"sha": HEAD, "merge_method": "merge"}
            state.main = MERGE
            state.pr.update(merged=True, state="closed")
            result = {"merged": True, "sha": MERGE}
        else:
            pytest.fail(f"unexpected {method} {path}")
        response = io.BytesIO(json.dumps(result).encode())
        response.status = 201 if method == "POST" else 200
        return response

    def opener(*handlers):
        assert any(
            isinstance(h, github._NoRedirect) and h.redirect_request() is None for h in handlers
        )
        return SimpleNamespace(open=respond)

    monkeypatch.setattr(github.subprocess, "run", git)
    monkeypatch.setattr(github.urllib.request, "build_opener", opener)
    return state


def proposal(remote, branch=BRANCH):
    return remote.worker.open(BASE, HEAD, branch, "candidate summary")


@pytest.mark.parametrize("branch", [BRANCH, "rollback/round_001", BRANCH + "-rollback"])
def test_merge_binds_candidate_and_checks_returned_tree(remote, branch):
    pr = proposal(remote, branch)
    assert pr["head"] == HEAD and pr["base"] == BASE and pr["branch"] == branch
    assert remote.worker.finish(pr, True, "gate evidence") == MERGE
    assert [(method, path) for method, path, _ in remote.writes] == [
        ("POST", "/pulls"),
        ("POST", "/issues/7/comments"),
        ("POST", f"/statuses/{HEAD}"),
        ("PUT", "/pulls/7/merge"),
    ]
    assert remote.writes[-2][2]["state"] == "success"
    assert remote.writes[-2][2]["description"] == (
        "Paired evaluation passed" if branch == BRANCH else "Restored pre-merge tree verified"
    )
    assert pr["comment_id"] == 77 and pr["status_id"] == 78


def test_reject_and_block_repeated_close(remote):
    pr = proposal(remote)
    assert remote.worker.finish(pr, False, "gate evidence") is None
    assert remote.writes[-2][2]["state"] == "failure"
    assert remote.pr["state"] == "closed" and remote.main == BASE
    with pytest.raises(RuntimeError):
        remote.worker.finish(pr, False, "gate evidence")
    assert len(remote.writes) == 4


@pytest.mark.parametrize(
    "branch", ["main", "../other", "refs/heads/main", "--delete", "x:main", "x//y"]
)
def test_bad_branch_has_no_side_effect(remote, branch):
    with pytest.raises(ValueError):
        proposal(remote, branch)
    assert not remote.commands and not remote.writes


def test_refuse_existing_branch(remote):
    remote.branches["refs/heads/" + BRANCH] = HEAD
    with pytest.raises(RuntimeError, match="already exists"):
        proposal(remote)
    assert "push" not in remote.commands and not remote.writes


@pytest.mark.parametrize(
    "change",
    [
        {"private": True},
        {"visibility": "internal"},
        {"full_name": "other/repo"},
        {"default_branch": "trunk"},
    ],
)
def test_only_designated_public_repository(remote, change):
    remote.repo.update(change)
    with pytest.raises(RuntimeError):
        remote.worker.current()
    assert not remote.commands and not remote.writes


@pytest.mark.parametrize("target", ["base", "head", "fork", "main", "replaced_repo"])
def test_changed_target_cannot_publish_gate(remote, target):
    pr = proposal(remote)
    if target == "main":
        remote.main = OTHER
    elif target == "fork":
        remote.pr["head"]["repo"]["id"] = 99
    elif target == "replaced_repo":
        remote.repo["id"] = 99
    else:
        remote.pr[target]["sha"] = OTHER
    with pytest.raises(RuntimeError):
        remote.worker.finish(pr, True, "gate evidence")
    assert len(remote.writes) == 1


def test_base_move_after_status_prevents_merge(remote):
    pr = proposal(remote)
    remote.after_status = lambda: setattr(remote, "main", OTHER)
    with pytest.raises(RuntimeError, match="Baseline"):
        remote.worker.finish(pr, True, "gate evidence")
    assert remote.writes[-1][1] == f"/statuses/{HEAD}"


@pytest.mark.parametrize("attr", ["merge_tree", "merge_base"])
def test_mismatched_merge_receipt_stops_loading(remote, attr):
    pr = proposal(remote)
    setattr(remote, attr, OTHER)
    with pytest.raises(RuntimeError, match="Merge tree|merge parents"):
        remote.worker.finish(pr, True, "gate evidence")
    assert sum(method == "PUT" for method, _, _ in remote.writes) == 1


@pytest.mark.parametrize("path", ["/pulls", "/pulls/7/merge"])
def test_timeout_redacts_and_does_not_retry(remote, path):
    remote.api_failure = path
    with pytest.raises(RuntimeError, match="reconcile") as err:
        remote.worker.finish(proposal(remote), True, "gate evidence")
    assert TOKEN not in str(err.value) and sum(p == path for _, p, _ in remote.writes) == 1


def test_failed_push_redacts_output(remote):
    remote.git_failure = "push"
    with pytest.raises(RuntimeError) as err:
        proposal(remote)
    assert TOKEN not in str(err.value) and remote.commands.count("push") == 1 and not remote.writes


def test_require_private_credential_file(remote):
    github.TOKEN_FILE.chmod(0o644)
    with pytest.raises(PermissionError):
        remote.worker.current()
    assert not remote.commands and not remote.writes


@pytest.mark.parametrize("change", [{"name": "other"}, {"protected": False}, {"protected": 1}])
def test_require_protected_main(remote, change):
    remote.branch.update(change)
    with pytest.raises(RuntimeError, match="protected main"):
        remote.worker.current()
    assert not remote.commands and not remote.writes


@pytest.mark.parametrize(
    "required",
    [
        None,
        {"contexts": ["rsi/paired-gate"]},
        {"strict": False, "contexts": ["rsi/paired-gate"]},
        {"strict": 1, "contexts": ["rsi/paired-gate"]},
        {"strict": True, "contexts": "rsi/paired-gate"},
        {"strict": True, "contexts": ["rsi/paired-gate-shadow"], "checks": [{"context": "other"}]},
        {"strict": True},
    ],
)
def test_missing_or_ambiguous_gate_protection_blocks_fetch(remote, required):
    remote.required = required
    with pytest.raises(RuntimeError, match="main"):
        remote.worker.current()
    assert not remote.commands and not remote.writes


@pytest.mark.parametrize("field", ["contexts", "checks"])
def test_gate_protection_accepts_exact_context(remote, field):
    remote.required = {"strict": True, field: remote.required[field]}
    assert remote.worker.current() == BASE


def test_protection_read_failure_prevents_push(remote):
    remote.api_failure = "/branches/main/protection"
    with pytest.raises(RuntimeError, match="reconcile"):
        proposal(remote)
    assert "push" not in remote.commands and not remote.writes


def test_lost_protection_after_status_prevents_merge(remote):
    pr = proposal(remote)
    remote.after_status = lambda: remote.required.update(strict=False)
    with pytest.raises(RuntimeError, match="strict"):
        remote.worker.finish(pr, True, "gate evidence")
    assert remote.writes[-1][1] == f"/statuses/{HEAD}" and remote.main == BASE


def test_wrong_rollback_tree_cannot_publish_gate(remote):
    pr = proposal(remote, BRANCH + "-rollback")
    remote.pre_merge_tree = OTHER
    with pytest.raises(RuntimeError, match="Rollback tree"):
        remote.worker.finish(pr, True, "gate evidence")
    assert len(remote.writes) == 1 and remote.main == BASE
