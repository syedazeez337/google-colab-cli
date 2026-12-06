# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Cross-platform offline CLI smoke test (Windows, macOS, Linux).

Runs the real CLI entrypoint in an isolated temporary profile (setting both
HOME and USERPROFILE, plus null keyring) without allocating any cloud VM.
"""

import os
import subprocess
import sys
import tempfile


def _run_colab(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "colab_cli.cli", *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="colab-smoke-") as tmp:
        env = {
            **os.environ,
            "HOME": tmp,
            "USERPROFILE": tmp,
            "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
            "PYTHONUTF8": "1",
        }
        for subcmd, expected in (
            (["--help"], "Usage:"),
            (["version"], "Version:"),
            (["readme"], "Colab CLI"),
            (["skill"], "colab"),
        ):
            res = _run_colab(*subcmd, env=env)
            if res.returncode != 0:
                print(f"FAIL {subcmd}: exit={res.returncode}\n{res.stderr}", file=sys.stderr)
                return 1
            if expected not in res.stdout:
                print(f"FAIL {subcmd}: missing {expected!r}\n{res.stdout}", file=sys.stderr)
                return 1

        # Unknown session must fail cleanly with non-zero exit
        res = _run_colab("status", "-s", "nonexistent-session", env=env)
        if res.returncode == 0:
            print("FAIL status nonexistent-session unexpectedly exited 0", file=sys.stderr)
            return 1

    print("PASS: cross-platform offline CLI smoke checks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
