"""Weabot 2.0 CLI entrypoint with Fail-Closed VPS remote-auth guard."""

from __future__ import annotations

import sys

import uvicorn

from .api.app import create_app
from .config import EnvSettings, load_env_settings

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def validate_startup_security(env: EnvSettings) -> None:
    """Refuse non-loopback binding without API_AUTH_TOKEN unless explicitly overridden."""
    if env.host not in _LOCAL_HOSTS and not env.auth_enabled and not env.allow_insecure_remote:
        raise SystemExit(
            "[Security Guard] Refusing to start: HOST is set to "
            f"'{env.host}' without API_AUTH_TOKEN. Set API_AUTH_TOKEN in .env "
            "(or ALLOW_INSECURE_REMOTE=true if behind an authenticated reverse proxy)."
        )


def main() -> None:
    env = load_env_settings(".env")
    validate_startup_security(env)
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
