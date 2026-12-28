"""Jembatan read-only ke utilitas & database core Karjimut.

Seluruh akses ke database Karjimut (`sleep_mcp.db`) WAJIB memakai SQLite URI
`?mode=ro` + `PRAGMA query_only=ON` sehingga mustahil menimbulkan write-lock
atau memodifikasi memori inti.

v0.2.0:
  - Reuse `KAMUS_SINONIM_ID_EN` dari core `fts_search.py` untuk ekspansi dwibahasa.
  - Verifikasi graf `relasi_solusi` (`SUPERSEDED`) secara read-only agar solusi
    usang yang sudah digantikan tidak pernah disarankan (otomatis diarahkan ke penggantinya).
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

_BRIDGE_PARENTS = Path(__file__).resolve().parents
_REPO_SLEEP_MCP = _BRIDGE_PARENTS[1] if len(_BRIDGE_PARENTS) > 1 and _BRIDGE_PARENTS[1].name == "sleep-mcp" else (
    (_BRIDGE_PARENTS[2] if len(_BRIDGE_PARENTS) > 2 else _BRIDGE_PARENTS[-1]) / "sleep-mcp"
)

_FALLBACK_SINONIM_ID_EN: dict[str, tuple[str, ...]] = {
    "koneksi": ("connection", "connect"),
    "connection": ("koneksi",),
    "connect": ("koneksi",),
    "terkunci": ("locked", "lock", "busy"),
    "locked": ("terkunci", "lock", "busy"),
    "lock": ("terkunci", "locked", "busy"),
    "busy": ("terkunci", "locked", "lock"),
    "lambat": ("slow", "latency", "timeout"),
    "slow": ("lambat", "latency"),
    "timeout": ("habis-waktu", "waktu-habis", "lambat"),
    "kedaluwarsa": ("expired", "kadaluarsa"),
    "kadaluarsa": ("expired", "kedaluwarsa"),
    "expired": ("kedaluwarsa", "kadaluarsa"),
    "izin": ("permission", "forbidden", "unauthorized"),
    "permission": ("izin", "akses"),
    "akses": ("access", "permission", "izin"),
    "autentikasi": ("auth", "authentication", "login"),
    "auth": ("autentikasi", "authentication"),
    "authentication": ("autentikasi", "auth"),
    "migrasi": ("migration",),
    "migration": ("migrasi",),
    "memori": ("memory", "oom"),
    "memory": ("memori", "oom"),
    "antrean": ("queue", "buffer"),
    "queue": ("antrean",),
    "sertifikat": ("ssl", "tls", "certificate"),
    "certificate": ("sertifikat", "ssl", "tls"),
}


def _load_karjimut_helpers() -> tuple[Any, Any, Any, Any, Any, dict[str, tuple[str, ...]]]:
    """Memuat helper langsung dari paket induk Karjimut (relative import native untuk wheel PyPI & lokal)."""
    try:
        from .. import db, fts_search, log_parser, tokenizer_utils

        sinonim = dict(getattr(fts_search, "KAMUS_SINONIM_ID_EN", _FALLBACK_SINONIM_ID_EN))
        return (
            log_parser.ringkas_stack_trace,
            log_parser.pisahkan_noise,
            log_parser.sanitasi_pesan_error,
            tokenizer_utils.hitung_token,
            db.normalisasi_kode_proyek,
            sinonim,
        )
    except Exception:
        pass
    order = ("src", "karjimut") if _REPO_SLEEP_MCP.is_dir() else ("karjimut", "src")
    for mod_prefix in order:
        if mod_prefix == "src" and _REPO_SLEEP_MCP.is_dir():
            p_str = str(_REPO_SLEEP_MCP)
            if p_str not in sys.path:
                sys.path.insert(0, p_str)
        try:
            lp = __import__(f"{mod_prefix}.log_parser", fromlist=["ringkas_stack_trace"])
            tu = __import__(f"{mod_prefix}.tokenizer_utils", fromlist=["hitung_token"])
            db_mod = __import__(f"{mod_prefix}.db", fromlist=["normalisasi_kode_proyek"])
            fts = __import__(f"{mod_prefix}.fts_search", fromlist=["KAMUS_SINONIM_ID_EN"])
            sinonim = dict(getattr(fts, "KAMUS_SINONIM_ID_EN", _FALLBACK_SINONIM_ID_EN))
            return (
                lp.ringkas_stack_trace,
                lp.pisahkan_noise,
                lp.sanitasi_pesan_error,
                tu.hitung_token,
                db_mod.normalisasi_kode_proyek,
                sinonim,
            )
        except Exception:
            continue
    return None, None, None, None, None, dict(_FALLBACK_SINONIM_ID_EN)


(
    _CORE_RINGKAS_TRACE,
    _CORE_PISAHKAN_NOISE,
    _CORE_SANITASI_ERROR,
    _CORE_HITUNG_TOKEN,
    _CORE_NORM_PROYEK,
    KAMUS_SINONIM_ID_EN,
) = _load_karjimut_helpers()

_TIKTOKEN_ENC: Any = None
_TIKTOKEN_TRIED = False

_RE_FALLBACK_TOK = re.compile(r"[A-Za-z]+|\d+|[^\sA-Za-z\d]")
_RE_SECRET_FALLBACK = re.compile(
    r"(?P<kv>\b(?:key|api[_-]?key|token|secret|password|passwd)=)[^\s&\"';]+|"
    r"(?P<auth>\b(?:Bearer|Basic)\s+)[A-Za-z0-9._~+/=-]{8,}|"
    r"\b(?:AIza[0-9A-Za-z_\-]{20,}|sk-[A-Za-z0-9_\-]{16,}|gsk_[A-Za-z0-9_\-]{16,}|gh[pousr]_[A-Za-z0-9_]{20,})",
    re.I,
)
_RE_TOKEN_QUERY = re.compile(r"#?[0-9a-z_]+(?:-[0-9a-z_]+)*")
_STOPWORDS_RO: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "from", "into", "this", "that", "have", "not",
        "are", "was", "were", "can", "will", "error", "errors", "failed", "failure",
        "exception", "traceback", "line", "file", "module", "return", "none", "true",
        "false", "self", "init", "test", "tests", "src", "app", "main", "utils",
        "run", "get", "set", "add", "new", "str", "int", "def", "cls", "arg", "val",
        "key", "row", "obj", "dir", "tmp", "out", "err", "log", "msg", "cfg", "ctx",
        "res", "ret", "req", "sub", "max", "min", "len", "sum",
        "yang", "dan", "dari", "untuk", "pada", "dengan", "tidak", "atau", "saat",
        "ada", "bisa", "akan", "dalam", "gagal", "masalah",
    }
)


def _cocok_kata_batas(token: str, teks_target: str) -> bool:
    """Pencocokan berbasis batas kata agar token pendek (`run`, `key`) tidak cocok di tengah kata lain."""
    if not token:
        return False
    if len(token) >= 5:
        pola = rf"(?<![0-9a-z_]){re.escape(token)}"
    else:
        pola = rf"(?<![0-9a-z_]){re.escape(token)}(?![0-9a-z_])"
    return bool(re.search(pola, teks_target))


def hitung_token(teks: str) -> int:
    """Menghitung jumlah token memakai `hitung_token` Karjimut (`tiktoken/cl100k_base`)."""
    if not teks:
        return 0
    if _CORE_HITUNG_TOKEN is not None:
        return int(_CORE_HITUNG_TOKEN(teks))
    global _TIKTOKEN_ENC, _TIKTOKEN_TRIED
    if not _TIKTOKEN_TRIED:
        _TIKTOKEN_TRIED = True
        try:
            import tiktoken

            _TIKTOKEN_ENC = tiktoken.get_encoding("cl100k_base")
        except Exception:
            _TIKTOKEN_ENC = None
    if _TIKTOKEN_ENC is not None:
        return len(_TIKTOKEN_ENC.encode(teks, disallowed_special=()))
    total = 0
    for part in _RE_FALLBACK_TOK.findall(teks):
        if part.isalpha() and part.isascii():
            total += max(1, math.ceil(len(part) / 4))
        elif part.isdigit():
            total += max(1, math.ceil(len(part) / 3))
        else:
            total += 1
    return total


def sanitasi_teks(teks: Any) -> str:
    """Menyensor API key, Bearer token, dan kredensial sebelum disimpan/ditampilkan."""
    raw = str(teks or "")
    if _CORE_SANITASI_ERROR is not None:
        return str(_CORE_SANITASI_ERROR(raw))

    def _sub(m: re.Match[str]) -> str:
        prefix = m.group("kv") or m.group("auth") or ""
        return f"{prefix}[REDACTED_SECRET]"

    return _RE_SECRET_FALLBACK.sub(_sub, raw)


def ringkas_stack_trace(teks: str) -> str:
    """Memangkas frame stack trace panjang dengan `log_parser.ringkas_stack_trace` Karjimut."""
    if _CORE_RINGKAS_TRACE is not None:
        return str(_CORE_RINGKAS_TRACE(teks))
    return str(teks or "")


def pisahkan_noise(teks: str) -> tuple[list[str], list[str], int]:
    """Memisahkan baris bersih dan baris error via `log_parser.pisahkan_noise` Karjimut."""
    if _CORE_PISAHKAN_NOISE is not None:
        return _CORE_PISAHKAN_NOISE(teks)
    lines = [b.strip() for b in str(teks or "").splitlines() if b.strip()]
    err = [b for b in lines if re.search(r"\b(Error|Exception|FAILED|ERROR)\b", b)]
    return lines, err, 0


def normalisasi_kode_proyek(kode: str) -> str:
    """Menyeragamkan kode proyek ke slug lowercase kebab-case."""
    if _CORE_NORM_PROYEK is not None:
        return str(_CORE_NORM_PROYEK(kode))
    slug = re.sub(r"[^a-z0-9_.\-]+", "-", str(kode or "").strip().lower().replace(" ", "-"))
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    return (slug or "default")[:100]


def cari_db_karjimut(workspace: Path, explicit_path: str | None = None) -> Path | None:
    """Menemukan file SQLite Karjimut inti tanpa membuat atau memodifikasi file apa pun."""
    if explicit_path is not None and str(explicit_path).strip():
        raw_exp = str(explicit_path).strip()
        if raw_exp == ":memory:":
            return None
        try:
            exp_p = Path(raw_exp).expanduser()
            return exp_p.resolve() if exp_p.is_file() else None
        except OSError:
            return None

    kandidat: list[Path] = []
    for env_key in ("KARJIMUT_DB_PATH", "SLEEP_MCP_DB_PATH"):
        val = (os.environ.get(env_key) or "").strip()
        if val == ":memory:":
            return None
        if val:
            p = Path(val).expanduser()
            if p.is_absolute():
                kandidat.append(p)
            else:
                kandidat.append(workspace / p)
                if _REPO_SLEEP_MCP.is_dir():
                    kandidat.append(_REPO_SLEEP_MCP / p)
    try:
        from ..config import get_settings

        cfg_db = get_settings().db_path
        if cfg_db and cfg_db != ":memory:":
            kandidat.append(Path(cfg_db))
    except Exception:
        pass
    kandidat.extend(
        [
            Path.home() / ".karjimut" / "data" / "sleep_mcp.db",
            workspace / "sleep-mcp" / "data" / "sleep_mcp.db",
            workspace / "data" / "sleep_mcp.db",
        ]
    )
    for path in kandidat:
        try:
            if path.is_file():
                return path.resolve()
        except OSError:
            continue
    return None


@contextmanager
def buka_karjimut_ro(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Membuka koneksi SQLite Karjimut secara STRICT READ-ONLY (`?mode=ro` + `query_only=ON`)."""
    # Pakai `as_uri()` agar karakter khusus (`#`, `?`, `%`, spasi) pada path Windows/POSIX ter-encode aman
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=3.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON;")
        conn.execute("PRAGMA busy_timeout=3000;")
        yield conn
    finally:
        conn.close()


