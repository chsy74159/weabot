"""Weabot 2.0 CLI entrypoint with Fail-Closed VPS remote-auth guard and stale-port cleanup."""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import uvicorn

from .api.app import create_app
from .config import EnvSettings, load_env_settings

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
_logger = logging.getLogger("weabot.cli")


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
    if env.host not in _LOCAL_HOSTS and env.auth_enabled:
        token = env.api_auth_token.get_secret_value().strip()
        if len(token) < 32:
            msg = (
                f"[Security Warning] HOST='{env.host}' is non-loopback and API_AUTH_TOKEN "
                f"length ({len(token)}) is shorter than 32 characters; "
                "use a strong random token (>= 32 chars, e.g. `openssl rand -hex 32`)."
            )
            _logger.warning(msg)
            print(msg, file=sys.stderr)


def _is_port_in_use(port: int) -> bool:
    for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as s:
                s.settimeout(0.4)
                if s.connect_ex((host, port)) == 0:
                    return True
        except OSError:
            continue
    return False


def _read_posix_cmdline(pid: int) -> str:
    proc_cmdline = Path(f"/proc/{pid}/cmdline")
    if proc_cmdline.is_file():
        try:
            raw = proc_cmdline.read_bytes()
            return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
        except OSError:
            pass
    try:
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "args="],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if res.returncode == 0:
            return (res.stdout or "").strip()
    except Exception:
        pass
    return ""


def _find_listening_processes(port: int, my_pid: int) -> list[tuple[int, str]]:
    """Return [(pid, cmdline), ...] for processes listening on TCP `port`."""
    results: list[tuple[int, str]] = []
    if sys.platform == "win32":
        ps_cmd = (
            f"$procs = @(Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue "
            f"| Select-Object -ExpandProperty OwningProcess -Unique "
            f"| Where-Object {{ $_ -ne {my_pid} -and $_ -gt 0 }} "
            f"| ForEach-Object {{ "
            f"$p = Get-CimInstance Win32_Process -Filter \"ProcessId=$_\" -ErrorAction SilentlyContinue; "
            f"[PSCustomObject]@{{ pid = [int]$_; cmd = if ($p) {{ [string]$p.CommandLine }} else {{ '' }} }} }}); "
            f"ConvertTo-Json -InputObject $procs -Compress"
        )
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            raw = (res.stdout or "").strip()
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    parsed = [parsed]
                if isinstance(parsed, list):
                    for item in parsed:
                        if isinstance(item, dict) and item.get("pid"):
                            results.append((int(item["pid"]), str(item.get("cmd") or "")))
        except Exception:
            pass
        return results

    pids: set[int] = set()
    try:
        lsof_res = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if lsof_res.returncode == 0 and lsof_res.stdout.strip():
            for line in lsof_res.stdout.splitlines():
                line = line.strip()
                if line.isdigit():
                    pid = int(line)
                    if pid != my_pid and pid > 0:
                        pids.add(pid)
    except Exception:
        pass

    if not pids:
        try:
            ss_res = subprocess.run(
                ["ss", "-ltnp", f"sport = :{port}"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if ss_res.returncode == 0 and ss_res.stdout:
                for m in re.finditer(r"pid=(\d+)", ss_res.stdout):
                    pid = int(m.group(1))
                    if pid != my_pid and pid > 0:
                        pids.add(pid)
        except Exception:
            pass

    for pid in sorted(pids):
        results.append((pid, _read_posix_cmdline(pid)))
    return results


def _terminate_pid_gracefully(pid: int, port: int) -> None:
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/PID", str(pid)],
            capture_output=True,
            timeout=5,
            check=False,
        )
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if not _is_port_in_use(port):
                return
            time.sleep(0.2)
        subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"Stop-Process -Id {pid} -Force -ErrorAction SilentlyContinue",
            ],
            capture_output=True,
            timeout=8,
            check=False,
        )
        time.sleep(0.5)
        return

    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if not _is_port_in_use(port):
            return
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.2)
    try:
        os.kill(pid, signal.SIGKILL)
        time.sleep(0.5)
    except OSError:
        pass


_WEABOT_ENTRY_BASENAMES = frozenset({"weabot", "weabot.exe", "weabot-script.py"})


def _is_verified_weabot_cmdline(cmdline: str) -> bool:
    """Return True if `cmdline` belongs to `python -m weabot.cli` or the `weabot` console entrypoint."""
    lower = (cmdline or "").strip().lower()
    if not lower:
        return False
    if "weabot.cli" in lower:
        return True
    normalized = lower.replace('"', " ").replace("'", " ")
    for token in normalized.split():
        base = token.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
        if base in _WEABOT_ENTRY_BASENAMES:
            return True
    return False


def ensure_port_available(port: int) -> None:
    """Stop a verified stale local Weabot instance on `port`, or fail fast if unrelated."""
    if not _is_port_in_use(port):
        return

    my_pid = os.getpid()
    listeners = _find_listening_processes(port, my_pid)
    if not listeners:
        raise SystemExit(
            f"[Weabot] Port {port} is already in use and the listening process could not be verified as Weabot."
        )

    for pid, cmdline in listeners:
        if not _is_verified_weabot_cmdline(cmdline):
            raise SystemExit(
                f"[Weabot] Port {port} is in use by an unrelated process (pid={pid}): {cmdline or '<unknown>'}"
            )

    print(f"[Weabot] Port {port} is in use by a previous Weabot instance; stopping old process...")
    for pid, _ in listeners:
        _terminate_pid_gracefully(pid, port)

    if _is_port_in_use(port):
        raise SystemExit(
            f"[Weabot] Port {port} is still in use after attempting to stop the old Weabot process."
        )


def main() -> None:
    env = load_env_settings(".env")
    _configure_stdio(env.weabot_log_dir)
    validate_startup_security(env)
    ensure_port_available(env.port)
    app = create_app(env=env, start_coordinator=True)
    config = uvicorn.Config(
        app,
        host=env.host,
        port=env.port,
        log_level="info",
        access_log=True,
        timeout_graceful_shutdown=5,
    )
    server = uvicorn.Server(config)
    app.state.uvicorn_server = server
    server.run()


if __name__ == "__main__":
    try:
        main()
    except SystemExit as exc:
        if exc.code not in (0, None):
            print(str(exc), file=sys.stderr)
        raise
