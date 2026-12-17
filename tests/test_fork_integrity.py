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

"""Guard tests ensuring upstream merges never silently revert fork invariants."""

import json
import tomllib
from pathlib import Path

from colab_cli import auto_update
from colab_cli.state import Settings

REPO_ROOT = Path(__file__).resolve().parent.parent
FORK_SLUG = "syedazeez337/google-colab-cli"


def test_pyproject_preserves_fork_urls_and_pure_python_deps():
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]

    for key in ("Homepage", "Repository", "Issues"):
        assert FORK_SLUG in project["urls"][key], f"pyproject.toml urls.{key} drifted"

    deps = [d.lower() for d in project["dependencies"]]
    assert not any(d.startswith("jupyter-kernel-client") for d in deps), (
        "jupyter-kernel-client must not be re-added (breaks Windows ARM64 via pyarrow)"
    )
    assert not any(d.startswith("pyarrow") for d in deps), (
        "pyarrow must not be re-added (breaks Windows ARM64)"
    )
    assert any(d.startswith("websocket-client") for d in deps)


def test_update_feeds_and_windows_self_install_preserved(monkeypatch):
    assert auto_update.FORK_REPO == FORK_SLUG

    defaults = Settings()
    assert FORK_SLUG in defaults.update_url
    assert FORK_SLUG in defaults.notices_url

    monkeypatch.setattr(auto_update.platform, "system", lambda: "Windows")
    assert auto_update.is_self_install_supported() is True


def test_antigravity_plugin_manifest_points_to_fork():
    manifest = json.loads(
        (REPO_ROOT / ".antigravity-plugin" / "plugin.json").read_text(encoding="utf-8")
    )
    assert FORK_SLUG in manifest["repository"]
