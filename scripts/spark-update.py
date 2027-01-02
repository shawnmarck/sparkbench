#!/usr/bin/env python3
"""Check for a SparkBench update and apply it without stopping inference."""
from __future__ import annotations

import fcntl
import json
import os
import pwd
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(os.environ.get("SPARK_ROOT", "/opt/spark"))
BRANCH = os.environ.get("SPARK_UPDATE_BRANCH", "main")
RUN = ROOT / "run"
STATUS_PATH = RUN / "update-status.json"
SETTINGS_PATH = RUN / "update-settings.json"
LOCK_PATH = RUN / "update.lock"
TOKEN_PATH = Path(os.environ.get("SPARK_UPDATE_TOKEN_FILE", "/etc/spark/update-token"))
CHECK_INTERVAL_S = 24 * 60 * 60
HOST_LOCAL = (
    "data/inference-profiles.yaml",
    "data/inference-benchmarks.yaml",
)
RESTART_UNITS = (
    "spark-gpu-metrics.service",
    "spark-shelf-api.service",
    "spark-hf-api.service",
    "spark-inference-api.service",
    "spark-benchmaster-api.service",
    "spark-client-activity.service",
    "spark-inference-gateway.service",
)

_check_lock = threading.Lock()
_apply_lock = threading.Lock()


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def read_token() -> str:
    """Token the HTTP API requires for apply and settings. Empty if not set up."""
    try:
        return TOKEN_PATH.read_text().strip()
    except OSError:
        return ""


def token_configured() -> bool:
    return bool(read_token())


def own_like_repo(path: Path) -> None:
    if os.geteuid() != 0 or not path.exists():
        return
    try:
        st = ROOT.stat()
        os.chown(path, st.st_uid, st.st_gid)
    except OSError:
        return


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    own_like_repo(path.parent)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n")
    tmp.replace(path)
    own_like_repo(path)


def repo_owner() -> str:
    return pwd.getpwuid(ROOT.stat().st_uid).pw_name


