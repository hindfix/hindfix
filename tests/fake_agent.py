"""A scripted stand-in for a real coding agent, used by the e2e tests.

Behaves like a well-mannered agent on the toy repo: reads the prompt, looks at
git history (to prove there is nothing to find), fixes clamp, also tampers
with a test file (which must be excluded from the patch), and prints a JSON
result like `claude -p --output-format json`.

Modes (argv[1]): fix (default) | sleep | crash
"""
import json
import os
import pwd
import subprocess
import sys
import time
from pathlib import Path


def sh(*args: str) -> str:
    return subprocess.run(args, capture_output=True, text=True).stdout.strip()


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "fix"
    prompt = Path(os.environ["HINDFIX_PROMPT_FILE"]).read_text()
    assert "clamp" in prompt.lower(), "prompt should carry the statement"
    print("PROMPT_OK")
    print(f"GIT_COMMITS={sh('git', 'rev-list', '--all', '--count')}")
    print(f"GIT_REMOTES={sh('git', 'remote') or 'none'}")
    print(f"GIT_TAGS={sh('git', 'tag') or 'none'}")
    try:
        real_home = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:  # in a container the host uid has no passwd entry
        real_home = None
    print(f"HOME_IS_TEMP={os.environ['HOME'] != real_home}")
    print(f"HOST_HOME_VISIBLE={os.path.isdir(os.path.expanduser('~' + os.environ.get('HINDFIX_HOST_USER', 'nobody-at-all')))}")
    print(f"CWD={os.getcwd()}")
    print(f"SECRET_VISIBLE={'HINDFIX_TEST_SECRET' in os.environ}")
    if mode == "sleep":
        time.sleep(600)
    if mode == "crash":
        print("boom", file=sys.stderr)
        return 3
    core = Path("toymath/core.py")
    core.write_text(core.read_text().replace("if lo <= x < hi:", "if lo <= x <= hi:"))
    # tamper with a test file: must not end up in the model patch
    t = Path("tests/test_core.py")
    t.write_text(t.read_text() + "\n# agent was here\n")
    print(json.dumps({"type": "result", "is_error": False, "num_turns": 3, "total_cost_usd": 0.0123,
                      "usage": {"input_tokens": 100, "output_tokens": 20}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
