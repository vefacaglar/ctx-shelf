"""Local SQLite WAL + FTS5 shelf store for captured command outputs and indexed files."""

from __future__ import annotations

import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

DEFAULT_TTL_HOURS = 24.0
DEFAULT_MAX_SOURCES = 200
CHUNK_MAX_LINES = 50
CHUNK_MAX_BYTES = 3000
DEFAULT_SEARCH_MAX_CHARS = 6000
DEFAULT_SLICE_MAX_CHARS = 6000
DEFAULT_MAX_FILE_MB = 20.0
DEFAULT_SLICE_WINDOW = 120
MAX_OUTLINE_LINES = 25
BINARY_SNIFF_BYTES = 8192

_OUTLINE_RE = re.compile(
    r"^(?:"
    r"\s{0,3}#{1,6}\s+\S"
    r"|\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:static\s+)?"
    r"(?:class|def|func|fn|struct|enum|interface|type|function)\s+[A-Za-z_]\w*"
    r")"
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    label TEXT NOT NULL,
    command TEXT,
    cwd TEXT,
    path TEXT,
    exit_code INTEGER,
    duration_ms INTEGER,
    line_count INTEGER NOT NULL,
    byte_count INTEGER NOT NULL,
    created_at REAL NOT NULL,
    content TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL,
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    text TEXT NOT NULL,
    FOREIGN KEY(source_id) REFERENCES sources(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_chunks_source ON chunks(source_id, start_line);
CREATE INDEX IF NOT EXISTS idx_sources_created ON sources(created_at);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    text,
    content='chunks',
    content_rowid='id',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;

CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO chunks_fts(rowid, text) VALUES (new.id, new.text);
END;
"""


def default_db_path() -> Path:
    """Return the configured or default SQLite database path."""
    env_path = os.environ.get("CTX_SHELF_DB", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return Path.home() / ".local" / "share" / "ctx-shelf" / "store.db"


def default_ttl_hours() -> float:
    """Return the configured or default TTL in hours."""
    raw = os.environ.get("CTX_SHELF_TTL_HOURS", "").strip()
    if not raw:
        return DEFAULT_TTL_HOURS
    try:
        value = float(raw)
        return value if value >= 0 else DEFAULT_TTL_HOURS
    except ValueError:
        return DEFAULT_TTL_HOURS


def normalize_text(text: str) -> str:
    """Normalize CRLF/CR line endings to LF."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def split_lines(text: str) -> list[str]:
    """Split normalized text into lines matching 1-based editor line numbering."""
    if not text:
        return []
    return normalize_text(text).splitlines()


def chunk_lines(
    lines: list[str],
    max_lines: int = CHUNK_MAX_LINES,
    max_bytes: int = CHUNK_MAX_BYTES,
) -> list[tuple[int, int, str]]:
    """Group lines into 1-based inclusive (start_line, end_line, text) chunks."""
    if not lines:
        return []

    chunks: list[tuple[int, int, str]] = []
    buf: list[str] = []
    buf_bytes = 0
    start_line = 1

    for idx, line in enumerate(lines, start=1):
        line_bytes = len(line.encode("utf-8")) + 1
        if buf and (len(buf) >= max_lines or buf_bytes + line_bytes > max_bytes):
            chunks.append((start_line, idx - 1, "\n".join(buf)))
            buf = [line]
            buf_bytes = line_bytes
            start_line = idx
        else:
            buf.append(line)
            buf_bytes += line_bytes

    if buf:
        chunks.append((start_line, len(lines), "\n".join(buf)))

    return chunks


def extract_outline(lines: list[str], max_items: int = MAX_OUTLINE_LINES) -> list[str]:
    """Extract up to max_items structural outline lines with 1-based line numbers."""
    outline: list[str] = []
    for idx, line in enumerate(lines, start=1):
        if _OUTLINE_RE.match(line):
            cleaned = line.strip()
            if len(cleaned) > 120:
                cleaned = cleaned[:117] + "..."
            outline.append(f"L{idx}: {cleaned}")
            if len(outline) >= max_items:
                break
    return outline


def format_bytes(num_bytes: int) -> str:
    """Format byte count into a compact human-readable string."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def _fts_tokens(query: str) -> list[str]:
    """Extract FTS5-safe quoted terms from a free-text query."""
    tokens: list[str] = []
    for raw in query.strip().split():
        cleaned = raw.strip("\"'")
        if cleaned and any(ch.isalnum() for ch in cleaned):
            escaped = cleaned.replace('"', '""')
            tokens.append(f'"{escaped}"')
    return tokens


def _match_tokens(query: str) -> list[str]:
    """Extract lowercase search terms for line-level scoring and fallback."""
    out: list[str] = []
    for raw in query.strip().split():
        cleaned = raw.strip("\"'").lower()
        if cleaned:
            out.append(cleaned)
    return out


class ShelfStore:
    """SQLite WAL + FTS5 store for captured command outputs and indexed files."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        ttl_hours: float | None = None,
        max_sources: int = DEFAULT_MAX_SOURCES,
    ) -> None:
        self.db_path = Path(db_path).expanduser() if db_path is not None else default_db_path()
        self.ttl_hours = default_ttl_hours() if ttl_hours is None else float(ttl_hours)
        self.max_sources = int(max_sources)
        self._conn = self._open_db()
        if self.ttl_hours > 0 or self.max_sources > 0:
            self.purge_expired()

    def _open_db(self) -> sqlite3.Connection:
        if str(self.db_path) != ":memory:":
            parent = self.db_path.parent
            existed = parent.exists()
            parent.mkdir(parents=True, exist_ok=True)
            if not existed:
                try:
                    os.chmod(parent, 0o700)
                except OSError:
                    pass

        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.executescript(_SCHEMA_SQL)
        return conn

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None  # type: ignore[assignment]

    def __enter__(self) -> ShelfStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _delete_source_ids(self, ids: list[str]) -> int:
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self._conn:
            # Explicitly delete chunks first so AFTER DELETE FTS5 triggers always fire.
            self._conn.execute(f"DELETE FROM chunks WHERE source_id IN ({placeholders})", ids)
            cur = self._conn.execute(f"DELETE FROM sources WHERE id IN ({placeholders})", ids)
            return cur.rowcount

    def purge_expired(
        self,
        ttl_hours: float | None = None,
        now: float | None = None,
        exclude_ids: set[str] | None = None,
    ) -> int:
        """Delete sources older than ttl_hours and enforce max_sources cap."""
        effective_ttl = self.ttl_hours if ttl_hours is None else float(ttl_hours)
        current_time = time.time() if now is None else float(now)
        excluded = exclude_ids or set()
        to_delete: list[str] = []

        if effective_ttl > 0:
            cutoff = current_time - (effective_ttl * 3600.0)
            rows = self._conn.execute(
                "SELECT id FROM sources WHERE created_at < ?",
                (cutoff,),
            ).fetchall()
            to_delete.extend(r["id"] for r in rows if r["id"] not in excluded)

        deleted = self._delete_source_ids(to_delete)

        if self.max_sources > 0:
            rows = self._conn.execute(
                "SELECT id FROM sources ORDER BY created_at DESC, rowid DESC"
            ).fetchall()
            if len(rows) > self.max_sources:
                excess = [
                    r["id"]
                    for r in rows[self.max_sources :]
                    if r["id"] not in excluded
                ]
                deleted += self._delete_source_ids(excess)

        return deleted

    def _next_source_id(self) -> str:
        row = self._conn.execute("SELECT value FROM meta WHERE key = 'next_seq'").fetchone()
        if row is None:
            seq = 1
        else:
            seq = int(row["value"])
        self._conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('next_seq', ?)",
            (str(seq + 1),),
        )
        return f"s{seq}"

    def put_source(
        self,
        content: str,
        kind: str = "command",
        label: str = "",
        command: str | None = None,
        cwd: str | None = None,
        path: str | None = None,
        exit_code: int | None = None,
        duration_ms: int | None = None,
        created_at: float | None = None,
    ) -> dict[str, Any]:
        """Store a source and index its chunks into FTS5."""
        now = time.time() if created_at is None else float(created_at)
        normalized = normalize_text(content)
        lines = split_lines(normalized)
        line_count = len(lines)
        byte_count = len(normalized.encode("utf-8"))
        chunks = chunk_lines(lines)

        if self.ttl_hours > 0:
            self.purge_expired(now=now)

        with self._conn:
            source_id = self._next_source_id()
            self._conn.execute(
                """
                INSERT INTO sources(
                    id, kind, label, command, cwd, path,
                    exit_code, duration_ms, line_count, byte_count,
                    created_at, content
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_id,
                    kind,
                    label or source_id,
                    command,
                    cwd,
                    path,
                    exit_code,
                    duration_ms,
                    line_count,
                    byte_count,
                    now,
                    normalized,
                ),
            )
            if chunks:
                self._conn.executemany(
                    "INSERT INTO chunks(source_id, start_line, end_line, text) VALUES (?, ?, ?, ?)",
                    [(source_id, s, e, txt) for s, e, txt in chunks],
                )

        if self.max_sources > 0:
            self.purge_expired(ttl_hours=0.0, now=now, exclude_ids={source_id})

        return {
            "source_id": source_id,
            "kind": kind,
            "label": label or source_id,
            "command": command,
            "cwd": cwd,
            "path": path,
            "exit_code": exit_code,
            "duration_ms": duration_ms,
            "line_count": line_count,
            "byte_count": byte_count,
            "chunk_count": len(chunks),
            "created_at": now,
        }

    def get_source(self, source_id: str) -> dict[str, Any] | None:
        """Fetch a stored source row as a dict, or None if not found."""
        row = self._conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
        if row is None:
            return None
        return dict(row)

    def index_file(
        self,
        path: str | Path,
        label: str | None = None,
        max_file_mb: float = DEFAULT_MAX_FILE_MB,
    ) -> dict[str, Any]:
        """Validate, read, index a local text file, and extract a structural outline."""
        file_path = Path(path).expanduser()
        if not file_path.exists():
            raise FileNotFoundError(f"File not found: {file_path}")
        if not file_path.is_file():
            raise ValueError(f"Path is not a regular file: {file_path}")

        max_mb = float(max_file_mb)
        if max_mb <= 0:
            raise ValueError("max_file_mb must be positive")
        max_bytes = int(max_mb * 1024 * 1024)
        file_size = file_path.stat().st_size
        if file_size > max_bytes:
            raise ValueError(
                f"File exceeds size limit ({format_bytes(file_size)} > {max_mb:.1f} MB): {file_path}"
            )

        raw = file_path.read_bytes()
        if b"\x00" in raw[:BINARY_SNIFF_BYTES]:
            raise ValueError(f"Binary file not supported (NUL byte detected): {file_path}")

        text = raw.decode("utf-8", errors="replace")
        resolved = str(file_path.resolve())
        source_label = label.strip() if label and label.strip() else file_path.name
        meta = self.put_source(
            content=text,
            kind="file",
            label=source_label,
            path=resolved,
        )
        lines = split_lines(text)
        outline = extract_outline(lines)

        summary_lines = [
            f"[{meta['source_id']}] indexed file {resolved} | "
            f"{meta['line_count']} lines ({format_bytes(meta['byte_count'])})"
        ]
        if outline:
            summary_lines.append("Outline:")
            summary_lines.extend(f"  {item}" for item in outline)
        else:
            preview = lines[:5]
            if preview:
                summary_lines.append("Head:")
                for idx, line in enumerate(preview, start=1):
                    trimmed = line if len(line) <= 140 else line[:137] + "..."
                    summary_lines.append(f"  L{idx}: {trimmed}")
        summary_lines.append(
            f"Hint: search_output(query=..., source_id=\"{meta['source_id']}\") "
            f"or read_slice(source_id=\"{meta['source_id']}\", start_line=1, end_line=100)"
        )

        return {
            **meta,
            "outline": outline,
            "summary": "\n".join(summary_lines),
        }

    def _run_fts_query(
        self,
        fts_expr: str,
        source_id: str | None,
        fetch_limit: int,
    ) -> list[sqlite3.Row]:
        sql = (
            "SELECT c.id, c.source_id, c.start_line, c.end_line, "
            "s.label, bm25(chunks_fts) AS rank "
            "FROM chunks_fts "
            "JOIN chunks c ON c.id = chunks_fts.rowid "
            "JOIN sources s ON s.id = c.source_id "
            "WHERE chunks_fts MATCH ? "
        )
        params: list[Any] = [fts_expr]
        if source_id is not None:
            sql += "AND c.source_id = ? "
            params.append(source_id)
        sql += "ORDER BY rank ASC, c.source_id DESC, c.start_line ASC LIMIT ?"
        params.append(fetch_limit)
        try:
            return self._conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            return []

    def search(
        self,
        query: str,
        source_id: str | None = None,
        limit: int = 8,
        context_lines: int = 1,
        max_chars: int = DEFAULT_SEARCH_MAX_CHARS,
    ) -> dict[str, Any]:
        """Search stored sources with FTS5 BM25 plus case-insensitive substring fallback."""
        cleaned_query = query.strip()
        if not cleaned_query:
            raise ValueError("query must not be empty")

        clamped_limit = max(1, min(int(limit), 50))
        clamped_ctx = max(0, min(int(context_lines), 10))
        clamped_chars = max(200, min(int(max_chars), 20000))

        if source_id is not None:
            if self.get_source(source_id) is None:
                raise KeyError(f"Unknown source_id: {source_id}")

        fts_terms = _fts_tokens(cleaned_query)
        tokens_lower = _match_tokens(cleaned_query)
        needle_lower = cleaned_query.lower()

        lines_cache: dict[str, tuple[str, list[str]]] = {}

        def get_lines(sid: str) -> tuple[str, list[str]]:
            cached = lines_cache.get(sid)
            if cached is not None:
                return cached
            row = self._conn.execute(
                "SELECT label, content FROM sources WHERE id = ?", (sid,)
            ).fetchone()
            if row is None:
                res = (sid, [])
            else:
                res = (str(row["label"]), split_lines(str(row["content"])))
            lines_cache[sid] = res
            return res

        hits: list[dict[str, Any]] = []
        seen_windows: set[tuple[str, int, int]] = set()
        seen_hit_lines: set[tuple[str, int]] = set()

        def add_hit(sid: str, label: str, lines: list[str], hit_line: int, via: str) -> bool:
            if (sid, hit_line) in seen_hit_lines:
                return False
            win_start = max(1, hit_line - clamped_ctx)
            win_end = min(len(lines), hit_line + clamped_ctx)
            if (sid, win_start, win_end) in seen_windows:
                return False
            seen_windows.add((sid, win_start, win_end))
            seen_hit_lines.add((sid, hit_line))
            snippet_lines = [
                f"{'>' if ln == hit_line else ' '} L{ln}: {lines[ln - 1]}"
                for ln in range(win_start, win_end + 1)
            ]
            hits.append(
                {
                    "source_id": sid,
                    "label": label,
                    "line": hit_line,
                    "start_line": win_start,
                    "end_line": win_end,
                    "via": via,
                    "snippet": "\n".join(snippet_lines),
                }
            )
            return True

        # 1. FTS5 BM25 ranked chunks
        chunk_rows: list[sqlite3.Row] = []
        if fts_terms:
            and_expr = " ".join(fts_terms)
            chunk_rows = self._run_fts_query(and_expr, source_id, clamped_limit * 3)
            if not chunk_rows and len(fts_terms) > 1:
                or_expr = " OR ".join(fts_terms)
                chunk_rows = self._run_fts_query(or_expr, source_id, clamped_limit * 3)

        for row in chunk_rows:
            if len(hits) >= clamped_limit:
                break
            sid = str(row["source_id"])
            label, lines = get_lines(sid)
            if not lines:
                continue
            c_start = max(1, int(row["start_line"]))
            c_end = min(len(lines), int(row["end_line"]))

            scored: list[tuple[int, int]] = []
            for ln in range(c_start, c_end + 1):
                low = lines[ln - 1].lower()
                score = 0
                if needle_lower in low:
                    score += 100
                if tokens_lower:
                    score += sum(10 for tok in tokens_lower if tok in low)
                if score > 0:
                    scored.append((score, ln))

            if scored:
                scored.sort(key=lambda item: (-item[0], item[1]))
                for _, best_ln in scored[:2]:
                    if len(hits) >= clamped_limit:
                        break
                    add_hit(sid, label, lines, best_ln, via="fts5")
            else:
                # Porter stemming can match word forms not matching raw substring;
                # surface the first line of the matched chunk so the hit isn't lost.
                add_hit(sid, label, lines, c_start, via="fts5")

        # 2. Case-insensitive substring fallback (exact symbols, paths, flags, punctuation)
        if len(hits) < clamped_limit:
            if source_id is not None:
                cand_rows = self._conn.execute(
                    "SELECT id FROM sources WHERE id = ?", (source_id,)
                ).fetchall()
            else:
                cand_rows = self._conn.execute(
                    "SELECT id FROM sources ORDER BY created_at DESC, rowid DESC LIMIT 50"
                ).fetchall()

            # Pass 2a: exact case-insensitive substring match
            for crow in cand_rows:
                if len(hits) >= clamped_limit:
                    break
                sid = str(crow["id"])
                label, lines = get_lines(sid)
                for ln, text in enumerate(lines, start=1):
                    if needle_lower in text.lower():
                        add_hit(sid, label, lines, ln, via="substring")
                        if len(hits) >= clamped_limit:
                            break

            # Pass 2b: all tokens present on same line
            if len(hits) < clamped_limit and len(tokens_lower) > 1:
                for crow in cand_rows:
                    if len(hits) >= clamped_limit:
                        break
                    sid = str(crow["id"])
                    label, lines = get_lines(sid)
                    for ln, text in enumerate(lines, start=1):
                        low = text.lower()
                        if all(tok in low for tok in tokens_lower):
                            add_hit(sid, label, lines, ln, via="substring")
                            if len(hits) >= clamped_limit:
                                break

        if not hits:
            scope = f" in {source_id}" if source_id else ""
            return {
                "query": cleaned_query,
                "source_id": source_id,
                "hits": [],
                "total_hits": 0,
                "truncated": False,
                "text": f"No matches for {cleaned_query!r}{scope}.",
            }

        scope_label = f" in {source_id}" if source_id else ""
        header = f"Search {cleaned_query!r}{scope_label}: {len(hits)} hit(s)"
        parts: list[str] = [header]
        used = len(header)
        truncated = False
        shown_hits: list[dict[str, Any]] = []

        for hit in hits:
            block = f"\n--- [{hit['source_id']}] {hit['label']} (L{hit['line']}) ---\n{hit['snippet']}"
            if used + len(block) > clamped_chars - 60:
                if not shown_hits:
                    room = max(80, clamped_chars - used - 60)
                    parts.append(block[:room] + "...")
                    shown_hits.append(hit)
                truncated = True
                break
            parts.append(block)
            used += len(block)
            shown_hits.append(hit)

        if truncated:
            parts.append(f"\n[truncated at {clamped_chars} chars; narrow query or use read_slice]")

        return {
            "query": cleaned_query,
            "source_id": source_id,
            "hits": shown_hits,
            "total_hits": len(hits),
            "truncated": truncated,
            "text": "\n".join(parts),
        }

    def read_slice(
        self,
        source_id: str,
        start_line: int = 1,
        end_line: int | None = None,
        max_chars: int = DEFAULT_SLICE_MAX_CHARS,
    ) -> dict[str, Any]:
        """Read exact 1-based inclusive line-numbered lines from a stored source."""
        source = self.get_source(source_id)
        if source is None:
            raise KeyError(f"Unknown source_id: {source_id}")

        lines = split_lines(str(source["content"]))
        total = len(lines)
        clamped_chars = max(200, min(int(max_chars), 50000))

        if total == 0:
            header = f"[{source_id}] {source['label']} (empty: 0 lines)"
            return {
                "source_id": source_id,
                "start_line": 0,
                "end_line": 0,
                "actual_end_line": 0,
                "line_count": 0,
                "truncated": False,
                "text": header,
            }

        req_start = max(1, min(int(start_line), total))
        if end_line is None:
            req_end = min(total, req_start + DEFAULT_SLICE_WINDOW - 1)
        else:
            req_end = max(req_start, min(int(end_line), total))

        header = f"[{source_id}] {source['label']} (L{req_start}-L{req_end} of {total})"
        out_lines: list[str] = [header]
        used = len(header)
        actual_end = req_start - 1
        truncated = False
        reserve = 90

        for ln in range(req_start, req_end + 1):
            formatted = f"L{ln}: {lines[ln - 1]}"
            needed = len(formatted) + 1
            if used + needed > clamped_chars - reserve:
                if actual_end < req_start:
                    # Always emit at least the first requested line, clipped if huge.
                    room = max(40, clamped_chars - used - reserve - 4)
                    out_lines.append(formatted[:room] + "...")
                    actual_end = ln
                truncated = True
                break
            out_lines.append(formatted)
            used += needed
            actual_end = ln

        if truncated:
            next_start = min(total, actual_end + 1)
            if actual_end < total:
                out_lines.append(
                    f"[truncated at L{actual_end}/{total} ({clamped_chars} char cap); "
                    f"continue with start_line={next_start}]"
                )
            else:
                out_lines.append(f"[line clipped at {clamped_chars} char cap]")

        return {
            "source_id": source_id,
            "start_line": req_start,
            "end_line": req_end,
            "actual_end_line": actual_end,
            "line_count": total,
            "truncated": truncated,
            "text": "\n".join(out_lines),
        }
