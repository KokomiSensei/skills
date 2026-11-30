---
name: codex-delegate
description: Delegate coding, research, or review tasks to the local Codex CLI via a context-isolated wrapper.
disable-model-invocation: true
---

# Codex Delegate

You may delegate work to the local `codex` CLI through [`scripts/codex_run.py`](./scripts/codex_run.py), so Codex's intermediate tool calls, reasoning, and command output stay on disk instead of entering your context window.

The default model to use is `gpt-6.2-astra` with `high` thinking effort. If it is unavailable, ask the user to confirm an alternative model before proceeding.

## Execution rules

- Run every `codex_run.py` call with `BypassSandbox: true` (Codex needs network access, `~/.codex` auth, and local proxy variables).
- Invoke the wrapper directly: `python3 ~/.agents/skills/codex-delegate/scripts/codex_run.py ...`. The wrapper locates `codex` and inherits proxy/auth variables automatically, redirects `--json` events and `stderr` to `/tmp/codex-delegate/`, and prints only `session_id`, status, log path, and the final message.
- Keep `session_id` in your notes for follow-up turns in the same conversation.
- Set `NotificationTimeoutSeconds` or other similar version of settings that are available to you when delegating non-trivial work so long runs notify cleanly without polling.

## Commands

### Start a new session

Default sandbox is `read-only`. Grant `workspace-write` only when Codex should edit files; add `--worktree` when Codex should work in an isolated Git worktree to avoid conflicting with your edits.

```bash
python3 ~/.agents/skills/codex-delegate/scripts/codex_run.py start \
  -C /path/to/repo \
  -s read-only \
  "Your concise task prompt. Ask for a concise final summary."
```

For multi-line prompts, pass `--prompt-file <path>` (write the brief to a scratch file first) or `-` with stdin.

### Continue an existing session

```bash
python3 ~/.agents/skills/codex-delegate/scripts/codex_run.py reply \
  -C /path/to/repo \
  <session_id> \
  "Follow-up instructions"
```

### Fork a session

Branch an existing session into a new `session_id` to explore an alternative approach without polluting the original thread:

```bash
python3 ~/.agents/skills/codex-delegate/scripts/codex_run.py fork \
  -C /path/to/repo \
  <session_id> \
  "Alternative direction to explore"
```

### Code review

```bash
python3 ~/.agents/skills/codex-delegate/scripts/codex_run.py review \
  -C /path/to/repo \
  --uncommitted
```

Also supports `--base <branch>`, `--commit <sha>`, and an optional custom review prompt.

## Keeping output tight

- Instruct Codex in the prompt to return a concise final report (findings, changed files, test results) — the wrapper captures only that final message.
- Pass `--output-schema <schema.json>` when you want strict structured JSON back.
- Adjust `--max-chars` (default `8000`) if a longer final report is expected; when truncated, read `last_message_file` selectively.

## Troubleshooting failed runs

Inspect the saved `.jsonl` log with the wrapper instead of reading the raw file:

```bash
python3 ~/.agents/skills/codex-delegate/scripts/codex_run.py inspect <log_jsonl> --errors
python3 ~/.agents/skills/codex-delegate/scripts/codex_run.py inspect <log_jsonl> --commands
python3 ~/.agents/skills/codex-delegate/scripts/codex_run.py inspect <log_jsonl> --tail 15
```

## Verification

A delegated task is complete when `status: ok` is returned, `session_id` is recorded if follow-up may be needed, and — for `workspace-write` tasks — you have verified the resulting diff or tests yourself.