def run_as_owner(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
    cmd = args
    if os.geteuid() == 0 and repo_owner() != "root":
        runner = shutil.which("runuser") or shutil.which("sudo")
        if runner and Path(runner).name == "runuser":
            cmd = ["runuser", "-u", repo_owner(), "--", *args]
        elif runner:
            cmd = ["sudo", "-u", repo_owner(), "--", *args]
    return subprocess.run(
        cmd,
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def git(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return run_as_owner(["git", "-C", str(ROOT), *args], timeout=timeout)


def git_out(args: list[str], timeout: int = 60) -> str:
    proc = git(args, timeout=timeout)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "git failed").strip()
        raise RuntimeError(err)
    return proc.stdout.strip()


def load_settings() -> dict[str, Any]:
    data = read_json(SETTINGS_PATH)
    return {
        "auto_update": bool(data.get("auto_update")),
        "dismissed_sha": data.get("dismissed_sha") or None,
    }


def save_settings(settings: dict[str, Any]) -> dict[str, Any]:
    clean = {
        "auto_update": bool(settings.get("auto_update")),
        "dismissed_sha": settings.get("dismissed_sha") or None,
    }
    write_json(SETTINGS_PATH, clean)
    return clean


def tracked_dirty() -> list[str]:
    proc = git(["status", "--porcelain", "--untracked-files=no"])
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "git status failed").strip()
        raise RuntimeError(err)
    dirty = []
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        path = path.strip()
        if path and path not in HOST_LOCAL:
            dirty.append(path)
    return dirty


def commit_info(rev: str) -> dict[str, str]:
    sha = git_out(["rev-parse", "--short", rev])
    full = git_out(["rev-parse", rev])
    subject = git_out(["log", "-1", "--format=%s", rev])
    date = git_out(["log", "-1", "--format=%cI", rev])
    return {"sha": sha, "full": full, "subject": subject, "date": date}


def blocked_reason(dirty: list[str], branch: str, ahead: int) -> str | None:
    if branch != BRANCH:
        return f"checkout is on {branch or 'a detached HEAD'}, not {BRANCH}"
    if ahead:
        return "local commits are not on origin"
    if dirty:
        shown = ", ".join(dirty[:4])
        extra = "" if len(dirty) <= 4 else f" and {len(dirty) - 4} more"
        return f"local edits in {shown}{extra}"
    return None


def inspect(fetch: bool) -> dict[str, Any]:
    if not (ROOT / ".git").exists():
        raise RuntimeError(f"{ROOT} is not a git checkout")
    if fetch:
        git_out(["fetch", "origin", BRANCH], timeout=90)
    branch = git_out(["branch", "--show-current"])
    local = commit_info("HEAD")
    remote_ref = f"origin/{BRANCH}"
    remote = commit_info(remote_ref)
    behind = int(git_out(["rev-list", "--count", f"HEAD..{remote_ref}"]) or "0")
    ahead = int(git_out(["rev-list", "--count", f"{remote_ref}..HEAD"]) or "0")
    dirty = tracked_dirty()
    reason = blocked_reason(dirty, branch, ahead)
    settings = load_settings()
    available = behind > 0 and local["full"] != remote["full"]
    dismissed = settings.get("dismissed_sha") == remote["full"]
    return {
        "ok": True,
        "checked_at": utc_now(),
        "branch": branch,
        "current": local,
        "latest": remote,
        "behind": behind,
        "ahead": ahead,
        "available": available,
        "can_apply": available and reason is None,
        "blocked": reason,
        "dirty": dirty,
        "auto_update": settings["auto_update"],
        "dismissed": dismissed,
        "prompt": available and not dismissed,
        "token_configured": token_configured(),
    }


def cached_status() -> dict[str, Any]:
    cached = read_json(STATUS_PATH)
    settings = load_settings()
    if not cached:
        return {
            "ok": True,
            "checked_at": None,
            "available": False,
            "can_apply": False,
            "prompt": False,
            "auto_update": settings["auto_update"],
            "dismissed": False,
            "stale": True,
            "token_configured": token_configured(),
        }
    latest = (cached.get("latest") or {}).get("full")
    cached["auto_update"] = settings["auto_update"]
    cached["dismissed"] = bool(latest and settings.get("dismissed_sha") == latest)
    cached["prompt"] = bool(cached.get("available") and not cached["dismissed"])
    checked = cached.get("checked_at")
    stale = True
    if isinstance(checked, str):
        try:
            then = datetime.fromisoformat(checked)
            stale = (datetime.now(timezone.utc) - then).total_seconds() >= CHECK_INTERVAL_S
        except ValueError:
            stale = True
    cached["stale"] = stale
    cached["ok"] = True
    cached["token_configured"] = token_configured()
    return cached


def check(force: bool = False) -> dict[str, Any]:
    with _check_lock:
        cached = cached_status()
        if not force and cached.get("checked_at") and not cached.get("stale"):
            return cached
        try:
            status = inspect(fetch=True)
        except Exception as exc:  # noqa: BLE001 — surface the fetch error to the portal
            status = cached_status()
            status["ok"] = False
            status["error"] = str(exc)
            status["checked_at"] = utc_now()
            status["stale"] = False
            write_json(STATUS_PATH, status)
            return status
        status["stale"] = False
        write_json(STATUS_PATH, status)
        return status


def refresh_if_stale() -> None:
    cached = cached_status()
    if cached.get("checked_at") and not cached.get("stale"):
        return
    threading.Thread(target=check, kwargs={"force": True}, daemon=True).start()


def systemctl(*args: str) -> bool:
    """Run systemctl as root. Unprivileged callers use the rule from update-api.sh."""
    cmd = ["/usr/bin/systemctl", *args]
    if os.geteuid() != 0:
        cmd = ["sudo", "-n", *cmd]
    try:
        return subprocess.run(cmd, capture_output=True, check=False).returncode == 0
    except OSError:
        return False


def unit_active(unit: str) -> bool:
    proc = subprocess.run(
        ["systemctl", "is-active", "--quiet", unit],
        check=False,
    )
    return proc.returncode == 0


def restart_services() -> tuple[list[str], list[str]]:
    """Restart the portal services. Returns (restarted, failed)."""
    restarted, failed = [], []
    for unit in RESTART_UNITS:
        if unit_active(unit):
            (restarted if systemctl("restart", unit) else failed).append(unit)
    if unit_active("nginx.service"):
        (restarted if systemctl("reload", "nginx.service") else failed).append("nginx.service")
    return restarted, failed


def protect_runtime() -> None:
    for rel in HOST_LOCAL:
        tracked = git(["ls-files", "--error-unmatch", rel])
        if tracked.returncode == 0:
            git(["update-index", "--skip-worktree", rel])
    script = ROOT / "scripts" / "sparky-protect-runtime.sh"
    if script.is_file():
        run_as_owner(["bash", str(script)], timeout=60)


def align_host_local_to_head() -> None:
    """Put host-local YAML back to HEAD so a pull can replace those paths."""
    for rel in HOST_LOCAL:
        tracked = git(["ls-files", "--error-unmatch", rel])
        if tracked.returncode != 0:
            continue
        git(["update-index", "--no-skip-worktree", rel])
        git_out(["checkout", "--", rel])


def restore_host_local(backup: Path) -> None:
    for rel in HOST_LOCAL:
        saved = backup / Path(rel).name
        dest = ROOT / rel
        if saved.is_file():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(saved, dest)
            own_like_repo(dest)


class ApplyLock:
    def __init__(self) -> None:
        self.fh = None

    def acquire(self) -> bool:
        RUN.mkdir(parents=True, exist_ok=True)
        own_like_repo(RUN)
        self.fh = open(LOCK_PATH, "a+", encoding="utf-8")
        own_like_repo(LOCK_PATH)
        try:
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.fh.close()
            self.fh = None
            return False
        return True

    def release(self) -> None:
        if self.fh is None:
            return
        fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        self.fh.close()
        self.fh = None


def restart_update_api(from_api: bool) -> None:
    unit = "spark-update-api.service"
    if from_api:
        # Let the HTTP response go out first. The API process stays alive for the timer.
        threading.Timer(2, systemctl, args=("restart", unit)).start()
    elif unit_active(unit):
        # The nightly unit kills its children on exit, so do not defer this one.
        systemctl("restart", unit)


def apply_update(from_api: bool = False) -> dict[str, Any]:
    if not _apply_lock.acquire(blocking=False):
        return {"ok": False, "error": "an update is already running"}
    lock = ApplyLock()
    if not lock.acquire():
        _apply_lock.release()
        return {"ok": False, "error": "an update is already running"}
    try:
        status = check(force=True)
        if not status.get("ok", True):
            return {"ok": False, "error": status.get("error") or "update check failed", "status": status}
        if not status.get("available"):
            return {"ok": False, "error": "already up to date", "status": status}
        if not status.get("can_apply"):
            return {"ok": False, "error": status.get("blocked") or "update blocked", "status": status}

        before = None
        active_path = RUN / "inference-active.json"
        if active_path.is_file():
            before = read_json(active_path).get("profile")

        backup = RUN / "update-host-local"
        if backup.exists():
            shutil.rmtree(backup)
        backup.mkdir(parents=True, exist_ok=True)
        own_like_repo(backup)
        for rel in HOST_LOCAL:
            src = ROOT / rel
            if src.is_file():
                saved = backup / Path(rel).name
                shutil.copy2(src, saved)
                own_like_repo(saved)

        try:
            align_host_local_to_head()
            pull = git(["pull", "--ff-only", "origin", BRANCH], timeout=180)
        except Exception:
            restore_host_local(backup)
            protect_runtime()
            raise
        if pull.returncode != 0:
            restore_host_local(backup)
            protect_runtime()
            err = (pull.stderr or pull.stdout or "git pull failed").strip()
            return {"ok": False, "error": err}

        restore_host_local(backup)
        protect_runtime()

        for script in ("scripts/migrate-host-local-data.sh", "scripts/spark-link-engine-bins.sh"):
            path = ROOT / script
            if path.is_file():
                run_as_owner(["bash", str(path)], timeout=60)

        inventory = ROOT / "scripts" / "spark-inventory-build.py"
        venv_py = ROOT / "venv" / "bin" / "python"
        if inventory.is_file() and venv_py.is_file():
            run_as_owner([str(venv_py), str(inventory)], timeout=180)

        restarted, failed = restart_services()
        after = read_json(active_path).get("profile") if active_path.is_file() else None
        status = check(force=True)
        result = {
            "ok": True,
            "updated_to": status.get("current"),
            "restarted": restarted,
            "inference_before": before,
            "inference_after": after,
            "restart_failed": failed,
            "restart_deferred": bool(failed),
            "status": status,
        }
        write_json(RUN / "update-last.json", {**result, "finished_at": utc_now()})
        restart_update_api(from_api)
        return result
    finally:
        lock.release()
        _apply_lock.release()


def set_auto_update(enabled: bool) -> dict[str, Any]:
    settings = load_settings()
    settings["auto_update"] = bool(enabled)
    save_settings(settings)
    status = cached_status()
    status["auto_update"] = settings["auto_update"]
    return status


def dismiss() -> dict[str, Any]:
    status = cached_status()
    latest = (status.get("latest") or {}).get("full")
    settings = load_settings()
    settings["dismissed_sha"] = latest
    save_settings(settings)
    status["dismissed"] = True
    status["prompt"] = False
    return status


def nightly() -> dict[str, Any]:
    status = check(force=True)
    if status.get("auto_update") and status.get("can_apply"):
        return apply_update()
    return {"ok": True, "applied": False, "status": status}


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "status"
    try:
        if cmd == "status":
            payload = cached_status() if "--cached" in argv else check(force="--force" in argv)
        elif cmd == "check":
            payload = check(force=True)
        elif cmd == "apply":
            payload = apply_update()
        elif cmd == "nightly":
            payload = nightly()
        elif cmd == "auto":
            if len(argv) < 3 or argv[2] not in {"on", "off"}:
                raise RuntimeError("usage: spark update auto on|off")
            payload = set_auto_update(argv[2] == "on")
        elif cmd == "token":
            token = read_token()
            if not token:
                raise RuntimeError(
                    f"cannot read {TOKEN_PATH}; run sudo bash install/spark-install module core/update-api.sh"
                )
            print(token)
            return 0
        elif cmd == "dismiss":
            payload = dismiss()
        else:
            raise RuntimeError("usage: spark update status|check|apply|token|auto on|off")
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    print(json.dumps(payload, indent=2))
    return 0 if payload.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
