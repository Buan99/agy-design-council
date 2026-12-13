#!/usr/bin/env python3
"""Read-only single-seat CLI Worker (Claude Code CLI / Codex CLI) over shared core."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from core.adapters import ReadOnlyRequest
from core.runtime import (
    SHUTDOWN_EVENT,
    get_shutdown_signal,
    install_signal_handlers,
    now_iso,
    resolve_budget,
    run_readonly,
)
from core.store import (
    assert_branch_not_busy,
    build_status_snapshot,
    commit_seat_result,
    init_run_dir,
    load_state,
    mark_round_interrupted,
    resolve_branch_session_id,
    resolve_run_dir,
    save_state,
    state_lock,
    validate_new_branch_name,
)

NAMESPACE = "cli-worker"
OWNER_SKILL = "cli-worker"

READONLY_TASK_PREFIX = (
    "[严格只读任务] 请基于当前工作区代码只读分析并完成以下任务。"
    "严禁修改、创建或删除任何文件，严禁执行有副作用的命令。\n\n"
)


def _git_head(cwd: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return res.stdout.strip() if res.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""


def _read_prompt(args: argparse.Namespace) -> str:
    if args.prompt_file:
        text = Path(args.prompt_file).expanduser().read_text(encoding="utf-8")
    elif args.prompt:
        text = args.prompt
    else:
        raise SystemExit("ERROR: Provide --prompt-file or --prompt")
    return READONLY_TASK_PREFIX + text.strip() + "\n"


def _next_turn_tag(rounds: dict[str, Any]) -> str:
    nums = [int(k[1:]) for k in rounds if k.startswith("t") and k[1:].isdigit()]
    return f"t{(max(nums) if nums else 0) + 1}"


def cmd_run(args: argparse.Namespace) -> None:
    """Start a fresh read-only single-seat worker session."""
    cwd = Path(args.cwd).expanduser().resolve()
    run_dir, ptr = init_run_dir(
        namespace=NAMESPACE,
        owner_skill=OWNER_SKILL,
        cwd=cwd,
        explicit_run_dir=args.run_dir,
        version="2.4",
    )
    prompt_text = _read_prompt(args)
    seat = args.seat
    startup_warn_s, hard_timeout_s = resolve_budget(args.budget, args.hard_timeout)
    head_sha = _git_head(cwd)

    with state_lock(run_dir):
        state = load_state(run_dir, expected_owner=OWNER_SKILL)
        state["seat"] = seat
        state["git_head_initial"] = head_sha
        state["config"] = {
            "seat": seat,
            "model": args.model,
            "effort": args.effort,
            "fallback": args.fallback,
            "profile": args.profile,
            "budget": args.budget,
            "hard_timeout_s": hard_timeout_s,
            "max_tool_calls": args.max_tool_calls,
        }
        state["rounds"]["t1"] = {
            "status": "running",
            "pid": os.getpid(),
            "started_at": now_iso(),
            "targets": [seat],
            "source_branch": "main",
            "target_branch": "main",
            "results": {},
        }
        save_state(run_dir, state)

    (run_dir / "prompt_t1.txt").write_text(prompt_text, encoding="utf-8")
    req = ReadOnlyRequest(
        seat=seat,
        round_tag="t1",
        prompt_text=prompt_text,
        cwd=cwd,
        run_dir=run_dir,
        model=args.model or None,
        effort=args.effort or None,
        fallback=(args.fallback or None) if seat == "claude" else None,
        profile=(args.profile or None) if seat == "gpt" else None,
        startup_warn_s=startup_warn_s,
        hard_timeout_s=hard_timeout_s,
        max_tool_calls=args.max_tool_calls,
        allow_wrapup=bool(args.wrapup),
    )

    try:
        res = run_readonly(req)
        commit_seat_result(run_dir, OWNER_SKILL, "t1", seat, res, update_main=True)
    except (KeyboardInterrupt, SystemExit):
        mark_round_interrupted(run_dir, OWNER_SKILL, "t1")
        raise

    if SHUTDOWN_EVENT.is_set():
        mark_round_interrupted(run_dir, OWNER_SKILL, "t1")
        raise SystemExit(128 + (get_shutdown_signal() or 15))

    with state_lock(run_dir):
        state = load_state(run_dir, expected_owner=OWNER_SKILL)
        state["rounds"]["t1"]["status"] = "completed"
        state["rounds"]["t1"]["finished_at"] = now_iso()
        save_state(run_dir, state)

    print(
        json.dumps(
            {
                "run_dir": str(run_dir),
                "pointer": str(ptr),
                "seat": seat,
                "round": "t1",
                "git_head": head_sha,
                "result": res,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_resume(args: argparse.Namespace) -> None:
    """Continue or fork an existing cli-worker session (enforces same-skill/policy/cwd/seat)."""
    run_dir = resolve_run_dir(NAMESPACE, args.run_dir, args.cwd)
    prompt_text = _read_prompt(args)
    branch = args.branch or "main"

    with state_lock(run_dir):
        state = load_state(run_dir, expected_owner=OWNER_SKILL)
        cwd = Path(state["cwd"])
        if args.cwd and Path(args.cwd).expanduser().resolve() != cwd:
            raise SystemExit(
                f"ERROR: Cross-repo resume forbidden: session cwd is {cwd}, requested {Path(args.cwd).expanduser().resolve()}."
            )
        seat = str(state.get("seat") or (state.get("config") or {}).get("seat") or "")
        if not seat:
            raise SystemExit(f"ERROR: Missing seat in worker state: {run_dir}")
        if args.seat and args.seat != seat:
            raise SystemExit(f"ERROR: Seat mismatch: session belongs to {seat!r}, not {args.seat!r}. Start a new worker instead.")

        cfg = state.get("config") or {}
        round_tag = _next_turn_tag(state.get("rounds", {}))

        if not args.fork:
            assert_branch_not_busy(state, [seat], branch)
            target_branch = branch
            parent_branch = None
        else:
            target_branch = args.branch_name or f"fork-{round_tag}"
            validate_new_branch_name(state, [seat], target_branch)
            parent_branch = branch

        # Ensure the source branch has a verified session baseline
        branch_meta = (state["sessions"].get(seat, {}).get("branches") or {}).get(branch) or {}
        if branch_meta and not branch_meta.get("verified_ok", True):
            raise SystemExit(
                f"ERROR: Source branch {branch!r} has no verified successful turn; start a fresh worker (`run`) instead."
            )

        sid = resolve_branch_session_id(state, seat, branch, strict=True)
        if not sid:
            raise SystemExit(f"ERROR: No session ID available for seat {seat!r} on branch {branch!r}.")

        current_head = _git_head(cwd)
        initial_head = str(state.get("git_head_initial") or "")
        git_head_changed = bool(initial_head and current_head and initial_head != current_head)

        (run_dir / f"prompt_{round_tag}.txt").write_text(prompt_text, encoding="utf-8")
        state["rounds"][round_tag] = {
            "status": "running",
            "pid": os.getpid(),
            "started_at": now_iso(),
            "targets": [seat],
            "fork": bool(args.fork),
            "source_branch": branch,
            "target_branch": target_branch,
            "git_head_changed": git_head_changed,
            "results": {},
        }
        save_state(run_dir, state)

    budget_name = args.budget or cfg.get("budget") or "standard"
    inherited_hard = args.hard_timeout if args.hard_timeout is not None else cfg.get("hard_timeout_s")
    startup_warn_s, hard_timeout_s = resolve_budget(budget_name, inherited_hard)
    max_tool_calls = args.max_tool_calls if args.max_tool_calls is not None else int(cfg.get("max_tool_calls", 40))

    model = args.model if args.model is not None else cfg.get("model")
    effort = args.effort if args.effort is not None else cfg.get("effort")
    fallback = args.fallback if args.fallback is not None else cfg.get("fallback")
    profile = args.profile if args.profile is not None else cfg.get("profile")

    req = ReadOnlyRequest(
        seat=seat,
        round_tag=round_tag,
        prompt_text=prompt_text,
        cwd=cwd,
        run_dir=run_dir,
        model=model or None,
        effort=effort or None,
        fallback=(fallback or None) if seat == "claude" else None,
        profile=(profile or None) if seat == "gpt" else None,
        resume_id=sid,
        fork=bool(args.fork),
        startup_warn_s=startup_warn_s,
        hard_timeout_s=hard_timeout_s,
        max_tool_calls=max_tool_calls,
        allow_wrapup=bool(args.wrapup),
    )

    try:
        res = run_readonly(req)
        commit_seat_result(
            run_dir,
            OWNER_SKILL,
            round_tag,
            seat,
            res,
            target_branch=target_branch,
            parent_branch=parent_branch,
            parent_session_id=sid,
            is_fork=bool(args.fork),
        )
    except (KeyboardInterrupt, SystemExit):
        mark_round_interrupted(run_dir, OWNER_SKILL, round_tag)
        raise

    if SHUTDOWN_EVENT.is_set():
        mark_round_interrupted(run_dir, OWNER_SKILL, round_tag)
        raise SystemExit(128 + (get_shutdown_signal() or 15))

    with state_lock(run_dir):
        state = load_state(run_dir, expected_owner=OWNER_SKILL)
        state["rounds"][round_tag]["status"] = "completed"
        state["rounds"][round_tag]["finished_at"] = now_iso()
        save_state(run_dir, state)

    print(
        json.dumps(
            {
                "run_dir": str(run_dir),
                "seat": seat,
                "round": round_tag,
                "fork": bool(args.fork),
                "branch": target_branch,
                "git_head_changed": git_head_changed,
                "result": res,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_status(args: argparse.Namespace) -> None:
    run_dir = resolve_run_dir(NAMESPACE, args.run_dir, args.cwd)
    snapshot = build_status_snapshot(run_dir, owner_skill=OWNER_SKILL)
    print(json.dumps(snapshot, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only single-seat CLI Worker (Claude / Codex)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Start a fresh read-only worker session")
    p_run.add_argument("--seat", choices=["claude", "gpt"], required=True)
    p_run.add_argument("--cwd", default=os.getcwd())
    p_run.add_argument("--run-dir", default=None)
    p_run.add_argument("--prompt-file", default=None)
    p_run.add_argument("--prompt", default=None)
    p_run.add_argument("--model", default="")
    p_run.add_argument("--effort", default="high")
    p_run.add_argument("--fallback", default="sonnet")
    p_run.add_argument("--profile", default="")
    p_run.add_argument("--budget", choices=["quick", "standard", "deep"], default="standard")
    p_run.add_argument("--hard-timeout", type=int, default=None)
    p_run.add_argument("--max-tool-calls", type=int, default=40)
    p_run.add_argument("--wrapup", action="store_true")
    p_run.set_defaults(func=cmd_run)

    p_res = sub.add_parser("resume", help="Continue or fork an existing read-only worker session")
    p_res.add_argument("--run-dir", default=None)
    p_res.add_argument("--cwd", default=None)
    p_res.add_argument("--seat", choices=["claude", "gpt"], default=None)
    p_res.add_argument("--prompt-file", default=None)
    p_res.add_argument("--prompt", default=None)
    p_res.add_argument("--fork", action="store_true")
    p_res.add_argument("--branch", default="main")
    p_res.add_argument("--branch-name", default=None)
    p_res.add_argument("--model", default=None)
    p_res.add_argument("--effort", default=None)
    p_res.add_argument("--fallback", default=None)
    p_res.add_argument("--profile", default=None)
    p_res.add_argument("--budget", choices=["quick", "standard", "deep"], default=None)
    p_res.add_argument("--hard-timeout", type=int, default=None)
    p_res.add_argument("--max-tool-calls", type=int, default=None)
    p_res.add_argument("--wrapup", action="store_true")
    p_res.set_defaults(func=cmd_resume)

    p_st = sub.add_parser("status", help="Show worker state and progress snapshots")
    p_st.add_argument("--run-dir", default=None)
    p_st.add_argument("--cwd", default=None)
    p_st.set_defaults(func=cmd_status)

    return parser


def main() -> None:
    install_signal_handlers()
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
