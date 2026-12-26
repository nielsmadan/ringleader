from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import IO, Any

from .. import codex_state
from ..capabilities import NativeRoots
from ..model import PreservationError
from .common import REPR_LIMIT, VerificationFailed

RPC_TIMEOUT = 60


class Client:
    def __init__(self, executable: str, base: Path, url: str | None = None) -> None:
        self.roots = NativeRoots(
            base / "home", base / "store", base / "cwd", base / "config", base / "cache"
        )
        for directory in ("home", "store", "cwd", "config", "cache", "tmp", "data", "state"):
            (base / directory).mkdir(parents=True, exist_ok=True)
        config = 'model_provider="smoke"\n' if url else ""
        config += "[analytics]\nenabled=false\n"
        if url:
            config += (
                f'\n[model_providers.smoke]\nname="smoke"\nbase_url="{url}"\nwire_api="responses"\n'
                "requires_openai_auth=false\nsupports_websockets=false\n"
            )
        (base / "store" / "config.toml").write_text(config)
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(base / "home"),
            "CODEX_HOME": str(base / "store"),
            "XDG_CONFIG_HOME": str(base / "config"),
            "XDG_CACHE_HOME": str(base / "cache"),
            "XDG_DATA_HOME": str(base / "data"),
            "XDG_STATE_HOME": str(base / "state"),
            "TMPDIR": str(base / "tmp"),
            "OTEL_SDK_DISABLED": "true",
            "RUST_LOG": "codex_rollout=trace",
        }
        self.stderr_path = base / "stderr.log"
        self.stderr = self.stderr_path.open("ab")
        self.process = subprocess.Popen(
            [executable, "app-server"],
            cwd=base / "cwd",
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.stderr,
            text=True,
        )
        self.queue: queue.Queue[dict[str, Any] | VerificationFailed] = queue.Queue()
        self.reader_failure: VerificationFailed | None = None
        self.notified: list[str] = []
        self.counter = 0
        self.reader = threading.Thread(target=self._receive, daemon=True)
        self.reader.start()
        try:
            self.call(
                "initialize",
                {
                    "clientInfo": {"name": "ringleader-verify", "version": "1"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            self._send({"method": "initialized"})
        except Exception:
            self._terminate()
            raise

    def _pipe(self, stream: IO[str] | None) -> IO[str]:
        if stream is None:
            raise VerificationFailed("self-verification failed: codex app-server pipe is closed")
        return stream

    def _receive(self) -> None:
        try:
            for line in self._pipe(self.process.stdout):
                try:
                    parsed = json.loads(line)
                except ValueError as exc:
                    self._fail(
                        VerificationFailed(
                            f"self-verification failed: codex app-server returned invalid JSON: {exc}"
                        )
                    )
                    return
                if not isinstance(parsed, dict):
                    self._fail(
                        VerificationFailed(
                            "self-verification failed: codex app-server returned non-object JSON: "
                            f"{type(parsed).__name__}"
                        )
                    )
                    return
                self.queue.put(parsed)
        except (OSError, UnicodeDecodeError) as exc:
            self._fail(
                VerificationFailed(f"self-verification failed: codex app-server pipe error: {exc}")
            )
            return
        with suppress(subprocess.TimeoutExpired):
            self.process.wait(timeout=0.2)
        self._fail(
            VerificationFailed(
                "self-verification failed: codex app-server closed stdout before responding "
                f"(exit={self.process.poll()}, stderr tail: {self._stderr_tail()!r})"
            )
        )

    def _fail(self, error: VerificationFailed) -> None:
        self.reader_failure = error
        self.queue.put(error)

    def _send(self, value: dict[str, Any]) -> None:
        stdin = self._pipe(self.process.stdin)
        try:
            stdin.write(json.dumps(value) + "\n")
            stdin.flush()
        except OSError as exc:
            self.reader.join(timeout=1)
            if self.reader_failure is not None:
                raise self.reader_failure from exc
            raise VerificationFailed(
                f"self-verification failed: codex app-server stdin closed: {exc}"
            ) from exc

    def call(self, method: str, params: dict[str, Any]) -> Any:
        self.counter += 1
        self._send({"id": self.counter, "method": method, "params": params})
        deadline = time.monotonic() + RPC_TIMEOUT
        while time.monotonic() < deadline:
            try:
                result = self.queue.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                break
            if isinstance(result, VerificationFailed):
                raise result
            if result.get("id") == self.counter:
                if "error" in result:
                    raise VerificationFailed(
                        f"self-verification failed: codex {method}: {result['error']}"
                    )
                if "result" not in result:
                    raise VerificationFailed(
                        f"self-verification failed: codex {method} response missing result"
                    )
                return result["result"]
            self.notified.append(result.get("method", ""))
        raise VerificationFailed(
            f"self-verification failed: codex {method} timed out "
            f"(exit={self.process.poll()}, stderr tail: {self._stderr_tail()!r})"
        )

    def turn(self, thread: str, text: str) -> None:
        """Start a turn and wait until Codex reports that it finished."""
        self.notified.clear()
        self.call("turn/start", {"threadId": thread, "input": [{"type": "text", "text": text}]})
        self._finish_turn()

    def compact(self, thread: str) -> None:
        self.notified.clear()
        self.call("thread/compact/start", {"threadId": thread})
        self._finish_turn()

    def _finish_turn(self) -> None:
        deadline = time.monotonic() + RPC_TIMEOUT
        while "turn/completed" not in self.notified:
            try:
                message = self.queue.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty as exc:
                raise VerificationFailed(
                    "self-verification failed: codex turn did not complete"
                ) from exc
            if isinstance(message, VerificationFailed):
                raise message
            self.notified.append(message.get("method", ""))

    def _stderr_tail(self, limit: int = REPR_LIMIT) -> str:
        try:
            data = self.stderr_path.read_bytes()
        except OSError:
            return ""
        return data[-limit:].decode(errors="replace").strip()

    def _terminate(self) -> None:
        with suppress(OSError):
            self.process.terminate()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            with suppress(OSError):
                self.process.kill()
            with suppress(subprocess.TimeoutExpired):
                self.process.wait(timeout=10)
        self.reader.join(timeout=10)
        for stream in (self.process.stdin, self.process.stdout, self.stderr):
            with suppress(OSError):
                if stream is not None:
                    stream.close()

    def close(self) -> None:
        self._terminate()


@contextmanager
def client(executable: str, base: Path, url: str | None = None) -> Iterator[Client]:
    session = Client(executable, base, url)
    try:
        yield session
    finally:
        session.close()


def initialize(executable: str, base: Path, url: str | None = None) -> NativeRoots:
    with client(executable, base, url) as session:
        session.call("thread/list", {"limit": 10})
        deadline = time.monotonic() + 10
        while True:
            try:
                codex_state.inspect_database(session.roots, None)
                return session.roots
            except PreservationError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)
