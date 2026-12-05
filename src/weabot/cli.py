"""Weabot 2.0 CLI entrypoint with Fail-Closed VPS remote-auth guard and stale-port cleanup."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import uvicorn

from .api.app import create_app
from .config import EnvSettings, load_env_settings

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _configure_stdio(log_dir: Path) -> None:
    """Guard against pythonw/silent mode where stdout/stderr may be None and force UTF-8."""
    log_dir.mkdir(parents=True, exist_ok=True)
    fallback_log = log_dir / "bot_run.log"
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None:
            try:
                setattr(sys, stream_name, open(fallback_log, "a", encoding="utf-8", buffering=1))
            except Exception:
                setattr(sys, stream_name, open(os.devnull, "w", encoding="utf-8"))
        elif hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def validate_startup_security(env: EnvSettings) -> None:
    """Refuse non-loopback binding without API_AUTH_TOKEN unless explicitly overridden."""
    if env.host not in _LOCAL_HOSTS and not env.auth_enabled and not env.allow_insecure_remote:
        raise SystemExit(
            "[Security Guard] Refusing to start: HOST is set to "
            f"'{env.host}' without API_AUTH_TOKEN. Set API_AUTH_TOKEN in .env "
            "(or ALLOW_INSECURE_REMOTE=true if behind an authenticated reverse proxy)."
        )


def ensure_port_available(port: int) -> None:
    """If an older local Weabot instance is still occupying the target port, stop it cleanly."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.4)
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return
    except Exception:
        return

    print(f"[Weabot] Port {port} is in use by a previous instance; stopping old process...")
    my_pid = os.getpid()
    try:
        if sys.platform == "win32":
            ps_cmd = (
                f"$conns = Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue; "
                f"foreach ($c in $conns) {{ if ($c.OwningProcess -ne {my_pid}) {{ "
                f"Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue }} }}"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                timeout=8,
                check=False,
            )
        else:
            subprocess.run(
                ["fuser", "-k", f"{port}/tcp"],
                capture_output=True,
                timeout=5,
                check=False,
            )
        time.sleep(0.8)
    except Exception:
        pass


def main() -> None:
    env = load_env_settings(".env")
    _configure_stdio(env.weabot_log_dir)
    validate_startup_security(env)
    ensure_port_available(env.port)
    app = create_app(env=env, start_coordinator=True)
    uvicorn.run(
        app,
        host=env.host,
        port=env.port,
        log_level="info",
        access_log=True,
    )


if __name__ == "__main__":
    try:
        main()
    except SystemExit as exc:
        if exc.code not in (0, None):
            print(str(exc), file=sys.stderr)
        raise
