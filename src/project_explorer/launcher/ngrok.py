"""Run ngrok for the public URL for as long as the server runs."""

from __future__ import annotations

import json
import signal
import subprocess
import threading
from urllib.parse import urlsplit


def _exit_on_signal(signum, _frame):
    raise SystemExit(128 + signum)


class NgrokTunnel:
    """Run `ngrok http` for the public URL while the server runs, and stop it with the server.

    ngrok starts only once the server has started every backend, so the public URL
    never forwards to a server that is still starting. If ngrok exits on its own,
    the server stops too, so a running serve always has its public URL.
    """

    SHUTDOWN_GRACE = 0.5

    def __init__(self, public_url, port, server, executable):
        parsed = urlsplit(public_url)
        self.origin = f"{parsed.scheme}://{parsed.netloc}"
        self.command = [
            executable,
            "http",
            f"127.0.0.1:{port}",
            "--url",
            self.origin,
            "--log",
            "stdout",
            "--log-format",
            "json",
        ]
        self.server = server
        self.process = None
        self.failure = None
        self.stopping = threading.Event()
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._run, name="ngrok", daemon=True)
        self.previous_sigterm = None

    def __enter__(self):
        # uvicorn re-raises SIGTERM after shutting down; the default action would end the
        # process without running cleanup, and ngrok, which never got the signal, would stay.
        self.previous_sigterm = signal.signal(signal.SIGTERM, _exit_on_signal)
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.stopping.set()
        with self.lock:
            process = self.process
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        self.thread.join(timeout=5)
        signal.signal(signal.SIGTERM, self.previous_sigterm)
        return False

    def _run(self):
        while not self.server.started:
            if self.stopping.wait(0.1):
                return
        with self.lock:
            if self.stopping.is_set():
                return
            # stderr carries ngrok's readable startup errors; stdout its JSON log.
            self.process = subprocess.Popen(
                self.command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
            )
        errors = []
        with self.process.stdout as output:
            for line in output:
                line = line.rstrip()
                try:
                    record = json.loads(line)
                except ValueError:
                    text = line.removeprefix("ERROR:").strip()
                    if text:
                        errors.append(text)
                    continue
                if isinstance(record, dict) and record.get("msg") == "started tunnel":
                    if record.get("url") == self.origin:
                        print(f"Public MCP URL: {self.origin}/mcp", flush=True)
                    else:
                        self._fail(f"ngrok opened {record.get('url')} instead of {self.origin}")
        status = self.process.wait()
        # Ctrl-C reaches ngrok and the server together; that is a normal stop.
        if self.stopping.wait(self.SHUTDOWN_GRACE) or self.server.should_exit:
            return
        message = "\n".join(errors[-12:]) or f"ngrok exited with status {status}"
        if "ERR_NGROK_334" in message:
            message += "\nAnother ngrok agent already serves this URL; stop it and start serve again."
        self._fail(message)

    def _fail(self, message):
        if self.failure is None:
            self.failure = message
        self.server.should_exit = True
