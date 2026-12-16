import base64
import json
import os
import pwd
import re
import stat
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from .assets import ROOT

REPOSITORY = "joe1chief/pi-sre-rsi"
URL = f"https://github.com/{REPOSITORY}"
API = f"https://api.github.com/repos/{REPOSITORY}"
TOKEN_FILE = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".config/pi-sre-rsi/github.token"
REMOTE = f"{URL}.git"
TRACKING = "refs/remotes/rsi-github/main"
CONTEXT = "rsi/paired-gate"


def _expect(ok: object, message: str) -> None:
    if not ok:
        raise RuntimeError(message)


def _sha(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value) or value == "0" * 40:
        raise ValueError("Expected a full Git SHA")
    return value


def _branch(value: str) -> str:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,160}", value)
        or value.lower() in {"main", "head"}
        or value.startswith("refs/")
        or ".." in value
        or any(
            not part or part.startswith(".") or part.endswith((".", ".lock"))
            for part in value.split("/")
        )
    ):
        raise ValueError("Expected a new experiment branch")
    return value


def _message(summary: str) -> str:
    if not isinstance(summary, str) or not summary.strip() or len(summary) > 60_000:
        raise ValueError("Invalid experiment summary")
    return summary


def _token() -> str:
    fd = os.open(TOKEN_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.getuid()
        ):
            raise PermissionError("Expected owner-only GitHub token file with mode 0600")
        value = f.read(1025)
    if len(value) > 1024 or not re.fullmatch(rb"[!-~]+\r?\n?", value):
        raise ValueError("Invalid GitHub credential format")
    return value.strip().decode("ascii")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class GitHub:
    def __init__(self, repo: Path = ROOT):
        self.repo = repo
        self._repo_id = None

    def _api(self, method: str, path: str, **payload: object) -> dict:
        auth = _token()
        data = (
            json.dumps(payload, ensure_ascii=False, allow_nan=False).encode() if payload else None
        )
        if data and auth.encode() in data:
            raise ValueError("Refusing to publish a credential")
        request = urllib.request.Request(
            API + path,
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "User-Agent": "pi-sre-rsi",
                "X-GitHub-Api-Version": "2022-11-28",
                "Authorization": "Bearer " + auth,
            },
        )
        opener = urllib.request.build_opener(_NoRedirect())
        try:
            with opener.open(request, timeout=30) as response:
                expected = 201 if method == "POST" else 200
                _expect(
                    response.status == expected,
                    "Unexpected GitHub response, reconcile before retry",
                )
                result = json.load(response)
        except urllib.error.HTTPError as exc:
            raise RuntimeError(
                f"GitHub {method} {path} HTTP {exc.code}, reconcile before retry"
            ) from None
        except (OSError, ValueError) as exc:
            raise RuntimeError(
                f"GitHub {method} {path} {type(exc).__name__}, reconcile before retry"
            ) from None
        _expect(isinstance(result, dict), "Invalid GitHub response")
        return result

    def _git(self, *args: str) -> str:
        env = {
            "PATH": "/usr/bin:/bin",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "https",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",
        }
        if args[0] in {"fetch", "push", "ls-remote"}:
            header = base64.b64encode(("x-access-token:" + _token()).encode()).decode()
            env.update(
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0=f"http.{REMOTE}.extraHeader",
                GIT_CONFIG_VALUE_0="Authorization: Basic " + header,
            )
        try:
            proc = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-c",
                    "credential.helper=",
                    "-c",
                    "http.followRedirects=false",
                    *args,
                ],
                cwd=self.repo,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired, UnicodeError) as exc:
            raise RuntimeError(
                f"Git {args[0]} {type(exc).__name__}, reconcile before retry"
            ) from None
        _expect(proc.returncode == 0, f"Git {args[0]} failed, reconcile before retry")
        return proc.stdout.strip()

    def current(self) -> str:
        info = self._api("GET", "")
        repo_id = info.get("id")
        _expect(
            info.get("full_name") == REPOSITORY
            and info.get("private") is False
            and info.get("visibility") == "public"
            and info.get("default_branch") == "main"
            and type(repo_id) is int
            and repo_id > 0
            and not info.get("archived")
            and not info.get("disabled")
            and self._repo_id in (None, repo_id),
            "Unexpected repository identity or visibility",
        )
        self._repo_id = repo_id
        branch = self._api("GET", "/branches/main")
        _expect(
            branch.get("name") == "main" and branch.get("protected") is True,
            "Expected protected main branch",
        )
        rules = self._api("GET", "/branches/main/protection")
        required = rules.get("required_status_checks")
        _expect(
            isinstance(required, dict) and required.get("strict") is True,
            "Expected strict required status checks on main",
        )
        contexts = required.get("contexts", [])
        checks = required.get("checks", [])
        _expect(
            isinstance(contexts, list)
            and isinstance(checks, list)
            and (
                CONTEXT in contexts
                or any(
                    isinstance(check, dict) and check.get("context") == CONTEXT for check in checks
                )
            ),
            f"Missing required {CONTEXT} check on main",
        )
        self._git(
            "fetch", "--no-tags", "--no-recurse-submodules", REMOTE, f"refs/heads/main:{TRACKING}"
        )
        return _sha(self._git("rev-parse", "--verify", f"{TRACKING}^{{commit}}"))

    def _binding(self, pr: dict, obj: dict, state: str) -> None:
        number = pr["number"]
        _expect(
            type(number) is int
            and number > 0
            and obj["number"] == number
            and pr["html_url"] == obj["html_url"] == f"{URL}/pull/{number}"
            and pr["repo_id"] == self._repo_id
            and obj["state"] == state
            and obj["merged"] is False,
            "PR identity or state changed",
        )
        for side, ref in (("head", pr["branch"]), ("base", "main")):
            source = obj[side]
            _expect(
                source["repo"]["id"] == self._repo_id
                and source["repo"]["full_name"] == REPOSITORY
                and source["ref"] == ref
                and source["sha"] == pr[side],
                f"PR {side} changed",
            )

    def _live(self, pr: dict, state: str = "open") -> None:
        _expect(
            self.current() == pr["base"] and pr["repo_id"] == self._repo_id,
            "Baseline or repository changed",
        )
        self._binding(pr, self._api("GET", f"/pulls/{pr['number']}"), state)

    def _candidate(self, base: str, head: str, branch: str) -> None:
        _branch(branch)
        _sha(base)
        _sha(head)
        _expect(
            head != base and self._git("rev-list", "--parents", "-1", head).split() == [head, base],
            "Candidate must be a direct child of the baseline",
        )

    def open(self, base: str, head: str, branch: str, summary: str) -> dict:
        _message(summary)
        self._candidate(base, head, branch)
        _expect(self.current() == base, "Baseline changed")
        ref = f"refs/heads/{branch}"
        _expect(not self._git("ls-remote", "--refs", REMOTE, ref), "Branch already exists")
        receipt = self._git(
            "push",
            "--porcelain",
            "--recurse-submodules=no",
            f"--force-with-lease={ref}:",
            REMOTE,
            f"{head}:{ref}",
        )
        _expect(
            any(
                line.startswith("*\t") and line.split("\t")[1].endswith(":" + ref)
                for line in receipt.splitlines()
            ),
            "Branch creation not confirmed",
        )
        _expect(self.current() == base, "Baseline changed after push")
        obj = self._api(
            "POST", "/pulls", title=f"RSI {branch}", head=branch, base="main", body=summary
        )
        pr = {
            "number": obj["number"],
            "html_url": obj["html_url"],
            "head": head,
            "base": base,
            "branch": branch,
            "repo_id": self._repo_id,
        }
        self._binding(pr, obj, "open")
        return pr

    def finish(self, pr: dict, approve: bool, summary: str) -> str | None:
        if type(approve) is not bool or type(pr["number"]) is not int or pr["number"] <= 0:
            raise ValueError("Invalid gate decision or PR number")
        _message(summary)
        head, base, number = pr["head"], pr["base"], pr["number"]
        self._candidate(base, head, pr["branch"])
        rollback = pr["branch"].endswith("-rollback") or pr["branch"].startswith("rollback/")
        if rollback and approve:
            _expect(
                _sha(self._git("rev-parse", f"{base}^1^{{tree}}"))
                == _sha(self._git("rev-parse", f"{head}^{{tree}}")),
                "Rollback tree differs from pre-merge baseline",
            )
        self._live(pr)
        note = self._api("POST", f"/issues/{number}/comments", body=summary)
        pr["comment_id"] = note["id"]
        self._live(pr)
        state = "success" if approve else "failure"
        if rollback:
            description = "Restored pre-merge tree verified" if approve else "Rollback did not pass"
        else:
            description = (
                "Paired evaluation passed" if approve else "Paired evaluation did not pass"
            )
        status = self._api(
            "POST",
            f"/statuses/{head}",
            context=CONTEXT,
            state=state,
            description=description,
        )
        _expect(status["context"] == CONTEXT and status["state"] == state, "Status mismatch")
        pr["status_id"] = status["id"]
        self._live(pr)
        if not approve:
            response = self._api("PATCH", f"/pulls/{number}", state="closed")
            self._binding(pr, response, "closed")
            self._live(pr, "closed")
            return None
        result = self._api("PUT", f"/pulls/{number}/merge", sha=head, merge_method="merge")
        _expect(result.get("merged") is True, "Merge not confirmed")
        merge = _sha(result["sha"])
        _expect(self.current() == merge, "Merged main changed")
        _expect(
            self._git("rev-list", "--parents", "-1", merge).split() == [merge, base, head],
            "Unexpected merge parents",
        )
        _expect(
            _sha(self._git("rev-parse", f"{merge}^{{tree}}"))
            == _sha(self._git("rev-parse", f"{head}^{{tree}}")),
            "Merge tree differs from tested candidate",
        )
        return merge
