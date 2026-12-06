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

from datetime import datetime, timezone
import getpass
import json
import logging
import queue
import threading
import time
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlencode, urlparse
import uuid

import requests
import websocket


# The longest single wait for a kernel message, so a lost connection is noticed.
_WAIT_SLICE_SEC = 1.0
# Kernel states that end any execution in progress.
_KERNEL_GONE = frozenset({"dead", "restarting"})
_DEFAULT_HTTP_TIMEOUT = 30.0
_DEFAULT_WS_CONNECT_TIMEOUT = 30.0


def _default_output_hook(
    outputs: List[Dict[str, Any]], message: Dict[str, Any]
) -> set[int]:
    """Convert a Jupyter IOPub message into an nbformat-compatible output dict."""
    msg_type = message.get("header", {}).get("msg_type")
    content = message.get("content", {})

    output = None
    if msg_type == "execute_result":
        output = {
            "output_type": msg_type,
            "metadata": content.get("metadata"),
            "data": content.get("data"),
            "execution_count": content.get("execution_count"),
        }
    elif msg_type == "stream":
        output = {
            "output_type": msg_type,
            "name": content.get("name"),
            "text": content.get("text"),
        }
    elif msg_type == "display_data":
        output = {
            "output_type": msg_type,
            "metadata": content.get("metadata"),
            "data": content.get("data"),
            "transient": content.get("transient"),
        }
    elif msg_type == "error":
        output = {
            "output_type": msg_type,
            "ename": content.get("ename"),
            "evalue": content.get("evalue"),
            "traceback": content.get("traceback"),
        }
    elif msg_type == "clear_output":
        size = len(outputs)
        outputs.clear()
        return set(range(size))
    elif msg_type == "update_display_data":
        display_id = content.get("transient", {}).get("display_id")
        indexes: set[int] = set()
        if display_id:
            for idx, existing in enumerate(outputs):
                if existing.get("transient", {}).get("display_id") == display_id:
                    existing["metadata"] = content.get("metadata")
                    existing["data"] = content.get("data")
                    indexes.add(idx)
        return indexes

    if output:
        idx = len(outputs)
        outputs.append(output)
        return {idx}
    return set()


def deserialize_ws_message(raw: Any) -> Optional[Dict[str, Any]]:
    """Decode a Jupyter default-protocol WebSocket frame (JSON text or binary)."""
    if isinstance(raw, str):
        return json.loads(raw)
    if isinstance(raw, (bytes, bytearray)):
        if len(raw) < 8:
            return None
        n_offsets = int.from_bytes(raw[:4], "big")
        header_end = 4 + 4 * n_offsets
        if n_offsets < 1 or header_end > len(raw):
            return None
        offsets = [
            int.from_bytes(raw[4 + 4 * i : 8 + 4 * i], "big")
            for i in range(n_offsets)
        ]
        msg_start = offsets[0]
        msg_end = offsets[1] if n_offsets > 1 else len(raw)
        if not (header_end <= msg_start <= msg_end <= len(raw)):
            return None
        msg = json.loads(raw[msg_start:msg_end].decode("utf-8"))
        if n_offsets > 1:
            buffers = []
            for i in range(1, n_offsets):
                b_start = offsets[i]
                b_end = offsets[i + 1] if i + 1 < n_offsets else len(raw)
                if b_start <= b_end <= len(raw):
                    buffers.append(bytes(raw[b_start:b_end]))
            msg["buffers"] = buffers
        return msg
    return None


