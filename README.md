# ctx-shelf

A zero-dependency local MCP server that keeps verbose command output and large text files out of LLM context windows by shelving them in a local SQLite WAL + FTS5 database.

## Design principles

- **Zero external dependencies:** Pure Python 3.10+ standard library (`sqlite3` FTS5, `subprocess`, `json`).
- **Strictly off-context storage:** Captures noisy logs/files locally and returns compact summaries + tiny sequential IDs (`s1`, `s2`, ...) so agents fetch only the exact lines they need.
- **Prefix-cache friendly:** 4 minimal tool schemas, no dynamic prompt injection, no hooks.
- **No memory/journal overlap:** Deliberately includes zero session memory, compaction, or journaling features so it never fights dedicated memory systems.
- **Private and local:** Zero telemetry, zero network calls.

## Tools

| Tool | Purpose |
|---|---|
| `run_captured` | Run a shell command, strip ANSI, shelve full stdout/stderr in SQLite FTS5, and return a compact summary (or immediate `query` hits) + `source_id`. |
| `index_file` | Index a local UTF-8 text file into the shelf and return `source_id`, line count, and a structural outline (Markdown headings and code definitions). |
| `search_output` | Search stored outputs or indexed files with FTS5 BM25 ranking plus automatic case-insensitive substring fallback for exact paths, flags, and symbols. |
| `read_slice` | Read exact 1-based line-numbered lines from any stored `source_id`, bounded by `max_chars`. |

### Typical workflow

1. Call `run_captured(command="pytest -vv")` -> receives `[s1] exit=1 | 840ms | 1420 lines (94.2 KB) | saved ~98%` with detected error lines, head/tail, and `source_id = "s1"`.
2. Call `search_output(query="AssertionError", source_id="s1", context_lines=2)` -> returns ranked, line-numbered snippets.
3. Call `read_slice(source_id="s1", start_line=410, end_line=460)` -> inspects exact traceback lines without polluting context with the other 1,370 lines.

## Installation & usage

No `pip install` is required — invoke `bin/ctx-shelf` directly with Python 3.10+, or install editable (`pip install -e .`) and run `python3 -m ctx_shelf` / `ctx-shelf`.

### MCP client configuration

Replace `/path/to/ctx-shelf` with your local clone path.

#### Claude Code (`~/.claude.json` or `.mcp.json`)

```json
{
  "mcpServers": {
    "ctx-shelf": {
      "command": "/path/to/ctx-shelf/bin/ctx-shelf"
    }
  }
}
```

#### Codex (`~/.codex/config.toml`)

```toml
[mcp_servers.ctx-shelf]
command = "/path/to/ctx-shelf/bin/ctx-shelf"
```

#### OpenCode (`opencode.json`)

```json
{
  "mcp": {
    "ctx-shelf": {
      "type": "local",
      "command": ["/path/to/ctx-shelf/bin/ctx-shelf"]
    }
  }
}
```

#### Pi / generic stdio MCP config

```json
{
  "mcpServers": {
    "ctx-shelf": {
      "command": "python3",
      "args": ["-m", "ctx_shelf"],
      "env": {
        "PYTHONPATH": "/path/to/ctx-shelf/src"
      }
    }
  }
}
```

#### Gemini CLI (`~/.gemini/settings.json`)

```json
{
  "mcpServers": {
    "ctx-shelf": {
      "command": "/path/to/ctx-shelf/bin/ctx-shelf"
    }
  }
}
```

#### Antigravity (`mcp_config.json`)

```json
{
  "mcpServers": {
    "ctx-shelf": {
      "command": "/path/to/ctx-shelf/bin/ctx-shelf"
    }
  }
}
```

## Configuration

| Option / Env var | Default | Description |
|---|---|---|
| `--db` / `CTX_SHELF_DB` | `~/.local/share/ctx-shelf/store.db` | SQLite database file path (WAL mode, parent dir `0700`). |
| `--ttl-hours` / `CTX_SHELF_TTL_HOURS` | `24` | Auto-prune stored sources older than this many hours (`0` disables TTL). |
| `--max-sources` | `200` | Maximum stored sources retained before oldest entries are pruned. |
| `--version` | — | Print `ctx-shelf <version>` and exit. |

## Security note

`run_captured` executes shell commands directly under your local OS user account (`shell=True`). `ctx-shelf` isolates **LLM context**, not OS permissions — treat `run_captured` with the same trust boundary as your local terminal or agent shell tool.

## Running tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).
