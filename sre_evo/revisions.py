import os
import re
import subprocess
import tempfile
from pathlib import Path

from .assets import INCIDENT, ROOT, SLOTS, digest
from .smoke import require, sha


class Revisions:
    def __init__(self, repo: Path = ROOT):
        self.repo = repo

    def git(self, *args: str, index: Path | None = None) -> str:
        env = {
            "PATH": os.environ["PATH"],
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "SRE RSI",
            "GIT_COMMITTER_NAME": "SRE RSI",
            "GIT_AUTHOR_EMAIL": "sre-rsi@users.noreply.github.com",
            "GIT_COMMITTER_EMAIL": "sre-rsi@users.noreply.github.com",
        }
        if index:
            env["GIT_INDEX_FILE"] = str(index)
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=self.repo,
            env=env,
            timeout=30,
            capture_output=True,
            check=True,
        ).stdout.decode()

    def head(self) -> str:
        return self.git("rev-parse", "--verify", "HEAD").strip()

    def verify_runtime(self, commit: str) -> None:
        self.git("diff", "--quiet", "HEAD", "--")
        require(
            not self.git("ls-files", "--others", "--exclude-standard"), "untracked runtime files"
        )
        require(
            set(self.git("diff", "--name-only", "HEAD", commit).splitlines()) <= {INCIDENT},
            "runtime and remote main diverged",
        )

    def assets(self, commit: str) -> dict[str, str]:
        require(bool(re.fullmatch("[0-9a-f]{40}", commit)), "invalid commit")
        entries = self.git("ls-tree", "-r", commit, "--", "skills", "hooks", "prompts").splitlines()
        require(
            len(entries) == len(SLOTS)
            and {line.split("\t")[1] for line in entries} == set(SLOTS)
            and all(line.startswith("100644 blob ") for line in entries),
            "unexpected assets or modes",
        )
        return {name: self.git("show", f"{commit}:{name}") for name in SLOTS}

    def commit(self, base: str, tree: str, label: str) -> str:
        require(
            self.git("diff", "--name-only", base, tree).splitlines() == [INCIDENT],
            "unreviewed change",
        )
        result = self.git("commit-tree", tree, "-p", base, "-m", f"RSI {label}").strip()
        self.git("update-ref", "refs/rsi/" + label, result, "0" * 40)
        return result

    def candidate(self, base: str, patch: Path, audit: dict, label: str) -> str:
        require(
            audit["allowed"] is True
            and audit["restored"] is True
            and audit["path"] == INCIDENT
            and digest(self.assets(base)) == audit["parent"]
            and sha(patch) == audit["patch"],
            "audit mismatch",
        )
        with tempfile.TemporaryDirectory() as tmp:
            index = Path(tmp) / "index"
            self.git("read-tree", base, index=index)
            self.git("apply", "--cached", "--check", str(patch.resolve()), index=index)
            self.git("apply", "--cached", str(patch.resolve()), index=index)
            tree = self.git("write-tree", index=index).strip()
        require(digest(self.assets(tree)) == audit["target"], "untested tree")
        return self.commit(base, tree, label)

    def tree(self, commit: str) -> str:
        return self.git("rev-parse", commit + "^{tree}").strip()

    def rollback(self, merged: str, original: str, label: str) -> str:
        return self.commit(merged, self.tree(original), label)
