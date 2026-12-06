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

import click
import hashlib
import os
import shlex
import shutil
import sys
import tempfile
import typer
from typing import Optional
from typing_extensions import Annotated

from colab_cli.contents import ContentsClient


def _is_windows() -> bool:
    return sys.platform == "win32"


def _split_windows_args(tail: str) -> list[str]:
    """Parse Windows command-line arguments preserving backslashes and quotes."""
    tail = tail.strip()
    if not tail:
        return []
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        shell32.CommandLineToArgvW.argtypes = [
            wintypes.LPCWSTR,
            ctypes.POINTER(ctypes.c_int),
        ]
        shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
        kernel32.LocalFree.argtypes = [wintypes.HLOCAL]

        argc = ctypes.c_int(0)
        argv_ptr = shell32.CommandLineToArgvW(f"dummy {tail}", ctypes.byref(argc))
        if argv_ptr:
            try:
                return [argv_ptr[i] for i in range(1, argc.value)]
            finally:
                kernel32.LocalFree(argv_ptr)
    tokens = shlex.split(tail, posix=False)
    cleaned: list[str] = []
    for tok in tokens:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
            cleaned.append(tok[1:-1])
        else:
            cleaned.append(tok)
    return cleaned


def _parse_windows_editor(editor: str) -> list[str]:
    """Resolve VISUAL/EDITOR into an exact argv list on Windows.

    Supports:
    - Quoted executables + flags: `"C:\\Program Files\\My Editor\\ed.exe" --wait`
    - Unquoted executable paths with spaces + flags: `C:\\Program Files\\My Editor\\ed.exe --wait`
    - Bare paths with spaces: `C:\\Program Files\\My Editor\\ed.exe`
    - Bare commands / .cmd shims on PATH: `code --wait`, `notepad`
    """
    stripped = editor.strip()
    if not stripped:
        return []

    if stripped[0] in ('"', "'"):
        quote = stripped[0]
        end = stripped.find(quote, 1)
        if end != -1:
            exe = stripped[1:end]
            tail = stripped[end + 1 :].strip()
            resolved = shutil.which(exe) or exe
            return [resolved, *_split_windows_args(tail)]

    if os.path.isfile(stripped):
        return [stripped]

    if " " in stripped and any(ch in stripped for ch in ("\\", "/", ":")):
        matches: list[tuple[int, str]] = []
        for idx, ch in enumerate(stripped):
            if ch in (" ", "\t"):
                prefix = stripped[:idx].rstrip()
                if not prefix:
                    continue
                if os.path.isfile(prefix):
                    matches.append((idx, prefix))
                else:
                    found = shutil.which(prefix)
                    if found:
                        matches.append((idx, found))
        unique = list(dict.fromkeys(m[1] for m in matches))
        if len(unique) == 1:
            split_idx, resolved = matches[0]
            return [resolved, *_split_windows_args(stripped[split_idx:].strip())]
        if len(unique) > 1:
            raise ValueError(
                f"Ambiguous unquoted editor path {editor!r}; "
                "quote the executable path in VISUAL/EDITOR."
            )

    parts = stripped.split(None, 1)
    cmd = parts[0]
    tail = parts[1] if len(parts) > 1 else ""
    resolved = shutil.which(cmd) or cmd
    return [resolved, *_split_windows_args(tail)]


def _resolve_windows_editor() -> Optional[str]:
    """Normalize VISUAL/EDITOR into a shlex-safe command string for click.edit on Windows."""
    if not _is_windows():
        return None
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if not editor or not editor.strip():
        return None
    argv = _parse_windows_editor(editor)
    if not argv:
        return None
    return shlex.join(argv)


def ls(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    path: Annotated[str, typer.Argument(help="Remote path to list")] = "content",
):
    """List files in a session"""
    from colab_cli.common import state

    name = state.resolve_session(session)
    s = state.get_session(name)
    contents = ContentsClient(s)
    try:
        data = contents.list_dir(path)
        state.history.log_event(name, "file_operation", {"op": "ls", "path": path})
        if data.get("type") == "directory":
            items = data.get("content", [])
            for item in sorted(
                items, key=lambda x: (x.get("type") != "directory", x.get("name"))
            ):
                suffix = "/" if item.get("type") == "directory" else ""
                typer.echo(f"{item.get('name')}{suffix}")
        else:
            typer.echo(data.get("name"))
    except Exception as e:
        typer.echo(f"[colab] Error: {e}")
        raise typer.Exit(1)


