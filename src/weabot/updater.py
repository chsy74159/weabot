"""System version inspection, Git one-click update, frontend rebuild, and graceful restart."""

from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import __version__
from .adapters.http_factory import HttpClientFactory
from .config import EnvSettings, redact_url_credentials
from .logging_utils import close_file_handlers, get_log_ring_buffer

logger = logging.getLogger("Updater")

_SENSITIVE_ENV_EXACT = frozenset(
    {
        "API_AUTH_TOKEN",
        "AI_API_KEY",
        "VPS_PASS",
        "PRIVATE_KEY",
    }
)
_SENSITIVE_ENV_PREFIXES = ("POLYMARKET_", "CLOB_")
_SENSITIVE_ENV_SUBSTRINGS = ("SECRET", "PASSWORD", "TOKEN", "PRIVATE_KEY", "API_KEY", "PASSPHRASE")
_BRANCH_FORBIDDEN_CHARS = frozenset("~^:?*[\\@{;|&$`<>()'\"!")


def _validate_branch_name(branch: str) -> str:
    """Validate git branch name to prevent option injection and ref/shell metacharacters."""
    if not isinstance(branch, str) or not branch:
        raise ValueError("分支名不能为空")
    if branch.startswith("-"):
        raise ValueError("分支名不能以 '-' 开头")
    if ".." in branch or "//" in branch:
        raise ValueError("分支名不能包含 '..' 或 '//'")
    if branch.startswith(("/", ".")) or branch.endswith(("/", ".")):
        raise ValueError("分支名不能以 '/' 或 '.' 开头或结尾")
    if any(ch.isspace() for ch in branch):
        raise ValueError("分支名不能包含空白字符")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in branch):
        raise ValueError("分支名不能包含控制字符")
    if any(ch in _BRANCH_FORBIDDEN_CHARS for ch in branch):
        raise ValueError("分支名包含非法元字符")
    return branch


def _is_sensitive_env_key(key: str) -> bool:
    upper = key.upper()
    if upper in _SENSITIVE_ENV_EXACT:
        return True
    if any(upper.startswith(prefix) for prefix in _SENSITIVE_ENV_PREFIXES):
        return True
    return any(sub in upper for sub in _SENSITIVE_ENV_SUBSTRINGS)


