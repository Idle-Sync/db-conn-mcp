"""The ``Dialect`` ABC — the extensibility contract every database must satisfy.

A dialect is one database family and the only place DB-specific SQL/behavior lives,
*including* native read-only enforcement (which must never leak upward).
"""

from abc import ABC, abstractmethod
from typing import Any


class Dialect(ABC):
    """One database family. Implement this + register it to add a new database."""

    #: The DSN scheme this dialect handles, e.g. ``"postgresql"``.
    scheme: str

    @abstractmethod
    async def connect(self, dsn: str, *, read_only: bool) -> Any:
        """Open a connection.

        When ``read_only=True``, enforce it *natively* before returning the
        connection (Postgres: ``SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY``).
        """

    @abstractmethod
    async def list_tables(
        self, conn: Any, pattern: str | None = None, limit: int | None = None
    ) -> list[dict]:
        """Return tables and views as ``[{schema, name, kind}]``.

        ``pattern`` narrows to names containing it (case-insensitive) — the same
        containment match :meth:`find_columns` applies to column names — and ``limit``
        returns at most that many rows. Both MUST be bound, never interpolated (Rule 9).
        The return shape never changes: a bare list, with no truncation marker.
        """

    @abstractmethod
    async def get_schema(self, conn: Any, table: str) -> dict:
        """Return columns, types, nullability, and PK/FK for one table.

        Raises ``ValueError`` naming the table when no table or view by that name exists.
        A relation that exists without visible columns answers with ``columns: []``.
        """

    @abstractmethod
    async def table_indexes(self, conn: Any, table: str) -> list[dict]:
        """Return one table's indexes as ``[{name, columns, unique, method}]``.

        ``columns`` is the index's key list *in index order* (an expression index
        reports its expression) — key columns only, so an INCLUDE payload is not
        listed; ``unique`` says whether it enforces uniqueness;
        ``method`` is the access method (``btree``, ``gin``, ...). ``table`` may be
        schema-qualified and MUST be resolved with bound parameters — the same
        resolution :meth:`get_schema` uses — never interpolated (Rule 9).
        """

    @abstractmethod
    async def get_database_schema(self, conn: Any) -> dict:
        """Return the whole database's schema in one deterministic pass.

        Returns ``{"tables": [{schema, name, columns, primary_key, foreign_keys}]}``
        covering every non-system base table, with columns ordered by position and
        tables ordered by ``schema, name`` so repeated runs are byte-identical. No
        user-supplied identifiers are involved, so there is no injection surface.
        """

    @abstractmethod
    async def get_database_ddl(self, conn: Any) -> str:
        """Return a runnable, self-contained DDL script recreating the whole schema.

        Assembled entirely from native catalog functions (Postgres: ``pg_get_*def``),
        ordered so the script runs top-to-bottom: schemas → sequences → tables →
        constraints (PK/UNIQUE/CHECK/FK, FKs last so references resolve) → indexes →
        trigger functions → triggers. No external tooling; covers the common cases.
        Identifiers are quoted by the database, so there is no injection surface.
        """

    @abstractmethod
    async def dump_schema_sql(self, dsn: str) -> dict:
        """Faithful schema dump via the database's own native dump tool (Postgres: ``pg_dump``).

        Takes the ``dsn`` rather than a live connection because the native tool manages
        its own connection. Returns one of:
        ``{"status": "ok", "ddl": str}`` on success,
        ``{"status": "pg_dump_not_found", "message": str}`` if the tool isn't installed,
        ``{"status": "pg_dump_failed", "message": str}`` on a (sanitized) failure.
        The message is always agent-safe — it never echoes the DSN, host, user, or
        password (Rule 6).
        """

    @abstractmethod
    async def sample_rows(self, conn: Any, table: str, n: int = 10) -> list[dict]:
        """Return the first ``n`` rows. The identifier MUST be safely quoted (Rule 9).

        Values render as in :meth:`execute` (Postgres: ``bytea`` as ``\\x`` hex text,
        ``"char"`` as its character).
        """

    @abstractmethod
    async def execute(
        self,
        conn: Any,
        sql: str,
        params: list[Any] | None = None,
        timeout_ms: int | None = None,
    ) -> dict:
        """Run raw SQL; return ``{columns, rows}`` or ``{rows_affected}``.

        ``{columns, rows}`` when the statement describes a result set, which includes a
        write with ``RETURNING`` and a query that matches no rows; otherwise
        ``{rows_affected}``. The database decides, not the SQL text. Row values must
        survive JSON serialization, so rendering follows the server's column type (Postgres:
        ``bytea`` as ``\\x`` hex text; a ``"char"`` column such as ``relkind``, ``contype`` or
        ``prokind`` as its character, hex when the byte is not valid UTF-8; a ``"char"``
        inside an anonymous ``ROW(...)`` as hex because the row description says only
        ``record``; an array of a domain over ``"char"`` as hex because that array has its
        own type).

        A statement that ran but whose rows cannot be decoded raises a sanitized
        ``ValueError`` saying that it ran.

        ``params`` are bound via the driver's native parameterization (Postgres:
        ``$1``/``$2`` placeholders) — never interpolated into the SQL text. A
        ``timeout_ms`` cancels the statement and raises a sanitized ``ValueError``
        when exceeded.
        """

    async def describe_query_error(self, conn: Any, sql: str, error: Exception) -> str:
        """Return lines to add to a failed statement's message, or ``""`` for none.

        Called on the connection the statement failed on, before it is closed. A dialect
        that can say more than the driver's message (where in ``sql`` the error is, which
        columns the table does have) overrides this. It must not raise: the caller is
        already reporting ``error``.
        """
        return ""

    @abstractmethod
    async def execute_dry_run(
        self,
        conn: Any,
        sql: str,
        params: list[Any] | None = None,
        timeout_ms: int | None = None,
    ) -> dict:
        """Run ``sql`` inside a transaction, report the outcome, then ROLL BACK.

        Returns the same shape as :meth:`execute` plus ``{"dry_run": True,
        "rolled_back": True}``. Nothing commits, but the statement really executes
        first (native transaction semantics): it briefly takes locks, may advance
        sequences, and fires triggers before the rollback discards their effects.
        """

    @abstractmethod
    async def open_cursor(self, conn: Any, sql: str, params: list[Any] | None = None) -> Any:
        """Open a native server-side cursor for a read-only query.

        Returns a cursor handle owning ``conn`` and its transaction, exposing
        ``await fetch(n) -> list[dict]`` and ``await close()`` (which must also
        close the underlying connection). The caller keeps the handle alive
        across tool calls; the dialect never stores it. Fetched values render as in
        :meth:`execute` (Postgres: ``bytea`` as ``\\x`` hex text, ``"char"`` as its
        character).
        """

    @abstractmethod
    async def get_object_definition(self, conn: Any, object_type: str, name: str) -> list[dict]:
        """Return faithful definitions for non-table objects by name.

        ``object_type`` is one of ``view``/``function``/``trigger``/``sequence``/
        ``index``; ``name`` may be schema-qualified. Returns every match (same
        name in several schemas, overloaded functions) as
        ``[{schema, name, kind, definition}]`` — definitions produced by the
        database's own ``pg_get_*def``-style functions, never hand-assembled.
        Raises ``ValueError`` for an unknown ``object_type``.
        """

    @abstractmethod
    async def cancel_backend(self, conn: Any, pid: int) -> dict:
        """Ask the server to cancel the query running in backend ``pid`` (native).

        Returns ``{"pid": pid, "cancelled": bool}`` — ``False`` means no such
        backend or no permission (only same-user backends can be cancelled
        without superuser). Cancels the *statement*; the session survives.
        """

    @abstractmethod
    async def explain(
        self,
        conn: Any,
        sql: str,
        analyze: bool = False,
        params: list[Any] | None = None,
    ) -> dict:
        """Return the query plan as ``{"plan": [str, ...]}``.

        With ``analyze=True`` the statement is actually executed to collect real
        timings — callers must only pass validated read-only SQL, and the
        read-only session blocks any write natively as defense-in-depth.

        ``params`` bind through the driver's native parameterization — the same
        mechanism :meth:`execute` uses — so the plan is the one the *bound* query
        gets, which can differ from the plan for the same SQL with literals.
        """

    @abstractmethod
    async def check_sequences(self, conn: Any, behind_only: bool = True) -> dict:
        """Compare every column-owned sequence with the max value in its column.

        Returns ``{"total_sequences": int, "sequences": [{sequence_schema, sequence,
        table_schema, table, column, last_value, is_called, max_id, behind}],
        "skipped": [{sequence_schema, sequence, table_schema, table, column, reason}]}``
        where ``behind=True`` means the next sequence value would collide with existing
        data (the classic post-migration stale-sequence problem).

        ``behind_only=True`` (the default) keeps only the problem rows in
        ``sequences``; ``False`` returns the full census. ``total_sequences`` always
        counts every sequence actually inspected, so a filtered answer still says how
        much was checked; it does not count skipped ones.

        ``skipped`` is always present (empty when nothing was skipped) and lists every
        sequence that could not be probed, so the tool's ``behind_count: 0`` means all
        clear only when ``skipped`` is empty. ``reason`` is ``"no_privilege"`` (grant
        USAGE on the schema and SELECT on the sequence and its table) or
        ``"probe_failed"`` (the owning column is not numeric or the sequence could not
        be read). An entry carries those six
        keys only, never the database's error text.
        """

    @abstractmethod
    async def table_stats(
        self,
        conn: Any,
        limit: int | None = None,
        min_size_bytes: int | None = None,
        table: str | None = None,
    ) -> list[dict]:
        """Approximate row counts and on-disk sizes per user table.

        Returns ``[{schema, table, approx_rows, table_bytes, index_bytes,
        total_bytes}]`` ordered largest-first. Row counts come from the
        database's own statistics (fast, approximate) — no table scans.

        ``table`` narrows to one table (may be schema-qualified), ``min_size_bytes``
        drops anything smaller than that total size, and ``limit`` caps the scan.
        Filter values MUST be bound, never interpolated (Rule 9). With ``limit`` set,
        implementations return up to ``limit + 1`` rows — the extra row is how the
        caller detects truncation; capping to ``limit`` is the caller's job.
        """

    @abstractmethod
    async def show_activity(self, conn: Any, include_query: bool = False) -> list[dict]:
        """Sanitized view of current server activity (who holds connections).

        Never includes user names or client addresses; query text only when
        ``include_query=True`` (truncated). Returns ``[{pid, state, wait_event_type,
        wait_event, backend_type, application_name, query_age, transaction_age[, query]}]``.
        """

    @abstractmethod
    def validate_read_only(self, sql: str) -> None:
        """Raise ``ValueError`` if ``sql`` is not a single read-only statement.

        Defense-in-depth for the read tool: the native read-only transaction is a
        *session* setting an attacker-influenced query could flip (Postgres: ``SET
        SESSION CHARACTERISTICS ... READ WRITE``) or smuggle a second statement past.
        This pure check rejects anything that isn't one read-only, row-returning
        statement, *before* a connection is opened.
        """

    @abstractmethod
    async def find_columns(self, conn: Any, pattern: str, limit: int | None = None) -> list[dict]:
        """Fuzzy (case-insensitive substring) search for columns by name across tables.

        Returns ``[{schema, table, column, type, nullable}]`` for columns whose name
        matches ``pattern``, at most ``limit`` of them when given. Both values MUST be
        bound, never interpolated (Rule 9); the return shape never changes.
        """

    @abstractmethod
    async def search_value(
        self, conn: Any, value: str, tables: list[str] | None = None, limit_per_column: int = 5
    ) -> dict:
        """Fuzzy search for ``value`` in the data across (optionally scoped) tables.

        When ``tables`` is given, only those are scanned; otherwise all non-system,
        non-junk base tables. Returns
        ``{"results": [{schema, table, column, matches, samples}], "truncated": bool}``.
        """

    @abstractmethod
    async def probe_listener(self, host: str, port: int) -> bool:
        """Credential-free check: is this database family listening at host:port?

        MUST NOT send credentials — connection-level handshake only (Postgres: TCP
        connect + 8-byte SSLRequest, read the 1-byte S/N reply). Returns False on
        refusal, timeout, or a non-matching reply. Used by the doctor's
        port-identity check; never logs or returns the host (Rule 6).
        """