def _hash_path_workspace_ro(path_workspace: str | Path) -> str:
    """Hash 16-hex identik dengan `db.hash_path_workspace` untuk lookup read-only `peta_workspace`."""
    norm = os.path.normcase(os.path.normpath(str(path_workspace).strip())).replace("\\", "/").rstrip("/")
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def _resolve_kode_ro(
    conn: sqlite3.Connection,
    kode_proyek: str,
    path_workspace: str | Path | None = None,
) -> str:
    """Mengikuti `peta_workspace` & `alias_proyek` secara read-only tanpa pernah menulis ke DB."""
    kode = normalisasi_kode_proyek(kode_proyek)
    if path_workspace is not None and str(path_workspace).strip():
        try:
            h = _hash_path_workspace_ro(path_workspace)
            ws_row = conn.execute(
                "SELECT kode_proyek FROM peta_workspace WHERE path_hash = ?", (h,)
            ).fetchone()
            if ws_row is not None and ws_row["kode_proyek"]:
                kode = str(ws_row["kode_proyek"])
        except sqlite3.Error:
            pass
    try:
        for _ in range(5):
            row = conn.execute("SELECT kode_proyek FROM alias_proyek WHERE alias = ?", (kode,)).fetchone()
            if row is None or row["kode_proyek"] == kode:
                break
            kode = str(row["kode_proyek"])
    except sqlite3.Error:
        pass
    return kode