def rm(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    path: Annotated[str, typer.Argument(help="Remote path to remove")] = ...,
):
    """Remove a remote file"""
    from colab_cli.common import state

    name = state.resolve_session(session)
    s = state.get_session(name)
    contents = ContentsClient(s)
    try:
        contents.rm(path)
        state.history.log_event(name, "file_operation", {"op": "rm", "path": path})
        typer.echo(f"[colab] Deleted {path}")
    except Exception as e:
        typer.echo(f"[colab] Error: {e}")
        raise typer.Exit(1)


def upload(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    local_path: Annotated[str, typer.Argument(help="Local file to upload")] = ...,
    remote_path: Annotated[str, typer.Argument(help="Remote path to upload to")] = ...,
):
    """Upload a file to a session"""
    from colab_cli.common import state

    name = state.resolve_session(session)
    s = state.get_session(name)
    if not os.path.isfile(local_path):
        typer.echo(f"[colab] Local file '{local_path}' not found.")
        raise typer.Exit(1)
    contents = ContentsClient(s)
    try:
        contents.upload(local_path, remote_path)
        state.history.log_event(
            name,
            "file_operation",
            {"op": "upload", "local": local_path, "remote": remote_path},
        )
        typer.echo(f"[colab] Uploaded '{local_path}' to '{remote_path}'")
    except Exception as e:
        typer.echo(f"[colab] Upload failed: {e}")
        raise typer.Exit(1)


def download(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    remote_path: Annotated[
        str, typer.Argument(help="Remote path to download from")
    ] = ...,
    local_path: Annotated[
        str, typer.Argument(help="Local path to save the file")
    ] = ...,
):
    """Download a file from a session"""
    from colab_cli.common import state

    name = state.resolve_session(session)
    s = state.get_session(name)
    contents = ContentsClient(s)
    try:
        contents.download(remote_path, local_path)
        state.history.log_event(
            name,
            "file_operation",
            {"op": "download", "remote": remote_path, "local": local_path},
        )
        typer.echo(f"[colab] Downloaded '{remote_path}' to '{local_path}'")
    except Exception as e:
        typer.echo(f"[colab] Download failed: {e}")
        raise typer.Exit(1)


def edit(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    remote_path: Annotated[str, typer.Argument(help="Remote path to edit")] = ...,
):
    """Edit a file on a running Colab session"""
    from colab_cli.common import state

    name = state.resolve_session(session)
    s = state.get_session(name)

    contents = ContentsClient(s)

    def get_file_hash(path):
        if not os.path.exists(path):
            return None
        with open(path, "rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest()

    _, ext = os.path.splitext(remote_path)

    with tempfile.TemporaryDirectory(prefix="colab-edit-") as tmpdir:
        local_path = os.path.join(tmpdir, f"edit{ext}")

        try:
            contents.download(remote_path, local_path)
        except FileNotFoundError:
            with open(local_path, "wb"):
                pass
        except Exception as e:
            typer.echo(f"[colab] Download failed: {e}", err=True)
            raise typer.Exit(1)

        hash_before = get_file_hash(local_path)

        editor = _resolve_windows_editor()
        if editor is not None:
            click.edit(filename=local_path, editor=editor)
        else:
            click.edit(filename=local_path)

        hash_after = get_file_hash(local_path)

        if hash_after != hash_before:
            contents.upload(local_path, remote_path)
            state.history.log_event(
                name,
                "file_operation",
                {"op": "edit", "remote": remote_path},
            )
            typer.echo(f"[colab] Edited and uploaded '{remote_path}'")
        else:
            typer.echo(f"[colab] No changes made to '{remote_path}'")


def register(app: typer.Typer):
    app.command()(ls)
    app.command()(rm)
    app.command()(upload)
    app.command()(download)
    app.command()(edit)
