#!/usr/bin/env python3
"""Run a command on a VPS over SSH (key or password auth) with optional HTTP CONNECT proxy.

Usage:
    VPS_HOST=... VPS_USER=... VPS_KEY_FILE=~/.ssh/id_ed25519 python vps_run.py "command"
Optional env: VPS_PORT (22), VPS_PASS, VPS_PROXY ("")
"""

from __future__ import annotations

import os
import socket
import sys

import paramiko


def main() -> int:
    host = os.environ["VPS_HOST"]
    user = os.environ.get("VPS_USER", "root")
    password = os.environ.get("VPS_PASS", "") or None
    key_file = os.environ.get("VPS_KEY_FILE", "").strip() or None
    if not key_file and not password:
        raise SystemExit("VPS_KEY_FILE or VPS_PASS must be set")

    port = int(os.environ.get("VPS_PORT", "22"))
    proxy = os.environ.get("VPS_PROXY", "").strip()
    command = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else sys.stdin.read()

    raw: socket.socket | None = None
    client: paramiko.SSHClient | None = None
    rc = 1
    try:
        if proxy:
            phost, pport = proxy.rsplit(":", 1)
            raw = socket.create_connection((phost, int(pport)), timeout=20)
            req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n"
            raw.sendall(req.encode())
            resp = b""
            while b"\r\n\r\n" not in resp:
                chunk = raw.recv(1024)
                if not chunk:
                    raise SystemExit("proxy closed connection")
                resp += chunk
            if b"200" not in resp.split(b"\r\n")[0]:
                raise SystemExit("proxy refused: " + resp.decode("latin1"))
        else:
            raw = socket.create_connection((host, port), timeout=20)

        client = paramiko.SSHClient()
        client.load_system_host_keys()
        client.set_missing_host_key_policy(paramiko.RejectPolicy())

        connect_kwargs: dict[str, object] = {
            "port": port,
            "username": user,
            "sock": raw,
            "timeout": 25,
            "banner_timeout": 40,
            "auth_timeout": 40,
        }
        if key_file:
            connect_kwargs["key_filename"] = key_file
        if password:
            connect_kwargs["password"] = password

        client.connect(host, **connect_kwargs)
        _stdin, stdout, stderr = client.exec_command(command, timeout=180)
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        rc = stdout.channel.recv_exit_status()
        if out:
            sys.stdout.write(out)
        if err:
            sys.stdout.write("\n--- stderr ---\n" + err)
        print(f"\n--- exit: {rc} ---")
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        if raw is not None:
            try:
                raw.close()
            except Exception:
                pass

    return rc


if __name__ == "__main__":
    sys.exit(main())
