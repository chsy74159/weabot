#!/usr/bin/env python3
"""Run a command on a VPS over SSH (password auth) via an HTTP CONNECT proxy.

Usage:
    VPS_HOST=... VPS_USER=... VPS_PASS=... python vps_run.py "command"
Optional env: VPS_PORT (22), VPS_PROXY (127.0.0.1:7896)
"""
import os
import socket
import sys

import paramiko

host = os.environ["VPS_HOST"]
user = os.environ.get("VPS_USER", "root")
password = os.environ["VPS_PASS"]
port = int(os.environ.get("VPS_PORT", "22"))
proxy = os.environ.get("VPS_PROXY", "127.0.0.1:7896")

command = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else sys.stdin.read()

if proxy:
    phost, pport = proxy.split(":")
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
client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
client.connect(
    host,
    port=port,
    username=user,
    password=password,
    sock=raw,
    timeout=25,
    banner_timeout=40,
    auth_timeout=40,
)
stdin, stdout, stderr = client.exec_command(command, timeout=180)
out = stdout.read().decode("utf-8", "replace")
err = stderr.read().decode("utf-8", "replace")
rc = stdout.channel.recv_exit_status()
if out:
    sys.stdout.write(out)
if err:
    sys.stdout.write("\n--- stderr ---\n" + err)
print(f"\n--- exit: {rc} ---")
client.close()
