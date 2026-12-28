"""Lapisan SQLite WAL sidecar untuk Karjimut Context Shield (`.karjimut/workspace_index.db`).

Terpisah sepenuhnya dari database core Karjimut (`sleep_mcp.db`).
v0.2.0:
  - Migrasi skema otomatis yang aman (idempoten) dari v0.1.0 ke v0.2.0.
  - Tabel `reexports` (pelacakan re-export hub) & `file_ranks` (PageRank sentralitas).
  - Provenance `git_branch` & `commit_sha` pada `dead_ends` (branch-aware, tanpa hard-delete).
  - Persistence log mentah `tee` pada `.karjimut/logs/<obs_id>.log` + flag `was_auto_raw`.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from .bridge import sanitasi_teks

SIDECAR_DIR_NAME = ".karjimut"
SIDECAR_DB_NAME = "workspace_index.db"
SIDECAR_LOG_SUBDIR = "logs"

_PRAGMAS: tuple[str, ...] = (
    "PRAGMA busy_timeout=5000;",
    "PRAGMA journal_mode=WAL;",
    "PRAGMA synchronous=NORMAL;",
    "PRAGMA foreign_keys=ON;",
)

_CONN_PRAGMAS: tuple[str, ...] = (
    "PRAGMA busy_timeout=5000;",
    "PRAGMA synchronous=NORMAL;",
    "PRAGMA foreign_keys=ON;",
)

_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS files (
        rel_path TEXT PRIMARY KEY,
        content_hash TEXT NOT NULL,
        mtime REAL NOT NULL,
        line_count INTEGER NOT NULL DEFAULT 0,
        lang TEXT NOT NULL DEFAULT 'unknown',
        indexed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS symbols (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        rel_path TEXT NOT NULL,
        name TEXT NOT NULL,
        kind TEXT NOT NULL,
        parent TEXT NOT NULL DEFAULT '',
        start_line INTEGER NOT NULL,
        end_line INTEGER NOT NULL,
        signature TEXT NOT NULL DEFAULT '',
        doc_summary TEXT NOT NULL DEFAULT '',
        body_hash TEXT NOT NULL DEFAULT '',
        decorators TEXT NOT NULL DEFAULT '',
        FOREIGN KEY (rel_path) REFERENCES files(rel_path) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS edges (
        source_path TEXT NOT NULL,
        target_path TEXT NOT NULL,
        edge_type TEXT NOT NULL,
        symbol_name TEXT NOT NULL DEFAULT '',
        line_no INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (source_path, target_path, edge_type, symbol_name)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS reexports (
        hub_path TEXT NOT NULL,
        origin_path TEXT NOT NULL,
        symbol_name TEXT NOT NULL,
        PRIMARY KEY (hub_path, origin_path, symbol_name)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS file_ranks (
        rel_path TEXT PRIMARY KEY,
        pagerank REAL NOT NULL DEFAULT 0.0,
        in_degree INTEGER NOT NULL DEFAULT 0,
        out_degree INTEGER NOT NULL DEFAULT 0
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS co_changes (
        file_a TEXT NOT NULL,
        file_b TEXT NOT NULL,
        co_count INTEGER NOT NULL,
        total_a INTEGER NOT NULL,
        ratio REAL NOT NULL,
        weight REAL NOT NULL,
        last_commit_ts INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (file_a, file_b)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS git_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS dead_ends (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        error_sig TEXT NOT NULL,
        target_path TEXT NOT NULL DEFAULT '',
        approach TEXT NOT NULL,
        reason TEXT NOT NULL,
        env_fingerprint TEXT NOT NULL DEFAULT '',
        git_branch TEXT NOT NULL DEFAULT '',
        commit_sha TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'ACTIVE',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        expires_at TIMESTAMP NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS observations (
        obs_id TEXT PRIMARY KEY,
        command TEXT NOT NULL,
        exit_code INTEGER NOT NULL,
        raw_output TEXT NOT NULL,
        stub_output TEXT NOT NULL,
        raw_tokens INTEGER NOT NULL DEFAULT 0,
        stub_tokens INTEGER NOT NULL DEFAULT 0,
        raw_lines INTEGER NOT NULL DEFAULT 0,
        raw_log_path TEXT NOT NULL DEFAULT '',
        was_auto_raw INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_symbols_path ON symbols(rel_path);",
    "CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);",
    "CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target_path, edge_type);",
    "CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source_path, edge_type);",
    "CREATE INDEX IF NOT EXISTS idx_reexports_origin ON reexports(origin_path);",
    "CREATE INDEX IF NOT EXISTS idx_reexports_hub ON reexports(hub_path);",
    "CREATE INDEX IF NOT EXISTS idx_cochanges_a ON co_changes(file_a, weight DESC);",
    "CREATE INDEX IF NOT EXISTS idx_dead_ends_status ON dead_ends(status, target_path);",
    "CREATE INDEX IF NOT EXISTS idx_obs_created ON observations(created_at DESC);",
)


def get_sidecar_db_path(workspace: Path, explicit_db: str | None = None) -> Path:
    """Menentukan path database sidecar `.karjimut/workspace_index.db` (anti symlink/traversal)."""
    if explicit_db:
        p = Path(explicit_db).expanduser()
        if p.is_symlink():
            raise ValueError(f"Path sidecar database tidak boleh symlink: {p}")
        return p.resolve()
    ws_res = workspace.resolve()
    sidecar_dir = ws_res / SIDECAR_DIR_NAME
    if sidecar_dir.is_symlink():
        raise ValueError(f"Direktori sidecar tidak boleh symlink: {sidecar_dir}")
    db_file = sidecar_dir / SIDECAR_DB_NAME
    if db_file.is_symlink():
        raise ValueError(f"File sidecar database tidak boleh symlink: {db_file}")
    return db_file


def get_obs_log_dir(sidecar_db: Path) -> Path:
    """Direktori penyimpanan file log mentah (`tee` pattern) berdampingan dengan sidecar DB."""
    return sidecar_db.parent / SIDECAR_LOG_SUBDIR


def _ensure_columns(conn: sqlite3.Connection, table: str, specs: tuple[tuple[str, str], ...]) -> None:
    cols = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if not cols:
        return
    for col_name, col_ddl in specs:
        if col_name not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_ddl};")


def _migrasi_sidecar_v2(conn: sqlite3.Connection) -> None:
    """Migrasi kolom idempoten untuk DB sidecar lama agar tetap kompatibel mundur."""
    _ensure_columns(conn, "symbols", (("decorators", "TEXT NOT NULL DEFAULT ''"),))
    _ensure_columns(
        conn,
        "dead_ends",
        (
            ("git_branch", "TEXT NOT NULL DEFAULT ''"),
            ("commit_sha", "TEXT NOT NULL DEFAULT ''"),
        ),
    )
    _ensure_columns(
        conn,
        "observations",
        (
            ("raw_log_path", "TEXT NOT NULL DEFAULT ''"),
            ("was_auto_raw", "INTEGER NOT NULL DEFAULT 0"),
        ),
    )


def init_sidecar_db(db_path: Path) -> Path:
    """Membuat dan memigrasikan tabel sidecar SQLite WAL secara idempoten."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        for p in _PRAGMAS:
            conn.execute(p)
        conn.execute("BEGIN IMMEDIATE;")
        try:
            for ddl in _DDL:
                conn.execute(ddl)
            _migrasi_sidecar_v2(conn)
        except BaseException:
            conn.execute("ROLLBACK;")
            raise
        else:
            conn.execute("COMMIT;")
    finally:
        conn.close()
    return db_path


