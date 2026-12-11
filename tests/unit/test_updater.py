"""Unit tests for SystemUpdater git operations, dependency/frontend rebuilds, and restart modes."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from weabot import updater as updater_mod
from weabot.config import EnvSettings
from weabot.updater import SystemUpdater


def _cp(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["git"], returncode=returncode, stdout=stdout, stderr=stderr)


def test_get_version_info_without_git_binary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(updater_mod, "find_git_cmd", lambda: None)
    upd = SystemUpdater(root_dir=tmp_path)
    info = upd.get_version_info()
    assert info["success"] is False
    assert info["is_git"] is False
    assert info["current_commit"] == "unknown"
    assert "git" in info["error"].lower()


def test_get_version_info_parses_detached_head_and_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(updater_mod, "find_git_cmd", lambda: "/usr/bin/git")
    upd = SystemUpdater(root_dir=tmp_path)

    def fake_run(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
        cmd = args[:2]
        if cmd == ["rev-parse", "--is-inside-work-tree"]:
            return _cp(0, "true\n")
        if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
            return _cp(0, "HEAD\n")
        if args == ["rev-parse", "--abbrev-ref", "@{u}"]:
            return _cp(0, "origin/master\n")
        if args == ["rev-parse", "--short", "HEAD"]:
            return _cp(0, "abc1234\n")
        if args == ["rev-parse", "HEAD"]:
            return _cp(0, "abc1234567890\n")
        if args[:2] == ["log", "-1"]:
            return _cp(0, "abc1234|Alice|feat: add updater|2026-12-05 03:00:00 +0800\n")
        if args == ["remote", "get-url", "origin"]:
            return _cp(0, "https://github.com/example/weabot.git\n")
        if args == ["status", "--porcelain"]:
            return _cp(0, " M src/weabot/cli.py\n?? scratch.txt\n")
        return _cp(1, "", "unexpected")

    monkeypatch.setattr(upd, "_run_git", fake_run)
    info = upd.get_version_info()

    assert info["success"] is True
    assert info["is_git"] is True
    assert info["branch"] == "master"
    assert info["current_commit"] == "abc1234"
    assert info["current_commit_full"] == "abc1234567890"
    assert info["commit_author"] == "Alice"
    assert info["commit_message"] == "feat: add updater"
    assert info["has_local_changes"] is True
    assert info["tracked_changes"] == ["M src/weabot/cli.py"]
    assert info["untracked_files"] == ["scratch.txt"]


def test_check_for_updates_behind_and_fetch_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(updater_mod, "find_git_cmd", lambda: "/usr/bin/git")
    upd = SystemUpdater(root_dir=tmp_path)

    base_info = {
        "success": True,
        "is_git": True,
        "app_version": "2.0.0",
        "branch": "master",
        "current_commit": "aaa1111",
        "current_commit_full": "aaa1111full",
        "commit_author": "Dev",
        "commit_message": "init",
        "commit_date": "2026-12-01",
        "remote_url": "https://github.com/example/weabot.git",
        "has_local_changes": False,
        "tracked_changes": [],
        "untracked_files": [],
        "is_updating": False,
        "pid": 1234,
        "restart_mode": "standalone",
    }
    monkeypatch.setattr(upd, "get_version_info", lambda: dict(base_info))

    def fake_run_ok(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["fetch", "origin"]:
            return _cp(0, "")
        if args == ["rev-list", "--count", "HEAD..origin/master"]:
            return _cp(0, "2\n")
        if args == ["rev-parse", "--short", "origin/master"]:
            return _cp(0, "ccc3333\n")
        if args[:2] == ["log", "HEAD..origin/master"]:
            return _cp(
                0,
                "ccc3333|Bob|fix: api route|2026-12-05\nbbb2222|Alice|feat: ui|2026-12-04\n",
            )
        return _cp(1, "")

    monkeypatch.setattr(upd, "_run_git", fake_run_ok)
    res = upd.check_for_updates()
    assert res["success"] is True
    assert res["has_update"] is True
    assert res["commits_behind"] == 2
    assert res["remote_commit"] == "ccc3333"
    assert len(res["changelog"]) == 2
    assert res["changelog"][0]["hash"] == "ccc3333"

    # Fetch error case
    monkeypatch.setattr(upd, "_run_git", lambda args, timeout=30: _cp(1, "", "network timeout"))
    err_res = upd.check_for_updates()
    assert err_res["success"] is False
    assert "network timeout" in err_res["error"]


def test_execute_update_concurrent_lock_rejected(tmp_path: Path) -> None:
    upd = SystemUpdater(root_dir=tmp_path)
    assert upd._update_lock.acquire(blocking=False) is True
    try:
        res = upd.execute_update(restart=False)
        assert res["success"] is False
        assert "正在执行中" in res["error"]
    finally:
        upd._update_lock.release()


def test_execute_update_blocks_dirty_when_stash_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    upd = SystemUpdater(root_dir=tmp_path)
    monkeypatch.setattr(
        upd,
        "get_version_info",
        lambda: {
            "success": True,
            "is_git": True,
            "branch": "master",
            "current_commit": "aaa1111",
            "current_commit_full": "aaa1111full",
            "has_local_changes": True,
        },
    )
    res = upd.execute_update(restart=False, stash_local=False, force=False)
    assert res["success"] is False
    assert "未提交修改" in res["error"]


def test_execute_update_stashes_pulls_pops_and_skips_unchanged_deps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "src" / "weabot").mkdir(parents=True)
    (tmp_path / "src" / "weabot" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[project]\nname='weabot'\n", encoding="utf-8")
    (tmp_path / "web" / "dist").mkdir(parents=True)
    (tmp_path / "web" / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "web" / "dist" / "index.html").write_text("<html></html>", encoding="utf-8")

    upd = SystemUpdater(root_dir=tmp_path)
    calls: list[list[str]] = []
    stash_seq = iter(["", "stash_sha_new"])
    ver_seq = iter(
        [
            {
                "success": True,
                "is_git": True,
                "branch": "master",
                "current_commit": "aaa1111",
                "current_commit_full": "aaa1111full",
                "has_local_changes": True,
            },
            {
                "success": True,
                "is_git": True,
                "branch": "master",
                "current_commit": "bbb2222",
                "current_commit_full": "bbb2222full",
                "has_local_changes": False,
            },
        ]
    )
    monkeypatch.setattr(upd, "get_version_info", lambda: next(ver_seq))
    restart_mock = MagicMock()
    monkeypatch.setattr(upd, "schedule_restart", restart_mock)

    def fake_run(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args == ["rev-parse", "-q", "--verify", "refs/stash"]:
            return _cp(0, next(stash_seq, "stash_sha_new"))
        if args[:2] == ["stash", "push"]:
            return _cp(0, "Saved working directory")
        if args[:2] == ["pull", "--no-rebase"]:
            return _cp(0, "Updating aaa1111..bbb2222")
        if args == ["stash", "apply"]:
            return _cp(0, "Applied refs/stash@{0}")
        if args == ["stash", "drop"]:
            return _cp(0, "Dropped refs/stash@{0}")
        if args[:2] == ["diff", "--name-only"]:
            return _cp(0, "")
        return _cp(0, "")

    monkeypatch.setattr(upd, "_run_git", fake_run)

    sub_calls: list[list[str]] = []

    def fake_subproc(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        sub_calls.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(updater_mod.subprocess, "run", fake_subproc)

    res = upd.execute_update(
        restart=True,
        install_deps=True,
        build_frontend=True,
        force=False,
        stash_local=True,
    )

    assert res["success"] is True
    assert res["restarted"] is True
    assert res["previous_commit"] == "aaa1111"
    assert res["new_commit"] == "bbb2222"
    assert ["stash", "apply"] in calls
    assert ["stash", "drop"] in calls
    assert ["stash", "pop"] not in calls
    restart_mock.assert_called_once_with(delay=1.5)
    # Only compileall ran; pip and npm skipped because pyproject.toml and web/ were unchanged
    assert len(sub_calls) == 1
    assert "-m" in sub_calls[0] and "compileall" in sub_calls[0]


def test_execute_update_conflict_on_stash_pop_aborts_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    upd = SystemUpdater(root_dir=tmp_path)
    monkeypatch.setattr(
        upd,
        "get_version_info",
        lambda: {
            "success": True,
            "is_git": True,
            "branch": "master",
            "current_commit": "aaa1111",
            "current_commit_full": "aaa1111full",
            "has_local_changes": True,
        },
    )
    restart_mock = MagicMock()
    monkeypatch.setattr(upd, "schedule_restart", restart_mock)
    stash_seq = iter(["", "new_stash"])

    def fake_run(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
        if args == ["rev-parse", "-q", "--verify", "refs/stash"]:
            return _cp(0, next(stash_seq, "new_stash"))
        if args[:2] == ["stash", "push"]:
            return _cp(0, "Saved")
        if args[:2] == ["pull", "--no-rebase"]:
            return _cp(0, "Updated")
        if args == ["stash", "apply"]:
            return _cp(1, "", "CONFLICT")
        if args == ["diff", "--name-only", "--diff-filter=U"]:
            return _cp(0, "src/weabot/config.py\n")
        return _cp(0, "")

    monkeypatch.setattr(upd, "_run_git", fake_run)
    res = upd.execute_update(restart=True, stash_local=True)

    assert res["success"] is False
    assert res["conflicts"] == ["src/weabot/config.py"]
    restart_mock.assert_not_called()


def test_execute_update_compileall_failure_aborts_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "src" / "weabot").mkdir(parents=True)
    upd = SystemUpdater(root_dir=tmp_path)
    monkeypatch.setattr(
        upd,
        "get_version_info",
        lambda: {
            "success": True,
            "is_git": True,
            "branch": "master",
            "current_commit": "aaa1111",
            "current_commit_full": "aaa1111full",
            "has_local_changes": False,
        },
    )
    restart_mock = MagicMock()
    monkeypatch.setattr(upd, "schedule_restart", restart_mock)
    monkeypatch.setattr(upd, "_run_git", lambda args, timeout=30: _cp(0, "ok"))
    monkeypatch.setattr(
        updater_mod.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            args=cmd, returncode=1, stdout="", stderr="SyntaxError: invalid syntax"
        ),
    )

    res = upd.execute_update(restart=True)
    assert res["success"] is False
    assert "语法检查未通过" in res["error"]
    restart_mock.assert_not_called()


def test_execute_update_force_stashes_does_not_pop_on_success_and_restores_on_fetch_fail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    upd = SystemUpdater(root_dir=tmp_path)
    monkeypatch.setattr(
        upd,
        "get_version_info",
        lambda: {
            "success": True,
            "is_git": True,
            "branch": "master",
            "current_commit": "aaa1111",
            "current_commit_full": "aaa1111full",
            "has_local_changes": True,
        },
    )

    # Case 1: force success -> stash push -u, no stash pop
    calls_ok: list[list[str]] = []
    stash_seq_ok = iter(["old_ref", "new_ref"])

    def fake_run_ok(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
        calls_ok.append(args)
        if args == ["rev-parse", "-q", "--verify", "refs/stash"]:
            return _cp(0, next(stash_seq_ok, "new_ref"))
        return _cp(0, "")

    monkeypatch.setattr(upd, "_run_git", fake_run_ok)
    res_ok = upd.execute_update(
        restart=False, install_deps=False, build_frontend=False, force=True
    )
    assert res_ok["success"] is True
    assert any(c[:3] == ["stash", "push", "-u"] for c in calls_ok)
    assert ["reset", "--hard", "origin/master"] in calls_ok
    assert ["stash", "pop"] not in calls_ok

    # Case 2: force fetch failure -> restores stash via stash pop
    calls_fail: list[list[str]] = []
    stash_seq_fail = iter(["old_ref", "new_ref"])

    def fake_run_fail(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
        calls_fail.append(args)
        if args == ["rev-parse", "-q", "--verify", "refs/stash"]:
            return _cp(0, next(stash_seq_fail, "new_ref"))
        if args[:2] == ["fetch", "origin"]:
            return _cp(1, "", "connection refused")
        return _cp(0, "")

    monkeypatch.setattr(upd, "_run_git", fake_run_fail)
    res_fail = upd.execute_update(restart=False, force=True)
    assert res_fail["success"] is False
    assert ["stash", "pop"] in calls_fail

    # Case 3: stash push -u failure -> aborts before fetch/reset
    calls_stash_fail: list[list[str]] = []

    def fake_stash_fail(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
        calls_stash_fail.append(args)
        if args[:3] == ["stash", "push", "-u"]:
            return _cp(1, "", "index lock error")
        return _cp(0, "")

    monkeypatch.setattr(upd, "_run_git", fake_stash_fail)
    res_abort = upd.execute_update(restart=False, force=True)
    assert res_abort["success"] is False
    assert not any(c[:2] == ["reset", "--hard"] for c in calls_stash_fail)


def test_execute_update_installs_deps_and_rebuilds_frontend_when_changed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "src" / "weabot").mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='weabot'\n", encoding="utf-8")
    (tmp_path / "web" / "node_modules").mkdir(parents=True)
    (tmp_path / "web" / "package.json").write_text("{}", encoding="utf-8")

    upd = SystemUpdater(root_dir=tmp_path)
    ver_seq = iter(
        [
            {
                "success": True,
                "is_git": True,
                "branch": "master",
                "current_commit": "aaa1111",
                "current_commit_full": "aaa1111full",
                "has_local_changes": False,
            },
            {
                "success": True,
                "is_git": True,
                "branch": "master",
                "current_commit": "bbb2222",
                "current_commit_full": "bbb2222full",
                "has_local_changes": False,
            },
        ]
    )
    monkeypatch.setattr(upd, "get_version_info", lambda: next(ver_seq))
    monkeypatch.setattr(upd, "_run_git", lambda args, timeout=30: _cp(0, "pyproject.toml\nweb/src/App.tsx\n"))
    monkeypatch.setattr(updater_mod, "find_npm_cmd", lambda: "/fake/node/npm.cmd")

    sub_calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_subproc(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        sub_calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(updater_mod.subprocess, "run", fake_subproc)

    res = upd.execute_update(restart=False, install_deps=True, build_frontend=True)
    assert res["success"] is True
    cmds = [c for c, _ in sub_calls]
    assert any("pip" in c for c in cmds)
    assert any(c[-2:] == ["run", "build"] for c in cmds)
    # Ensure npm's parent dir is prepended to PATH
    build_kwargs = next(kw for c, kw in sub_calls if c[-2:] == ["run", "build"])
    env_dict = build_kwargs["env"]
    assert isinstance(env_dict, dict)
    assert "/fake/node" in env_dict["PATH"] or "\\fake\\node" in env_dict["PATH"]


def test_execute_update_frontend_missing_npm_warns_and_build_failure_aborts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "web").mkdir(parents=True)
    (tmp_path / "web" / "package.json").write_text("{}", encoding="utf-8")
    upd = SystemUpdater(root_dir=tmp_path)

    monkeypatch.setattr(
        upd,
        "get_version_info",
        lambda: {
            "success": True,
            "is_git": True,
            "branch": "master",
            "current_commit": "aaa1111",
            "current_commit_full": "aaa1111full",
            "has_local_changes": False,
        },
    )
    monkeypatch.setattr(upd, "_run_git", lambda args, timeout=30: _cp(0, "web/src/App.tsx\n"))

    # Missing npm -> skips gracefully
    monkeypatch.setattr(updater_mod, "find_npm_cmd", lambda: None)
    res_skip = upd.execute_update(restart=False, install_deps=False, build_frontend=True)
    assert res_skip["success"] is True
    assert any("未检测到 npm" in line for line in res_skip["logs"])

    # npm present, build fails -> aborts restart
    (tmp_path / "web" / "node_modules").mkdir(parents=True)
    monkeypatch.setattr(updater_mod, "find_npm_cmd", lambda: "/fake/npm")
    restart_mock = MagicMock()
    monkeypatch.setattr(upd, "schedule_restart", restart_mock)
    monkeypatch.setattr(
        updater_mod.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            args=cmd, returncode=1, stdout="", stderr="TS2304: Cannot find name"
        ),
    )

    res_fail = upd.execute_update(restart=True, install_deps=False, build_frontend=True)
    assert res_fail["success"] is False
    assert "前端构建失败" in res_fail["error"]
    restart_mock.assert_not_called()


def test_detect_restart_modes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # exit via EnvSettings
    env_exit = EnvSettings(_env_file=None, RESTART_MODE="exit")
    assert SystemUpdater(root_dir=tmp_path, env=env_exit)._detect_restart_mode() == "exit"

    # systemd env var
    env_auto = EnvSettings(_env_file=None, RESTART_MODE="auto")
    monkeypatch.setenv("INVOCATION_ID", "unit-123")
    orig_exists = Path.exists

    def fake_exists(self: Path) -> bool:
        if str(self) in {"/.dockerenv", "/run/.containerenv"} or self.as_posix() in {
            "/.dockerenv",
            "/run/.containerenv",
        }:
            return False
        return orig_exists(self)

    monkeypatch.setattr(Path, "exists", fake_exists)
    assert SystemUpdater(root_dir=tmp_path, env=env_auto)._detect_restart_mode() == "systemd"

    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.delenv("JOURNAL_STREAM", raising=False)
    assert SystemUpdater(root_dir=tmp_path, env=env_auto)._detect_restart_mode() == "standalone"

    def fake_docker_exists(self: Path) -> bool:
        if self.as_posix() == "/.dockerenv":
            return True
        return orig_exists(self)

    monkeypatch.setattr(Path, "exists", fake_docker_exists)
    assert SystemUpdater(root_dir=tmp_path, env=env_auto)._detect_restart_mode() == "docker"
