"""Command runner that captures stdout/stderr, shelves full output, and returns compact summaries."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from ctx_shelf.store import ShelfStore, format_bytes, normalize_text, split_lines

DEFAULT_TIMEOUT_S = 120.0
DEFAULT_MAX_CHARS = 2500

_ANSI_RE = re.compile(
    r"\x1b(?:"
    r"\[[0-?]*[ -/]*[@-~]"
    r"|\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|[@-Z\\-_]"
    r")"
)

_HIGH_SIGNAL_ERROR_RE = re.compile(
    r"\b(?:error|err|fail(?:ed|ure|ing)?|exception|traceback|panic|fatal|assert(?:ion)?)\b",
    re.IGNORECASE,
)
_WARN_SIGNAL_RE = re.compile(r"\b(?:warning|warn)\b", re.IGNORECASE)


def strip_ansi(text: str) -> str:
    """Remove ANSI/VT100 escape sequences from terminal output."""
    return _ANSI_RE.sub("", text)


def _to_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _kill_process_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass


def _extract_signal_lines(lines: list[str], max_items: int = 12) -> list[tuple[int, str]]:
    """Extract high-signal error/failure/warning lines with 1-based line numbers."""
    errors: list[tuple[int, str]] = []
    warnings: list[tuple[int, str]] = []
    for idx, line in enumerate(lines, start=1):
        if _HIGH_SIGNAL_ERROR_RE.search(line):
            errors.append((idx, line))
        elif _WARN_SIGNAL_RE.search(line):
            warnings.append((idx, line))
    combined = errors[:max_items]
    if len(combined) < max_items:
        combined.extend(warnings[: max_items - len(combined)])
    combined.sort(key=lambda pair: pair[0])
    return combined


def _clip_line(line: str, limit: int = 180) -> str:
    if len(line) <= limit:
        return line
    return line[: limit - 3] + "..."


def _saved_percent(summary_chars: int, total_bytes: int) -> int:
    if total_bytes <= 0:
        return 0
    saved = 100.0 * (1.0 - (summary_chars / float(total_bytes)))
    return max(0, min(99, int(round(saved))))


def _build_summary(
    store: ShelfStore,
    source_id: str,
    lines: list[str],
    byte_count: int,
    exit_code: int,
    timed_out: bool,
    duration_ms: int,
    query: str | None,
    max_chars: int,
) -> str:
    status = "exit=-1 (TIMED OUT)" if timed_out else f"exit={exit_code}"
    base_header = f"[{source_id}] {status} | {duration_ms}ms | {len(lines)} lines ({format_bytes(byte_count)})"
    hint = (
        f"Hint: search_output(query=..., source_id=\"{source_id}\") "
        f"or read_slice(source_id=\"{source_id}\", start_line=1, end_line=100)"
    )

    def finalize(body: str, include_hint: bool) -> str:
        tail = f"\n{hint}" if include_hint else ""
        # Estimate saved % against stored byte_count (provisional header width + body + tail)
        est_len = len(base_header) + 16 + len(body) + len(tail)
        saved = _saved_percent(est_len, byte_count)
        header = f"{base_header} | saved ~{saved}%" if byte_count > 0 else base_header

        full = f"{header}\n{body}{tail}" if body else f"{header}{tail}"
        if len(full) <= max_chars:
            return full

        # Trim body cleanly while preserving header and hint.
        budget = max_chars - len(header) - len(tail) - 18
        if budget <= 0:
            return full[:max_chars]
        clipped_body = body[:budget].rstrip() + "\n[summary capped]"
        return f"{header}\n{clipped_body}{tail}"[:max_chars]

    # Case 1: explicit query requested -> return immediate search matches.
    if query and query.strip():
        search_budget = max(240, max_chars - len(base_header) - len(hint) - 40)
        res = store.search(
            query.strip(),
            source_id=source_id,
            limit=8,
            context_lines=1,
            max_chars=search_budget,
        )
        return finalize(res["text"], include_hint=True)

    # Case 2: empty output.
    if not lines:
        return finalize("(no output)", include_hint=False)

    # Case 3: small output fits directly within max_chars.
    direct_lines = [f"L{idx}: {line}" for idx, line in enumerate(lines, start=1)]
    direct_body = "\n".join(direct_lines)
    if len(base_header) + 20 + len(direct_body) <= max_chars:
        return finalize(direct_body, include_hint=False)

    # Case 4: large output -> high-signal errors/warnings + head + tail + hint.
    sections: list[str] = []
    signal_lines = _extract_signal_lines(lines, max_items=12)
    if signal_lines:
        sec = ["Key matches (errors/warnings):"]
        for ln, text in signal_lines:
            sec.append(f"  L{ln}: {_clip_line(text)}")
        sections.append("\n".join(sec))

    head_count = min(8, len(lines))
    head_sec = [f"Head (L1-L{head_count}):"]
    for ln in range(1, head_count + 1):
        head_sec.append(f"  L{ln}: {_clip_line(lines[ln - 1])}")
    sections.append("\n".join(head_sec))

    tail_start = max(head_count + 1, len(lines) - 11)
    if tail_start <= len(lines):
        tail_sec = [f"Tail (L{tail_start}-L{len(lines)}):"]
        for ln in range(tail_start, len(lines) + 1):
            tail_sec.append(f"  L{ln}: {_clip_line(lines[ln - 1])}")
        sections.append("\n".join(tail_sec))

    body = "\n".join(sections)
    return finalize(body, include_hint=True)


def run_captured(
    store: ShelfStore,
    command: str,
    cwd: str | None = None,
    query: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_chars: int = DEFAULT_MAX_CHARS,
    label: str | None = None,
) -> dict[str, Any]:
    """Execute a shell command, store its full output in ShelfStore, and return a compact summary."""
    if not command or not command.strip():
        raise ValueError("command must not be empty")

    resolved_cwd: str | None = None
    if cwd is not None and cwd.strip():
        cwd_path = Path(cwd).expanduser()
        if not cwd_path.exists():
            raise ValueError(f"cwd does not exist: {cwd_path}")
        if not cwd_path.is_dir():
            raise ValueError(f"cwd is not a directory: {cwd_path}")
        resolved_cwd = str(cwd_path.resolve())

    eff_timeout = float(timeout_s)
    if eff_timeout <= 0:
        raise ValueError("timeout_s must be positive")
    eff_max_chars = max(250, min(int(max_chars), 20000))

    start_mono = time.monotonic()
    timed_out = False
    raw_output = ""
    exit_code = -1

    proc = subprocess.Popen(
        command,
        shell=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        cwd=resolved_cwd,
        start_new_session=True,
    )

    try:
        stdout_text, _ = proc.communicate(timeout=eff_timeout)
        raw_output = _to_text(stdout_text)
        exit_code = int(proc.returncode if proc.returncode is not None else -1)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = -1
        pre_out = _to_text(exc.output)
        _kill_process_group(proc.pid, signal.SIGTERM)
        try:
            tail_out, _ = proc.communicate(timeout=0.5)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc.pid, signal.SIGKILL)
            tail_out, _ = proc.communicate(timeout=2.0)
        final_out = _to_text(tail_out)
        # On POSIX CPython, the follow-up communicate() returns the full buffered
        # output including pre-timeout bytes; prefer it if it starts with pre_out.
        if pre_out and not final_out.startswith(pre_out):
            raw_output = pre_out + final_out
        else:
            raw_output = final_out or pre_out

    duration_ms = int((time.monotonic() - start_mono) * 1000)
    cleaned = normalize_text(strip_ansi(raw_output))
    lines = split_lines(cleaned)
    source_label = label.strip() if label and label.strip() else command.strip()[:80]

    meta = store.put_source(
        content=cleaned,
        kind="command",
        label=source_label,
        command=command,
        cwd=resolved_cwd,
        exit_code=exit_code,
        duration_ms=duration_ms,
    )

    summary = _build_summary(
        store=store,
        source_id=meta["source_id"],
        lines=lines,
        byte_count=meta["byte_count"],
        exit_code=exit_code,
        timed_out=timed_out,
        duration_ms=duration_ms,
        query=query,
        max_chars=eff_max_chars,
    )

    return {
        **meta,
        "timed_out": timed_out,
        "summary": summary,
    }