def _strip_dot_slash(path_str: str) -> str:
    norm = str(path_str or "").replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


_sidecar_init_lock = threading.Lock()
_sidecar_initialized: set[str] = set()


@contextmanager
def sidecar_conn(db_path: Path, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
    """Context manager koneksi sidecar WAL dengan auto-init ter-cache (atau strictly read-only tanpa membuat file)."""
    if db_path.is_symlink() or db_path.parent.is_symlink():
        raise ValueError(f"Path sidecar tidak boleh symlink: {db_path}")
    if read_only:
        if not db_path.is_file():
            raise FileNotFoundError(f"Sidecar DB belum tersedia: {db_path}")
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only = ON;")
            yield conn
        finally:
            conn.close()
        return
    key = os.path.normcase(str(db_path.resolve()))
    with _sidecar_init_lock:
        if key not in _sidecar_initialized or not db_path.is_file():
            init_sidecar_db(db_path)
            _sidecar_initialized.add(key)
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        for p in _CONN_PRAGMAS:
            conn.execute(p)
        yield conn
    finally:
        conn.close()


@contextmanager
def transaksi(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Transaksi atomik BEGIN IMMEDIATE."""
    conn.execute("BEGIN IMMEDIATE;")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK;")
        raise
    else:
        conn.execute("COMMIT;")


# ---------------------------------------------------------------------------
# CRUD Observations (Lossless Observation Store + tee log file on disk)
# ---------------------------------------------------------------------------
def save_observation(
    conn: sqlite3.Connection,
    *,
    obs_id: str,
    command: str,
    exit_code: int,
    raw_output: str,
    stub_output: str,
    raw_tokens: int,
    stub_tokens: int,
    raw_lines: int,
    raw_log_path: str = "",
    was_auto_raw: bool = False,
    max_keep: int = 200,
) -> str:
    """Menyimpan observasi mentah secara lossless dan memangkas entri sangat lama."""
    cmd_clean = sanitasi_teks(command)[:1000]
    raw_clean = sanitasi_teks(raw_output)
    stub_clean = sanitasi_teks(stub_output)
    pruned_paths: list[str] = []

    with transaksi(conn):
        conn.execute(
            """
            INSERT OR REPLACE INTO observations
                (obs_id, command, exit_code, raw_output, stub_output,
                 raw_tokens, stub_tokens, raw_lines, raw_log_path, was_auto_raw)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                obs_id,
                cmd_clean,
                int(exit_code),
                raw_clean,
                stub_clean,
                max(0, int(raw_tokens)),
                max(0, int(stub_tokens)),
                max(0, int(raw_lines)),
                str(raw_log_path or ""),
                1 if was_auto_raw else 0,
            ),
        )
        old_rows = conn.execute(
            """
            SELECT obs_id, raw_log_path FROM observations
            WHERE obs_id NOT IN (
                SELECT obs_id FROM observations ORDER BY rowid DESC LIMIT ?
            )
            """,
            (max(10, int(max_keep)),),
        ).fetchall()
        if old_rows:
            pruned_paths = [str(r["raw_log_path"]) for r in old_rows if r["raw_log_path"]]
            conn.execute(
                """
                DELETE FROM observations
                WHERE obs_id NOT IN (
                    SELECT obs_id FROM observations ORDER BY rowid DESC LIMIT ?
                )
                """,
                (max(10, int(max_keep)),),
            )

    for lp in pruned_paths:
        try:
            Path(lp).unlink(missing_ok=True)
        except OSError:
            pass
    return obs_id


