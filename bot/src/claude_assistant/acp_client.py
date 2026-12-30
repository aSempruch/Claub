"""Backend-agnostic Agent Client Protocol (ACP) JSON-RPC 2.0 client over stdio.

Any CLI that speaks ACP (``agy acp``, and any future backend that adopts ACP) can be driven
through this transport. It handles:

- NDJSON framing over ``stdin``/``stdout`` (10 MiB line limit) and stderr tail capture
- Request/response correlation with timeouts and clean cancellation
- Incoming ``session/update`` notifications dispatched to a listener
- Incoming ``session/request_permission`` server-to-client requests answered synchronously
  through a caller-supplied policy callback
- Activity timestamp tracking so the caller can enforce inactivity / tool-silence watchdogs
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


class AcpError(RuntimeError):
    """A JSON-RPC error returned by an ACP server."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"ACP error {code}: {message}")
        self.code = code
        self.error_message = message
        self.data = data


class AcpClosed(RuntimeError):
    """The ACP subprocess closed its stdout or exited while a request was in flight."""


@dataclass(frozen=True)
class AcpUpdate:
    """One ``session/update`` notification (or other server notification)."""

    method: str
    params: dict[str, Any]

    @property
    def update(self) -> dict[str, Any]:
        u = self.params.get("update")
        return u if isinstance(u, dict) else {}

    @property
    def kind(self) -> str:
        return str(self.update.get("sessionUpdate") or self.method)


PermissionHandler = Callable[[dict[str, Any]], dict[str, Any]]
UpdateHandler = Callable[[AcpUpdate], None]