def _sanitized_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of os.environ with all secrets/credentials stripped for child processes."""
    clean = {k: v for k, v in os.environ.items() if not _is_sensitive_env_key(k)}
    if extra:
        clean.update(extra)
    return clean


def resolve_repo_root() -> Path:
    """Resolve repository root directory from package location or cwd."""
    candidate = Path(__file__).resolve().parents[2]
    if (candidate / ".git").exists() or (candidate / "pyproject.toml").exists():
        return candidate
    return Path.cwd()


def find_git_cmd() -> str | None:
    """Locate git executable across PATH and common Windows portable/system locations."""
    found = shutil.which("git")
    if found:
        return found

    if sys.platform == "win32":
        candidates = [
            Path(r"C:\Program Files\Git\cmd\git.exe"),
            Path(r"C:\Program Files (x86)\Git\cmd\git.exe"),
        ]
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            candidates.append(Path(local_app_data) / "Programs" / "Git" / "cmd" / "git.exe")
        for path in candidates:
            if path.is_file():
                return str(path)

        portable_root = Path.home() / ".workbuddy" / "binaries" / "PortableGit" / "versions"
        if portable_root.is_dir():
            matches = sorted(portable_root.glob("*/cmd/git.exe"), reverse=True)
            for match in matches:
                if match.is_file():
                    return str(match)
    return None


def find_npm_cmd() -> str | None:
    """Locate npm executable across PATH and common Windows Node.js locations."""
    names = ("npm.cmd", "npm") if sys.platform == "win32" else ("npm",)
    for name in names:
        found = shutil.which(name)
        if found:
            return found

    if sys.platform == "win32":
        sys_npm = Path(r"C:\Program Files\nodejs\npm.cmd")
        if sys_npm.is_file():
            return str(sys_npm)

        node_root = Path.home() / ".workbuddy" / "binaries" / "node" / "versions"
        if node_root.is_dir():
            matches = sorted(node_root.glob("*/npm.cmd"), reverse=True)
            for match in matches:
                if match.is_file():
                    return str(match)
    return None


class SystemUpdater:
    """Manages Git version checks, safe updates, dependency/frontend rebuilds, and restarts."""

    def __init__(
        self,
        *,
        root_dir: Path | None = None,
        env: EnvSettings | None = None,
        http_factory: HttpClientFactory | None = None,
        log_dir: Path | None = None,
        on_before_restart: Callable[[], None] | None = None,
    ) -> None:
        self.root_dir = Path(root_dir).resolve() if root_dir is not None else resolve_repo_root()
        self._env = env
        self._http_factory = http_factory
        self._log_dir = (
            Path(log_dir)
            if log_dir is not None
            else (env.weabot_log_dir if env is not None else self.root_dir / "logs")
        )
        self._on_before_restart = on_before_restart
        self.is_updating: bool = False
        self._update_lock = threading.Lock()
        self._restart_lock = threading.Lock()
        self._restart_scheduled: bool = False
        self._update_owner_tid: int | None = None

    def _effective_proxy_url(self) -> str | None:
        if self._http_factory is not None:
            if hasattr(self._http_factory, "raw_proxy_url"):
                return self._http_factory.raw_proxy_url()
            cfg = self._http_factory.effective_proxy_dict()
            if cfg.get("enabled"):
                url = str(cfg.get("url") or "").strip()
                if url:
                    return url
            return None
        if self._env is not None and self._env.proxy_enabled:
            url = str(self._env.proxy_url or "").strip()
            if url:
                return url
        return None

    def _detect_restart_mode(self) -> str:
        if self._env is not None and self._env.restart_mode == "exit":
            return "exit"
        if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
            return "docker"
        if os.environ.get("INVOCATION_ID") or os.environ.get("JOURNAL_STREAM"):
            return "systemd"
        return "standalone"

    def _run_git(self, args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
        git_path = find_git_cmd()
        if not git_path:
            return subprocess.CompletedProcess(
                args=["git", *args],
                returncode=-2,
                stdout="",
                stderr="系统未检测到 git 命令，请先安装 Git",
            )

        cmd = [git_path, "-c", f"safe.directory={self.root_dir}", *args]
        extra_env: dict[str, str] = {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "LC_ALL": "C.UTF-8",
            "LANG": "C.UTF-8",
        }
        proxy_url = self._effective_proxy_url()
        if proxy_url:
            extra_env["http_proxy"] = proxy_url
            extra_env["https_proxy"] = proxy_url
        git_env = _sanitized_subprocess_env(extra_env)

        try:
            return subprocess.run(
                cmd,
                cwd=str(self.root_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=git_env,
            )
        except subprocess.TimeoutExpired:
            logger.error(f"[Updater] Git 命令执行超时 ({timeout}s): {' '.join(args)}")
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=-1,
                stdout="",
                stderr=f"Git 命令执行超时 ({timeout} 秒)",
            )
        except Exception as exc:
            logger.error(f"[Updater] Git 命令执行异常: {exc}")
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=-2,
                stdout="",
                stderr=str(exc),
            )

    def _get_stash_ref(self) -> str:
        res = self._run_git(["rev-parse", "-q", "--verify", "refs/stash"], timeout=5)
        return (res.stdout or "").strip() if res.returncode == 0 else ""

    def _resolve_branch(self) -> str:
        branch_res = self._run_git(["rev-parse", "--abbrev-ref", "HEAD"], timeout=5)
        branch = branch_res.stdout.strip() if branch_res.returncode == 0 else ""
        if not branch or branch == "HEAD":
            upstream_res = self._run_git(["rev-parse", "--abbrev-ref", "@{u}"], timeout=5)
            if upstream_res.returncode == 0 and upstream_res.stdout.strip():
                up_val = upstream_res.stdout.strip()
                return up_val.split("/", 1)[-1] if "/" in up_val else up_val
            return "main"
        return branch

    def check_is_git_repo(self) -> bool:
        if not find_git_cmd():
            return False
        res = self._run_git(["rev-parse", "--is-inside-work-tree"], timeout=5)
        return res.returncode == 0 and "true" in res.stdout.strip().lower()

    def get_version_info(self) -> dict[str, Any]:
        """Collect local Git commit metadata and working-tree status."""
        restart_mode = self._detect_restart_mode()
        base: dict[str, Any] = {
            "success": False,
            "is_git": False,
            "app_version": __version__,
            "branch": "unknown",
            "current_commit": "unknown",
            "current_commit_full": "",
            "commit_author": "",
            "commit_message": "",
            "commit_date": "",
            "remote_url": "",
            "has_local_changes": False,
            "tracked_changes": [],
            "untracked_files": [],
            "is_updating": self.is_updating,
            "pid": os.getpid(),
            "restart_mode": restart_mode,
        }

        if not find_git_cmd():
            base["error"] = "系统未检测到 git 命令，请先安装 Git"
            return base

        if not self.check_is_git_repo():
            base["error"] = "当前项目目录不是通过 git clone 初始化的版本库"
            return base

        branch = self._resolve_branch()
        commit_res = self._run_git(["rev-parse", "--short", "HEAD"], timeout=5)
        commit_short = commit_res.stdout.strip() if commit_res.returncode == 0 else "unknown"

        full_commit_res = self._run_git(["rev-parse", "HEAD"], timeout=5)
        commit_full = full_commit_res.stdout.strip() if full_commit_res.returncode == 0 else ""

        log_res = self._run_git(["log", "-1", "--format=%h|%an|%s|%ci"], timeout=5)
        author, msg, date = "", "", ""
        if log_res.returncode == 0 and log_res.stdout.strip():
            parts = log_res.stdout.strip().split("|", 3)
            if len(parts) >= 4:
                commit_short, author, msg, date = parts[0], parts[1], parts[2], parts[3]

        remote_res = self._run_git(["remote", "get-url", "origin"], timeout=5)
        remote_url = (
            redact_url_credentials(remote_res.stdout.strip())
            if remote_res.returncode == 0
            else ""
        )

        status_res = self._run_git(["status", "--porcelain"], timeout=5)
        tracked_changes: list[str] = []
        untracked_files: list[str] = []
        if status_res.returncode == 0 and status_res.stdout.strip():
            for raw_line in status_res.stdout.splitlines():
                line = raw_line.rstrip()
                if not line.strip():
                    continue
                if line.startswith("??"):
                    untracked_files.append(line[3:].strip())
                else:
                    tracked_changes.append(line.strip())

        return {
            **base,
            "success": True,
            "is_git": True,
            "branch": branch,
            "current_commit": commit_short,
            "current_commit_full": commit_full,
            "commit_author": author,
            "commit_message": msg,
            "commit_date": date,
            "remote_url": remote_url,
            "has_local_changes": len(tracked_changes) > 0,
            "tracked_changes": tracked_changes[:20],
            "untracked_files": untracked_files[:20],
        }

    def check_for_updates(self) -> dict[str, Any]:
        """Fetch origin and inspect commits behind and changelog."""
        if not self._update_lock.acquire(blocking=False):
            return {
                "success": False,
                "error": "当前已有更新任务正在执行中，请稍后再检查更新",
            }
        try:
            ver_info = self.get_version_info()
            if not ver_info.get("is_git"):
                return ver_info

            try:
                branch = _validate_branch_name(str(ver_info.get("branch") or "main"))
            except ValueError as exc:
                return {
                    **ver_info,
                    "success": False,
                    "is_git": True,
                    "error": f"非法分支名: {exc}",
                    "version_info": ver_info,
                }
            remote_name = "origin"
            logger.info(f"[Updater] 正在向远端 {remote_name}/{branch} 检查更新...")

            fetch_res = self._run_git(["fetch", remote_name, branch], timeout=25)
            if fetch_res.returncode != 0:
                fetch_res = self._run_git(["fetch", remote_name], timeout=25)

            if fetch_res.returncode != 0:
                err_msg = fetch_res.stderr.strip() or fetch_res.stdout.strip() or "连接远端仓库失败"
                logger.warning(f"[Updater] git fetch 失败: {err_msg}")
                return {
                    **ver_info,
                    "success": False,
                    "is_git": True,
                    "error": f"检查更新失败 (git fetch 异常): {err_msg}",
                    "version_info": ver_info,
                }

            target_ref = f"{remote_name}/{branch}"
            rev_count_res = self._run_git(["rev-list", "--count", f"HEAD..{target_ref}"], timeout=10)
            if rev_count_res.returncode != 0:
                target_ref = "FETCH_HEAD"
                rev_count_res = self._run_git(["rev-list", "--count", "HEAD..FETCH_HEAD"], timeout=5)

            commits_behind = 0
            if rev_count_res.returncode == 0:
                try:
                    commits_behind = int(rev_count_res.stdout.strip())
                except ValueError:
                    commits_behind = 0

            remote_commit_res = self._run_git(["rev-parse", "--short", target_ref], timeout=5)
            remote_commit = remote_commit_res.stdout.strip() if remote_commit_res.returncode == 0 else ""

            changelog: list[dict[str, str]] = []
            if commits_behind > 0:
                log_res = self._run_git(
                    ["log", f"HEAD..{target_ref}", "--format=%h|%an|%s|%ci", "-n", "20"],
                    timeout=10,
                )
                if log_res.returncode == 0 and log_res.stdout.strip():
                    for line in log_res.stdout.strip().splitlines():
                        pts = line.strip().split("|", 3)
                        if len(pts) >= 4:
                            changelog.append(
                                {
                                    "hash": pts[0],
                                    "author": pts[1],
                                    "message": pts[2],
                                    "date": pts[3],
                                }
                            )

            has_update = commits_behind > 0
            logger.info(
                f"[Updater] 远端检查完成: 落后 {commits_behind} 个提交 (has_update={has_update})"
            )

            return {
                **ver_info,
                "success": True,
                "remote_commit": remote_commit,
                "has_update": has_update,
                "commits_behind": commits_behind,
                "changelog": changelog,
            }
        finally:
            self._update_lock.release()

    def _has_changed_between(self, prev_commit: str, new_commit: str, rel_path: str) -> bool:
        if not prev_commit or prev_commit == "unknown" or not new_commit:
            return True
        if prev_commit == new_commit:
            return False
        diff_res = self._run_git(
            ["diff", "--name-only", prev_commit, "HEAD", "--", rel_path],
            timeout=5,
        )
        if diff_res.returncode == 0:
            return bool(diff_res.stdout.strip())
        return True

    def _install_python_deps(
        self,
        *,
        prev_commit_full: str,
        new_commit_full: str,
        force: bool,
        log_step: Callable[[str], None],
    ) -> str | None:
        pyproject_path = self.root_dir / "pyproject.toml"
        if not pyproject_path.exists():
            return None

        changed = self._has_changed_between(prev_commit_full, new_commit_full, "pyproject.toml")
        if not changed and not force:
            log_step("依赖清单 pyproject.toml 未发生变化，跳过 pip 安装")
            return None

        log_step("正在同步 Python 依赖 (pip install --prefer-binary -e .)...")
        pip_cmd = [sys.executable, "-m", "pip", "install", "--prefer-binary", "-e", "."]
        allow_break = (
            os.environ.get("WEABOT_ALLOW_BREAK_SYSTEM_PACKAGES", "").strip().lower() == "true"
        )
        if sys.prefix == sys.base_prefix and allow_break:
            pip_cmd.append("--break-system-packages")

        extra_env: dict[str, str] = {}
        proxy_url = self._effective_proxy_url()
        if proxy_url:
            extra_env["HTTP_PROXY"] = proxy_url
            extra_env["HTTPS_PROXY"] = proxy_url
        pip_env = _sanitized_subprocess_env(extra_env)

        try:
            pip_res = subprocess.run(
                pip_cmd,
                cwd=str(self.root_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                env=pip_env,
            )
            if pip_res.returncode == 0:
                log_step("Python 依赖检查与同步完成")
                return None
            detail = (pip_res.stderr or pip_res.stdout or "").strip()[:200]
            log_step(f"❌ pip 安装依赖失败: {detail}")
            return f"Python 依赖安装失败: {detail}"
        except subprocess.TimeoutExpired:
            log_step("❌ pip 安装依赖超时")
            return "Python 依赖安装超时"
        except Exception as exc:
            log_step(f"❌ 执行 pip 异常: {exc}")
            return f"Python 依赖安装异常: {exc}"

    def _build_frontend_bundle(
        self,
        *,
        prev_commit_full: str,
        new_commit_full: str,
        force: bool,
        log_step: Callable[[str], None],
    ) -> str | None:
        """Rebuild web/dist when web/ changed or bundle is missing. Returns error message on fatal build failure."""
        web_dir = self.root_dir / "web"
        pkg_json = web_dir / "package.json"
        if not pkg_json.exists():
            return None

        dist_index = web_dir / "dist" / "index.html"
        web_changed = self._has_changed_between(prev_commit_full, new_commit_full, "web/")
        if not web_changed and dist_index.exists() and not force:
            log_step("前端 web/ 目录未发生变化且构建产物存在，跳过 npm build")
            return None

        npm_cmd = find_npm_cmd()
        if not npm_cmd:
            log_step("⚠️ 未检测到 npm 命令，跳过前端自动构建（请手动执行 npm run build）")
            return None

        npm_env = _sanitized_subprocess_env()
        npm_bin_dir = str(Path(npm_cmd).parent)
        npm_env["PATH"] = f"{npm_bin_dir}{os.pathsep}{npm_env.get('PATH', '')}"
        proxy_url = self._effective_proxy_url()
        if proxy_url:
            npm_env["HTTP_PROXY"] = proxy_url
            npm_env["HTTPS_PROXY"] = proxy_url

        pkg_changed = (
            self._has_changed_between(prev_commit_full, new_commit_full, "web/package.json")
            or self._has_changed_between(prev_commit_full, new_commit_full, "web/package-lock.json")
        )
        node_modules_missing = not (web_dir / "node_modules").exists()

        if pkg_changed or node_modules_missing:
            npm_subcmd = "ci" if (web_dir / "package-lock.json").exists() else "install"
            log_step(f"正在同步前端 npm 依赖 (npm {npm_subcmd})...")
            try:
                install_res = subprocess.run(
                    [npm_cmd, npm_subcmd],
                    cwd=str(web_dir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=180,
                    env=npm_env,
                )
                if install_res.returncode != 0:
                    detail = (install_res.stderr or install_res.stdout or "").strip()[:240]
                    log_step(f"❌ npm {npm_subcmd} 失败: {detail}")
                    return f"前端依赖安装失败，已取消重启: {detail}"
            except subprocess.TimeoutExpired:
                log_step(f"❌ npm {npm_subcmd} 超时")
                return "前端依赖安装超时，已取消重启"
            except Exception as exc:
                log_step(f"❌ npm {npm_subcmd} 执行异常: {exc}")
                return f"前端依赖安装异常: {exc}"

        log_step("正在构建前端控制台产物 (npm run build)...")
        try:
            build_res = subprocess.run(
                [npm_cmd, "run", "build"],
                cwd=str(web_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                env=npm_env,
            )
            if build_res.returncode != 0:
                detail = (build_res.stderr or build_res.stdout or "").strip()[:240]
                log_step(f"❌ 前端构建失败: {detail}")
                return f"前端构建失败，已取消自动重启: {detail}"
            log_step("前端控制台构建完成 (web/dist 已更新)")
            return None
        except subprocess.TimeoutExpired:
            log_step("❌ 前端构建超时")
            return "前端构建超时，已取消自动重启"
        except Exception as exc:
            log_step(f"❌ 前端构建异常: {exc}")
            return f"前端构建异常: {exc}"

    def _rollback_if_head_moved(
        self,
        prev_commit_full: str,
        log_step: Callable[[str], None],
        *,
        restore_stash: bool = False,
    ) -> None:
        if not prev_commit_full:
            return
        head_res = self._run_git(["rev-parse", "HEAD"], timeout=5)
        cur_head = (head_res.stdout or "").strip() if head_res.returncode == 0 else ""
        if cur_head and cur_head == prev_commit_full:
            return
        rb_res = self._run_git(["reset", "--hard", prev_commit_full], timeout=15)
        if rb_res.returncode == 0:
            log_step(f"已回滚代码至更新前提交: {prev_commit_full[:8]}")
            if restore_stash:
                reapply_res = self._run_git(["stash", "apply"], timeout=15)
                if reapply_res.returncode == 0:
                    self._run_git(["stash", "drop"], timeout=10)
                    log_step("已还原回滚前的本地暂存修改")
                else:
                    log_step("⚠️ 回滚后重新应用暂存修改失败，改动仍安全保留在 git stash 中")
        else:
            rb_err = (rb_res.stderr or rb_res.stdout or "").strip()
            log_step(f"⚠️ 代码回滚失败: {rb_err}")

    def execute_update(
        self,
        *,
        restart: bool = True,
        install_deps: bool = True,
        build_frontend: bool = True,
        force: bool = False,
        stash_local: bool = True,
    ) -> dict[str, Any]:
        """Run one-click Git pull, syntax check, dependency sync, frontend rebuild, and optional restart."""
        if not self._update_lock.acquire(blocking=False):
            return {
                "success": False,
                "error": "当前已有更新任务正在执行中，请勿重复操作",
                "logs": [],
            }

        self.is_updating = True
        self._update_owner_tid = threading.get_ident()
        execution_logs: list[str] = []

        def log_step(msg: str) -> None:
            ts = time.strftime("%H:%M:%S")
            execution_logs.append(f"[{ts}] {msg}")
            logger.info(f"[Updater] {msg}")

        try:
            ver_info = self.get_version_info()
            if not ver_info.get("is_git"):
                return {
                    "success": False,
                    "error": ver_info.get("error", "非 Git 仓库，无法更新"),
                    "logs": execution_logs,
                }

            try:
                branch = _validate_branch_name(str(ver_info.get("branch") or "main"))
            except ValueError as exc:
                return {
                    "success": False,
                    "error": f"非法分支名: {exc}",
                    "logs": execution_logs,
                }
            prev_commit = str(ver_info.get("current_commit") or "unknown")
            prev_commit_full = str(ver_info.get("current_commit_full") or "")
            remote_name = "origin"
            log_step(f"开始执行系统更新流程 (目标分支: {remote_name}/{branch})...")

            # Step 1: Protect local workspace modifications
            has_changes = bool(ver_info.get("has_local_changes"))
            stashed = False
            if force:
                log_step("已指定强制覆盖模式 (force=True)，正在备份工作区改动（含未追踪文件）...")
                prev_stash = self._get_stash_ref()
                stash_res = self._run_git(
                    [
                        "stash",
                        "push",
                        "-u",
                        "-m",
                        f"Auto-stashed by Weabot Updater (force) at {time.strftime('%Y-%m-%d %H:%M:%S')}",
                    ],
                    timeout=20,
                )
                if stash_res.returncode != 0:
                    err_detail = (stash_res.stderr or stash_res.stdout or "").strip()
                    log_step(f"❌ 强制更新暂存失败，已中止更新以保护本地改动: {err_detail}")
                    return {
                        "success": False,
                        "error": f"暂存本地改动失败，已中止更新以免丢失改动: {err_detail}",
                        "logs": execution_logs,
                    }
                new_stash = self._get_stash_ref()
                if new_stash and new_stash != prev_stash:
                    stashed = True
                    log_step("本地改动（含未追踪文件）已安全备份至 git stash")
                else:
                    log_step("工作区无本地改动，无需暂存")
            elif has_changes:
                if not stash_local:
                    return {
                        "success": False,
                        "error": "本地存在未提交修改，更新已中止。请开启'自动暂存本地修改'或使用'强制覆盖更新'",
                        "logs": execution_logs,
                    }
                log_step("检测到本地存在未提交修改，正在自动暂存 (git stash)...")
                prev_stash = self._get_stash_ref()
                stash_res = self._run_git(
                    [
                        "stash",
                        "push",
                        "-m",
                        f"Auto-stashed by Weabot Updater at {time.strftime('%Y-%m-%d %H:%M:%S')}",
                    ],
                    timeout=15,
                )
                if stash_res.returncode != 0:
                    err_detail = (stash_res.stderr or stash_res.stdout or "").strip()
                    log_step(f"❌ 暂存本地修改失败，已中止更新: {err_detail}")
                    return {
                        "success": False,
                        "error": f"暂存本地修改失败: {err_detail}",
                        "logs": execution_logs,
                    }
                new_stash = self._get_stash_ref()
                if new_stash and new_stash != prev_stash:
                    stashed = True
                    log_step("本地修改已安全暂存 (stash 保存成功)")

            # Step 2: Fetch / Pull remote code
            if force:
                log_step(f"正在拉取远端最新提交并覆盖工作区 ({remote_name}/{branch})...")
                fetch_res = self._run_git(["fetch", remote_name, branch], timeout=30)
                if fetch_res.returncode != 0:
                    err = fetch_res.stderr.strip() or fetch_res.stdout.strip() or "连接远端仓库失败"
                    log_step(f"❌ 强制更新远端拉取失败: {err}")
                    if stashed:
                        log_step("正在还原之前暂存的本地改动...")
                        self._run_git(["stash", "pop"], timeout=10)
                    return {
                        "success": False,
                        "error": f"强制更新远端拉取失败: {err}",
                        "logs": execution_logs,
                    }

                reset_res = self._run_git(["reset", "--hard", f"{remote_name}/{branch}"], timeout=15)
                if reset_res.returncode != 0:
                    err = reset_res.stderr.strip() or reset_res.stdout.strip() or "重置失败"
                    log_step(f"❌ 强制重置失败: {err}")
                    if stashed:
                        log_step("正在还原之前暂存的本地改动...")
                        self._run_git(["stash", "pop"], timeout=10)
                    return {
                        "success": False,
                        "error": f"强制更新重置失败: {err}",
                        "logs": execution_logs,
                    }

                self._run_git(["clean", "-fd"], timeout=10)
                log_step("强制重置至远端最新提交成功")
                if stashed:
                    log_step("提示: 之前的本地改动仍保留在 git stash 中，如需找回可执行 git stash pop")
            else:
                log_step(f"正在从远端拉取代码 (git pull --no-rebase {remote_name} {branch})...")
                pull_res = self._run_git(["pull", "--no-rebase", remote_name, branch], timeout=40)
                pull_output = (pull_res.stdout + "\n" + pull_res.stderr).strip()
                if pull_res.returncode != 0:
                    err = pull_res.stderr.strip() or pull_res.stdout.strip() or "git pull 执行失败"
                    log_step(f"❌ git pull 执行失败: {err}")
                    if stashed:
                        log_step("正在还原之前暂存的本地修改...")
                        self._run_git(["stash", "pop"], timeout=10)
                    return {
                        "success": False,
                        "error": f"代码拉取失败: {err}",
                        "logs": execution_logs,
                    }

                log_step("代码拉取成功！")
                for line in pull_output.splitlines():
                    if line.strip():
                        execution_logs.append(f"  {line.strip()}")

            # Step 3: Apply stash (non-force only), keep stash until all checks pass
            stash_pending_drop = False
            if stashed and not force:
                log_step("正在应用之前暂存的本地修改 (git stash apply)...")
                apply_res = self._run_git(["stash", "apply"], timeout=15)
                if apply_res.returncode == 0:
                    stash_pending_drop = True
                    log_step("本地修改已成功应用（暂存将保留至全部校验完成）")
                else:
                    conflict_res = self._run_git(
                        ["diff", "--name-only", "--diff-filter=U"],
                        timeout=5,
                    )
                    conflicts = (
                        conflict_res.stdout.strip().splitlines()
                        if conflict_res.returncode == 0 and conflict_res.stdout.strip()
                        else []
                    )
                    if conflicts:
                        conflict_str = ", ".join(conflicts)
                        log_step(f"❌ 暂存应用发生代码合并冲突！冲突文件: {conflict_str}")
                        log_step("⚠️ 为防止冲突标记破坏服务，系统已中止自动重启，请手动解决冲突。")
                        return {
                            "success": False,
                            "error": f"更新后存在合并冲突: {conflict_str}。已取消自动重启。",
                            "conflicts": conflicts,
                            "logs": execution_logs,
                        }
                    detail = (apply_res.stderr or apply_res.stdout or "").strip()
                    log_step(f"⚠️ 暂存应用提示: {detail}")

            # Step 4: Python syntax barrier
            pkg_dir = self.root_dir / "src" / "weabot"
            if pkg_dir.exists():
                try:
                    compile_res = subprocess.run(
                        [sys.executable, "-m", "compileall", "-q", str(pkg_dir)],
                        cwd=str(self.root_dir),
                        capture_output=True,
                        text=True,
                        timeout=20,
                        env=_sanitized_subprocess_env(),
                    )
                    if compile_res.returncode != 0:
                        comp_err = (compile_res.stderr or compile_res.stdout or "").strip()
                        log_step(f"❌ Python 代码语法检查未通过: {comp_err[:200]}")
                        log_step("⚠️ 已取消自动重启以保护在线服务！")
                        self._rollback_if_head_moved(
                            prev_commit_full, log_step, restore_stash=stash_pending_drop
                        )
                        return {
                            "success": False,
                            "error": f"代码语法检查未通过，取消重启: {comp_err[:120]}",
                            "logs": execution_logs,
                        }
                    log_step("Python 核心代码语法编译校验通过")
                except Exception as exc:
                    logger.warning(f"[Updater] compileall 语法校验跳过: {exc}")

            after_ver = self.get_version_info()
            new_commit = str(after_ver.get("current_commit") or "unknown")
            new_commit_full = str(after_ver.get("current_commit_full") or "")

            # Step 5: Sync Python dependencies if pyproject.toml changed
            if install_deps:
                deps_err = self._install_python_deps(
                    prev_commit_full=prev_commit_full,
                    new_commit_full=new_commit_full,
                    force=force,
                    log_step=log_step,
                )
                if deps_err:
                    self._rollback_if_head_moved(
                        prev_commit_full, log_step, restore_stash=stash_pending_drop
                    )
                    return {
                        "success": False,
                        "error": deps_err,
                        "logs": execution_logs,
                    }

            # Step 6: Rebuild frontend Vite bundle if web/ changed
            if build_frontend:
                build_err = self._build_frontend_bundle(
                    prev_commit_full=prev_commit_full,
                    new_commit_full=new_commit_full,
                    force=force,
                    log_step=log_step,
                )
                if build_err:
                    self._rollback_if_head_moved(
                        prev_commit_full, log_step, restore_stash=stash_pending_drop
                    )
                    return {
                        "success": False,
                        "error": build_err,
                        "logs": execution_logs,
                    }

            if stash_pending_drop:
                drop_res = self._run_git(["stash", "drop"], timeout=10)
                if drop_res.returncode == 0:
                    log_step("全部校验通过，已清理临时 git stash")
                else:
                    drop_err = (drop_res.stderr or drop_res.stdout or "").strip()
                    log_step(f"⚠️ 清理临时 git stash 提示: {drop_err}")

            log_step(f"🎉 系统更新完成！当前运行版本已切换至: {new_commit}")
            get_log_ring_buffer().add_event(
                "INFO",
                f"【系统一键更新】代码更新成功 ({prev_commit} -> {new_commit})",
                logger_name="Updater",
            )

            restart_triggered = False
            if restart:
                log_step("正在准备平滑重启后台服务以使新代码立即生效...")
                self.schedule_restart(delay=1.5)
                restart_triggered = True
                log_step("已下发服务重启信号，控制台将在数秒后重新连接")

            return {
                "success": True,
                "updated": True,
                "restarted": restart_triggered,
                "previous_commit": prev_commit,
                "new_commit": new_commit,
                "logs": execution_logs,
                "message": f"系统已成功更新至版本 {new_commit}！"
                + ("服务正在自动重启..." if restart_triggered else "请按需手动重启服务。"),
            }
        except Exception as exc:
            logger.error(f"[Updater] 更新流程发生未捕获异常: {exc}", exc_info=True)
            log_step(f"❌ 更新发生严重异常: {exc}")
            return {
                "success": False,
                "error": f"更新失败: {exc}",
                "logs": execution_logs,
            }
        finally:
            self.is_updating = False
            self._update_owner_tid = None
            self._update_lock.release()

    def schedule_restart(
        self, delay: float = 1.5, *, _from_update: bool = False
    ) -> tuple[bool, str]:
        """Schedule a delayed service restart so HTTP response finishes flushing first."""
        is_from_update = _from_update or (self._update_owner_tid == threading.get_ident())
        with self._restart_lock:
            if (not is_from_update and self._update_lock.locked()) or self._restart_scheduled:
                return False, "系统正在更新或已安排重启，请勿重复操作"
            self._restart_scheduled = True

        clamped_delay = max(0.5, min(float(delay), 10.0))

        def _worker() -> None:
            time.sleep(clamped_delay)
            self._perform_restart()

        t = threading.Thread(target=_worker, daemon=True, name="ServiceRestarter")
        t.start()
        return True, "服务平滑重启信号已下发"

    def _perform_restart(self) -> None:
        mode = self._detect_restart_mode()
        logger.info(f"[Updater] 开始执行服务平滑重启 (mode={mode})...")
        get_log_ring_buffer().add_event(
            "INFO",
            f"【系统重启】正在执行服务平滑重启 (模式: {mode})...",
            logger_name="Updater",
        )

        graceful_signaled = False
        if self._on_before_restart is not None:
            try:
                graceful_signaled = bool(self._on_before_restart())
            except Exception as exc:
                logger.warning(f"[Updater] 重启前回调执行异常: {exc}")

        def _force_exit() -> None:
            close_file_handlers()
            os._exit(0)

        if mode in {"exit", "docker", "systemd"}:
            logger.info(f"[Updater] 当前处于 {mode} 托管模式，退出进程等待守护程序拉起...")
            if sys.platform != "win32":
                fallback = threading.Timer(15.0, _force_exit)
                fallback.daemon = True
                fallback.start()
                try:
                    os.kill(os.getpid(), signal.SIGTERM)
                except Exception:
                    _force_exit()
            elif graceful_signaled:
                fallback = threading.Timer(10.0, _force_exit)
                fallback.daemon = True
                fallback.start()
            else:
                _force_exit()
            return

        # Standalone mode: spawn a detached mini-launcher that waits for current PID to exit, then launches python -m weabot.cli
        self._log_dir.mkdir(parents=True, exist_ok=True)
        log_file = self._log_dir / "bot_run.log"
        src_dir = self.root_dir / "src"
        parent_pid = os.getpid()
        launcher_code = (
            "import os, subprocess, sys, time\n"
            f"parent_pid = {parent_pid}\n"
            "deadline = time.time() + 8.0\n"
            "while time.time() < deadline:\n"
            "    try:\n"
            "        os.kill(parent_pid, 0)\n"
            "    except OSError:\n"
            "        break\n"
            "    time.sleep(0.25)\n"
            "time.sleep(0.4)\n"
            f"root_dir = {repr(str(self.root_dir))}\n"
            f"src_dir = {repr(str(src_dir))}\n"
            f"log_path = {repr(str(log_file))}\n"
            "env = os.environ.copy()\n"
            "prev_pp = env.get('PYTHONPATH', '')\n"
            "env['PYTHONPATH'] = f'{src_dir}{os.pathsep}{prev_pp}' if prev_pp else src_dir\n"
            "with open(log_path, 'a', encoding='utf-8') as out:\n"
            "    out.write(f\"\\n--- [Updater Restart] {time.strftime('%Y-%m-%d %H:%M:%S')} ---\\n\")\n"
            "    out.flush()\n"
            "    if sys.platform == 'win32':\n"
            "        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS\n"
            "        subprocess.Popen([sys.executable, '-m', 'weabot.cli'], cwd=root_dir, env=env, creationflags=flags, stdout=out, stderr=out)\n"
            "    else:\n"
            "        subprocess.Popen([sys.executable, '-m', 'weabot.cli'], cwd=root_dir, env=env, start_new_session=True, stdout=out, stderr=out, stdin=subprocess.DEVNULL)\n"
        )

        try:
            if sys.platform == "win32":
                flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
                subprocess.Popen(
                    [sys.executable, "-c", launcher_code],
                    cwd=str(self.root_dir),
                    creationflags=flags,
                    close_fds=True,
                )
            else:
                subprocess.Popen(
                    [sys.executable, "-c", launcher_code],
                    cwd=str(self.root_dir),
                    start_new_session=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    close_fds=True,
                )
        except Exception as exc:
            logger.error(f"[Updater] 启动独立重启守护进程失败: {exc}")

        if sys.platform != "win32":
            fallback = threading.Timer(15.0, _force_exit)
            fallback.daemon = True
            fallback.start()
            try:
                os.kill(os.getpid(), signal.SIGTERM)
                return
            except Exception:
                _force_exit()
        elif graceful_signaled:
            fallback = threading.Timer(10.0, _force_exit)
            fallback.daemon = True
            fallback.start()
            return

        close_file_handlers()
        time.sleep(0.2)
        os._exit(0)
