#!/usr/bin/env python3
"""Context-isolated wrapper for delegating tasks to the Codex CLI.

All streaming JSONL events and stderr are written to log files on disk.
Stdout emits only session_id, status, log paths, and the final message
(with truncation protection) so the caller's context stays clean.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

ENV_BEGIN = b"__CODEX_DELEGATE_ENV_BEGIN__\x00"
ENV_END = b"__CODEX_DELEGATE_ENV_END__\x00"

PROXY_KEYS = (
    "http_proxy",
    "https_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "all_proxy",
    "ALL_PROXY",
    "no_proxy",
    "NO_PROXY",
)

EXTRA_ENV_KEYS = (
    "CODEX_HOME",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
)

DEFAULT_MAX_CHARS = 8000


def _probe_interactive_env() -> dict[str, str]:
    """Read PATH and proxy/auth env vars from an interactive shell cleanly."""
    shell = os.environ.get("SHELL") or "/bin/bash"
    if not Path(shell).exists():
        shell = "/bin/bash"
    probe_cmd = (
        'printf "__CODEX_DELEGATE_ENV_BEGIN__\\0"; '
        'env -0; '
        'printf "__CODEX_DELEGATE_ENV_END__\\0"'
    )
    try:
        proc = subprocess.run(
            [shell, "-ic", probe_cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except Exception:
        return {}

    raw = proc.stdout
    start = raw.find(ENV_BEGIN)
    if start == -1:
        return {}
    start += len(ENV_BEGIN)
    end = raw.find(ENV_END, start)
    if end == -1:
        return {}

    parsed: dict[str, str] = {}
    for entry in raw[start:end].split(b"\x00"):
        if b"=" not in entry:
            continue
        k_b, v_b = entry.split(b"=", 1)
        try:
            parsed[k_b.decode("utf-8", errors="ignore")] = v_b.decode(
                "utf-8", errors="ignore"
            )
        except Exception:
            continue
    return parsed


def build_runtime_env(codex_bin_override: str | None = None) -> tuple[str, dict[str, str]]:
    """Locate the codex binary and assemble an environment with proxy/auth vars."""
    env = os.environ.copy()
    has_proxy = any(env.get(k) for k in PROXY_KEYS)
    codex_bin = codex_bin_override or env.get("CODEX_BIN") or shutil.which("codex")

    if not codex_bin:
        for candidate in (
            Path.home() / ".local" / "bin" / "codex",
            Path("/usr/local/bin/codex"),
        ):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                codex_bin = str(candidate)
                break

    if not codex_bin or not has_proxy:
        probed = _probe_interactive_env()
        if probed:
            if "PATH" in probed:
                existing = env.get("PATH", "")
                env["PATH"] = (
                    f"{probed['PATH']}:{existing}" if existing else probed["PATH"]
                )
            for key in (*PROXY_KEYS, *EXTRA_ENV_KEYS):
                if key not in env and key in probed and probed[key]:
                    env[key] = probed[key]
            if not codex_bin:
                codex_bin = shutil.which("codex", path=env.get("PATH"))

    if not codex_bin:
        raise FileNotFoundError(
            "codex binary not found in PATH or interactive shell. "
            "Set CODEX_BIN or install @openai/codex."
        )

    return codex_bin, env


def resolve_prompt(prompt_arg: str | None, prompt_file: str | None) -> str | None:
    if prompt_file:
        return Path(prompt_file).read_text(encoding="utf-8")
    if prompt_arg == "-":
        return sys.stdin.read()
    return prompt_arg


def make_log_paths(log_dir: str | None, tag: str) -> tuple[Path, Path, Path]:
    base = Path(
        log_dir
        or os.environ.get("CODEX_DELEGATE_LOG_DIR")
        or "/tmp/codex-delegate"
    )
    base.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    short_id = uuid.uuid4().hex[:6]
    prefix = base / f"{stamp}-{tag}-{short_id}"
    return (
        Path(f"{prefix}.jsonl"),
        Path(f"{prefix}.err"),
        Path(f"{prefix}.last.txt"),
    )


def parse_jsonl_metadata(jsonl_path: Path) -> dict[str, Any]:
    """Extract thread_id and light event stats without loading payloads into context."""
    thread_id: str | None = None
    event_count = 0
    errors: list[str] = []
    if not jsonl_path.exists():
        return {"thread_id": None, "events": 0, "errors": []}

    with jsonl_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            event_count += 1
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            if thread_id is None and isinstance(ev.get("thread_id"), str):
                thread_id = ev["thread_id"]
            ev_type = str(ev.get("type", ""))
            if "error" in ev_type or "failed" in ev_type:
                msg = ev.get("message") or ev.get("error") or ev
                errors.append(str(msg)[:300])

    return {
        "thread_id": thread_id,
        "events": event_count,
        "errors": errors[:5],
    }


def run_codex_command(
    cmd: list[str],
    *,
    env: dict[str, str],
    cwd: str | None,
    tag: str,
    log_dir: str | None,
    max_chars: int,
    as_json: bool,
    timeout: int | None,
) -> int:
    jsonl_path, err_path, last_path = make_log_paths(log_dir, tag)
    full_cmd = [*cmd, "--json", "-o", str(last_path)]

    with jsonl_path.open("wb") as out_f, err_path.open("wb") as err_f:
        try:
            proc = subprocess.run(
                full_cmd,
                env=env,
                cwd=cwd,
                stdout=out_f,
                stderr=err_f,
                timeout=timeout,
                check=False,
            )
            exit_code = proc.returncode
            timed_out = False
        except subprocess.TimeoutExpired:
            exit_code = 124
            timed_out = True

    meta = parse_jsonl_metadata(jsonl_path)
    last_text = ""
    if last_path.exists():
        last_text = last_path.read_text(encoding="utf-8", errors="replace").strip()

    truncated = False
    display_text = last_text
    if len(display_text) > max_chars:
        display_text = display_text[:max_chars]
        truncated = True

    stderr_tail = ""
    if exit_code != 0 and err_path.exists():
        err_lines = err_path.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines()
        stderr_tail = "\n".join(err_lines[-20:])[:1500]

    payload: dict[str, Any] = {
        "session_id": meta["thread_id"],
        "status": "timeout" if timed_out else ("ok" if exit_code == 0 else "error"),
        "exit_code": exit_code,
        "events": meta["events"],
        "log_jsonl": str(jsonl_path),
        "log_err": str(err_path),
        "last_message_file": str(last_path),
        "truncated": truncated,
        "last_message": display_text,
    }
    if meta["errors"]:
        payload["event_errors"] = meta["errors"]
    if stderr_tail:
        payload["stderr_tail"] = stderr_tail

    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"session_id: {payload['session_id'] or '(unknown)'}")
        print(f"status: {payload['status']} (exit={exit_code}, events={meta['events']})")
        print(f"log_jsonl: {jsonl_path}")
        if truncated:
            print(f"last_message_file: {last_path} (truncated to {max_chars} chars)")
        if meta["errors"]:
            print("event_errors:")
            for err in meta["errors"]:
                print(f"  - {err}")
        if stderr_tail:
            print("--- stderr (tail) ---")
            print(stderr_tail)
        print("--- last_message ---")
        print(display_text or "(empty)")

    return exit_code


def cmd_inspect(args: argparse.Namespace) -> int:
    path = Path(args.log_jsonl)
    if not path.exists():
        print(f"log not found: {path}", file=sys.stderr)
        return 1

    events: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
                if isinstance(ev, dict):
                    events.append(ev)
            except json.JSONDecodeError:
                continue

    if args.commands:
        for ev in events:
            item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
            if item.get("type") == "command_execution" and ev.get("type") == "item.completed":
                cmd = item.get("command", "")
                code = item.get("exit_code")
                print(f"[exit={code}] {cmd}")
        return 0

    if args.errors:
        found = False
        for ev in events:
            ev_type = str(ev.get("type", ""))
            item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
            failed_cmd = (
                item.get("type") == "command_execution"
                and ev.get("type") == "item.completed"
                and item.get("exit_code") not in (None, 0)
            )
            if "error" in ev_type or "failed" in ev_type or failed_cmd:
                found = True
                print(json.dumps(ev, ensure_ascii=False)[:600])
        if not found:
            print("(no errors found in jsonl)")
        return 0

    for ev in events[-args.tail :]:
        ev_type = ev.get("type", "?")
        item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
        item_type = item.get("type", "")
        summary = ""
        if item_type == "command_execution":
            summary = f"cmd={item.get('command', '')[:120]} exit={item.get('exit_code')}"
        elif item_type == "agent_message":
            summary = str(item.get("text", ""))[:160].replace("\n", " ")
        elif "thread_id" in ev:
            summary = f"thread_id={ev['thread_id']}"
        elif "usage" in ev:
            summary = f"usage={ev['usage']}"
        print(f"{ev_type} {item_type} {summary}".strip())
    return 0


def add_common_exec_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("-m", "--model", help="Codex model override")
    p.add_argument("-C", "--cd", help="Working directory for the session")
    p.add_argument("--worktree", action="store_true", help="Run in a managed Git worktree")
    p.add_argument("--output-schema", help="Path to JSON Schema for final response")
    p.add_argument("-i", "--image", action="append", default=[], help="Attach image file")
    p.add_argument("-c", "--config", action="append", default=[], help="Codex -c key=value override")
    p.add_argument("--ephemeral", action="store_true", help="Do not persist session files")
    p.add_argument("--prompt-file", help="Read prompt from file instead of positional arg")
    p.add_argument("--log-dir", help="Directory for jsonl/err/last-message logs")
    p.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS, help="Max chars of last_message to print")
    p.add_argument("--timeout", type=int, default=None, help="Optional timeout in seconds")
    p.add_argument("--json", dest="as_json", action="store_true", help="Emit wrapper summary as JSON")
    p.add_argument("--codex-bin", help="Explicit path to codex executable")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Context-isolated wrapper around Codex CLI."
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_start = sub.add_parser("start", help="Start a new Codex session (codex exec)")
    add_common_exec_flags(p_start)
    p_start.add_argument(
        "-s",
        "--sandbox",
        choices=("read-only", "workspace-write", "danger-full-access"),
        default="read-only",
        help="Codex sandbox policy (default: read-only)",
    )
    p_start.add_argument("--add-dir", action="append", default=[], help="Additional writable directories")
    p_start.add_argument("--approve-for-me", action="store_true", help="Pass --approve-for-me to codex exec")
    p_start.add_argument("prompt", nargs="?", help="Prompt text, or '-' to read from stdin")

    p_reply = sub.add_parser("reply", help="Continue an existing Codex session (codex exec resume)")
    add_common_exec_flags(p_reply)
    p_reply.add_argument("--last", action="store_true", help="Resume the most recent session")
    p_reply.add_argument("session_id", nargs="?", help="Session/thread UUID (omit when using --last)")
    p_reply.add_argument("prompt", nargs="?", help="Follow-up prompt, or '-' to read from stdin")

    p_fork = sub.add_parser("fork", help="Fork an existing Codex session (codex exec fork)")
    add_common_exec_flags(p_fork)
    p_fork.add_argument("session_id", help="Session/thread UUID to fork")
    p_fork.add_argument("prompt", nargs="?", help="Prompt for the forked branch")

    p_review = sub.add_parser("review", help="Run Codex repository review (codex exec review)")
    add_common_exec_flags(p_review)
    p_review.add_argument("--uncommitted", action="store_true", help="Review uncommitted changes")
    p_review.add_argument("--base", help="Review changes against base branch")
    p_review.add_argument("--commit", help="Review a specific commit SHA")
    p_review.add_argument("--title", help="Optional title for the review")
    p_review.add_argument("prompt", nargs="?", help="Optional custom review instructions")

    p_inspect = sub.add_parser("inspect", help="Inspect a saved .jsonl log concisely")
    p_inspect.add_argument("log_jsonl", help="Path to the .jsonl log file")
    p_inspect.add_argument("--commands", action="store_true", help="List executed commands and exit codes")
    p_inspect.add_argument("--errors", action="store_true", help="Show error events and failed commands")
    p_inspect.add_argument("--tail", type=int, default=15, help="Show last N event summaries (default: 15)")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.subcommand == "inspect":
        return cmd_inspect(args)

    try:
        codex_bin, env = build_runtime_env(args.codex_bin)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 127

    cmd = [codex_bin, "exec"]

    def append_shared(target: list[str]) -> None:
        if args.model:
            target.extend(["-m", args.model])
        if args.worktree:
            target.append("--worktree")
        if args.output_schema:
            target.extend(["--output-schema", args.output_schema])
        if args.ephemeral:
            target.append("--ephemeral")
        for img in args.image:
            target.extend(["-i", img])
        for cfg in args.config:
            target.extend(["-c", cfg])

    cwd = args.cd

    if args.subcommand == "start":
        cmd.extend(["-s", args.sandbox])
        if args.approve_for_me:
            cmd.append("--approve-for-me")
        if args.cd:
            cmd.extend(["-C", args.cd])
        for extra_dir in args.add_dir:
            cmd.extend(["--add-dir", extra_dir])
        append_shared(cmd)
        prompt = resolve_prompt(args.prompt, args.prompt_file)
        if not prompt:
            parser.error("start requires a prompt (positional, '-', or --prompt-file)")
        cmd.append(prompt)
        tag = "start"

    elif args.subcommand == "reply":
        cmd.append("resume")
        append_shared(cmd)
        if args.last:
            cmd.append("--last")
            # If user passed a single positional arg with --last, treat it as prompt.
            prompt_raw = args.prompt if args.prompt is not None else args.session_id
        else:
            if not args.session_id:
                parser.error("reply requires session_id (or pass --last)")
            cmd.append(args.session_id)
            prompt_raw = args.prompt
        prompt = resolve_prompt(prompt_raw, args.prompt_file)
        if not prompt:
            parser.error("reply requires a prompt (positional, '-', or --prompt-file)")
        cmd.append(prompt)
        tag = "reply"

    elif args.subcommand == "fork":
        cmd.append("fork")
        append_shared(cmd)
        cmd.append(args.session_id)
        prompt = resolve_prompt(args.prompt, args.prompt_file)
        if prompt:
            cmd.append(prompt)
        tag = "fork"

    elif args.subcommand == "review":
        cmd.append("review")
        append_shared(cmd)
        if args.uncommitted:
            cmd.append("--uncommitted")
        if args.base:
            cmd.extend(["--base", args.base])
        if args.commit:
            cmd.extend(["--commit", args.commit])
        if args.title:
            cmd.extend(["--title", args.title])
        prompt = resolve_prompt(args.prompt, args.prompt_file)
        if prompt:
            cmd.append(prompt)
        tag = "review"

    else:
        parser.error(f"unknown subcommand: {args.subcommand}")
        return 2

    return run_codex_command(
        cmd,
        env=env,
        cwd=cwd,
        tag=tag,
        log_dir=args.log_dir,
        max_chars=args.max_chars,
        as_json=args.as_json,
        timeout=args.timeout,
    )


if __name__ == "__main__":
    raise SystemExit(main())
