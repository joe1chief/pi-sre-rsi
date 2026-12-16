import os
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[1]
assert Path.cwd() == root
assert sys.executable == str(root / ".venv/bin/python")
assert sys.flags.dont_write_bytecode
assert Path.home().is_relative_to(root / "launch")
assert len(sys.argv) == 2 and sys.argv[1] in {"probe-success", "probe-failure"}
assert not any(k.endswith(("_TOKEN", "_SECRET", "_KEY")) for k in os.environ)
print("discard_simulated_stdout")
print("discard_simulated_stderr", file=sys.stderr)
raise SystemExit(17 if sys.argv[1] == "probe-failure" else 0)
