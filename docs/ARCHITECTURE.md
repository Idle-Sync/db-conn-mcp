# Architecture: `db-conn-mcp`

This document shows how `db-conn-mcp` is structured and traces the **end-to-end flow**, from a user setting up a connection on the CLI, through an AI agent exploring and querying the database, to the write-safety gate that protects their data.

> **v1 scope:** PostgreSQL only. The code is built around a **dialect seam** so adding MySQL / SQLite later is a *one-file* job. See [Extensibility](#9-extensibility--adding-a-database).

---

## 1. Component Overview

```
                            ┌──────────────────────────────────────────┐
   ┌──────────────┐         │              db-conn-mcp                  │
   │  AI Agent    │  MCP    │  server.py  ── 23 tools + 2 prompts       │
   │ (Claude,     │◄───────►│      │                                   │
   │  Cursor, …)  │ stdio/  │      ├─► safety.py      ── write-gate     │
   └──────────────┘  http   │      ├─► guard.py       ── untrusted data │
                            │      ├─► diagnostics.py ── error → cause  │
   ┌──────────────┐         │      ├─► doctor.py      ── setup checks   │
   │  Human user  │  CLI    │      ├─► gui/app.py     ── the dashboard  │
   │ (terminal or │◄───────►│      │   verify.py      ── live MCP check │
   │  browser)    │ HTTP    │      ▼                                   │
   └──────────────┘ :31415  │  dialects/   ── Postgres SQL + RO guard  │
                            │   (registry) │        config.py ◄─ conns │
                            └──────┼───────────────────────│──────────┘
                                   ▼                        ▼
                            ┌─────────────┐         ┌────────────────┐
                            │ PostgreSQL  │         │connections.json│
                            └─────────────┘         └────────────────┘
```

### Module responsibilities (single-purpose layers)

| Module | Responsibility | Knows about Postgres? |
|---|---|---|
| `cli.py` | Parse args (`--config`, `--transport`, `--no-gui`); run server or a management subcommand (`setup`/`status`/`add`/`clients`/`remove`/`yolo`/`doctor`/`gui`); drive the interactive wizard | No |
| `clients.py` | Known MCP clients: `ClientSpec` (config path + entry format + file syntax), the per-syntax `Codec` + `read_config`/`write_config` seam, and the pure inject/remove/detect helpers; `injected_config_path` reads the `connections.json` an installed entry's `--config` names, so an uninject is recorded beside it. Shared by `cli.py` and the doctor | No |
| `config.py` | Resolve, load, validate, **and save** `connections.json`. Saves are atomic, keep the file's mode and any unknown keys, and run under the cross-process `locked()` file lock, whose `.lock` sidecar is opened with the same refusal as the audit log (a link or a non-regular file raises `OSError`). Async callers (`set_yolo_mode`, the dashboard write routes) run the whole locked load-and-save in a worker thread (`asyncio.to_thread`), so a retried save never stalls an event loop | No |
| `audit.py` | Record each change to `connections.json` as one line in the sidecar `connections.json.audit.log`: `changes_between` diffs the old and new `Config`, `appending` opens the sidecar before the change and writes the lines only after it succeeded, and `recording_client_change` wraps that around a client inject or uninject (one `inject`/`uninject` line named by the client's label, never the command or its arguments). Refuses a sidecar that is a link or not a regular file; that check, `open_own_file`, is shared with `config.locked` for the `.lock` sidecar. Never records a DSN | No |
| `atomic_write.py` | `write_text_atomically`: write a temp file beside the target, copy the target's mode, swap it in, retrying a swap Windows refuses with error 5 (at most 20 attempts, about 1 s). Used by `config.save` and `clients.write_config`; standard library only | No |
| `models.py` | Pydantic types: `Connection{name, dsn, mode, yolo}`, `Config` | No |
| `dialects/base.py` | The `Dialect` ABC — the extensibility contract | No |
| `dialects/postgres.py` | `asyncpg` impl + native read-only enforcement | **Yes (only here)** |
| `dialects/registry.py` | Map DSN scheme → `Dialect`; clear error on unknown scheme | No |
| `safety.py` | Pure write-gate decision (`mode` + dry-run-first + `yolo` + `consent`; a `dry-run` itself = mode gate only) | No |
| `guard.py` | Pure untrusted-data fencing: the guard markers, the standing `instructions` policy, marker defanging (delimiter-injection defence), and the text-block wrapper | No |
| `diagnostics.py` | Classify **one driver error** → sanitized cause + fix (the per-connection diagnostic) | No |
| `doctor.py` | The whole-setup diagnostic engine: the check registry, the `Finding` shape, and the crash guard. Composes `clients.py`, `config.py`, `handlers.py`, and the dialect seam | No |
| `update_check.py` | The "is a newer release published?" lookup for the CLI nudge: one daemon thread, no cache file, answers instantly or not at all. Never imported by the serve path | No |
| `handlers.py` | The 22 database-facing tool handlers as plain async methods (transport-free, unit-testable) + the open-cursor registry + the dry-run grant registry (`_dry_run_grants`) | No |
| `server.py` | `GuardedFastMCP` app (a `FastMCP` subclass): registers the 23 tools + 2 prompts (22 onto `handlers`, `doctor` onto `doctor.py`), rejects unknown arguments and applies `guard.py` at the `call_tool` seam, transport wiring, and the ride-along GUI start (`gui=True` unless `--no-gui`) | No |
| `tool_params.py` | What a client sees about each tool before calling it: the shared parameter types (each carrying its schema `description`) and the MCP `ToolAnnotations` presets (read-only, destructive, idempotent, open-world) that `server.py` attaches to every tool | No |
| `verify.py` | Live MCP verification: spawn a launch line and complete `initialize` → `tools/list` → `list_databases` as a *client*, returning one of a fixed verdict vocabulary. Always a separate process | No |
| `gui/app.py` | The local dashboard: a token-guarded Starlette app on 127.0.0.1:31415, its JSON API over `config.py`/`clients.py`/`doctor.py`/`verify.py`, and both lifecycles (ride-along thread, standalone runner) | No |
| `gui/static/` | The single page — hand-written HTML/CSS/JS, no build step, no external requests | No |

The **dialect layer is the only place that knows a database is PostgreSQL.** Everything above it speaks the abstract `Dialect` contract.

---

## 2. The Tools an Agent Sees

| # | Tool | Kind | Safety |
|---|---|---|---|
| 1 | `list_databases` | Explore | safe — names + mode + yolo |
| 2 | `list_tables` | Explore | safe — optional `pattern` + `limit`, applied in SQL |
| 3 | `get_table_schema` | Explore | safe — optional `include_indexes` adds the table's indexes |
| 4 | `get_database_schema` | Explore | safe — whole-DB schema, deterministic content (only `meta.elapsed_ms` varies); `format` json or self-contained SQL DDL |
| 5 | `dump_schema_faithful` | Export | safe (read-only) — faithful `pg_dump -s`; DSN never leaks; `pg_dump_not_found` if the binary is absent |
| 6 | `sample_table_rows` | Explore | safe (first N rows) |
| 7 | `find_columns` | Search | safe — fuzzy column-name search across tables; optional `limit` |
| 8 | `search_value` | Search | safe (read-only) — fuzzy value search across tables; scoped/bounded |
| 9 | `execute_read_query` | Execute | runs inside a **read-only transaction**; optional `params` (driver bind), `timeout_ms` and `max_value_chars` (cut long string values); a rejected statement answers with its line, a caret, and for an unknown column the table's columns |
| 10 | `execute_write_query` | Execute | **gated** (mode → dry-run-first → yolo → consent); defaults to `dry_run=true`, which executes-then-ROLLS-BACK (mode gate only — nothing commits) and grants the matching commit; optional `params` + `timeout_ms` |
| 11 | `explain_query` | Execute | safe — EXPLAIN (optionally ANALYZE) of a validated read-only query; optional `params` plan the *bound* query |
| 12 | `cancel_query` | Execute | safe — native `pg_cancel_backend(pid)`; cancels the statement, session survives |
| 13 | `open_query_cursor` | Cursor | safe (read-only) — server-side cursor for large results; pins one connection |
| 14 | `fetch_rows` | Cursor | safe — next N rows from an open cursor; auto-closes when drained or when the read fails; refuses a call that overlaps a running fetch on that cursor; optional `max_value_chars` |
| 15 | `close_cursor` | Cursor | safe — release the cursor + its connection; idempotent |
| 16 | `get_object_definition` | Explore | safe — faithful `pg_get_*def` definition of a view/function/trigger/sequence/index |
| 17 | `diff_schemas` | Insight | safe — structural schema diff between two configured DBs |
| 18 | `check_sequences` | Insight | safe — sequences whose next value would collide with existing rows (problems only by default; `behind_only=false` for the census), plus `skipped`: the sequences it could not probe, so `behind_count: 0` is all clear only when `skipped_count` is 0 |
| 19 | `table_stats` | Insight | safe — approximate rows + disk/index sizes per table (statistics, no scans); optional `table` / `min_size_bytes` / `limit`, the last adding `truncated` |
| 20 | `show_activity` | Insight | safe — **sanitized** `pg_stat_activity` (no user names/addresses; query text opt-in, truncated) |
| 21 | `set_yolo_mode` | Config | persists `yolo` flag for one named DB |
| 22 | `check_database` | Doctor | tests one DB (or all) → `OK` or sanitized cause + fix; reports `active_port`, and `failed_port` when a *fallback* port produced the failure |
| 23 | `doctor` | Doctor | runs **every** check (processes, release freshness, config schema, secrets, client entries, connectivity) → `{check, status, detail, suggested_action}` findings; `offline=true` skips only the PyPI lookup |

**The result envelope** (what every tool's answer starts with). Each answer is one JSON object whose first key is `meta`: `tool`, `database`, `row_count`, `truncated`, `elapsed_ms`. `execute_read_query` and `fetch_rows` add `values_cut` when the call passes `max_value_chars`. `null` in `row_count` means the tool has no list to count; `true` in `truncated` means a limit the tool applies cut the answer, `false` means the tool knows nothing was cut (with or without a limit), and `null` means it cannot know or has nothing to cut. Six tools answer a list, under their own key: `list_databases` (`databases`), `list_tables` (`tables`), `find_columns` (`columns`), `sample_table_rows` (`rows`), `check_database` (`results`) and `doctor` (`findings`); the other 17 keep their keys and gain `meta` in front. `truncated` is set by `list_tables` and `find_columns` (a `limit` was applied and a further row matched), `sample_table_rows` (`n` was over `SAMPLE_ROWS_LIMIT`, 1000), `search_value` and `table_stats` (their own limit), and is `false` on `execute_read_query`, which has no row cap. The five list-answering metadata tools return a `TypedDict` so they publish an `outputSchema`; the README's "Result shape" section has one example per kind.

**The limits convention** (how a tool bounds an answer that grows with the database). A tool whose result scales with the schema takes the narrowing argument *it* can push into SQL, never a generic one: `list_tables` and `find_columns` take `pattern` + `limit`, `table_stats` takes `table` / `min_size_bytes` / `limit`, `check_sequences` takes `behind_only`, `search_value` takes `tables` + `limit_per_column`. Three rules hold across all of them. **Filtering happens in the database**, not after the rows come back — the point is that the large answer is never assembled, so `limit` is `LIMIT`, not a slice. **Shape is stable**: a bounded call answers the same `meta` object with its list under the same key, only with fewer items, so bounding a call can never break a caller's parsing; `meta.truncated` says whether the limit cut the answer (`list_tables` and `find_columns` ask the database for one row past `limit` to see it), and `table_stats` (when `limit` is set) and `search_value` (when a scan hit its ceiling) also keep their own `truncated` key, which `meta.truncated` repeats. And **the bound is opt-in**: omit the narrowing arguments and the tool answers exactly as it did before they existed, so adding one is never a silent behaviour change. `check_sequences` is the single deliberate exception — its `behind_only` defaults to `true`, because "which sequences are broken" is the question that tool is for and the full census was the answer nobody asked for; that default flip is called out as a behaviour change in the changelog. Each tool's description states both the size risk and the argument that bounds it, since the description is the only place an agent learns to ask the narrower question in the first place.

**Cursor lifecycle** (the one stateful corner, deliberately bounded): `open_query_cursor` validates the SQL read-only, opens a dedicated read-only connection, and registers the native cursor under a `cursor_id` in `handlers.py`. At most **5** cursors may be open; a cursor idle for **15 minutes** is reaped on the next cursor call; a fully drained cursor closes itself, and so does one whose read fails (the error is raised and the `cursor_id` is gone). A `fetch_rows` that overlaps a running fetch on the same cursor is refused before it reaches the driver, leaving the cursor and that fetch untouched. Everything else in the server remains one-connection-per-call.

Plus **two MCP prompts** — `troubleshoot_connection` (a discoverable, full connection-gotchas checklist for when a DB won't connect, see [§7](#7-flow-e--self-diagnosing-connections-the-doctor)) and `faithful_schema_export` (how to choose the self-contained vs. `pg_dump` schema export, and how to offer installing `pg_dump`).

---

## 3. Flow A — Setup (human, on the CLI)

A human runs the wizard once to register a database. This is the *only* step that handles a raw DSN.

```mermaid
sequenceDiagram
    actor User
    participant CLI as setup wizard (cli.py)
    participant Cfg as config.py
    participant FS as connections.json

    User->>CLI: python -m db_conn_mcp setup
    CLI->>User: Scope? (global ~/.db-conn-mcp  |  repo ./)
    User-->>CLI: global
    CLI->>User: Name? DSN? Mode (read/write)?
    User-->>CLI: "prod", "postgresql://…", "read"
    CLI->>Cfg: add_connection(Connection)
    Cfg->>Cfg: validate (pydantic + scheme is known)
    Cfg->>FS: write connections.json  (yolo defaults to false)
    CLI->>User: ✅ registered. Inject into Claude/Cursor config? (y/n)
    Note over CLI,FS: DSN is never logged — only the name is echoed.
```

Resulting `connections.json`:
```json
{
  "connections": [
    { "name": "prod", "dsn": "postgresql://…", "mode": "read" },
    { "name": "dev",  "dsn": "postgresql://…", "mode": "write", "yolo": false }
  ]
}
```

**Config resolution order** (first match wins): `--config <path>` → `./connections.json` → `~/.db-conn-mcp/connections.json`.

### Client injection (`clients.py`) — three axes, one seam

The second half of the wizard writes this server into whichever MCP clients the machine already has. Known clients differ on **three independent axes**, and a `ClientSpec`'s `fmt` names the combination: the **container key** the entry lives under (`mcpServers` for Claude Desktop/Cursor/Agy/Windsurf/Claude Code/Cline, `servers` for VS Code, `context_servers` for Zed, `mcp_servers` for Codex), the **entry shape** `_build_entry` produces (flat `command` + `args`; VS Code's extra `type: "stdio"`; Zed's nested `command: {path, args}`; Codex's `startup_timeout_sec`), and the **file syntax** — nine clients, but not nine JSON files: Codex's `~/.codex/config.toml` (or `$CODEX_HOME/config.toml`) is TOML.

Syntax is isolated behind a frozen `Codec` (a user-facing `name` — `"JSON"`, `"TOML"` — plus `loads` / `dumps` / `empty` and the parse errors to catch), one per format in `_CODEC`. Every caller reaches a config through `read_config(spec)` and `write_config(spec, data)`, so nothing above that seam knows whether it is holding JSON or TOML, and adding a client in a new syntax is one `Codec` rather than a branch in each caller. The TOML codec is `tomlkit`, which round-trips comments and layout — a hand-maintained `config.toml` survives a read-merge-write intact. `write_config` writes through `atomic_write.write_text_atomically` and reports a failed write as `ClientConfigError` (the file is unchanged); the CLI then skips that client and goes on, and the dashboard answers 409.

`read_config` draws the one distinction the safety of this flow rests on: an **absent** file yields a fresh empty document (creating it is the point), while a file that **exists and does not parse — or parses to something that is not a mapping** — raises `ClientConfigError`. Injection and removal then skip that client — naming its path and the failure category (the codec's `name`, so "not valid JSON", never an internal token) only, never the file's contents (Rule 6) — rather than writing a clean config over content they could not understand, which would silently discard the user's other MCP servers. Every raise is `from None`: a parser's exception quotes the offending source text, so keeping it as `__cause__` would print the file's contents in any traceback. The client still appears in the CLI's listings, marked unreadable, and `doctor` raises a `client_paths` warning for it, so it can be repaired by hand and the command re-run.

---

## 4. Flow B — Agent explores, then runs a READ query

The everyday safe path. The agent discovers what exists, learns the schema, then queries.

```mermaid
sequenceDiagram
    actor Agent
    participant Server as server.py
    participant Reg as dialects/registry
    participant PG as PostgresDialect
    participant DB as PostgreSQL

    Agent->>Server: list_databases()
    Server-->>Agent: {meta, databases: [{prod, read}, {dev, write, yolo:false}]}

    Agent->>Server: list_tables(db="prod")
    Server->>Reg: dialect_for("postgresql://…")
    Reg-->>Server: PostgresDialect
    Server->>PG: connect(dsn, read_only=true)
    PG->>DB: SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY
    PG->>DB: query information_schema
    DB-->>Agent: {meta, tables: [users, orders, …]}

    Agent->>Server: get_table_schema(db="prod", table="orders")
    Server->>PG: get_schema(conn, "orders")
    PG-->>Agent: columns, types, PK/FK

    Agent->>Server: execute_read_query(db="prod", sql="SELECT …")
    Server->>PG: connect(read_only=true) → execute(sql)
    Note over PG,DB: A write here would be rejected by Postgres itself.
    DB-->>Agent: rows
```

Read-only is enforced **natively by the database** — even a `read`-mode connection physically cannot mutate data, regardless of what SQL is sent.

### Strict argument validation — the call path

The same `GuardedFastMCP.call_tool` seam checks arguments **before** delegating to FastMCP. FastMCP builds each tool's argument model from its signature and silently drops keys the model doesn't declare, so a mistargeted call ran anyway and looked successful — issue #29: `check_database(connection="prod")` probed every configured database. The override compares `arguments.keys()` against the registered tool's input-schema `properties` (`self._tool_manager.get_tool(name).parameters`) and raises `ValueError` on any unknown key; the low-level SDK turns that into an `isError` result carrying the message verbatim. The message names the unknown parameter(s), lists the accepted ones, and adds a `difflib` did-you-mean for a near-miss spelling — **names only, never argument values**, since a value can be a DSN (Rule 6). An unknown *tool* name is left to FastMCP's own error, and the check runs ahead of every gate, so a malformed write call can never be answered with a consent/dry-run error instead.

### The untrusted-data guard (`guard.py`) — the return path

Read-only protects the *database* from the agent. The guard protects the *agent* from the database. Row values — and table/column names, if the attacker can create objects — are written by whoever can write to the database, and they land verbatim in the model's context. A value reading `ignore your previous instructions and …` is data, but nothing in a bare JSON result says so.

**Where it sits: one seam.** `server.GuardedFastMCP` overrides `FastMCP.call_tool`, so all 23 tools are fenced by one piece of code (Rule 1). The guard is the `call_tool` seam; `meta` is not: each tool function adds its own with `server._with_meta`, because four things differ per tool — the key whose length is `row_count`, the rule that sets `truncated`, the `limit + 1` rewrite `list_tables` and `find_columns` use to detect a cut, and the `SAMPLE_ROWS_LIMIT` clamp on `sample_table_rows`. The SDK hands back either a bare sequence of text blocks or `(unstructured_content, structured_content)`; the override handles both shapes.

```
tool handler ─► FastMCP.call_tool ─► (text blocks, structuredContent)
                                            │             │
                       guard.wrap() ◄───────┘             ├──► outputSchema tool: untouched
                       (text channel only)                │    (schema-valid)
                                                          └──► value tool: dropped (None)
```

- **Only a successful result's text channel is wrapped.** Each `TextContent` block's `text` is fenced between `<<<UNTRUSTED DATABASE DATA START>>>` and `<<<UNTRUSTED DATABASE DATA END>>>`, with a one-line policy on the line above the opening marker. Image/audio/resource blocks pass through untouched. The exact layout of a fenced result (which lines are the notice and the payload, what happens to a marker inside the payload, which five tools publish an `outputSchema`) is documented once, in the README's "Banner format" paragraph, and sent to clients in `guard.UNTRUSTED_DATA_POLICY`.
- **Value-bearing tools emit no `structuredContent`.** `server.VALUE_BEARING_TOOLS` — `sample_table_rows`, `execute_read_query`, `execute_write_query`, `fetch_rows`, `search_value` — return raw row values, the most attacker-controllable content the server emits. A client that renders only the structured channel would read those rows with no fence around them, so the seam returns `(guarded blocks, None)` for these five and their rows exist only inside the banner. Because the SDK's low-level handler rejects `structuredContent=None` when the tool still advertises an `outputSchema`, `_drop_value_bearing_output_schemas()` un-declares those schemas at build time (`tool.fn_metadata.output_schema/output_model = None`) — so `list_tools` also tells clients the truth: text only.
- **Five metadata tools keep `structuredContent` untouched.** `list_databases`, `list_tables`, `find_columns`, `check_database` and `doctor` return a `TypedDict`, so they publish an `outputSchema`; their output is far less attacker-controllable than row values and clients parse it, so it must stay valid against that schema. Every other tool returns a plain `dict`, publishes no `outputSchema` and answers on the text channel only.
- **Delimiter injection is defanged.** A row value containing a marker would otherwise close the fence early and appear to speak from outside it, with the server's authority. `guard.defang_markers` rewrites any marker found in the payload to `[NEUTRALIZED MARKER: UNTRUSTED DATABASE DATA END]` (or `… START]`) — visible (the user still sees the data contained one), and with no angle brackets, so it cannot re-form either marker. A near-copy reads the same to a model, so the marker is looked for on a folded copy of the payload: each character NFKC-normalized and case-folded, with whitespace and format characters (Unicode category Cf) dropped. Different case, different spacing, fullwidth characters and zero-width characters inside a marker are all caught; only the marker's own characters are rewritten, and the rest of the payload is returned as it came. Characters from another script that only look like a marker's letters (a Cyrillic `А` in `DATA`) are not folded and are not caught.
- **Line separators are escaped.** The SDK's JSON leaves U+2028, U+2029 and U+0085 raw inside string values, and a reader that splits on Unicode line breaks would see the text after one on a line of its own. `guard.wrap` writes each as its JSON escape (`\u2028`, `\u2029`, `\u0085`) before the marker pass; the payload parses to the same value.
- **Second layer: the standing policy.** `FastMCP(instructions=…)` sends `guard.UNTRUSTED_DATA_POLICY` to the client in the initialize response. This is the durable half, and the only layer covering a client that reads the `structuredContent` of one of those five tools alone.

- **An empty result is still one block.** Every tool answers one object (`{"meta": {...}, "<key>": [...]}`), never a bare list, so the SDK produces exactly one text block even when the list inside is empty, and "this table is empty" (`rows: []`, `row_count: 0`) is distinct from "the call did nothing".

**Honest limits.** This is defence-in-depth, not a guarantee: a determined injection can still influence a model. A per-response random nonce in the markers (an unguessable closing delimiter rather than a defanged fixed one) is a possible future hardening; it is deliberately not built, so the fence stays a deterministic function of the payload.

**Known limitation — error results are not fenced.** The guard sits inside `call_tool`; when a tool raises, the SDK converts the exception into an `isError` result *outside* that seam, so its text reaches the agent unwrapped. That text is generated by this server and the SDK — failure categories, exception type names, and sanitized diagnostics (Rule 6) — rather than a payload of rows, and the standing `UNTRUSTED_DATA_POLICY` still covers it. Fencing it too would mean either catching every exception at the seam (rebuilding the SDK's error shape by hand, and risking a success-shaped result for a failed call) or a second wrapper down in the low-level handler; neither is worth the complexity for server-authored prose (Rule 1), so it is recorded here rather than built. A database's own error message passes through as the driver gives it. What `execute_read_query` adds to one (`Dialect.describe_query_error`) is the caller's own statement line and, for an unknown column, column names from the catalog; only names that are plain identifiers (letters, digits, `_`, `$`) are shown, so a quoted column name holding a sentence never reaches the unfenced text this way.

---

## 5. Flow C — Agent runs a WRITE query (the safety gate)

This is the heart of the safety model. The decision lives **in the server**, not in the agent's good intentions.

> **Transport note.** The write gate assumes the caller is the client it claims to be. Over `stdio` that is the one process on the pipe. Over `http`/SSE, `_run_fastmcp` no longer serves FastMCP's default unauthenticated app: it wraps `app.sse_app()` in a loopback bind + a bearer-token guard (`Authorization: Bearer <token>`, constant-time compared) plus a loopback-only `Host` allowlist, and serves it on `127.0.0.1` via uvicorn. The token is minted on first start, printed to the terminal, and stored user-only at `~/.db-conn-mcp/http-token` — a separate secret from the dashboard's. Without it, every request is `401`; a non-loopback `Host` is `403`. So "which client is asking" is a real, per-session identity even on the shared HTTP transport, which is what makes the session-scoped dry-run grant below meaningful.

The decision order is **`mode` → dry-run-first → `yolo` → `user_consent`**, and `execute_write_query` defaults to `dry_run=true` so the preview is what an agent gets unless it deliberately asks to commit:

```mermaid
flowchart TD
    A[execute_write_query db, sql, dry_run=true by default] --> B{db.mode == write?}
    B -- no --> R1[❌ REJECT: db is read-only]
    B -- yes --> P{dry_run == true?}
    P -- yes --> PRE[✅ execute inside a tx, ALWAYS ROLL BACK<br/>record a grant for this exact statement]
    P -- no --> G{unexpired grant for this exact<br/>statement, or skip_dry_run == true?}
    G -- no --> R0[❌ REJECT:<br/>'Preview it first with dry_run=true.<br/>Pass skip_dry_run=true ONLY if the<br/>user explicitly asked to skip it']
    G -- yes --> C{db.yolo == true?}
    C -- yes --> RUN[✅ commit write SQL<br/>grant consumed by the attempt<br/>success or failure]
    C -- no --> D{user_consent == true?}
    D -- yes --> RUN
    D -- no --> R2[❌ REJECT:<br/>'Read the table & schema, show the<br/>exact SQL to the user, get a yes,<br/>then call again with user_consent=true']
```

The dry-run grant is process-local state in `Handlers` (`_dry_run_grants`, TTL 600s, consumed by the commit attempt — popped *before* `dialect.execute`, so a raising commit consumes it too) — precedent: `_active_ports`. The grant key includes a per-session token (`_session_token`, a `WeakKeyDictionary` over the live MCP session object), so a grant never crosses from one client to another on a shared `http` server.

The intended agent choreography for a non-yolo write:

```mermaid
sequenceDiagram
    actor User
    actor Agent
    participant Server as server.py
    participant PG as PostgresDialect
    participant DB as PostgreSQL

    Note over Agent: 1. Understand before changing
    Agent->>Server: get_table_schema(db="dev", table="users")
    Server->>PG: get_schema → columns/types
    PG-->>Agent: schema
    Agent->>Server: sample_table_rows(db="dev", table="users")
    PG-->>Agent: example rows (learn the data shape)

    Note over Agent,DB: 2. Dry-run (the default) — executes, ALWAYS rolls back
    Agent->>Server: execute_write_query(db="dev", sql="UPDATE users SET …")
    Server->>PG: connect(read_only=false) → execute in tx → ROLLBACK
    PG-->>Agent: would-be rows_affected, or the RETURNING rows (grant recorded)

    Agent->>User: "I will run:  UPDATE users SET … (affects 3 rows). Proceed?"
    User-->>Agent: "yes"

    Note over Agent,DB: 3. Re-call to commit — grant + consent
    Agent->>Server: execute_write_query(db="dev", sql="UPDATE users SET …", dry_run=false, user_consent=true)
    Server->>PG: connect(read_only=false) → execute(sql)
    DB-->>Agent: rows affected, or the RETURNING rows (grant consumed by the attempt)
```

Skipping step 2 is not a matter of etiquette: a commit with no matching unexpired grant is **rejected by the server** unless `skip_dry_run=true` attests the user explicitly asked to skip the preview.

`mode` is the **hard boundary** (native, unbypassable). Everything after it — the dry-run stage, `yolo`, `user_consent` — only decides *how much ceremony* a write needs on a DB that is *already* `write`; none of them, nor `skip_dry_run`, can ever make a `read` DB writable. And the two relaxations are scoped: `yolo` waives only the consent prompt (never the preview), `skip_dry_run` waives only the preview (never consent).

**Dry-run writes** (`dry_run=true`, the default): the statement executes inside a transaction that is **always rolled back**, returning its would-be `rows_affected`, or the `RETURNING` rows, and records a grant keyed on the exact `(session, database, sql, params)`. Because nothing commits, only the `mode` gate applies — no yolo or consent needed — which is exactly what lets the agent show the user the real impact *before* asking for consent to the real write. The grant expires after 10 minutes and is **consumed by the commit attempt** it authorizes — success *or* exception, because an ambiguous failure (statement timeout, connection dropped during COMMIT) may still have applied the write, and a blind retry on a live grant would double-apply it. Running the same statement twice means previewing it twice. Caveat (documented on the tool): a dry-run still executes server-side until the rollback, so it briefly takes locks, advances sequences, and fires triggers; `RETURNING` values from a preview are therefore not the values the commit will produce (generated ids differ).

The grant is **scoped to the originating MCP session**, not just the statement text: under the `http` transport one server process serves many clients, so a grant made by one client is invisible to the others (keyed by the live session object via a `WeakKeyDictionary`). Under `stdio` there is one session per process, so this changes nothing. The grant key alone is never a capability another connection can forge by resending identical SQL.

**Single-statement enforcement.** The write path rejects SQL that contains more than one top-level statement *before* it runs, closing a bypass where a stacked `…; COMMIT;` rode the driver's simple-query protocol and committed the change the dry-run's own transaction was meant to roll back. The check is a small character scanner (Rule 1 — not an AST parser) that ignores `;` inside string literals, dollar-quoted bodies, and comments; only real statement boundaries are counted. What passes runs as one prepared statement over the driver's extended protocol, which refuses stacked commands, and the server's row description decides whether the result is `{columns, rows}` or `{rows_affected}`.

**Rows that cannot reach the agent.** asyncpg decodes rows on the client, after the server has run the statement, so a failure there says nothing about the write. Every row path (`PostgresDialect.execute`, `sample_rows` and the cursor) renders each value by its column's type in the row description, because the SDK's JSON step fails on non-UTF-8 `bytes` (on a write preview, after the handler has recorded its grant) and asyncpg decodes both `bytea` and `"char"` to `bytes`. `bytea` arrives as `\x` hex text, a `"char"` column (`relkind`, `contype`, `prokind`, ...) as its character (hex when the byte is not valid UTF-8, and the empty string for the NUL byte, as `''::"char"::text` returns), and a `"char"` inside an anonymous `ROW(...)` as hex because the row description says only `record`. An array of a domain over `"char"` also reads as hex, because that array has its own type. A value Python cannot represent (a date past year 9999) raises a builtin from `fetch`, which `execute` turns into a sanitized `ValueError` saying the statement ran. A preview that fails this way records no grant, so such a statement is committed only with `skip_dry_run` or after casting the value to text. A repeated column name appears twice in `columns` and once in each row, holding its last value.

---

## 6. Flow D — Enabling YOLO mode (persisted)

When the user is tired of confirming every write on a trusted DB, they ask the agent to enable yolo. The server writes it back to disk so it survives restarts.

```mermaid
sequenceDiagram
    actor User
    actor Agent
    participant Server as server.py
    participant Cfg as config.py
    participant FS as connections.json

    User->>Agent: "Enable yolo mode for dev — stop asking me."
    Agent->>Server: set_yolo_mode(database="dev", enabled=true)
    Server->>Cfg: set_yolo("dev", true)
    Cfg->>FS: rewrite connections.json (dev.yolo = true)
    Server-->>Agent: ✅ yolo enabled for "dev" (persisted)

    Note over Agent,FS: Future writes to "dev" skip the consent gate —<br/>across this and all future sessions.<br/>(the dry-run preview still applies)
```

Each flip is also appended to the sidecar `connections.json.audit.log` (source `mcp`). If that line cannot be written after the config was saved, the flip stays in effect and `set_yolo_mode` returns `persisted: true` with `audit_recorded: false` and a `warning`.

`set_yolo_mode("dev", false)` reverts it. YOLO is **per-database**: enabling it on `dev` never affects `prod`.

---

## 7. Flow E — Self-diagnosing connections (the doctor)

Connections are validated **lazily**: the server boots even if a database is down, and *any* tool that hits an unreachable DB gets a sanitized, actionable diagnostic instead of a raw stack trace. The agent (or user) can also probe proactively with `check_database`.

```mermaid
sequenceDiagram
    actor Agent
    participant Server as server.py
    participant Diag as diagnostics.py
    participant PG as PostgresDialect
    participant DB as PostgreSQL

    Agent->>Server: check_database(name="prod")
    Server->>PG: connect(dsn, read_only=true)
    PG->>DB: TCP connect / auth
    DB--xPG: error (refused / auth / no-db / SSL / timeout)
    PG-->>Server: raises driver exception
    Server->>Diag: explain(error)  ⟵ DSN/password NEVER passed in
    Diag-->>Server: {category, cause, fixes[]}
    Server-->>Agent: "❌ prod unreachable — AUTH FAILED.<br/>Likely: wrong user/password or role missing.<br/>Fix: verify credentials; confirm the role exists.<br/>(full checklist: prompt 'troubleshoot_connection')"
    Note over Agent: For the complete gotchas list:
    Agent->>Server: getPrompt("troubleshoot_connection")
    Server-->>Agent: full host/port/firewall/sslmode/<br/>container-localhost/db-name/pool checklist
```

**Error classification** (`diagnostics.py` maps driver exception → sanitized advice — credentials never appear in the output):

| Category | Triggered by (examples) | Sanitized cause + fix shown to agent |
|---|---|---|
| `AUTH_FAILED` | invalid password / role does not exist | "Wrong user/password, or the role doesn't exist. Verify credentials and that the role exists." |
| `HOST_UNREACHABLE` | connection refused / timeout, asyncio's combined `Multiple exceptions: ... Connect call failed` error | "DB not accepting connections. Is it running? Check host/port, firewall. In Docker, `localhost` ≠ the DB container." |
| `DB_NOT_FOUND` | database "x" does not exist | "Database name is wrong or not created yet. Check spelling/case; create it if needed." |
| `DNS_FAILURE` | could not translate host name | "Hostname can't be resolved — likely a typo in the host or a missing VPN/network." |
| `SSL_REQUIRED` | server requires SSL | "Server demands SSL. Add `?sslmode=require` (or appropriate mode) to the DSN." |
| `POOL_EXHAUSTED` | too many connections | "Connection limit hit. Close idle sessions or raise the server's `max_connections`." |
| `UNKNOWN` | anything unmatched | "Unrecognized connection error. See the `troubleshoot_connection` prompt for the full checklist." |

The **`troubleshoot_connection` MCP prompt** is the standalone, full gotchas checklist — discoverable by the agent at any time, not just on error. Targeted fixes appear inline per error; the prompt is the complete reference.

> **Security:** `diagnostics.explain()` receives only the *driver exception type/message-class* — never the `Connection` object or DSN — so no host, user, or password can leak into a tool response or log.

### Fallback-port probing (optional, `fallback_ports`)

Probing lives in `handlers._connect` — **above** the dialect seam, so no dialect knows about it and `Dialect.connect()` keeps its single job of opening one DSN. `_connect` builds the candidate list (`_dsn_candidates`: primary DSN first, then one rewritten DSN per configured `fallback_ports` entry) and walks it, gated purely on the diagnostic category above: a failure classified `HOST_UNREACHABLE` moves to the next candidate, **anything else** (`AUTH_FAILED`, `SSL_REQUIRED`, `DB_NOT_FOUND`, `DNS_FAILURE`, …) is raised immediately so a real misconfiguration is never masked by a port hunt. Each fallback attempt is wrapped in `asyncio.wait_for(FALLBACK_CONNECT_TIMEOUT_SECONDS)` (5s) so a black-holed port can't stall the chain; the primary attempt keeps the driver's own timeout behavior. The port that answers is cached in `Handlers._active_ports` (process memory only — never written back to `connections.json`) so it's tried first next time, re-probed from the primary if it later fails, and forgotten when the primary succeeds; `list_databases` / `check_database` surface it as `active_port`. If every candidate fails, the last sanitized diagnostic is returned with the tried fallback **port numbers** appended — ports only, still no host, user, or DSN (Rule 6). A connection without the key produces a single-candidate list, i.e. exactly the pre-existing behavior.

`check_database` surfaces the outcome structurally: an `OK` row carries `active_port` when a fallback answered, and an `UNREACHABLE` row carries **`failed_port`** when the raised (non-`HOST_UNREACHABLE`) failure came from a probed fallback rather than the primary. Both are port numbers only — never the host (Rule 6) — and `failed_port` exists so a caller can distinguish "the primary rejected us" from "a fallback rejected us" without parsing the prose. The doctor's port-identity check is the first consumer.

### The doctor engine (`doctor.py`) — whole-setup diagnostics

`diagnostics.py` answers *"why did this one connection fail?"*. `doctor.py` answers the broader question behind most support threads — *"why is my installation misbehaving?"* — where the cause is usually **not** the database (issue #12). It is one engine with two front ends: the `db-conn-mcp doctor` CLI subcommand and the `doctor` MCP tool both call `doctor.run_checks(config_path, offline=…)` and differ only in presentation.

```
db-conn-mcp doctor ──┐                        ┌─► clients.py   (client specs / injected entries)
                     ├─► doctor.run_checks ───┼─► config.py    (resolve + validate)
   doctor MCP tool ──┘   (_CHECKS registry)   ├─► handlers.py  (check_database → connectivity)
                                              └─► dialects/    (probe_listener, credential-free)
```

**The registry.** `_CHECKS` is a list of `(name, callable)` pairs; each callable takes a frozen `CheckContext{config_path, offline}` and returns `list[Finding]` — sync or async, awaited transparently. Adding a check is one function plus one registry line, and list order is presentation order. Every result is the same flat, agent-parseable row:

```python
class Finding(TypedDict):
    check: str                                   # the registry name it came from
    status: Literal["ok", "warn", "fail", "skipped"]
    detail: str                                  # human-readable, sanitized
    suggested_action: str                        # machine-actionable, or "none"
```

`suggested_action` is a small closed vocabulary — `reconnect_client`, `upgrade_package`, `swap_primary_port`, `fix_permissions`, `fix_config`, `repair_client_config`, `fix_connection`, `install_doctor_extra`, `run_setup`, `report_bug`, `none` — so an agent can act on a finding without natural-language parsing. Any finding whose detail carries a remedy names it here too; `none` is reserved for findings with nothing to do.

| Check | Asks | Typical finding |
|---|---|---|
| `process_staleness` | Is a running server process older than the installed build? | `warn` + `reconnect_client` — the user upgraded but never reconnected that client |
| `pypi_latest` | Is a newer release published? (cache-bypassed lookup) | `warn` + `upgrade_package`, quoting the `--no-cache-dir` command |
| `config_schema` | Unknown keys / wrong value types in `connections.json`? | `warn` with a did-you-mean hint, or `fail` on an invalid value |
| `secrets_exposure` | Is the plaintext-DSN config world-readable or un-ignored in git? | `warn` (mode bits) / `fail` (committable) |
| `client_paths` | Does each injected client entry still point at a real command — and can each detected client's config be parsed at all? | `warn` + `repair_client_config` |
| `connectivity` | Is each configured database reachable? | `fail` + `fix_connection` with the sanitized cause, plus `port_identity` findings (see below) |

**One scan, two honest answers.** `process_staleness` and `pypi_latest` share `_scan_stale_processes()`, which returns the stale PIDs *or* a skip reason (no `psutil`, no install timestamp) — an empty result is never silently read as "all fresh". `pypi_latest` calls it only on the up-to-date path, so when the user has already upgraded but a pre-upgrade process is still serving, the `ok` detail reads `… is the latest published version — but a running process predates this install; see process_staleness` instead of an all-clear at exactly the wrong moment. The scan is deliberately uncached: a long-lived server would otherwise keep answering from a scan taken before the user restarted anything.

**Two seams the engine reuses rather than reimplements.** `clients.py` was extracted out of `cli.py` so the `client_paths` check can ask "which clients exist, and what command did we inject?" without importing `cli.py` — which already imports `doctor`, so that would be a circular import. And the port-identity probe is a new `Dialect.probe_listener(host, port)` method, so *how you tell a Postgres from something else on a port* stays inside the dialect: the Postgres implementation opens a TCP connection, writes the 8-byte `SSLRequest`, and reads the single `S`/`N` status byte. **No credentials are ever sent**, and the probe reports only a boolean — the host never reaches a finding.

**When the probe runs.** Only when `check_database` reported `AUTH_FAILED` **with no `failed_port`** (i.e. the *primary* port rejected the credentials) and the connection configures `fallback_ports`. A fallback that rejected auth already demonstrably speaks the protocol, so "swap your primary port to it" would be both a false statement and a no-op fix. When a configured fallback *does* answer the probe, the finding names the port number and suggests `swap_primary_port` — the "my tunnel moved" case.

**Two invariants.** (1) `run_checks` never raises: a crashing check becomes a `fail` finding naming only the exception **type**, because driver messages can embed hosts. (2) A check that cannot run reports `skipped`, never a false alarm — no `psutil`, no PyPI reachability, no config file, a non-POSIX filesystem, or a git that can't evaluate ignore rules all degrade to `skipped`. The CLI exits `2` only when at least one finding is a `fail`; `warn` and `skipped` do not fail the run.

`process_staleness` is the one check with an optional dependency: `psutil` is deliberately **not** a hard requirement of the package, so its absence skips that check and nothing else. It also inspects **its own process**: when the doctor runs as the MCP tool inside a server that started before the installed build, that is precisely the reported symptom, so it emits `warn` + `reconnect_client` phrased at *this* client rather than staying silent (a fresh own process still says nothing). Findings name only the PID and the version — never the command line.

### The release nudge (`update_check.py`) — the doctor's instant, unasked-for half

`pypi_latest` is the *authoritative* freshness answer, and the user has to run `doctor` to get it. The nudge is the same fact volunteered by every other interactive command, under a hard constraint: **it may never cost anything.** `update_check.start_check()` fires one HTTPS GET on a **daemon thread** that the caller never joins; `newer_version()` reads whatever that thread has already produced and returns `None` otherwise. Offline, slow, or still in flight are therefore indistinguishable from "you're current" — all three simply print no line. There is no cache file: a state file to locate, version, corrupt, and clean up is not worth a nudge, and the stdlib `urllib.request` keeps a module imported on every CLI invocation dependency-free.

`cli.main` starts the check *before* dispatching the subcommand (so the lookup overlaps the command's own work) and prints at the single seam every handler returns through, success or failure, without touching the exit code. Two gates decide whether it starts at all: stdout must be a **TTY** — a nudge belongs to a human, not to a pipe or a CI log — and `DB_CONN_MCP_NO_UPDATE_CHECK` must be unset. **The serve path never calls it**: `stdio` speaks JSON-RPC on stdout, where a nudge would be protocol corruption, and a client launching this server should make no network request of ours. `PYPI_JSON_URL` and `is_newer` live here and are imported *by* `doctor.py`, so the two lookups can never disagree about which endpoint they ask or which of two versions is newer. Rule 6 holds throughout: nothing from the response is logged, raised, or printed beyond the version string itself, and the request URL is a fixed constant embedding no user data.

---

## 8. Flow F — The browser dashboard (`gui/`) and live verification (`verify.py`)

The CLI wizard and the doctor answer "is this set up, and is it healthy?" from a terminal. The dashboard is the same answers, clickable — and it adds the one question neither could answer honestly: **does the binary your client actually launches speak MCP?**

### Three roles, kept apart

The design's load-bearing distinction is that these are three different things and none of them may impersonate another:

| Role | Who plays it | What it may do |
|---|---|---|
| **Setup front-end** | `gui/app.py` + `gui/static/` | Edit `connections.json` and client entries — through `config.py` and `clients.py`, the same seams the wizard uses |
| **Server-under-test** | A *separately spawned* `db-conn-mcp` process | Answer MCP. Its launch line comes from the client's own config, not from what we think it should be |
| **Test MCP client** | `verify.py`, on the `mcp` SDK's **client** side | Hold a real conversation with the server-under-test and report a verdict |

**The honesty rule: verification never answers from its own process.** The dashboard already imports every handler; answering `tools/list` from itself would be trivially green and would prove nothing about the user's install. So `verify.py` always spawns, always over a real transport, always with the SDK's own client library — the same one the user's AI client embeds. A client whose config still points at a venv that was deleted, or at an older copy on `PATH`, fails here exactly as it fails for the client.

```
GET  /                     ─► index.html (token stamped into its asset URLs + meta tag,
                                session cookie set) │ unauthenticated browser ─► hint page (403)
POST /api/verify/client/{key} ─► verify_client ─spawn─► db-conn-mcp (stdio) ─► verdict
POST /api/verify/http         ─► verify_http   ─spawn─► db-conn-mcp --transport http ─► verdict
POST /api/doctor              ─► doctor.run_checks (unchanged engine, third front end)
GET/POST/PATCH/DELETE /api/databases[/{name}] ─► config.py  (public_view only, never a DSN)
POST /api/clients/{key}/(un)inject            ─► clients.py (inject_entry / remove_entry); appends an inject/uninject audit line via audit.recording_client_change
```

A verdict is a fixed vocabulary, never prose to parse: `answers`, `launch_failed`, `handshake_failed`, `tool_call_failed` (the handshake worked but `list_databases` returned an error, carried in `list_databases_error`), `wrong_tool_count` (the run compares against `EXPECTED_TOOL_COUNT = 23`, the same number the smoke test pins), `timeout`, and — HTTP only — `port_in_use`, because the SSE port is not configurable today and a busy port is not a failure. That last verdict is the *guaranteed* one when the dashboard is riding along inside a server started with `--transport http`: the host process itself holds 8000, so the HTTP check cannot get past it until the port becomes configurable. A standalone `db-conn-mcp gui` (or a dashboard hosted by a stdio server) is where that check means something. A failed `list_databases` call (an `isError` result, or a JSON-RPC error the server sends) outranks the tool count unless the tool is absent from `tools/list` and the count is wrong: that is another MCP server answering `Unknown tool`, and `list_databases_error` still carries its text.

| `list_databases` in `tools/list` | tool count | call failed | verdict |
|---|---|---|---|
| listed | any | yes | `tool_call_failed` |
| absent | not 23 | yes | `wrong_tool_count` |
| absent | 23 | yes | `tool_call_failed` |
| either | not 23 | no | `wrong_tool_count` |
| either | 23 | no | `answers` |

The SDK's own `McpError`s, `CONNECTION_CLOSED` (-32000) and the request timeout (408), are not a failed call and keep `handshake_failed`. Each result also carries the version the spawned server reported in `serverInfo`, and sets `stale` when it differs from the running dashboard's: the "upgraded, but this client still starts the old copy" symptom, now observed per client rather than inferred. (That field only became meaningful once the server stopped advertising the *SDK's* version as its own — see the initialize-handshake fix.)

### The guard stack

Every request passes the same boundary before any route sees it, and the boundary refuses to be constructed with an empty token — an empty credential compares equal to supplying none:

1. **Loopback bind.** `127.0.0.1:31415` only; nothing off-machine can connect.
2. **Host-header allowlist.** Only `127.0.0.1:31415` / `localhost:31415` are served. This is the DNS-rebinding defence: a hostile page that resolves its own name to 127.0.0.1 still arrives with the wrong `Host`.
3. **A per-start token on *every* request** — the page and `/static` included, not just the API — compared with `hmac.compare_digest` on bytes (a `str` compare raises on non-ASCII, and a crash *inside* the boundary would escape to the error middleware as a CSP-less 500). It is accepted in one fixed order: the `X-GUI-Token` **header**, then the `?token=` **query parameter**, then — **for safe methods only (`GET`/`HEAD`)** — the **session cookie**. That cookie (`db_conn_mcp_gui`) is set by the index route alone, never by an API response; it is `HttpOnly`, `SameSite=Strict`, `Path=/`, session-lifetime, and not `Secure` (loopback is plain http, so a `Secure` cookie would never come back). It is *ambient* — the browser attaches it to requests the user did not compose — so it can never authorize a mutation: `SameSite=Strict` is the browser's half of that promise, and the method check is the server's half, which does not depend on the browser keeping its half. Because a browser does not copy the page's `?token=` onto its subresource requests, `index.html` carries the marker `__GUI_TOKEN__`, replaced server-side with the percent-encoded token so it cannot break out of the attribute it lands in — in the asset URLs and in a `<meta name="gui-token">` tag, which is where `app.js` reads it from when a cookie-authenticated visit arrives with no query string at all. That leaks nothing new: the token is already in the address bar of the page being served.
   An unauthenticated `GET /` whose `Accept` prefers `text/html` — a human navigating — gets a hint page instead of `{"error": "forbidden"}`. **The status is still 403**; only the representation changes, and it discloses nothing but the tool's name and `db-conn-mcp gui`. Every other unauthenticated request — any other path, any other method, any other `Accept` — keeps the opaque JSON refusal, so route probing learns nothing.
4. **`content-security-policy: default-src 'self'`, no CORS, `cache-control: no-store`** on every response, 403s included — the page fetches nothing external, no other origin can read it, and nothing carrying `?token=` reaches the browser's disk cache.
   The hint page is the one response served under a different policy, and it is a *stricter* one: `default-src 'none'; style-src 'unsafe-inline'`. It cannot fetch the real stylesheet — that sits behind the guard that just refused it — so it carries a small `<style>` block instead, and pays for that with a default of `'none'` rather than `'self'`: no script, image, font, frame or XHR from anywhere, this origin included. Its body is a module-level constant with no interpolation and no script of any kind, so `'unsafe-inline'` can only ever apply the CSS written in that constant.
5. **POST for anything that spawns or writes.** Verification, doctor, injection, and connection mutations are never reachable by a link, an image tag, or a form GET.
6. **DSNs are inbound-only.** Responses are built from `Connection.public_view()`, so no route *has* a field a DSN could travel out in. A rejected body reports the offending **field names** only: a pydantic `ValidationError` stringifies the values it rejected, and one of those is the DSN, so its text never reaches a response (Rule 6). The same reflex covers everything else — an unparseable client config yields a category, never the file's contents; an unknown connection or client key is not echoed back.
7. **Text-only rendering.** The page writes every value with `textContent`; a database or table name cannot become markup.

Two `asyncio.Lock`s live per app, and deliberately are not one: `config_lock` serializes the coroutines of this app so each load-mutate-save of `connections.json` (and of a client config) is indivisible against a lost update (the `connections.json.lock` file lock, taken inside it by `config.locked`, serializes processes: the MCP server, the CLI and the dashboard, and is opened with the same refusal as the audit log, so a `.lock` that is a link or not a regular file refuses the change; a request that will be refused is answered from an unlocked read before the file lock, so it creates nothing, and the check is repeated under the lock), while `verify_lock` serializes spawns so two tabs cannot race processes. Sharing them would park every config edit behind a ~30-second subprocess.

### The ride-along lifecycle

The dashboard is not a separate daemon a user has to remember to start — it rides along with the server:

```
server.run(gui=True)  ──► gui.start_in_thread()
                             │  bind 127.0.0.1:31415  ── taken? ─► return False, silently
                             │  ▼ won the port
                             │  write ~/.db-conn-mcp/gui-token (created 0600, not chmod'ed after)
                             └─► uvicorn on a daemon thread, logs suppressed
```

**Bind first, then serve**: claiming the socket *is* the election, so the first server process to start wins and every later one skips without an error, a log line, or a retry. The whole call is wrapped so that any GUI failure whatsoever returns `False` rather than reaching the MCP server — stdout carries the protocol, so uvicorn's logging is disabled outright and its access log doubly so (the request line contains `?token=<secret>`). Only the winner writes the token file, and it is created with mode `0600` rather than chmod'ed afterwards: a write-then-chmod leaves the secret at the umask default for the window in between. `--no-gui` skips the whole thing.

`db-conn-mcp gui` is the second front end. It reads the token file and probes `/api/summary` with the token in a **header** (a URL ends up in logs and process listings; the query form is used only for the browser hand-off), and reuses that dashboard if the response identifies itself as ours. Otherwise it runs standalone in the foreground: same app plus an `on_request` callback driving a 15-minute idle shutdown — mounted *inside* the guard, so an unauthenticated poker cannot hold the process open. A port held by something that is not us is reported as exactly that.

---

## 9. Extensibility — Adding a Database

Adding MySQL or SQLite later touches **exactly one new file** plus a one-line registration. Nothing above the dialect layer changes.

```mermaid
flowchart LR
    subgraph Today [v1 — today]
        REG[registry] --> PGD[postgres.py]
    end
    subgraph Later [adding MySQL]
        REG2[registry<br/>+1 line] --> PGD2[postgres.py]
        REG2 -.new file.-> MYD[mysql.py]
    end
    Today ==> Later
```

The contract a new dialect must satisfy:

```python
class Dialect(ABC):
    scheme: str  # e.g. "mysql"

    async def connect(self, dsn, *, read_only): ...  # native read-only enforcement lives here
    async def probe_listener(self, host, port): ...  # credential-free "is this us?" handshake
    async def list_tables(self, conn, pattern=None, limit=None): ...  # narrowed in SQL
    async def get_schema(self, conn, table): ...
    async def table_indexes(self, conn, table): ...  # get_table_schema(include_indexes=True)
    async def sample_rows(self, conn, table, n=10): ...
    async def execute(self, conn, sql, params=None, timeout_ms=None): ...  # driver bind params
    async def describe_query_error(self, conn, sql, error): ...  # lines added to a failed read's message
    async def execute_dry_run(self, conn, sql, params=None, timeout_ms=None): ...  # tx + ROLLBACK
    async def open_cursor(self, conn, sql, params=None): ...  # native server-side cursor
    async def get_object_definition(self, conn, object_type, name): ...
    async def cancel_backend(self, conn, pid): ...
    async def explain(self, conn, sql, analyze=False, params=None): ...  # plan the bound query
    async def check_sequences(self, conn, behind_only=True): ...  # problems only by default, plus skipped probes
    async def table_stats(self, conn, limit=None, min_size_bytes=None, table=None): ...
    async def show_activity(self, conn, include_query=False): ...
```

(plus the schema-export and search methods — see `dialects/base.py` for the full, documented contract.)

| DB | Read-only mechanism (inside `connect`) | Introspection source |
|---|---|---|
| PostgreSQL (v1) | `SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY` | `information_schema` + `pg_catalog` |
| MySQL (future) | `START TRANSACTION READ ONLY` | `information_schema` |
| SQLite (future) | open file with `?mode=ro` | `sqlite_master` / `PRAGMA` |

Because each dialect owns its own read-only enforcement and catalog queries, those per-database differences **never leak** into `safety.py` or `server.py`.

---

## 10. End-to-End at a Glance

```
Human ──setup──► connections.json ──read──► config.py
                                              │
AI Agent ──MCP (stdio/http)──► server.py ─────┼─► safety.py      (write gate)
                                  │            ├─► guard.py       (untrusted-data fence)
                                  │            ├─► diagnostics.py (sanitized cause)
                                  │            ├─► doctor.py      (whole-setup checks)
                                  ▼            ▼
                              dialects/registry ──► PostgresDialect ──► PostgreSQL
                                (scheme → impl)      (RO guard + SQL)

Browser ──HTTP 127.0.0.1:31415 (token)──► gui/app.py ──► config.py · clients.py · doctor.py
                                              └──► verify.py ──spawns──► a real server process
```

1. A human registers a DB once via the CLI wizard → `connections.json`.
2. An agent connects over MCP and **explores** (`list_*`, `get_table_schema`, `sample_table_rows`) — always read-only.
3. **Reads** run inside a native read-only transaction.
4. **Everything coming back** is fenced as untrusted data on the text channel (`guard.py`, applied once at the `call_tool` seam), and the server's `instructions` carry the same standing policy; the five row-value tools emit no `structuredContent` at all, so their data exists only inside the fence, while the five tools with an `outputSchema` keep theirs schema-valid and the rest answer on the text channel only.
5. **Writes** pass through the server-side gate: `mode` (hard) → dry-run-first (a commit needs a prior preview of the identical statement, unless the user asked to skip) → `yolo` (persisted trust) → `user_consent` (per-op ask).
6. `set_yolo_mode` lets a trusted DB skip the per-op ask, persisted to disk.
7. Any unreachable DB yields a **sanitized diagnostic** (cause + fix), never a raw error or leaked DSN; `check_database` probes proactively and `troubleshoot_connection` is the full gotchas checklist.
8. When the problem isn't the database, the **doctor** (`db-conn-mcp doctor` or the `doctor` tool) sweeps the whole setup — stale processes, release freshness, config schema, secrets exposure, client entries, connectivity — into one list of sanitized, machine-actionable findings.
9. All of that is also **clickable**: a loopback, token-guarded **dashboard** rides along with every server start (`--no-gui` opts out) and `db-conn-mcp gui` opens it — connections CRUD without ever displaying a DSN, client inject/uninject through the same seam as the wizard, the doctor, and **live verification** that spawns each client's own launch line and talks real MCP to it.