def get_observation(conn: sqlite3.Connection, obs_id: str) -> dict[str, Any] | None:
    """Mengambil satu entri observasi lengkap berdasarkan ID handle."""
    row = conn.execute(
        """
        SELECT obs_id, command, exit_code, raw_output, stub_output,
               raw_tokens, stub_tokens, raw_lines, raw_log_path, was_auto_raw, created_at
        FROM observations WHERE obs_id = ?
        """,
        (obs_id.strip(),),
    ).fetchone()
    return dict(row) if row is not None else None


# ---------------------------------------------------------------------------
# CRUD Dead-End Graveyard (Branch-Aware, Provenance-Bound, Non-Destructive)
# ---------------------------------------------------------------------------
def add_dead_end(
    conn: sqlite3.Connection,
    *,
    error_sig: str,
    approach: str,
    reason: str,
    target_path: str = "",
    env_fingerprint: str = "",
    git_branch: str = "",
    commit_sha: str = "",
    ttl_days: int = 7,
) -> int:
    """Mencatat pendekatan gagal baru dengan provenance `(git_branch, commit_sha, env_fingerprint)`."""
    sig = sanitasi_teks(error_sig).strip()[:240]
    app = sanitasi_teks(approach).strip()[:300]
    rsn = sanitasi_teks(reason).strip()[:300]
    norm_path = _strip_dot_slash(target_path)
    branch_clean = str(git_branch or "").strip()[:120]
    sha_clean = str(commit_sha or "").strip()[:40]
    if not sig or not app or not rsn:
        raise ValueError("error_sig, approach, dan reason wajib diisi.")

    expires_at = None
    if ttl_days > 0:
        exp_dt = datetime.now(timezone.utc) + timedelta(days=int(ttl_days))
        expires_at = exp_dt.strftime("%Y-%m-%d %H:%M:%S")

    with transaksi(conn):
        existing = conn.execute(
            """
            SELECT id FROM dead_ends
            WHERE status = 'ACTIVE' AND lower(error_sig) = lower(?) AND lower(approach) = lower(?)
              AND target_path = ? AND git_branch = ?
            LIMIT 1
            """,
            (sig, app, norm_path, branch_clean),
        ).fetchone()
        if existing is not None:
            conn.execute(
                """
                UPDATE dead_ends
                SET reason = ?, env_fingerprint = ?, commit_sha = ?, expires_at = ?, created_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (rsn, env_fingerprint, sha_clean, expires_at, int(existing["id"])),
            )
            return int(existing["id"])

        cur = conn.execute(
            """
            INSERT INTO dead_ends
                (error_sig, target_path, approach, reason, env_fingerprint, git_branch, commit_sha, status, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?)
            """,
            (sig, norm_path, app, rsn, env_fingerprint, branch_clean, sha_clean, expires_at),
        )
        return int(cur.lastrowid)


def prune_expired_dead_ends(conn: sqlite3.Connection) -> int:
    """Menandai dead-end kedaluwarsa sebagai STALE (temporal versioning, tanpa hard-delete)."""
    with transaksi(conn):
        cur = conn.execute(
            """
            UPDATE dead_ends
            SET status = 'STALE'
            WHERE status = 'ACTIVE'
              AND expires_at IS NOT NULL
              AND expires_at <= CURRENT_TIMESTAMP
            """
        )
        return int(cur.rowcount or 0)


def list_dead_ends(
    conn: sqlite3.Connection,
    *,
    target_path: str | None = None,
    git_branch: str | None = None,
    include_all: bool = False,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Mengambil daftar dead-end (default hanya ACTIVE & belum kedaluwarsa)."""
    prune_expired_dead_ends(conn)
    clauses: list[str] = []
    params: list[Any] = []
    if not include_all:
        clauses.append("status = 'ACTIVE'")
    if target_path:
        norm = _strip_dot_slash(target_path)
        clauses.append("(target_path = ? OR target_path = '')")
        params.append(norm)
    if git_branch:
        clauses.append("(git_branch = ? OR git_branch = '')")
        params.append(git_branch.strip())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, int(limit)))
    rows = conn.execute(
        f"""
        SELECT id, error_sig, target_path, approach, reason, env_fingerprint,
               git_branch, commit_sha, status, created_at, expires_at
        FROM dead_ends {where}
        ORDER BY id DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def resolve_dead_end(conn: sqlite3.Connection, dead_end_id: int) -> bool:
    """Menandai satu dead-end telah terpecahkan (RESOLVED — riwayat tetap tersimpan)."""
    with transaksi(conn):
        cur = conn.execute(
            "UPDATE dead_ends SET status = 'RESOLVED' WHERE id = ?",
            (int(dead_end_id),),
        )
        return (cur.rowcount or 0) > 0


def find_matching_dead_ends(
    conn: sqlite3.Connection,
    *,
    error_text: str = "",
    target_path: str = "",
    current_branch: str = "",
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Mencari dead-end aktif yang cocok, memprioritaskan branch yang sama."""
    prune_expired_dead_ends(conn)
    rows = conn.execute(
        """
        SELECT id, error_sig, target_path, approach, reason, env_fingerprint,
               git_branch, commit_sha, status, created_at
        FROM dead_ends
        WHERE status = 'ACTIVE'
        ORDER BY id DESC
        LIMIT 100
        """
    ).fetchall()
    if not rows:
        return []

    norm_target = _strip_dot_slash(target_path).lower()
    err_lower = (error_text or "").lower()
    cur_br = (current_branch or "").strip().lower()
    scored: list[tuple[int, dict[str, Any]]] = []
    for r in rows:
        item = dict(r)
        score = 0
        tp = str(item["target_path"] or "").lower()
        sig = str(item["error_sig"] or "").lower()
        br = str(item["git_branch"] or "").strip().lower()
        if norm_target and tp:
            if tp == norm_target or ("/" not in tp and Path(norm_target).name == tp):
                score += 3
        if err_lower and sig:
            if sig in err_lower:
                score += 4
            else:
                sig_words = [w for w in sig.replace(":", " ").replace("_", " ").split() if len(w) >= 4]
                hits = sum(1 for w in sig_words if w in err_lower)
                if sig_words and hits >= max(1, (len(sig_words) + 1) // 2):
                    score += 2 + hits
        if score > 0:
            # Prioritaskan dead-end pada branch yang sama
            if cur_br and br and br == cur_br:
                score += 3
            scored.append((score, item))
    scored.sort(key=lambda pair: (pair[0], pair[1]["id"]), reverse=True)
    return [item for _, item in scored[:limit]]


def get_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    """Menghitung ringkasan ROI & status indeks sidecar."""
    files_cnt = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
    sym_cnt = int(conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0])
    edge_cnt = int(conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0])
    reexp_cnt = int(conn.execute("SELECT COUNT(*) FROM reexports").fetchone()[0])
    co_cnt = int(conn.execute("SELECT COUNT(*) FROM co_changes").fetchone()[0])
    de_active = int(
        conn.execute(
            """
            SELECT COUNT(*) FROM dead_ends
            WHERE status = 'ACTIVE'
              AND (expires_at IS NULL OR TRIM(expires_at) = '' OR expires_at > CURRENT_TIMESTAMP)
            """
        ).fetchone()[0]
    )
    de_resolved = int(conn.execute("SELECT COUNT(*) FROM dead_ends WHERE status = 'RESOLVED'").fetchone()[0])
    obs_row = conn.execute(
        """
        SELECT COUNT(*) AS cnt,
               COALESCE(SUM(raw_tokens), 0) AS raw_tok,
               COALESCE(SUM(stub_tokens), 0) AS stub_tok,
               COALESCE(SUM(was_auto_raw), 0) AS auto_raw_cnt
        FROM observations
        """
    ).fetchone()
    obs_cnt = int(obs_row["cnt"])
    raw_tok = int(obs_row["raw_tok"])
    stub_tok = int(obs_row["stub_tok"])
    auto_raw_cnt = int(obs_row["auto_raw_cnt"])
    saved_tok = raw_tok - stub_tok
    saved_pct = round((saved_tok / raw_tok) * 100.0, 2) if raw_tok > 0 else 0.0
    return {
        "files_indexed": files_cnt,
        "symbols_indexed": sym_cnt,
        "edges_indexed": edge_cnt,
        "reexports_indexed": reexp_cnt,
        "co_change_pairs": co_cnt,
        "dead_ends_active": de_active,
        "dead_ends_resolved": de_resolved,
        "observations_count": obs_cnt,
        "obs_auto_raw_count": auto_raw_cnt,
        "obs_raw_tokens": raw_tok,
        "obs_stub_tokens": stub_tok,
        "obs_tokens_saved": saved_tok,
        "obs_savings_pct": saved_pct,
    }