def baca_ktp_terpisah_ro(
    db_path: Path | None,
    kode_proyek: str,
    path_workspace: str | Path | None = None,
) -> dict[str, Any] | None:
    """Membaca KTP Proyek secara read-only dan memisahkannya menjadi blok statis vs volatil."""
    if db_path is None or not db_path.is_file():
        return None
    try:
        with buka_karjimut_ro(db_path) as conn:
            kode = _resolve_kode_ro(conn, kode_proyek, path_workspace=path_workspace)
            row = conn.execute(
                """
                SELECT ringkasan_inti, jumlah_token, versi_ktp, waktu_update
                FROM ktp_proyek WHERE kode_proyek = ?
                """,
                (kode,),
            ).fetchone()
            if row is None:
                return None
            pending_row = conn.execute(
                "SELECT COUNT(*) AS jml FROM antrean_mentah WHERE kode_proyek = ? AND status_rangkum = 0",
                (kode,),
            ).fetchone()
            return {
                "kode_proyek": kode,
                "static_core": str(row["ringkasan_inti"] or "").strip(),
                "jumlah_token": int(row["jumlah_token"] or 0),
                "versi_ktp": int(row["versi_ktp"] or 1),
                "waktu_update": str(row["waktu_update"] or ""),
                "pending_count": int(pending_row["jml"] if pending_row else 0),
            }
    except sqlite3.Error:
        return None


