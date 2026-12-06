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

"""Cross-platform and Windows storage, encoding, BOM, and filename tests."""

import json
import os
from unittest.mock import MagicMock

import nbformat
import pytest
from typer.testing import CliRunner

from colab_cli.cli import app
from colab_cli.commands.run import _build_script_payload
from colab_cli.history import HistoryLogger
from colab_cli.state import SessionState, Settings, SettingsStore, StateStore, UpdateNotice

runner = CliRunner()


def test_state_store_bare_relative_filename(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = StateStore("sessions.json")
    store.add(SessionState(name="rel", token="t", url="http://u", endpoint="e"))
    assert store.get("rel") is not None
    assert (tmp_path / "sessions.json").exists()


def test_settings_store_unicode_and_atomic_write(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    store = SettingsStore(str(path))
    original = Settings(
        update_notices=[UpdateNotice(affects="<9.0.0", message="日本語 notice 🚀")]
    )
    store.save(original)
    reloaded = store.load()
    assert reloaded.update_notices[0].message == "日本語 notice 🚀"

    monkeypatch.setattr(os, "replace", MagicMock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        store.save(Settings(latest_version="9.9.9"))

    assert path.stat().st_size > 0
    assert json.loads(path.read_text(encoding="utf-8"))["update_notices"][0][
        "message"
    ] == "日本語 notice 🚀"


def test_history_windows_safe_and_case_distinct_names(tmp_path):
    logger = HistoryLogger(log_dir=str(tmp_path))
    names = ["build", "Build", "foo:bar", "CON", "NUL", "a/b\\c?*", "s1"]
    for name in names:
        logger.log_event(name, "execution", {"code": f"print({name!r})"})

    listed = set(logger.list_sessions())
    assert listed == set(names)
    for name in names:
        events = logger.get_history(name)
        assert len(events) == 1
        assert events[0]["code"] == f"print({name!r})"

    # Legacy pre-upgrade mixed-case/dotted history file remains readable
    legacy_file = tmp_path / "Work.V1.jsonl"
    legacy_file.write_text(
        json.dumps({"event_type": "execution", "code": "print('legacy')"}) + "\n",
        encoding="utf-8",
    )
    assert "Work.V1" in logger.list_sessions()
    assert logger.get_history("Work.V1")[0]["code"] == "print('legacy')"

    # 260-char lowercase alias does not exceed Windows MAX_PATH
    long_name = "a" * 260
    logger.log_event(long_name, "execution", {"code": "print('long')"})
    assert logger.get_history(long_name)[0]["code"] == "print('long')"


def test_run_build_script_payload_strips_utf8_bom(tmp_path):
    script = tmp_path / "bom_script.py"
    script.write_bytes("\ufeff# -*- coding: utf-8 -*-\nprint('日本語')\n".encode("utf-8"))
    payload = _build_script_payload(str(script), [])
    assert "\ufeff" not in payload
    compile(payload, str(script), "exec")


def test_exec_handles_bom_uppercase_ipynb_and_utf8_py(
    tmp_path, mocker, mock_common_state
):
    mock_session = MagicMock()
    mock_session.name = "s1"
    mock_session.url = "http://url"
    mock_session.token = "tok"
    mock_session.kernel_id = None
    mock_session.session_id = None
    mock_common_state.resolve_session.return_value = "s1"
    mock_common_state.get_session.return_value = mock_session

    mock_rt = mocker.patch("colab_cli.commands.execution.ColabRuntime").return_value
    mock_rt.execute_code.return_value = []

    nb = nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("print('日本語')")])
    nb_path = tmp_path / "DEMO.IPYNB"
    nb_path.write_bytes(("\ufeff" + nbformat.writes(nb)).encode("utf-8"))

    res_nb = runner.invoke(app, ["exec", "-s", "s1", "-f", str(nb_path)])
    assert res_nb.exit_code == 0, res_nb.output
    assert (tmp_path / "DEMO_output.ipynb").exists()

    py_path = tmp_path / "utf8_bom.py"
    py_path.write_bytes("\ufeffprint('こんにちは 🚀')\n".encode("utf-8"))
    res_py = runner.invoke(app, ["exec", "-s", "s1", "-f", str(py_path)])
    assert res_py.exit_code == 0, res_py.output


def test_state_and_settings_read_utf8_bom_and_preserve_malformed(tmp_path):
    sessions_path = tmp_path / "sessions.json"
    existing = {
        "s1": {
            "name": "s1",
            "token": "t1",
            "url": "http://u1",
            "endpoint": "e1",
        }
    }
    sessions_path.write_bytes(("\ufeff" + json.dumps(existing)).encode("utf-8"))

    store = StateStore(str(sessions_path))
    assert "s1" in store.list()
    store.add(SessionState(name="s2", token="t2", url="http://u2", endpoint="e2"))
    assert set(store.list().keys()) == {"s1", "s2"}

    # Malformed non-empty file must NOT be silently overwritten on add/remove
    corrupt = "{broken json"
    sessions_path.write_text(corrupt, encoding="utf-8")
    with pytest.raises(ValueError, match="malformed state file"):
        store.add(SessionState(name="s3", token="t3", url="http://u3", endpoint="e3"))
    assert sessions_path.read_text(encoding="utf-8") == corrupt

    settings_path = tmp_path / "settings.json"
    settings_path.write_bytes(
        ("\ufeff" + json.dumps({"enable_update_check": False})).encode("utf-8")
    )
    assert SettingsStore(str(settings_path)).load().enable_update_check is False
