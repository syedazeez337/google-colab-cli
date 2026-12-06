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

import datetime
import hashlib
import json
import os
import re
from typing import Any, Dict, List

from colab_cli.state import make_private, private_opener

_SAFE_PLAIN_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_ENCODED_PREFIX = "_s_"


_MAX_PLAIN_NAME_LEN = 80


def _is_plain_safe_name(session_name: str) -> bool:
    """True when session_name is safe as a literal filename on all filesystems."""
    return bool(
        len(session_name) <= _MAX_PLAIN_NAME_LEN
        and _SAFE_PLAIN_NAME_RE.fullmatch(session_name)
        and session_name not in _WINDOWS_RESERVED_NAMES
        and not session_name.startswith(_ENCODED_PREFIX)
    )


def _history_filename(session_name: str) -> str:
    """Map an arbitrary session alias to a collision-free, Windows-safe filename."""
    if _is_plain_safe_name(session_name):
        return f"{session_name}.jsonl"
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", session_name).strip("_")[:32] or "session"
    digest = hashlib.sha256(session_name.encode("utf-8")).hexdigest()[:12]
    return f"{_ENCODED_PREFIX}{slug}_{digest}.jsonl"


class HistoryLogger:
    def __init__(self, log_dir: str = "~/.config/colab-cli/history"):
        self.log_dir = os.path.expanduser(log_dir)
        os.makedirs(self.log_dir, exist_ok=True)
        for fname in self._iter_log_files():
            make_private(os.path.join(self.log_dir, fname))

    def _iter_log_files(self) -> List[str]:
        if not os.path.exists(self.log_dir):
            return []
        return [f for f in os.listdir(self.log_dir) if f.endswith(".jsonl")]

    def _get_log_path(self, session_name: str) -> str:
        return os.path.join(self.log_dir, _history_filename(session_name))

    def log_event(self, session_name: str, event_type: str, data: Dict[str, Any]):
        """
        Appends a structured event to the session's history file.

        event_types:
          - session_created
          - session_terminated
          - execution (code + outputs)
          - input_requested (stdin prompts/replies)
          - file_operation (ls, rm, upload, download)
          - automation (auth, install, drivemount)
        """
        log_path = self._get_log_path(session_name)
        event = {
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "session_name": session_name,
            "event_type": event_type,
            **data,
        }
        with open(log_path, "a", encoding="utf-8", opener=private_opener) as f:
            f.write(json.dumps(event) + "\n")
        make_private(log_path)

    def _session_name_for_file(self, fname: str) -> str:
        if not fname.startswith(_ENCODED_PREFIX):
            return fname[:-6]
        full_path = os.path.join(self.log_dir, fname)
        try:
            with open(full_path, "r", encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        data = json.loads(line)
                        if isinstance(data, dict) and isinstance(
                            data.get("session_name"), str
                        ):
                            return data["session_name"]
                        break
        except Exception:
            pass
        return fname[:-6]

    def list_sessions(self) -> List[str]:
        return [self._session_name_for_file(f) for f in self._iter_log_files()]

    def _legacy_log_path(self, session_name: str) -> str | None:
        if (
            not session_name
            or len(session_name) > _MAX_PLAIN_NAME_LEN
            or any(ch in session_name for ch in ("/", "\\", ":", "\x00"))
            or session_name in (".", "..")
        ):
            return None
        candidate = os.path.join(self.log_dir, f"{session_name}.jsonl")
        if os.path.dirname(os.path.abspath(candidate)) != os.path.abspath(self.log_dir):
            return None
        return candidate

    def get_history(self, session_name: str) -> List[Dict[str, Any]]:
        log_path = self._get_log_path(session_name)
        if not os.path.exists(log_path):
            legacy = self._legacy_log_path(session_name)
            if not legacy or not os.path.exists(legacy):
                return []
            log_path = legacy

        history = []
        with open(log_path, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    history.append(json.loads(line))
        return history