def _ekstrak_kata_kunci_ro(teks: str) -> list[str]:
    """Ekstraksi token kueri + ekspansi sinonim dwibahasa ID<->EN."""
    base_tokens: list[str] = []
    for raw in _RE_TOKEN_QUERY.findall((teks or "").lower()):
        inti = raw.lstrip("#").strip("-")
        if len(inti) < 3 or inti in _STOPWORDS_RO:
            continue
        if inti not in base_tokens:
            base_tokens.append(inti)
        if "_" in inti:
            for part in inti.split("_"):
                if len(part) >= 3 and part not in _STOPWORDS_RO and part not in base_tokens:
                    base_tokens.append(part)
        if "-" in inti:
            for part in inti.split("-"):
                if len(part) >= 3 and part not in _STOPWORDS_RO and part not in base_tokens:
                    base_tokens.append(part)

    expanded: list[str] = []
    for tok in base_tokens[:12]:
        if tok not in expanded:
            expanded.append(tok)
        for sin in KAMUS_SINONIM_ID_EN.get(tok, ()):
            s_clean = sin.lower().strip()
            if s_clean and s_clean not in expanded:
                expanded.append(s_clean)
    return expanded[:24]


def _peta_superseded_ro(conn: sqlite3.Connection) -> dict[int, int]:
    """Membaca peta `target_id -> source_id` dari `relasi_solusi` (SUPERSEDED) secara read-only."""
    try:
        ada = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='relasi_solusi'"
        ).fetchone()
        if not ada:
            return {}
        rows = conn.execute(
            "SELECT source_id, target_id FROM relasi_solusi WHERE relasi = 'SUPERSEDED'"
        ).fetchall()
        return {int(r["target_id"]): int(r["source_id"]) for r in rows}
    except sqlite3.Error:
        return {}