class _JupyterSession:
    """Minimal Jupyter wire-protocol message builder."""

    def __init__(self, session_id: Optional[str] = None):
        self.session = session_id or uuid.uuid4().hex

    def msg(
        self,
        msg_type: str,
        content: Optional[Dict[str, Any]] = None,
        parent: Optional[Dict[str, Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        msg_id = uuid.uuid4().hex
        header = {
            "msg_id": msg_id,
            "msg_type": msg_type,
            "username": "colab-cli",
            "session": self.session,
            "date": datetime.now(timezone.utc).isoformat(),
            "version": "5.3",
        }
        return {
            "header": header,
            "msg_id": msg_id,
            "msg_type": msg_type,
            "parent_header": parent or {},
            "metadata": metadata or {},
            "content": content or {},
        }


class _StdinChannel:
    """Thin channel adapter matching ``wsclient.stdin_channel.send(reply)``."""

    def __init__(self, client: "_DirectWSClient"):
        self._client = client

    def send(self, msg: Dict[str, Any]) -> None:
        self._client.send_message(msg, channel="stdin")


class _DirectWSClient:
    """Direct Jupyter WebSocket channel client built on ``websocket-client``."""

    def __init__(
        self,
        ws_url: str,
        headers: Dict[str, str],
        session_id: Optional[str] = None,
    ):
        self.ws_url = ws_url
        self._headers = headers
        self.session = _JupyterSession(session_id)
        self.stdin_channel = _StdinChannel(self)
        self.connection_ready = threading.Event()
        self.kernel_socket: Optional[websocket.WebSocketApp] = None
        self._ws_thread: Optional[threading.Thread] = None
        self._iopub_queue: queue.Queue[Dict[str, Any]] = queue.Queue()
        self._shell_queue: queue.Queue[Dict[str, Any]] = queue.Queue()
        self._stdin_queue: queue.Queue[Dict[str, Any]] = queue.Queue()
        self._closed = False
        self._connect_error: Optional[BaseException] = None
        self._send_lock = threading.Lock()
        self.colab_request_hook: Optional[Callable[[Dict[str, Any], Any], Any]] = None

    def start_channels(self, timeout: float = _DEFAULT_WS_CONNECT_TIMEOUT) -> None:
        header_list = [f"{k}: {v}" for k, v in self._headers.items()]
        self.kernel_socket = websocket.WebSocketApp(
            self.ws_url,
            header=header_list,
            on_open=self._on_open,
            on_message=self._on_message,
            on_error=self._on_error,
            on_close=self._on_close,
        )
        self._ws_thread = threading.Thread(
            target=self.kernel_socket.run_forever,
            kwargs={"suppress_origin": True},
            daemon=True,
        )
        self._ws_thread.start()
        if not self.connection_ready.wait(timeout=timeout):
            if self._connect_error is not None:
                raise self._connect_error
            raise TimeoutError(
                f"Timed out connecting to kernel WebSocket after {timeout:g}s."
            )

    def _on_open(self, _ws) -> None:
        self.connection_ready.set()

    def _on_error(self, _ws, error) -> None:
        if not self.connection_ready.is_set() and isinstance(error, BaseException):
            self._connect_error = error
        logging.getLogger("jupyter_kernel_client").debug("Kernel WS error: %s", error)

    def _on_close(self, _ws, _code, _msg) -> None:
        self._closed = True
        self.connection_ready.clear()

    def _on_message(self, _ws, raw) -> None:
        try:
            msg = deserialize_ws_message(raw)
        except Exception as e:
            logging.debug("Failed to deserialize kernel message: %s", e)
            return
        if not isinstance(msg, dict):
            return

        msg_type = msg.get("msg_type") or msg.get("header", {}).get("msg_type")
        if msg_type == "colab_request" and self.colab_request_hook:
            try:
                if self.colab_request_hook(msg, self):
                    return
            except Exception as e:
                logging.debug("Error in colab_request hook: %s", e)

        channel = msg.get("channel")
        if channel == "iopub":
            self._iopub_queue.put(msg)
        elif channel == "shell":
            self._shell_queue.put(msg)
        elif channel == "stdin":
            self._stdin_queue.put(msg)

    def send_message(self, msg: Dict[str, Any], channel: str = "shell") -> str:
        wire = {
            "channel": channel,
            "header": msg["header"],
            "parent_header": msg.get("parent_header", {}),
            "metadata": msg.get("metadata", {}),
            "content": msg.get("content", {}),
            "buffers": [],
        }
        payload = json.dumps(wire)
        with self._send_lock:
            if not self.kernel_socket or not self.connection_ready.is_set():
                raise RuntimeError("Kernel WebSocket is not connected.")
            self.kernel_socket.send(payload)
        return msg["header"]["msg_id"]

    def execute(self, code: str, allow_stdin: bool = False) -> str:
        msg = self.session.msg(
            "execute_request",
            {
                "code": code,
                "silent": False,
                "store_history": True,
                "user_expressions": {},
                "allow_stdin": allow_stdin,
                "stop_on_error": True,
            },
        )
        return self.send_message(msg, channel="shell")

    def input(self, value: str, parent_header: Optional[Dict[str, Any]] = None) -> None:
        msg = self.session.msg(
            "input_reply",
            {"value": value},
            parent=parent_header,
        )
        self.send_message(msg, channel="stdin")

    def get_iopub_msg(self, timeout: Optional[float] = None) -> Dict[str, Any]:
        return self._iopub_queue.get(timeout=timeout)

    def get_shell_msg(self, timeout: Optional[float] = None) -> Dict[str, Any]:
        return self._shell_queue.get(timeout=timeout)

    def get_stdin_msg(self, timeout: Optional[float] = None) -> Dict[str, Any]:
        return self._stdin_queue.get(timeout=timeout)

    def stop_channels(self) -> None:
        self._closed = True
        self.connection_ready.clear()
        if self.kernel_socket:
            try:
                self.kernel_socket.close()
            except Exception:
                pass


class _DirectKernelManager:
    """Minimal REST kernel manager matching ``_kernel_client._manager``."""

    def __init__(
        self,
        server_url: str,
        token: str,
        headers: Dict[str, str],
        kernel_id: Optional[str] = None,
        session_id: Optional[str] = None,
    ):
        self.server_url = server_url.rstrip("/")
        self.token = token
        self._headers = {
            "Authorization": f"Bearer {token}",
            **headers,
        }
        self.kernel_id = kernel_id
        self._session_id = session_id
        self.client: Optional[_DirectWSClient] = None

    def _kernel_url(self, suffix: str = "") -> str:
        return f"{self.server_url}/api/kernels/{self.kernel_id}{suffix}"

    def _ws_url(self, session_id: str) -> str:
        parsed = urlparse(self.server_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        base_path = parsed.path.rstrip("/")
        qs = urlencode(
            {
                "session_id": session_id,
                "token": self.token,
                "colab-runtime-proxy-token": self.token,
            }
        )
        return f"{scheme}://{parsed.netloc}{base_path}/api/kernels/{self.kernel_id}/channels?{qs}"

    def start(self) -> None:
        if self.kernel_id:
            resp = requests.get(
                self._kernel_url(),
                headers=self._headers,
                timeout=_DEFAULT_HTTP_TIMEOUT,
            )
            resp.raise_for_status()
        else:
            resp = requests.post(
                f"{self.server_url}/api/kernels",
                headers=self._headers,
                json={"name": "python3"},
                timeout=_DEFAULT_HTTP_TIMEOUT,
            )
            resp.raise_for_status()
            self.kernel_id = resp.json()["id"]

        session_id = self._session_id or uuid.uuid4().hex
        self.client = _DirectWSClient(
            self._ws_url(session_id),
            headers=self._headers,
            session_id=session_id,
        )
        self.client.start_channels()

    def restart(self, timeout: Optional[float] = None) -> None:
        resp = requests.post(
            self._kernel_url("/restart"),
            headers=self._headers,
            timeout=timeout or _DEFAULT_HTTP_TIMEOUT,
        )
        resp.raise_for_status()

    def shutdown_kernel(self, now: bool = True) -> None:
        if not self.kernel_id:
            return
        resp = requests.delete(
            self._kernel_url(),
            headers=self._headers,
            timeout=10.0,
        )
        resp.raise_for_status()


class DirectKernelClient:
    """Self-contained Jupyter REST + WebSocket kernel client (pure Python)."""

    def __init__(
        self,
        server_url: str,
        token: str,
        kernel_id: Optional[str] = None,
        session_id: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
    ):
        self._manager = _DirectKernelManager(
            server_url=server_url,
            token=token,
            headers=headers or {},
            kernel_id=kernel_id,
            session_id=session_id,
        )
        self._own_kernel = False

    @property
    def id(self) -> Optional[str]:
        return self._manager.kernel_id

    def start(self) -> None:
        self._manager.start()

    def restart(self, timeout: Optional[float] = None) -> None:
        self._manager.restart(timeout=timeout)

    def execute(
        self,
        code: str,
        allow_stdin: bool = False,
        stdin_hook: Optional[Callable[[Dict[str, Any]], Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Execute code with optional interactive stdin and return reply + outputs."""
        client = self._manager.client
        assert client is not None
        msg_id = client.execute(code, allow_stdin=allow_stdin)
        outputs: List[Dict[str, Any]] = []
        reply_content: Optional[Dict[str, Any]] = None
        idle_seen = False
        deadline = (
            (time.monotonic() + timeout)
            if (timeout is not None and timeout > 0)
            else None
        )

        while not (idle_seen and reply_content is not None):
            if not client.connection_ready.is_set():
                raise RuntimeError("Connection was lost.")
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timeout waiting for execution reply after {timeout:g}s."
                )

            if allow_stdin and stdin_hook is not None:
                try:
                    stdin_msg = client.get_stdin_msg(timeout=0.05)
                except queue.Empty:
                    stdin_msg = None
                if (
                    stdin_msg is not None
                    and stdin_msg.get("header", {}).get("msg_type") == "input_request"
                    and stdin_msg.get("parent_header", {}).get("msg_id") == msg_id
                ):
                    stdin_hook(stdin_msg)

            try:
                shell_msg = client.get_shell_msg(timeout=0.05)
            except queue.Empty:
                shell_msg = None
            if (
                shell_msg is not None
                and shell_msg.get("parent_header", {}).get("msg_id") == msg_id
            ):
                reply_content = shell_msg.get("content", {})

            try:
                iopub_msg = client.get_iopub_msg(timeout=0.1)
            except queue.Empty:
                continue

            state = iopub_msg.get("content", {}).get("execution_state")
            if (
                iopub_msg.get("header", {}).get("msg_type") == "status"
                and state in _KERNEL_GONE
            ):
                raise RuntimeError(f"Kernel {state} before the code finished.")
            if iopub_msg.get("parent_header", {}).get("msg_id") != msg_id:
                continue

            _default_output_hook(outputs, iopub_msg)
            if (
                iopub_msg.get("header", {}).get("msg_type") == "status"
                and state == "idle"
            ):
                idle_seen = True

        result = dict(reply_content or {})
        result["outputs"] = outputs
        return result


class ColabRuntime:
    def __init__(
        self,
        url: str,
        token: str,
        session_name: Optional[str] = None,
        history: Optional[Any] = None,
        kernel_id: Optional[str] = None,
        session_id: Optional[str] = None,
        on_kernel_started: Optional[Callable[[str], None]] = None,
        on_session_started: Optional[Callable[[str], None]] = None,
    ):
        self.url = url
        self.token = token
        self.session_name = session_name
        self.history = history
        self.kernel_id = kernel_id
        self.session_id = session_id
        self.on_kernel_started = on_kernel_started
        self.on_session_started = on_session_started
        self._kernel_client = None
        self.colab_request_hook: Optional[Callable[[Dict[str, Any], Any], None]] = None

    def _apply_ws_hook(self):
        wsclient = self._kernel_client._manager.client
        wsclient.colab_request_hook = lambda msg, client: (
            bool(self.colab_request_hook(msg, client))
            if self.colab_request_hook
            else False
        )

    @property
    def kernel_client(self):
        if not self._kernel_client:
            retries = 3
            backoff = 2
            last_err = None

            for i in range(retries):
                try:
                    self._kernel_client = DirectKernelClient(
                        server_url=self.url,
                        token=self.token,
                        kernel_id=self.kernel_id,
                        session_id=self.session_id,
                        headers={
                            "X-Colab-Client-Agent": "colab-cli",
                            "X-Colab-Runtime-Proxy-Token": self.token,
                        },
                    )
                    self._kernel_client.start()
                    self._apply_ws_hook()

                    if not self.kernel_id and self._kernel_client.id:
                        self.kernel_id = self._kernel_client.id
                        if self.on_kernel_started:
                            self.on_kernel_started(self.kernel_id)

                    if (
                        not self.session_id
                        and self._kernel_client._manager.client
                        and self._kernel_client._manager.client.session.session
                    ):
                        self.session_id = (
                            self._kernel_client._manager.client.session.session
                        )
                        if self.on_session_started:
                            self.on_session_started(self.session_id)
                    break
                except (
                    requests.exceptions.ReadTimeout,
                    requests.exceptions.ConnectTimeout,
                ) as e:
                    last_err = e
                    if i < retries - 1:
                        sleep_time = backoff ** (i + 1)
                        logging.debug(
                            f"Kernel startup timeout, retrying in {sleep_time}s..."
                            f" ({i + 1}/{retries})"
                        )
                        time.sleep(sleep_time)
                    else:
                        raise last_err
                except Exception as e:
                    raise e

        return self._kernel_client

    def restart(
        self,
        timeout: Optional[float] = None,
    ):
        self.kernel_client.restart(timeout=timeout)

    def execute_code(
        self,
        code: str,
        allow_stdin: bool = False,
        stdin_hook: Any = None,
        output_hook: Optional[Callable[[Dict[str, Any]], None]] = None,
        timeout: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        if allow_stdin and output_hook is not None:
            raise NotImplementedError(
                "output_hook is not supported when allow_stdin is True"
            )

        if allow_stdin:
            original_stdin_hook = stdin_hook

            def wrapped_stdin_hook(prompt):
                is_jupyter_msg = isinstance(prompt, dict)
                if is_jupyter_msg:
                    content = prompt.get("content", {})
                    prompt_text = content.get("prompt", "")
                    is_password = bool(content.get("password", False))
                    parent_header = prompt.get("header")
                else:
                    prompt_text = str(prompt)
                    is_password = False
                    parent_header = None

                if self.history and self.session_name:
                    self.history.log_event(
                        self.session_name, "stdin_request", {"prompt": prompt_text}
                    )

                if original_stdin_hook:
                    res = original_stdin_hook(prompt)
                elif is_password:
                    res = getpass.getpass(prompt_text)
                else:
                    res = input(prompt_text)

                if self.history and self.session_name:
                    self.history.log_event(
                        self.session_name, "input_reply", {"value": "REDACTED"}
                    )
                if is_jupyter_msg and res is not None:
                    ws_client = getattr(
                        getattr(self._kernel_client, "_manager", None), "client", None
                    )
                    if ws_client is not None and hasattr(ws_client, "input"):
                        try:
                            ws_client.input(res, parent_header=parent_header)
                        except TypeError:
                            ws_client.input(res)
                return res

            kwargs: Dict[str, Any] = {
                "allow_stdin": True,
                "stdin_hook": wrapped_stdin_hook,
            }
            if timeout is not None:
                kwargs["timeout"] = timeout

            reply = self.kernel_client.execute(code, **kwargs)
            if not reply:
                return []
            outputs = reply.get("outputs", [])
            reply_content = reply
        else:
            outputs = []

            def wrapped_output_hook(msg):
                new_indexes = _default_output_hook(outputs, msg)
                if output_hook and new_indexes:
                    for idx in sorted(new_indexes):
                        if idx < len(outputs):
                            output_hook(outputs[idx])

            reply = self._execute_streaming(code, wrapped_output_hook, timeout)
            reply_content = reply["content"] if reply else {"status": "error"}

        if reply_content.get("status") == "error":
            has_error_output = any(o.get("output_type") == "error" for o in outputs)
            if not has_error_output:
                outputs.append(
                    {
                        "output_type": "error",
                        "ename": reply_content.get("ename", "Error"),
                        "evalue": reply_content.get("evalue", "Unknown error"),
                        "traceback": reply_content.get("traceback", []),
                    }
                )

        return outputs

    def _execute_streaming(
        self,
        code: str,
        output_hook: Callable[[Dict[str, Any]], None],
        timeout: Optional[float],
    ) -> Dict[str, Any]:
        """Run ``code``, pass each output message to ``output_hook``, return the reply."""
        if timeout is not None and timeout <= 0:
            timeout = None
        client = self.kernel_client._manager.client
        msg_id = client.execute(code, allow_stdin=False)

        def next_message(get_msg, waiting_for):
            deadline = (time.monotonic() + timeout) if timeout is not None else None
            while True:
                if not client.connection_ready.is_set():
                    raise RuntimeError("Connection was lost.")
                wait = _WAIT_SLICE_SEC
                if deadline is not None:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise TimeoutError(
                            f"Timeout waiting for {waiting_for}: no message from "
                            f"the kernel for {timeout:g}s. Use --timeout to allow "
                            "longer silences."
                        )
                    wait = min(wait, left)
                try:
                    msg = get_msg(timeout=wait)
                except queue.Empty:
                    continue
                state = msg["content"].get("execution_state")
                if msg["header"]["msg_type"] == "status" and state in _KERNEL_GONE:
                    raise RuntimeError(f"Kernel {state} before the code finished.")
                if msg["parent_header"].get("msg_id") == msg_id:
                    return msg

        while True:
            msg = next_message(client.get_iopub_msg, "output")
            output_hook(msg)
            if (
                msg["header"]["msg_type"] == "status"
                and msg["content"].get("execution_state") == "idle"
            ):
                return next_message(client.get_shell_msg, "reply")

    def stop(self, shutdown_kernel: bool = False):
        if self._kernel_client:
            try:
                client = self._kernel_client._manager.client
                if client is not None:
                    client.stop_channels()
                    if client.kernel_socket:
                        client.kernel_socket.close()

                if shutdown_kernel:
                    self._kernel_client._manager.shutdown_kernel(now=True)
            except Exception:
                logging.exception("Error stopping kernel client")
