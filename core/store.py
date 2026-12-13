"""Flock-protected state store, cross-skill/policy session isolation, branch integrity, and PID liveness."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any, Iterator

from .policy import READ_ONLY
from .runtime import atomic_write_json, now_iso


def state_root_for(namespace: str) -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return base / namespace


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def repo_key(cwd: Path) -> str:
    return hashlib.sha256(str(cwd.resolve()).encode("utf-8")).hexdigest()[:12]


def ensure_private_new_dir(path: Path) -> None:
    """Create a new private directory (0700). Never blindly chmod an existing external directory."""
    if path.exists():
        if not path.is_dir():
            raise SystemExit(f"ERROR: Target run-dir exists and is not a directory: {path}")
        if (path / "state.json").exists():
            raise SystemExit(f"ERROR: Target run-dir already contains state.json: {path}")
        if any(path.iterdir()):
            raise SystemExit(f"ERROR: Refusing to initialize into non-empty existing directory: {path}")
        return
    path.mkdir(parents=True, exist_ok=False)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def ensure_root_dir(path: Path) -> None:
    if not path.exists():
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


def pointer_path_for(namespace: str, cwd: Path) -> Path:
    root = state_root_for(namespace)
    ensure_root_dir(root)
    return root / f"latest-{repo_key(cwd)}"


def resolve_run_dir(namespace: str, run_dir_arg: str | None, cwd_arg: str | None = None) -> Path:
    if run_dir_arg:
        return Path(run_dir_arg).expanduser().resolve()
    base_cwd = Path(cwd_arg).expanduser().resolve() if cwd_arg else Path.cwd().resolve()
    ptr = pointer_path_for(namespace, base_cwd)
    if ptr.exists():
        text = ptr.read_text(encoding="utf-8").strip()
        if text:
            return Path(text).expanduser().resolve()
    raise SystemExit(
        f"ERROR: --run-dir not provided and no latest run found for cwd={base_cwd} ({ptr})."
    )


def init_run_dir(
    *,
    namespace: str,
    owner_skill: str,
    cwd: Path,
    explicit_run_dir: str | None,
    version: str = "2.3",
) -> tuple[Path, Path]:
    cwd_resolved = cwd.expanduser().resolve()
    if not cwd_resolved.is_dir():
        raise SystemExit(f"ERROR: --cwd does not exist or is not a directory: {cwd_resolved}")

    if explicit_run_dir:
        run_dir = Path(explicit_run_dir).expanduser().resolve()
        if run_dir == cwd_resolved:
            raise SystemExit(f"ERROR: --run-dir must not be the target repository itself: {run_dir}")
        ensure_private_new_dir(run_dir)
    else:
        runs_root = state_root_for(namespace) / "runs"
        ensure_root_dir(runs_root)
        run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
        run_dir = runs_root / run_id
        ensure_private_new_dir(run_dir)

    state = {
        "version": version,
        "owner_skill": owner_skill,
        "policy": READ_ONLY.name,
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "run_dir": str(run_dir),
        "cwd": str(cwd_resolved),
        "hashes": {},
        "config": {},
        "sessions": {
            "claude": {"main": "", "branches": {}},
            "gpt": {"main": "", "branches": {}},
        },
        "rounds": {},
    }
    with state_lock(run_dir):
        save_state(run_dir, state)

    ptr = pointer_path_for(namespace, cwd_resolved)
    ptr.write_text(str(run_dir) + "\n", encoding="utf-8")
    try:
        os.chmod(ptr, 0o600)
    except OSError:
        pass
    return run_dir, ptr


@contextlib.contextmanager
def state_lock(run_dir: Path) -> Iterator[None]:
    lock_path = run_dir / ".state.lock"
    with lock_path.open("a+b") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def is_pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def load_state(run_dir: Path, expected_owner: str | None = None) -> dict[str, Any]:
    state_path = run_dir / "state.json"
    if not state_path.exists():
        raise SystemExit(f"ERROR: state.json not found in {run_dir}. Run `init` first.")
    state = json.loads(state_path.read_text(encoding="utf-8"))

    # Policy & cross-skill isolation gate
    state_policy = state.get("policy", READ_ONLY.name)
    if state_policy != READ_ONLY.name:
        raise SystemExit(
            f"ERROR: Policy mismatch for {run_dir}: state policy is {state_policy!r}, expected {READ_ONLY.name!r}."
        )
    owner = state.get("owner_skill")
    if expected_owner and owner and owner != expected_owner:
        raise SystemExit(
            f"ERROR: Cross-skill resume forbidden: {run_dir} belongs to {owner!r}, not {expected_owner!r}."
        )

    # Backward-compatible normalization for v2.0 flat session schema
    sessions = state.setdefault("sessions", {})
    if "claude" not in sessions or not isinstance(sessions.get("claude"), dict):
        old_sid = str(sessions.pop("claude_sid", "") or "")
        sessions["claude"] = {
            "main": old_sid,
            "branches": {"main": {"head_id": old_sid, "parent": None, "round": "r1"}} if old_sid else {},
        }
    if "gpt" not in sessions or not isinstance(sessions.get("gpt"), dict):
        old_tid = str(sessions.pop("gpt_tid", "") or "")
        sessions["gpt"] = {
            "main": old_tid,
            "branches": {"main": {"head_id": old_tid, "parent": None, "round": "r1"}} if old_tid else {},
        }
    state.setdefault("hashes", {})
    state.setdefault("config", {})
    state.setdefault("rounds", {})
    return state


def save_state(run_dir: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = now_iso()
    atomic_write_json(run_dir / "state.json", state)


def assert_round_not_running(state: dict[str, Any], round_tag: str) -> None:
    existing = state.get("rounds", {}).get(round_tag)
    if isinstance(existing, dict) and existing.get("status") == "running":
        pid = existing.get("pid")
        if is_pid_alive(pid):
            raise SystemExit(f"ERROR: Round {round_tag!r} is already running (pid={pid}).")
        existing["status"] = "stale_interrupted"


def assert_branch_not_busy(state: dict[str, Any], seats: list[str], branch: str) -> None:
    """Prevent concurrent non-fork resume against the same (seat, branch)."""
    for rtag, rinfo in (state.get("rounds") or {}).items():
        if not isinstance(rinfo, dict) or rinfo.get("status") != "running":
            continue
        pid = rinfo.get("pid")
        if not is_pid_alive(pid):
            rinfo["status"] = "stale_interrupted"
            continue
        if rinfo.get("fork"):
            continue
        active_branch = rinfo.get("target_branch") or rinfo.get("source_branch") or "main"
        active_targets = set(rinfo.get("targets") or ["claude", "gpt"])
        if active_branch == branch and (active_targets & set(seats)):
            raise SystemExit(
                f"ERROR: Branch {branch!r} is currently busy in running round {rtag!r} (pid={pid}). "
                "Wait for it to finish or pass --fork."
            )


def resolve_branch_session_id(
    state: dict[str, Any],
    seat: str,
    branch: str,
    *,
    strict: bool = True,
) -> str:
    """Resolve branch head_id. Never silently fall back to main when a named branch is missing."""
    seat_info = state["sessions"].get(seat, {})
    branches = seat_info.get("branches") or {}
    if branch in branches and isinstance(branches[branch], dict):
        head = str(branches[branch].get("head_id") or "")
        if head:
            return head
    if branch == "main":
        return str(seat_info.get("main") or "")
    if strict:
        raise SystemExit(f"ERROR: Branch {branch!r} does not exist for seat {seat!r}. Available: {sorted(branches.keys())}")
    return ""


def validate_new_branch_name(state: dict[str, Any], seats: list[str], branch_name: str) -> None:
    if not branch_name or branch_name == "main":
        raise SystemExit("ERROR: Fork branch name cannot be empty or 'main'.")
    for seat in seats:
        branches = (state["sessions"].get(seat) or {}).get("branches") or {}
        if branch_name in branches:
            raise SystemExit(f"ERROR: Branch {branch_name!r} already exists for seat {seat!r}. Choose a unique --branch-name.")


def commit_seat_result(
    run_dir: Path,
    owner_skill: str,
    round_tag: str,
    seat: str,
    res: dict[str, Any],
    *,
    update_main: bool = False,
    target_branch: str | None = None,
    parent_branch: str | None = None,
    parent_session_id: str | None = None,
    is_fork: bool = False,
) -> None:
    with state_lock(run_dir):
        state = load_state(run_dir, expected_owner=owner_skill)
        state["rounds"].setdefault(round_tag, {}).setdefault("results", {})[seat] = res

        sid = str(res.get("session_id") or "")
        res_ok = res.get("status") == "ok"

        if sid:
            branches = state["sessions"][seat].setdefault("branches", {})
            if update_main:
                state["sessions"][seat]["main"] = sid
                branches["main"] = {
                    "head_id": sid,
                    "parent": None,
                    "round": round_tag,
                    "verified_ok": res_ok,
                    "owner_skill": owner_skill,
                    "policy": READ_ONLY.name,
                }
            elif target_branch:
                if is_fork:
                    # Fork must produce a distinct session ID and succeed before registering branch head
                    if res_ok and (not parent_session_id or sid != parent_session_id):
                        branches[target_branch] = {
                            "head_id": sid,
                            "parent": parent_branch,
                            "round": round_tag,
                            "verified_ok": True,
                            "owner_skill": owner_skill,
                            "policy": READ_ONLY.name,
                        }
                    elif res_ok and parent_session_id and sid == parent_session_id:
                        res["fork_warning"] = "Fork returned identical session_id as parent; branch head not created"
                else:
                    # Preserve existing lineage parent on normal resume; do not clobber verified head on failure
                    prev = branches.get(target_branch) or {}
                    if res_ok or not prev.get("head_id"):
                        branches[target_branch] = {
                            "head_id": sid,
                            "parent": prev.get("parent"),
                            "round": round_tag,
                            "verified_ok": bool(prev.get("verified_ok") or res_ok),
                            "owner_skill": owner_skill,
                            "policy": READ_ONLY.name,
                        }
        save_state(run_dir, state)


def mark_round_interrupted(run_dir: Path, owner_skill: str, round_tag: str) -> None:
    try:
        with state_lock(run_dir):
            state = load_state(run_dir, expected_owner=owner_skill)
            if round_tag in state.get("rounds", {}) and state["rounds"][round_tag].get("status") == "running":
                state["rounds"][round_tag]["status"] = "interrupted"
                state["rounds"][round_tag]["finished_at"] = now_iso()
                save_state(run_dir, state)
    except Exception:
        pass


def build_status_snapshot(run_dir: Path, owner_skill: str | None = None) -> dict[str, Any]:
    with state_lock(run_dir):
        state = load_state(run_dir, expected_owner=owner_skill)
        dirty = False
        for rinfo in (state.get("rounds") or {}).values():
            if isinstance(rinfo, dict) and rinfo.get("status") == "running":
                if not is_pid_alive(rinfo.get("pid")):
                    rinfo["status"] = "stale_interrupted"
                    dirty = True
        if dirty:
            save_state(run_dir, state)

    live_progress: dict[str, Any] = {}
    historical_progress: dict[str, Any] = {}
    for pf in sorted(run_dir.glob("*.progress.json")):
        try:
            data = json.loads(pf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        key = pf.stem.replace(".progress", "")
        pid = data.get("pid")
        phase = data.get("phase")
        if phase not in ("exited", "timeout", "tool_loop_cap", "interrupted") and is_pid_alive(pid):
            live_progress[key] = data
        else:
            historical_progress[key] = data

    return {
        "state": state,
        "live_progress": live_progress,
        "historical_progress": historical_progress,
    }