def _ikuti_rantai_supersede_ro(
    conn: sqlite3.Connection,
    kode: str,
    item_id: int,
    superseded_map: dict[int, int],
    *,
    has_entry_type: bool = False,
    has_catatan: bool = False,
    has_provenance: bool = False,
) -> sqlite3.Row | None:
    """Mengikuti rantai SUPERSEDED (maks. 5 lompatan) ke solusi pengganti terbaru yang aktif."""
    cur_id = item_id
    visited: set[int] = {cur_id}
    for _ in range(5):
        nxt = superseded_map.get(cur_id)
        if nxt is None or nxt in visited:
            break
        visited.add(nxt)
        cur_id = nxt
    if cur_id == item_id:
        return None
    et_clause = "AND COALESCE(entry_type, 'SOLUTION') = 'SOLUTION'" if has_entry_type else ""
    prov_sel = (
        "COALESCE(provenance, CASE WHEN COALESCE(hit_count, 0) >= 1 THEN 'VERIFIED' ELSE 'INFERRED' END) AS provenance,"
        if has_provenance
        else "CASE WHEN COALESCE(hit_count, 0) >= 1 THEN 'VERIFIED' ELSE 'INFERRED' END AS provenance,"
    )
    cat_sel = (
        "COALESCE(catatan_evaluasi, '') AS catatan_evaluasi"
        if has_catatan
        else "'' AS catatan_evaluasi"
    )
    return conn.execute(
        f"""
        SELECT id, tag_masalah, solusi_paten,
               COALESCE(confidence, 0.7) AS confidence,
               COALESCE(hit_count, 0) AS hit_count,
               COALESCE(miss_count, 0) AS miss_count,
               COALESCE(is_stale, 0) AS is_stale,
               {prov_sel}
               {cat_sel}
        FROM laci_arsip
        WHERE id = ? AND kode_proyek = ? AND COALESCE(is_stale, 0) = 0 {et_clause}
        """,
        (cur_id, kode),
    ).fetchone()


