#!/usr/bin/env python3
"""Context guard hook for Claude Code (PostToolUse and UserPromptSubmit).

Reads the session transcript, estimates how full the context window is, and once
the share reaches the threshold (default 70%) injects a reminder telling the
model to hand off to a fresh session and clear this one (see CLAUDE.md).

A hook cannot run /clear itself. It only adds context; the model then calls the
start_session and clear_session tools.

Design rules:
  * Fail open. Any error exits 0 with no output, so the guard never blocks work.
  * Standard library only.
  * Reads only the tail of the transcript, so it stays cheap on every tool call.

Environment overrides:
  TEASMART_CONTEXT_GUARD=0          turn the guard off
  TEASMART_CONTEXT_WINDOW=<tokens>  context window size (default 1000000)
  TEASMART_CONTEXT_THRESHOLD=<0-1>  share that triggers the reminder (default 0.70)
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

DEFAULT_WINDOW = 1_000_000
DEFAULT_THRESHOLD = 0.70
# Remind again only after the context grew by this share of the window.
REMIND_STEP = 0.02
TAIL_BYTES = 600_000


def read_tail(path: str, size: int = TAIL_BYTES) -> list[str]:
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        end = handle.tell()
        handle.seek(max(0, end - size))
        data = handle.read()
    lines = data.decode("utf-8", errors="replace").splitlines()
    # The first line may be cut in half when we started mid-file.
    return lines[1:] if end > size else lines


def latest_context_tokens(path: str) -> int | None:
    for line in reversed(read_tail(path)):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("isSidechain"):
            continue
        message = row.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        usage = message.get("usage")
        if not isinstance(usage, dict):
            continue
        total = sum(
            int(usage.get(key) or 0)
            for key in (
                "input_tokens",
                "cache_creation_input_tokens",
                "cache_read_input_tokens",
            )
        )
        if total > 0:
            return total
    return None


def env_float(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def state_path(session_id: str) -> str:
    safe = "".join(ch for ch in session_id if ch.isalnum() or ch in "-_") or "unknown"
    return os.path.join(tempfile.gettempdir(), f"teasmart-context-guard-{safe}.json")


def already_reminded(session_id: str, tokens: int, window: int) -> bool:
    try:
        with open(state_path(session_id), encoding="utf-8") as handle:
            last = int(json.load(handle).get("tokens", 0))
    except (OSError, ValueError, AttributeError):
        return False
    return tokens < last + REMIND_STEP * window


def remember(session_id: str, tokens: int) -> None:
    try:
        with open(state_path(session_id), "w", encoding="utf-8") as handle:
            json.dump({"tokens": tokens}, handle)
    except OSError:
        pass


def build_message(tokens: int, window: int, share: float, threshold: float) -> str:
    return (
        f"[context-guard] context ใช้ไป {share * 100:.0f}% ({tokens:,} จาก {window:,} โทเคน) "
        f"ถึงเกณฑ์ {threshold * 100:.0f}% ตาม CLAUDE.md ให้ส่งต่อไป session ใหม่ตามลำดับนี้ "
        "ห้ามเริ่มงานใหม่:\n"
        "1. จบเฉพาะขั้นที่ค้างอยู่ให้ถึงจุดที่ทดสอบผ่านและปลอดภัยที่จะหยุด\n"
        "2. อัปเดต docs/STATE.md ถ้ามีงานที่เสร็จและผ่านเทสต์ให้ commit ตามกฎ AGENTS.md "
        "ส่วนการ push ต้องเป็นไปตามที่ผู้ใช้อนุมัติไว้ อย่า commit งานที่ยังไม่ผ่าน "
        "ให้เขียนลงในบันทึกส่งต่อแทน\n"
        "3. เรียก mcp__ccd_session__start_session (initiation user_asked, context fresh) "
        "โดย prompt เป็นบันทึกส่งต่อ ระบุเป้าหมาย สถานะ ไฟล์และ branch ที่เกี่ยว ขั้นถัดไป "
        "และคำสั่งตรวจ พร้อมสั่งให้ session ใหม่อ่าน AGENTS.md กับ docs/STATE.md ก่อน\n"
        "4. บอกผู้ใช้หนึ่งบรรทัดว่าส่งต่อไป session ใหม่แล้ว จากนั้นเรียก "
        "mcp__ccd_session_mgmt__clear_session ด้วย session_id เป็น self เป็นขั้นสุดท้าย\n"
        "ถ้าเครื่องมือถูกปฏิเสธหรือไม่พร้อมใช้ ให้บอกผู้ใช้ให้พิมพ์ /clear เอง "
        "และห้ามสร้างงานซ้ำจากบันทึกส่งต่อเดียวกันสองครั้ง"
    )


def main() -> int:
    if os.environ.get("TEASMART_CONTEXT_GUARD", "1") == "0":
        return 0
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(payload, dict) or payload.get("agent_id"):
        # Subagents have their own context; only the main thread is guarded.
        return 0
    transcript = payload.get("transcript_path")
    if not isinstance(transcript, str) or not os.path.isfile(transcript):
        return 0

    tokens = latest_context_tokens(transcript)
    if tokens is None:
        return 0
    window = int(env_float("TEASMART_CONTEXT_WINDOW", DEFAULT_WINDOW))
    threshold = env_float("TEASMART_CONTEXT_THRESHOLD", DEFAULT_THRESHOLD)
    share = tokens / window
    if share < threshold:
        return 0

    session_id = str(payload.get("session_id") or "unknown")
    if already_reminded(session_id, tokens, window):
        return 0

    event = payload.get("hook_event_name")
    if event not in ("PostToolUse", "UserPromptSubmit"):
        event = "PostToolUse"
    output = {
        "hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": build_message(tokens, window, share, threshold),
        }
    }
    # ensure_ascii escapes the Thai text, because stdout on Windows is often cp1252
    # and cannot encode it. The harness decodes the escapes back to Thai.
    sys.stdout.write(json.dumps(output, ensure_ascii=True))
    sys.stdout.flush()
    # Record the reminder only after it was written, so a failed write never
    # silences the next attempt.
    remember(session_id, tokens)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # fail open: the guard must never block work
        sys.exit(0)