class AcpClient:
    """Persistent JSON-RPC 2.0 client talking to an ACP server over stdio."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        label: str = "acp",
        on_update: UpdateHandler | None = None,
        on_permission: PermissionHandler | None = None,
    ) -> None:
        self.argv = list(argv)
        self.cwd = cwd
        self.env = dict(env)
        self.label = label
        self.on_update = on_update
        self.on_permission = on_permission

        self._proc: asyncio.subprocess.Process | None = None
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail: list[str] = []
        self._last_activity: float = 0.0
        self._write_lock = asyncio.Lock()

    @property
    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode if self._proc is not None else None

    @property
    def stderr_tail(self) -> list[str]:
        return list(self._stderr_tail)

    @property
    def last_activity(self) -> float:
        return self._last_activity

    async def start(self) -> None:
        self._stderr_tail = []
        self._proc = await asyncio.create_subprocess_exec(
            *self.argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.cwd,
            env=self.env,
            limit=10 * 1024 * 1024,
        )
        self._last_activity = time.monotonic()
        self._stdout_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._drain_stderr())

    async def wait_exit(self, timeout: float = 2.0) -> int | None:
        """Wait briefly for the subprocess and stderr drain to finish so error tails are complete."""
        if self._stderr_task is not None and not self._stderr_task.done():
            await asyncio.wait({self._stderr_task}, timeout=timeout)
        if self._proc is None:
            return None
        try:
            return await asyncio.wait_for(self._proc.wait(), timeout=timeout)
        except (TimeoutError, asyncio.TimeoutError, OSError):
            return self._proc.returncode

    async def stop(self) -> None:
        """Terminate the subprocess (SIGTERM, then SIGKILL after 10 s) and cancel reader tasks."""
        if self._proc is not None and self._proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=10)
            except (TimeoutError, asyncio.TimeoutError):
                log.warning("ACP process %s did not end 10s after SIGTERM; killing it", self.label)
                with contextlib.suppress(ProcessLookupError):
                    self._proc.kill()
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
                    await asyncio.wait_for(self._proc.wait(), timeout=5)
        tasks = [t for t in (self._stdout_task, self._stderr_task)
                 if t is not None and not t.done() and t is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._fail_pending(AcpClosed(f"ACP process {self.label} stopped"))

    def _fail_pending(self, exc: Exception) -> None:
        pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(exc)

    async def _drain_stderr(self) -> None:
        if not self._proc or not self._proc.stderr:
            return
        while line := await self._proc.stderr.readline():
            text = line.decode(errors="replace").strip()
            self._stderr_tail = [*self._stderr_tail[-19:], text]
            lowered = text.lower()
            if any(k in lowered for k in ("error", "exception", "timeout", "traceback", "fatal")):
                log.info("%s stderr: %s", self.label, text)
            else:
                log.debug("%s stderr: %s", self.label, text)

    async def _read_stdout(self) -> None:
        assert self._proc and self._proc.stdout
        try:
            while line := await self._proc.stdout.readline():
                self._last_activity = time.monotonic()
                raw = line.decode(errors="replace").strip()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    log.debug("%s non-JSON stdout: %s", self.label, raw[:200])
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg and "method" not in msg:
                    req_id = msg["id"]
                    fut = self._pending.pop(req_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                    continue
                if "id" in msg and "method" in msg:
                    await self._handle_server_request(msg)
                    continue
                if "method" in msg and self.on_update is not None:
                    params = msg.get("params")
                    try:
                        self.on_update(AcpUpdate(str(msg["method"]), params if isinstance(params, dict) else {}))
                    except Exception:
                        log.exception("ACP update handler failed (%s)", self.label)
        except (OSError, ValueError) as exc:
            log.warning("Reading ACP stdout failed (%s): %r", self.label, exc)
        finally:
            self._fail_pending(AcpClosed(f"ACP process {self.label} closed stdout"))

    async def _handle_server_request(self, msg: dict[str, Any]) -> None:
        req_id = msg["id"]
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "session/request_permission":
            try:
                outcome = (self.on_permission(params) if self.on_permission is not None
                           else {"outcome": "cancelled"})
            except Exception:
                log.exception("ACP permission handler failed (%s); failing closed", self.label)
                outcome = {"outcome": "cancelled"}
            with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
                await self._send({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": outcome}})
            return
        with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
            await self._send({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unsupported client method: {method}"},
            })

    async def _send(self, payload: dict[str, Any]) -> None:
        if not self._proc or not self._proc.stdin:
            raise AcpClosed(f"ACP process {self.label} not started")
        encoded = (json.dumps(payload) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(encoded)
            await self._proc.stdin.drain()

    async def call(
        self, method: str, params: dict[str, Any], *, timeout: float | None = 60.0,
        on_sent: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        """Send a JSON-RPC request and return its ``result`` mapping, raising ``AcpError`` on error."""
        req_id = self._next_id
        self._next_id += 1
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            try:
                await self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                self._pending.pop(req_id, None)
                raise AcpClosed(f"ACP process {self.label} closed input: {exc!r}") from exc
            if on_sent is not None:
                on_sent.set()
            resp = await (asyncio.wait_for(fut, timeout=timeout) if timeout is not None else fut)
        except BaseException:
            self._pending.pop(req_id, None)
            raise
        if "error" in resp:
            err = resp["error"]
            if isinstance(err, dict):
                raise AcpError(int(err.get("code", -32000)), str(err.get("message", "")), err.get("data"))
            raise AcpError(-32000, str(err))
        result = resp.get("result")
        return result if isinstance(result, dict) else {}

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        """Send a JSON-RPC notification (no response expected)."""
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    # --- Standard ACP methods ---

    async def initialize(
        self,
        *,
        protocol_version: int = 1,
        compaction: bool = False,
        client_name: str = "claub",
        client_version: str = "1.0.0",
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        return await self.call(
            "initialize",
            {
                "protocolVersion": protocol_version,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                    **({"session": {"compaction": {}}} if compaction else {}),
                },
                "clientInfo": {"name": client_name, "version": client_version},
            },
            timeout=timeout,
        )

    async def session_new(
        self,
        *,
        cwd: str,
        mcp_servers: Sequence[dict[str, Any]] = (),
        meta: dict[str, Any] | None = None,
        extra: Mapping[str, Any] | None = None,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"cwd": cwd, "mcpServers": list(mcp_servers), **(extra or {})}
        if meta:
            params["_meta"] = meta
        return await self.call("session/new", params, timeout=timeout)

    async def session_load(
        self,
        *,
        session_id: str,
        cwd: str,
        mcp_servers: Sequence[dict[str, Any]] = (),
        meta: dict[str, Any] | None = None,
        extra: Mapping[str, Any] | None = None,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "sessionId": session_id, "cwd": cwd, "mcpServers": list(mcp_servers), **(extra or {}),
        }
        if meta:
            params["_meta"] = meta
        return await self.call("session/load", params, timeout=timeout)

    async def session_set_config_option(
        self, session_id: str, config_id: str, value: str, *, timeout: float = 30.0,
    ) -> dict[str, Any]:
        return await self.call(
            "session/set_config_option",
            {"sessionId": session_id, "configId": config_id, "value": value},
            timeout=timeout,
        )

    async def session_set_model(
        self, session_id: str, model_id: str, *, timeout: float = 30.0,
    ) -> dict[str, Any]:
        return await self.call(
            "session/set_model",
            {"sessionId": session_id, "modelId": model_id},
            timeout=timeout,
        )

    async def session_prompt(
        self, session_id: str, prompt: Sequence[dict[str, Any]], *, on_sent: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        return await self.call(
            "session/prompt",
            {"sessionId": session_id, "prompt": list(prompt)},
            timeout=None,
            on_sent=on_sent,
        )

    async def session_cancel(self, session_id: str) -> None:
        await self.notify("session/cancel", {"sessionId": session_id})