def cari_solusi_ro(
    db_path: Path | None,
    kode_proyek: str,
    query: str,
    limit: int = 3,
    include_stale: bool = False,
    path_workspace: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Pencarian cepat read-only (FTS5 BM25 + fallback LIKE + sinonim ID-EN + filter SUPERSEDED).

    Sengaja menghindari inisialisasi ONNX `fastembed` agar latensi CLI tetap <20 ms.
    Bila kandidat yang cocok ternyata sudah di-SUPERSEDED di `relasi_solusi`, fungsi ini
    otomatis mengikuti rantai ke solusi pengganti terbarunya (bukan menyarankan solusi usang).
    """
    if db_path is None or not db_path.is_file():
        return []
    tokens = _ekstrak_kata_kunci_ro(query)
    if not tokens:
        return []

    try:
        with buka_karjimut_ro(db_path) as conn:
            kode = _resolve_kode_ro(conn, kode_proyek, path_workspace=path_workspace)
            superseded_map = _peta_superseded_ro(conn)
            stale_clause = "" if include_stale else "AND COALESCE(a.is_stale, 0) = 0"
            try:
                laci_cols = {str(c["name"]) for c in conn.execute("PRAGMA table_info(laci_arsip)").fetchall()}
            except sqlite3.Error:
                laci_cols = set()
            type_clause = (
                "AND COALESCE(a.entry_type, 'SOLUTION') = 'SOLUTION'"
                if "entry_type" in laci_cols
                else ""
            )

            # 1. Coba FTS5 BM25 lebih dulu
            rows: list[sqlite3.Row] = []
            ada_fts = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='laci_arsip_fts'"
            ).fetchone()
            if ada_fts:
                terms: list[str] = []
                for tok in tokens:
                    terms.append(f'"{tok}"')
                    terms.append(f'"#{tok}"')
                    if len(tok) >= 4:
                        terms.append(f'"#{tok}"*')
                match_expr = "{tag_masalah solusi_paten} : (" + " OR ".join(dict.fromkeys(terms)) + ")"
                prov_sel = (
                    "COALESCE(a.provenance, CASE WHEN COALESCE(a.hit_count, 0) >= 1 THEN 'VERIFIED' ELSE 'INFERRED' END) AS provenance,"
                    if "provenance" in laci_cols
                    else "CASE WHEN COALESCE(a.hit_count, 0) >= 1 THEN 'VERIFIED' ELSE 'INFERRED' END AS provenance,"
                )
                cat_sel = (
                    "COALESCE(a.catatan_evaluasi, '') AS catatan_evaluasi,"
                    if "catatan_evaluasi" in laci_cols
                    else "'' AS catatan_evaluasi,"
                )
                try:
                    rows = conn.execute(
                        f"""
                        SELECT a.id, a.tag_masalah, a.solusi_paten,
                               COALESCE(a.confidence, 0.7) AS confidence,
                               COALESCE(a.hit_count, 0) AS hit_count,
                               COALESCE(a.miss_count, 0) AS miss_count,
                               COALESCE(a.is_stale, 0) AS is_stale,
                               {prov_sel}
                               {cat_sel}
                               bm25(laci_arsip_fts) AS skor_bm25
                        FROM laci_arsip_fts f
                        JOIN laci_arsip a ON f.rowid = a.id
                        WHERE laci_arsip_fts MATCH ? AND a.kode_proyek = ? {stale_clause} {type_clause}
                        ORDER BY bm25(laci_arsip_fts) ASC, COALESCE(a.confidence, 0.7) DESC
                        LIMIT ?
                        """,
                        (match_expr, kode, max(1, int(limit) * 4)),
                    ).fetchall()
                except sqlite3.Error:
                    rows = []

            # 2. Fallback LIKE bila FTS5 nihil/tidak tersedia
            if not rows:
                prov_sel = (
                    "COALESCE(a.provenance, CASE WHEN COALESCE(a.hit_count, 0) >= 1 THEN 'VERIFIED' ELSE 'INFERRED' END) AS provenance,"
                    if "provenance" in laci_cols
                    else "CASE WHEN COALESCE(a.hit_count, 0) >= 1 THEN 'VERIFIED' ELSE 'INFERRED' END AS provenance,"
                )
                cat_sel = (
                    "COALESCE(a.catatan_evaluasi, '') AS catatan_evaluasi,"
                    if "catatan_evaluasi" in laci_cols
                    else "'' AS catatan_evaluasi,"
                )
                where_parts = ["(lower(a.tag_masalah) LIKE ? OR lower(a.solusi_paten) LIKE ?)" for _ in tokens]
                params: list[Any] = [kode]
                for tok in tokens:
                    pola = f"%{tok}%"
                    params.extend([pola, pola])
                params.append(max(1, int(limit) * 4))
                rows = conn.execute(
                    f"""
                    SELECT a.id, a.tag_masalah, a.solusi_paten,
                           COALESCE(a.confidence, 0.7) AS confidence,
                           COALESCE(a.hit_count, 0) AS hit_count,
                           COALESCE(a.miss_count, 0) AS miss_count,
                           COALESCE(a.is_stale, 0) AS is_stale,
                           {prov_sel}
                           {cat_sel}
                           NULL AS skor_bm25
                    FROM laci_arsip a
                    WHERE a.kode_proyek = ? {stale_clause} {type_clause}
                      AND ({' OR '.join(where_parts)})
                    ORDER BY COALESCE(a.confidence, 0.7) DESC, a.id DESC
                    LIMIT ?
                    """,
                    params,
                ).fetchall()

            # 3. Verifikasi relevansi, resolusi SUPERSEDED, & peringkat gabungan
            scored_by_id: dict[int, tuple[float, dict[str, Any]]] = {}
            for r in rows:
                rid = int(r["id"])
                active_row = r
                replaced_from: int | None = None
                if rid in superseded_map and not include_stale:
                    pengganti = _ikuti_rantai_supersede_ro(
                        conn,
                        kode,
                        rid,
                        superseded_map,
                        has_entry_type=("entry_type" in laci_cols),
                        has_catatan=("catatan_evaluasi" in laci_cols),
                        has_provenance=("provenance" in laci_cols),
                    )
                    if pengganti is None:
                        continue  # Solusi sudah digantikan namun pengganti tidak aktif -> jangan sarankan solusi usang
                    active_row = pengganti
                    replaced_from = rid

                gab = f"{active_row['tag_masalah']} {active_row['solusi_paten']}".lower()
                gab_orig = f"{r['tag_masalah']} {r['solusi_paten']}".lower()
                cocok = max(
                    sum(1 for tok in tokens if _cocok_kata_batas(tok, gab)),
                    sum(1 for tok in tokens if _cocok_kata_batas(tok, gab_orig)),
                )
                if cocok == 0:
                    continue
                conf = float(active_row["confidence"])
                aid = int(active_row["id"])
                score = cocok * 2.0 + conf + (0.15 if replaced_from is not None else 0.0)
                row_keys = set(active_row.keys())
                cat_ev = str(active_row["catatan_evaluasi"] or "") if "catatan_evaluasi" in row_keys else ""
                prov_val = (
                    str(active_row["provenance"] or "INFERRED").upper()
                    if "provenance" in row_keys
                    else ("VERIFIED" if int(active_row["hit_count"]) >= 1 else "INFERRED")
                )
                entry: dict[str, Any] = {
                    "id": aid,
                    "tag_masalah": str(active_row["tag_masalah"]),
                    "solusi_paten": str(active_row["solusi_paten"]),
                    "confidence": round(conf, 2),
                    "hit_count": int(active_row["hit_count"]),
                    "is_stale": int(active_row["is_stale"]),
                    "provenance": prov_val,
                    "catatan_evaluasi": cat_ev,
                    "has_drift": ("[AST_DRIFT]" in cat_ev or "[AST_MOVED]" in cat_ev),
                    "matched_terms": cocok,
                }
                if replaced_from is not None:
                    entry["supersedes_id"] = replaced_from
                prev = scored_by_id.get(aid)
                if prev is None or score > prev[0]:
                    scored_by_id[aid] = (score, entry)

            ranked = sorted(
                scored_by_id.values(),
                key=lambda x: (x[0], x[1]["confidence"], x[1]["id"]),
                reverse=True,
            )
            return [item for _, item in ranked[:limit]]
    except sqlite3.Error:
        return []
