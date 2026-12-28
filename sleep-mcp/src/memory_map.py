"""Exporter Peta Memori Visual Karjimut (`karjimut map`) — 100% Read-Only & Offline.

Membaca database inti Karjimut (`sleep_mcp.db`) dan opsional sidecar Context Shield
(`.karjimut/workspace_index.db`) secara strictly read-only (`?mode=ro` + `PRAGMA query_only=ON`),
lalu mengekspor satu berkas HTML interaktif mandiri tanpa CDN eksternal.

Menampilkan relasi antara:
  - Core KTP & Aturan Proyek
  - Solusi Paten (`VERIFIED` vs `INFERRED` vs `DRIFT/STALE`, ukuran mengikuti confidence & salience)
  - Dead-End Aktif per branch (bila sidecar Context Shield tersedia)
  - File/Modul Kode (referensi memori + top PageRank/imports/co-changes)
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .archive_manager import (
    ENTRY_TYPE_DECISION,
    _path_workspace_diizinkan,
    hitung_stabilitas_ebbinghaus,
    normalisasi_entry_type,
    normalisasi_provenance,
    normalisasi_salience,
)
from .config import get_settings, setup_logging
from .db import hash_path_workspace, normalisasi_kode_proyek
from .fts_search import normalisasi_tag
from .ktp_manager import urai_ktp
from .log_parser import _TAG_GENERIK_DEDUP
from .self_healing import ekstrak_referensi_kode

logger = setup_logging("sleep_mcp.memory_map")

_MAX_SOLUSI_NODES = 120
_MAX_FILE_NODES = 32
_MAX_EXTRA_HUB_FILES = 16
_MAX_DEAD_END_NODES = 40
_MAX_RULE_NODES = 16
_MAX_CODE_EDGES = 60
_MAX_TAG_EDGES = 60


def _connect_ro(db_file: Path, *, allow_symlink: bool = True) -> sqlite3.Connection | None:
    """Membuka SQLite dalam mode strictly read-only (`?mode=ro`) & memvalidasi header DB."""
    if not db_file.is_file():
        return None
    if not allow_symlink and db_file.is_symlink():
        return None
    conn: sqlite3.Connection | None = None
    try:
        uri = f"{db_file.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=3.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON;")
        conn.execute("PRAGMA busy_timeout=3000;")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Gagal membuka DB read-only (%s): %s", db_file, exc)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        return None


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    try:
        return {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}
    except sqlite3.Error:
        return set()


def _ikuti_alias_ro(conn: sqlite3.Connection, kode: str) -> str:
    if not _table_exists(conn, "alias_proyek"):
        return kode
    for _ in range(5):
        row = conn.execute("SELECT kode_proyek FROM alias_proyek WHERE alias = ?", (kode,)).fetchone()
        if row is None or str(row["kode_proyek"]) == kode:
            break
        kode = str(row["kode_proyek"])
    return kode


def _daftar_proyek_ro(conn: sqlite3.Connection) -> list[str]:
    """Daftar proyek yang benar-benar memiliki data pada DB inti (read-only)."""
    proyek: set[str] = set()
    for tbl in ("ktp_proyek", "laci_arsip", "antrean_mentah"):
        if _table_exists(conn, tbl):
            for r in conn.execute(f"SELECT DISTINCT kode_proyek FROM {tbl}").fetchall():
                if r["kode_proyek"]:
                    proyek.add(str(r["kode_proyek"]))
    return sorted(proyek)


def _resolve_proyek_ro(
    conn: sqlite3.Connection,
    kode_proyek: str | None,
    workspace: Path | None,
    *,
    cwd_hint: Path | None = None,
) -> tuple[str, Path | None]:
    """Resolusi kode proyek kanonik & path workspace secara 100% read-only tanpa kebocoran lintas proyek."""
    ws_explicit = workspace.resolve() if workspace is not None else None
    ws_probe = ws_explicit or (cwd_hint.resolve() if cwd_hint is not None and cwd_hint.is_dir() else None)
    tersedia = _daftar_proyek_ro(conn)
    explicit_proj = bool(kode_proyek and str(kode_proyek).strip())
    kode = ""

    if explicit_proj:
        kode = _ikuti_alias_ro(conn, normalisasi_kode_proyek(str(kode_proyek)))

    if ws_probe is not None and _table_exists(conn, "peta_workspace"):
        h = hash_path_workspace(str(ws_probe))
        row = conn.execute(
            "SELECT kode_proyek FROM peta_workspace WHERE path_hash = ?", (h,)
        ).fetchone()
        if row is not None:
            kode_ws = _ikuti_alias_ro(conn, str(row["kode_proyek"]))
            if not kode or (ws_explicit is not None and kode == normalisasi_kode_proyek(ws_explicit.name)):
                kode = kode_ws

    if not kode and ws_probe is not None:
        kandidat_ws = _ikuti_alias_ro(conn, normalisasi_kode_proyek(ws_probe.name))
        if kandidat_ws in tersedia:
            kode = kandidat_ws

    if not kode and not explicit_proj and len(tersedia) == 1:
        kode = tersedia[0]

    if not kode or kode not in tersedia:
        daftar_str = ", ".join(tersedia[:10]) if tersedia else "(database masih kosong)"
        if explicit_proj:
            raise ValueError(
                f"Proyek '{kode}' tidak ditemukan di database Karjimut. Proyek tersedia: {daftar_str}"
            )
        raise ValueError(
            f"Workspace saat ini tidak cocok dengan proyek mana pun di database Karjimut. "
            f"Gunakan --project <nama>. Proyek tersedia: {daftar_str}"
        )

    # Tentukan workspace pemilik proyek target agar sidecar CWD proyek lain TIDAK pernah bocor
    ws_resolved: Path | None = ws_explicit
    if ws_resolved is None and _table_exists(conn, "peta_workspace"):
        row_ws = conn.execute(
            "SELECT path_workspace FROM peta_workspace WHERE kode_proyek = ? ORDER BY waktu_dibuat DESC LIMIT 1",
            (kode,),
        ).fetchone()
        if row_ws and str(row_ws["path_workspace"] or "").strip():
            cand = Path(str(row_ws["path_workspace"]).strip())
            if _path_workspace_diizinkan(cand):
                ws_resolved = cand.resolve()
    if ws_resolved is None and ws_probe is not None and not explicit_proj:
        if _ikuti_alias_ro(conn, normalisasi_kode_proyek(ws_probe.name)) == kode:
            ws_resolved = ws_probe

    return kode, ws_resolved


def _strip_dot_slash(path_str: str) -> str:
    norm = str(path_str or "").replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _resolve_file_match(
    fref: str,
    known_files_lower: dict[str, str],
    by_basename: dict[str, list[str]],
) -> str:
    """Mencocokkan referensi file dari teks memori ke path kanonik bila tersedia."""
    norm = _strip_dot_slash(fref)
    low = norm.lower()
    if low in known_files_lower:
        return known_files_lower[low]
    for rp_low, rp in known_files_lower.items():
        if f"/{rp_low}".endswith(f"/{low}"):
            return rp
    base_hits = by_basename.get(Path(low).name, [])
    if len(base_hits) == 1:
        return base_hits[0]
    return norm


def kumpulkan_data_peta_memori(
    db_path: str | Path | None = None,
    kode_proyek: str | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Mengumpulkan graf memori proyek dari DB inti (+ sidecar Context Shield opsional) secara read-only."""
    settings = get_settings()
    if db_path is not None:
        core_db = Path(db_path)
    else:
        core_db = Path(settings.db_path)
        if not core_db.is_file():
            user_db = Path.home() / ".karjimut" / "data" / "sleep_mcp.db"
            if user_db.is_file():
                core_db = user_db
    ws_path: Path | None = None
    if workspace is not None and str(workspace).strip():
        ws_path = Path(str(workspace).strip())
        if not ws_path.is_dir():
            raise FileNotFoundError(f"Direktori workspace tidak ditemukan: {ws_path}")

    conn = _connect_ro(core_db)
    if conn is None:
        raise FileNotFoundError(f"Database Karjimut tidak ditemukan atau tidak dapat dibaca: {core_db}")

    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    node_ids: set[str] = set()
    edge_keys: set[tuple[str, str, str]] = set()

    def add_node(node: dict[str, Any]) -> None:
        nid = str(node["id"])
        if nid not in node_ids:
            node_ids.add(nid)
            nodes.append(node)

    def add_edge(src: str, dst: str, kind: str, label: str = "", weight: float = 1.0) -> bool:
        if src == dst or src not in node_ids or dst not in node_ids:
            return False
        key = (src, dst, kind)
        if key in edge_keys:
            return False
        edge_keys.add(key)
        edges.append(
            {
                "source": src,
                "target": dst,
                "kind": kind,
                "label": label or kind,
                "weight": round(float(weight), 3),
            }
        )
        return True

    try:
        kode, ws_resolved = _resolve_proyek_ro(
            conn,
            kode_proyek,
            ws_path,
            cwd_hint=None if ws_path is not None else Path.cwd(),
        )
        if not kode:
            raise ValueError("Tidak ada proyek yang ditemukan pada database Karjimut.")

        # 1. KTP Proyek & Aturan Inti
        ktp_text = ""
        ktp_versi = 0
        ktp_tokens = 0
        ktp_updated = ""
        if _table_exists(conn, "ktp_proyek"):
            r_ktp = conn.execute(
                "SELECT ringkasan_inti, jumlah_token, versi_ktp, waktu_update FROM ktp_proyek WHERE kode_proyek = ?",
                (kode,),
            ).fetchone()
            if r_ktp:
                ktp_text = str(r_ktp["ringkasan_inti"] or "")
                ktp_tokens = int(r_ktp["jumlah_token"] or 0)
                ktp_versi = int(r_ktp["versi_ktp"] or 0)
                ktp_updated = str(r_ktp["waktu_update"] or "")

        ktp_drift_ringkas = ""
        if _table_exists(conn, "audit_drift_memori"):
            r_dr = conn.execute(
                "SELECT ktp_drift_ringkas FROM audit_drift_memori WHERE kode_proyek = ?", (kode,)
            ).fetchone()
            if r_dr:
                ktp_drift_ringkas = str(r_dr["ktp_drift_ringkas"] or "").strip()

        parsed_ktp = urai_ktp(ktp_text, kode) if ktp_text else {"identitas": "", "stack": [], "struktur": [], "aturan": []}

        core_id = f"core:{kode}"
        add_node(
            {
                "id": core_id,
                "type": "core",
                "status": "drift" if ktp_drift_ringkas else "core",
                "label": kode,
                "title": f"KTP Core — {kode}",
                "summary": parsed_ktp["identitas"] or f"Proyek {kode}",
                "stack": parsed_ktp["stack"],
                "struktur": parsed_ktp["struktur"],
                "versi_ktp": ktp_versi,
                "jumlah_token": ktp_tokens,
                "waktu_update": ktp_updated,
                "drift_notice": ktp_drift_ringkas,
                "size": 28,
            }
        )

        # 2. Solusi Laci Arsip
        solusi_rows: list[dict[str, Any]] = []
        if _table_exists(conn, "laci_arsip"):
            cols_laci = _table_columns(conn, "laci_arsip")
            prov_sel = "provenance" if "provenance" in cols_laci else "NULL AS provenance"
            sal_sel = "COALESCE(salience, 1.0) AS salience" if "salience" in cols_laci else "1.0 AS salience"
            cat_sel = "COALESCE(catatan_evaluasi, '') AS catatan_evaluasi" if "catatan_evaluasi" in cols_laci else "'' AS catatan_evaluasi"
            et_sel = "COALESCE(entry_type, 'SOLUTION') AS entry_type" if "entry_type" in cols_laci else "'SOLUTION' AS entry_type"
            rows_raw = conn.execute(
                f"""
                SELECT id, tag_masalah, solusi_paten,
                       COALESCE(confidence, 0.7) AS confidence,
                       COALESCE(hit_count, 0) AS hit_count,
                       COALESCE(miss_count, 0) AS miss_count,
                       COALESCE(is_stale, 0) AS is_stale,
                       {cat_sel}, {prov_sel}, {sal_sel}, {et_sel},
                       waktu_dibuat, last_hit
                FROM laci_arsip
                WHERE kode_proyek = ?
                ORDER BY COALESCE(is_stale, 0) ASC,
                         COALESCE(confidence, 0.7) DESC,
                         COALESCE(hit_count, 0) DESC,
                         id DESC
                LIMIT ?
                """,
                (kode, _MAX_SOLUSI_NODES),
            ).fetchall()
            solusi_rows = [dict(r) for r in rows_raw]

        # 3. Relasi antar solusi
        relasi_rows: list[dict[str, Any]] = []
        if _table_exists(conn, "relasi_solusi") and solusi_rows:
            s_ids = [int(r["id"]) for r in solusi_rows]
            ph = ",".join("?" for _ in s_ids)
            relasi_rows = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT source_id, target_id, relasi, COALESCE(weight, 1.0) AS weight
                    FROM relasi_solusi
                    WHERE source_id IN ({ph}) AND target_id IN ({ph})
                    """,
                    [*s_ids, *s_ids],
                ).fetchall()
            ]

        # 4. Metrik Penghematan Token (ringkas read-only)
        token_stats = {"t_baseline": 0, "t_aktif_mcp": 0, "efisiensi_aktif_persen": 0.0}
        if _table_exists(conn, "log_metrik_token"):
            m_rows = conn.execute(
                """
                SELECT jenis_aktivitas,
                       COALESCE(SUM(token_mentah_setara), 0) AS mentah,
                       COALESCE(SUM(token_aktual_terpakai), 0) AS aktual
                FROM log_metrik_token
                WHERE kode_proyek = ?
                GROUP BY jenis_aktivitas
                """,
                (kode,),
            ).fetchall()
            t_read_base = t_write_base = t_search_base = t_akt = t_sleep_base = 0
            for mr in m_rows:
                ja = str(mr["jenis_aktivitas"])
                if ja == "TOOL_READ_KTP":
                    t_read_base += int(mr["mentah"])
                    t_akt += int(mr["aktual"])
                elif ja == "TOOL_WRITE_LOG":
                    t_write_base += int(mr["mentah"])
                    t_akt += int(mr["aktual"])
                elif ja == "TOOL_SEARCH_SOLUSI":
                    t_search_base += int(mr["mentah"])
                    t_akt += int(mr["aktual"])
                elif ja == "SLEEP_CONSOLIDATION":
                    t_sleep_base += int(mr["mentah"])
            # Hindari double-counting antara TOOL_READ_KTP dan TOOL_WRITE_LOG
            t_base = (t_read_base if t_read_base > 0 else t_write_base) + t_search_base
            if t_base == 0 and t_sleep_base > 0:
                t_base = t_sleep_base
            eff = max(0.0, ((t_base - t_akt) / t_base) * 100.0) if t_base > 0 else 0.0
            token_stats = {
                "t_baseline": t_base,
                "t_aktif_mcp": t_akt,
                "efisiensi_aktif_persen": round(eff, 1),
            }
    finally:
        conn.close()

    # 5. Sidecar Context Shield opsional (strict ?mode=ro)
    sidecar_available = False
    sidecar_files: dict[str, dict[str, Any]] = {}
    sidecar_edges: list[tuple[str, str, str, float]] = []
    dead_ends: list[dict[str, Any]] = []

    if ws_resolved is not None and _path_workspace_diizinkan(ws_resolved):
        sidecar_db = ws_resolved / ".karjimut" / "workspace_index.db"
        sconn = _connect_ro(sidecar_db, allow_symlink=False)
        if sconn is not None:
            sidecar_available = True
            try:
                if _table_exists(sconn, "file_ranks"):
                    for fr in sconn.execute(
                        "SELECT rel_path, pagerank, in_degree, out_degree FROM file_ranks ORDER BY pagerank DESC, in_degree DESC"
                    ).fetchall():
                        rel = _strip_dot_slash(str(fr["rel_path"]))
                        sidecar_files[rel] = {
                            "rel_path": rel,
                            "pagerank": round(float(fr["pagerank"] or 0.0), 4),
                            "in_degree": int(fr["in_degree"] or 0),
                            "out_degree": int(fr["out_degree"] or 0),
                        }
                elif _table_exists(sconn, "files"):
                    for fr in sconn.execute("SELECT rel_path FROM files LIMIT 200").fetchall():
                        rel = _strip_dot_slash(str(fr["rel_path"]))
                        sidecar_files[rel] = {"rel_path": rel, "pagerank": 0.0, "in_degree": 0, "out_degree": 0}

                if _table_exists(sconn, "edges"):
                    for er in sconn.execute(
                        "SELECT DISTINCT source_path, target_path, edge_type FROM edges LIMIT 600"
                    ).fetchall():
                        s_p = _strip_dot_slash(str(er["source_path"]))
                        t_p = _strip_dot_slash(str(er["target_path"]))
                        sidecar_edges.append((s_p, t_p, str(er["edge_type"] or "IMPORTS").upper(), 1.0))

                if _table_exists(sconn, "co_changes"):
                    for cr in sconn.execute(
                        "SELECT file_a, file_b, weight FROM co_changes WHERE weight >= 0.4 ORDER BY weight DESC LIMIT 100"
                    ).fetchall():
                        fa = _strip_dot_slash(str(cr["file_a"]))
                        fb = _strip_dot_slash(str(cr["file_b"]))
                        sidecar_edges.append((fa, fb, "CO_CHANGE", float(cr["weight"] or 0.5)))

                if _table_exists(sconn, "dead_ends"):
                    de_cols = _table_columns(sconn, "dead_ends")
                    br_sel = "COALESCE(git_branch, '') AS git_branch" if "git_branch" in de_cols else "'' AS git_branch"
                    exp_clause = (
                        "AND (expires_at IS NULL OR TRIM(expires_at) = '' OR expires_at > CURRENT_TIMESTAMP)"
                        if "expires_at" in de_cols
                        else ""
                    )
                    for dr in sconn.execute(
                        f"""
                        SELECT id, error_sig, target_path, approach, reason, status, {br_sel}, created_at
                        FROM dead_ends
                        WHERE status = 'ACTIVE' {exp_clause}
                        ORDER BY id DESC
                        LIMIT ?
                        """,
                        (_MAX_DEAD_END_NODES,),
                    ).fetchall():
                        dead_ends.append(dict(dr))
            except sqlite3.Error as exc:
                logger.debug("Pembacaan sidecar untuk peta memori dilewati: %s", exc)
            finally:
                sconn.close()

    known_files_lower = {k.lower(): k for k in sidecar_files}
    by_basename: dict[str, list[str]] = {}
    for rp in sidecar_files:
        by_basename.setdefault(Path(rp).name.lower(), []).append(rp)

    referenced_files: set[str] = set()

    def _label_file_pendek(rel_path: str) -> str:
        p = Path(rel_path)
        if p.name in ("__init__.py", "index.js", "index.ts", "mod.rs", "main.py") and p.parent.name:
            return f"{p.parent.name}/{p.name}"
        return p.name

    def ensure_file_node(rel_path: str) -> str:
        fid = f"file:{rel_path}"
        if fid not in node_ids:
            info = sidecar_files.get(rel_path, {"pagerank": 0.0, "in_degree": 0, "out_degree": 0})
            pr = float(info["pagerank"])
            indeg = int(info["in_degree"])
            size = round(min(24.0, 11.0 + indeg * 1.4 + pr * 35.0), 1)
            add_node(
                {
                    "id": fid,
                    "type": "file",
                    "status": "file",
                    "label": _label_file_pendek(rel_path),
                    "title": rel_path,
                    "rel_path": rel_path,
                    "pagerank": pr,
                    "in_degree": indeg,
                    "out_degree": int(info["out_degree"]),
                    "size": size,
                }
            )
        return fid

    # 6. Tambahkan Node Aturan KTP
    aturan_list = parsed_ktp["aturan"]
    for idx, aturan_teks in enumerate(aturan_list[:_MAX_RULE_NODES], 1):
        rid = f"rule:{idx}"
        short_lbl = f"Rule #{idx}"
        add_node(
            {
                "id": rid,
                "type": "rule",
                "status": "rule",
                "label": short_lbl,
                "title": f"Aturan #{idx}",
                "text": aturan_teks,
                "size": 13,
            }
        )
        add_edge(core_id, rid, "HAS_RULE", "aturan", 1.0)
        frefs, _ = ekstrak_referensi_kode(aturan_teks)
        for fr in frefs[:4]:
            canon = _resolve_file_match(fr, known_files_lower, by_basename)
            referenced_files.add(canon)
            fid = ensure_file_node(canon)
            add_edge(rid, fid, "REFERENCES", "merujuk", 0.9)

    # 7. Tambahkan Node Solusi + Statistik
    count_verified = 0
    count_inferred = 0
    count_decisions = 0
    count_drift = 0
    count_stale = 0
    count_drift_or_stale = 0
    sol_tags_map: dict[str, set[str]] = {}

    for r in solusi_rows:
        sid = int(r["id"])
        nid = f"sol:{sid}"
        entry_type = normalisasi_entry_type(r.get("entry_type"))
        conf = round(float(r["confidence"]), 2)
        hits = int(r["hit_count"])
        misses = int(r["miss_count"])
        stale = int(r["is_stale"]) == 1
        cat_ev = str(r["catatan_evaluasi"] or "")
        has_drift = "[AST_DRIFT]" in cat_ev
        prov = normalisasi_provenance(r.get("provenance"), hits)
        sal = normalisasi_salience(r.get("salience"))
        stab = hitung_stabilitas_ebbinghaus(hits, sal)

        if has_drift:
            count_drift += 1
        if stale:
            count_stale += 1
        if has_drift or stale:
            count_drift_or_stale += 1
        elif entry_type == ENTRY_TYPE_DECISION:
            count_decisions += 1
        elif prov == "VERIFIED":
            count_verified += 1
        else:
            count_inferred += 1

        if has_drift:
            status = "drift"
        elif stale:
            status = "stale"
        elif entry_type == ENTRY_TYPE_DECISION:
            status = "decision"
        elif prov == "VERIFIED":
            status = "verified"
        else:
            status = "inferred"

        tags = normalisasi_tag(r["tag_masalah"])
        first_tag = tags[0] if tags else f"#{sid}"
        size = round(min(26.0, 11.5 + conf * 6.5 + max(0.0, sal - 1.0) * 6.0 + min(hits, 6) * 0.7), 1)
        add_node(
            {
                "id": nid,
                "type": "solution",
                "entry_type": entry_type,
                "status": status,
                "provenance": "DECISION" if entry_type == ENTRY_TYPE_DECISION else prov,
                "label": f"#{sid} {first_tag}",
                "title": f"{'Keputusan' if entry_type == ENTRY_TYPE_DECISION else 'Solusi'} #{sid}",
                "tags": tags,
                "text": str(r["solusi_paten"] or ""),
                "confidence": conf,
                "salience": sal,
                "stability": stab,
                "hit_count": hits,
                "miss_count": misses,
                "is_stale": stale,
                "has_drift": has_drift,
                "eval_note": cat_ev,
                "created_at": str(r.get("waktu_dibuat") or ""),
                "last_hit": str(r.get("last_hit") or ""),
                "size": size,
            }
        )

        spec_tags = set(tags) - _TAG_GENERIK_DEDUP
        if spec_tags:
            sol_tags_map[nid] = spec_tags

        frefs, _ = ekstrak_referensi_kode(f"{r['tag_masalah']} {r['solusi_paten']}")
        if frefs:
            for fr in frefs[:4]:
                canon = _resolve_file_match(fr, known_files_lower, by_basename)
                referenced_files.add(canon)
                fid = ensure_file_node(canon)
                add_edge(nid, fid, "REFERENCES", "terkait file", 1.0)
        else:
            add_edge(core_id, nid, "HAS_SOLUTION", "memori", 0.5)

    # 8. Edge relasi kausal / supersesi antar solusi
    for rel in relasi_rows:
        add_edge(
            f"sol:{int(rel['source_id'])}",
            f"sol:{int(rel['target_id'])}",
            str(rel["relasi"]),
            str(rel["relasi"]).lower(),
            float(rel["weight"]),
        )

    # 9. Edge SHARED_TAG halus (dibatasi agar graf tetap bersih, bukan hairball)
    sol_ids_tagged = list(sol_tags_map.keys())
    tag_edges_added = 0
    for i in range(len(sol_ids_tagged)):
        if tag_edges_added >= _MAX_TAG_EDGES:
            break
        a = sol_ids_tagged[i]
        for j in range(i + 1, len(sol_ids_tagged)):
            if tag_edges_added >= _MAX_TAG_EDGES:
                break
            b = sol_ids_tagged[j]
            shared = sorted(sol_tags_map[a] & sol_tags_map[b])
            if shared:
                add_edge(a, b, "SHARED_TAG", shared[0], 0.4)
                tag_edges_added += 1

    # 10. Tambahkan Node Dead-End aktif dari sidecar Context Shield
    for de in dead_ends:
        de_id = f"deadend:{int(de['id'])}"
        err_sig = str(de.get("error_sig") or "Dead-End")
        lbl = err_sig[:24] + ("…" if len(err_sig) > 24 else "")
        add_node(
            {
                "id": de_id,
                "type": "dead_end",
                "status": "dead_end",
                "label": lbl,
                "title": f"Dead-End #{int(de['id'])}",
                "error_sig": err_sig,
                "approach": str(de.get("approach") or ""),
                "reason": str(de.get("reason") or ""),
                "git_branch": str(de.get("git_branch") or ""),
                "target_path": str(de.get("target_path") or ""),
                "created_at": str(de.get("created_at") or ""),
                "size": 15,
            }
        )
        tp = _strip_dot_slash(str(de.get("target_path") or ""))
        if tp:
            canon = _resolve_file_match(tp, known_files_lower, by_basename)
            referenced_files.add(canon)
            fid = ensure_file_node(canon)
            add_edge(de_id, fid, "DEAD_END_ON", "jalan buntu", 1.1)
        else:
            add_edge(core_id, de_id, "DEAD_END_ON", "jalan buntu", 0.7)

    # 11. Tambahkan Top File Hubs nyata (in_degree >= 1) dari sidecar agar graf tetap lega & fokus
    current_file_count = sum(1 for n in nodes if n["type"] == "file")
    extra_hubs = 0
    for rel, info in sidecar_files.items():
        if current_file_count >= _MAX_FILE_NODES or extra_hubs >= _MAX_EXTRA_HUB_FILES:
            break
        if int(info.get("in_degree", 0)) < 1:
            continue
        if Path(rel).name == "__init__.py" and int(info.get("in_degree", 0)) < 3:
            continue
        if f"file:{rel}" not in node_ids:
            ensure_file_node(rel)
            current_file_count += 1
            extra_hubs += 1

    # Alokasikan budget terpisah untuk IMPORT/CALL vs CO_CHANGE agar CO_CHANGE tidak pernah mati kelaparan
    code_edges_added = 0
    co_edges_added = 0
    max_co_edges = max(16, _MAX_CODE_EDGES // 3)
    max_dep_edges = max(20, _MAX_CODE_EDGES - max_co_edges)
    for s_p, t_p, etype, w in sidecar_edges:
        sf = f"file:{s_p}"
        tf = f"file:{t_p}"
        if sf not in node_ids or tf not in node_ids:
            continue
        if etype == "CO_CHANGE":
            if co_edges_added >= max_co_edges:
                continue
            if add_edge(sf, tf, etype, "co-change", w):
                co_edges_added += 1
        else:
            if code_edges_added >= max_dep_edges:
                continue
            if add_edge(sf, tf, etype, etype.lower().replace("_", " "), w):
                code_edges_added += 1

    # Hubungkan file hub teratas (tanpa edge ke core) ke core agar graf tidak terpecah jauh
    connected_to_non_file: set[str] = set()
    for e in edges:
        if not e["source"].startswith("file:") and e["target"].startswith("file:"):
            connected_to_non_file.add(e["target"])
    top_hubs = sorted(
        (n for n in nodes if n["type"] == "file"),
        key=lambda n: (float(n.get("pagerank", 0.0)), int(n.get("in_degree", 0))),
        reverse=True,
    )[:6]
    for hub in top_hubs:
        if hub["id"] not in connected_to_non_file:
            add_edge(core_id, hub["id"], "CORE_HUB", "modul inti", 0.5)

    # 12. Disambiguasi label node file bila ada 2+ file berbeda dengan basename sama (mis. store.py di 2 folder)
    file_nodes = [n for n in nodes if n["type"] == "file"]
    for depth in (2, 3, 4):
        buckets: dict[str, list[dict[str, Any]]] = {}
        for fn in file_nodes:
            buckets.setdefault(str(fn["label"]), []).append(fn)
        dups = [grp for grp in buckets.values() if len(grp) > 1]
        if not dups:
            break
        for grp in dups:
            for fn in grp:
                parts = [p for p in str(fn.get("rel_path") or fn["title"]).replace("\\", "/").split("/") if p]
                if len(parts) >= depth:
                    fn["label"] = "/".join(parts[-depth:])
                else:
                    fn["label"] = "/".join(parts)

    # 13. Hitung derajat koneksi & label cluster semantik (dipakai hull, semantic zoom, & tabel)
    deg_map: dict[str, int] = {str(n["id"]): 0 for n in nodes}
    for e in edges:
        deg_map[e["source"]] = deg_map.get(e["source"], 0) + 1
        deg_map[e["target"]] = deg_map.get(e["target"], 0) + 1
    cluster_by_type = {
        "core": "core",
        "rule": "core",
        "solution": "solutions",
        "file": "files",
        "dead_end": "dead_ends",
    }
    for n in nodes:
        nid = str(n["id"])
        n["degree"] = deg_map.get(nid, 0)
        n["cluster"] = cluster_by_type.get(str(n["type"]), "files")

    return {
        "project": kode,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "sidecar_available": sidecar_available,
        "stats": {
            "total_nodes": len(nodes),
            "total_edges": len(edges),
            "solutions": len(solusi_rows),
            "verified": count_verified,
            "inferred": count_inferred,
            "decisions": count_decisions,
            "drift": count_drift,
            "stale": count_stale,
            "drift_or_stale": count_drift_or_stale,
            "dead_ends": len(dead_ends),
            "rules": min(len(aturan_list), _MAX_RULE_NODES),
            "rules_total": len(aturan_list),
            "files": sum(1 for n in nodes if n["type"] == "file"),
            "token_efficiency_pct": token_stats["efisiensi_aktif_persen"],
            "token_baseline": token_stats["t_baseline"],
            "token_actual": token_stats["t_aktif_mcp"],
        },
        "nodes": nodes,
        "edges": edges,
    }


def _safe_json_for_script(data: dict[str, Any]) -> str:
    """Serialisasi JSON aman untuk disisipkan ke dalam tag <script> HTML (anti XSS breakout)."""
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_html_peta_memori(graph_data: dict[str, Any]) -> str:
    """Menghasilkan 1 berkas HTML interaktif mandiri bergaya matte obsidian radial command center (0 CDN, 100% offline, XSS-safe)."""
    payload_js = _safe_json_for_script(graph_data)
    proj_safe = (
        str(graph_data.get("project") or "karjimut")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
    html = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Karjimut Memory — __KARJIMUT_PROJECT__</title>
<style>
  :root {
    --bg: #0c0d0c;
    --surface-0: #111211;
    --surface-1: #151615;
    --surface-2: #1b1c1b;
    --surface-3: #222422;
    --surface-pill: #2a2c2a;
    --line: rgba(255, 255, 255, 0.065);
    --line-mid: rgba(255, 255, 255, 0.11);
    --line-strong: rgba(255, 255, 255, 0.18);
    --text: #f3f5f3;
    --text-2: #b4bab4;
    --muted: #767d76;
    --dim: #4c524c;
    --lime: #a3e635;
    --emerald: #34d399;
    --teal: #2dd4bf;
    --cyan: #22d3ee;
    --blue: #3b82f6;
    --sky: #60a5fa;
    --violet: #a78bfa;
    --orchid: #c084fc;
    --amber: #f59e0b;
    --pink: #ec4899;
    --rose: #f43f5e;
    --font: -apple-system, BlinkMacSystemFont, "Segoe UI", "Inter", system-ui, sans-serif;
    --mono: ui-monospace, "Cascadia Mono", "SFMono-Regular", Consolas, monospace;
    --radius-lg: 14px;
    --radius-md: 10px;
    --radius-sm: 7px;
  }

  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    width: 100%;
    height: 100%;
    overflow: hidden;
    background: var(--bg);
    color: var(--text);
    font-family: var(--font);
    font-size: 13px;
    -webkit-font-smoothing: antialiased;
    color-scheme: dark;
  }

  button, input, select { font-family: inherit; color: inherit; }
  button { cursor: pointer; }
  button:focus-visible, input:focus-visible, select:focus-visible {
    outline: 1.5px solid var(--emerald);
    outline-offset: 2px;
  }

  /* Custom slim dark scrollbar */
  ::-webkit-scrollbar { width: 6px; height: 6px; }
  ::-webkit-scrollbar-track { background: transparent; }
  ::-webkit-scrollbar-thumb { background: rgba(255,255,255,0.12); border-radius: 99px; }
  ::-webkit-scrollbar-thumb:hover { background: rgba(255,255,255,0.22); }

  .app {
    display: grid;
    grid-template-rows: 52px 1fr;
    width: 100vw;
    height: 100vh;
    background: var(--bg);
  }

  /* ========== TOP BAR ========== */
  .topbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 0 14px 0 12px;
    background: var(--surface-0);
    border-bottom: 1px solid var(--line);
    z-index: 20;
    gap: 12px;
  }
  .brand-group {
    display: flex;
    align-items: center;
    gap: 10px;
    min-width: 0;
  }
  .brand-shield {
    width: 28px;
    height: 28px;
    border-radius: 8px;
    display: grid;
    place-items: center;
    background: radial-gradient(circle at 50% 45%, rgba(163,230,53,0.18), rgba(52,211,153,0.04) 70%);
    box-shadow: 0 0 16px rgba(163,230,53,0.18);
    flex-shrink: 0;
  }
  .brand-title {
    font-size: 13.5px;
    font-weight: 600;
    letter-spacing: -0.01em;
    color: var(--text);
    white-space: nowrap;
  }
  .proj-pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 10px;
    border-radius: 999px;
    background: var(--surface-2);
    border: 1px solid var(--line-mid);
    font-size: 11.5px;
    font-weight: 500;
    color: var(--text-2);
    white-space: nowrap;
    max-width: 200px;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .proj-pill:hover { background: var(--surface-3); color: var(--text); }
  .proj-dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: var(--emerald);
    box-shadow: 0 0 8px rgba(52,211,153,0.7);
    flex-shrink: 0;
  }

  /* Center segmented toggle */
  .seg-switch {
    display: inline-flex;
    align-items: center;
    padding: 3px;
    border-radius: 999px;
    background: #171917;
    border: 1px solid var(--line);
    gap: 2px;
  }
  .seg-btn {
    border: none;
    background: transparent;
    color: var(--muted);
    font-size: 11.5px;
    font-weight: 500;
    padding: 5px 15px;
    border-radius: 999px;
    transition: background 0.16s, color 0.16s;
    white-space: nowrap;
  }
  .seg-btn:hover { color: var(--text-2); }
  .seg-btn.active {
    background: var(--surface-pill);
    color: var(--text);
    box-shadow: 0 1px 2px rgba(0,0,0,0.45), inset 0 1px 0 rgba(255,255,255,0.06);
  }

  /* Top right pills */
  .top-actions {
    display: flex;
    align-items: center;
    gap: 7px;
  }
  .icon-pill-btn {
    width: 29px;
    height: 29px;
    border-radius: 50%;
    border: 1px solid var(--line-mid);
    background: var(--surface-2);
    color: var(--text-2);
    display: grid;
    place-items: center;
    transition: background 0.15s, border-color 0.15s, color 0.15s;
  }
  .icon-pill-btn:hover {
    background: var(--surface-3);
    border-color: var(--line-strong);
    color: var(--text);
  }
  .stat-pill {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    height: 28px;
    padding: 0 10px;
    border-radius: 999px;
    background: var(--surface-2);
    border: 1px solid var(--line-mid);
    font-size: 11.5px;
    font-weight: 500;
    font-variant-numeric: tabular-nums;
    color: var(--text-2);
    white-space: nowrap;
    transition: background 0.15s, border-color 0.15s;
  }
  .stat-pill:hover { background: var(--surface-3); border-color: var(--line-strong); }
  .stat-pill.amber-active { color: #fcd34d; border-color: rgba(245,158,11,0.34); background: rgba(245,158,11,0.08); }
  .stat-pill.pink-active { color: #f9a8d4; border-color: rgba(236,72,153,0.36); background: rgba(236,72,153,0.09); }
  .stat-pill.ro-pill {
    color: var(--muted);
    font-size: 11px;
    padding: 0 10px;
  }

  /* ========== MAIN WORKSPACE ========== */
  .workspace {
    display: grid;
    grid-template-columns: 54px 1fr 348px;
    min-height: 0;
    position: relative;
    overflow: hidden;
  }
  .workspace.panel-collapsed {
    grid-template-columns: 54px 1fr 0px;
  }

  /* ========== LEFT ICON RAIL ========== */
  .rail {
    background: var(--surface-0);
    border-right: 1px solid var(--line);
    display: flex;
    flex-direction: column;
    align-items: center;
    padding: 12px 0;
    gap: 7px;
    z-index: 15;
  }
  .rail-btn {
    position: relative;
    width: 34px;
    height: 34px;
    border-radius: 50%;
    border: 1px solid transparent;
    background: transparent;
    color: var(--muted);
    display: grid;
    place-items: center;
    transition: background 0.15s, color 0.15s, border-color 0.15s, box-shadow 0.18s;
  }
  .rail-btn:hover {
    color: var(--text);
    background: rgba(255,255,255,0.05);
  }
  .rail-btn.active {
    color: var(--lime);
    background: radial-gradient(circle, rgba(163,230,53,0.16) 0%, rgba(163,230,53,0.04) 75%);
    border-color: rgba(163,230,53,0.52);
    box-shadow: 0 0 14px rgba(163,230,53,0.18);
  }
  .rail-btn.toggle-on {
    color: var(--emerald);
    background: rgba(52,211,153,0.08);
    border-color: rgba(52,211,153,0.28);
  }
  .rail-spacer { flex: 1; }
  .rail-divider {
    width: 22px;
    height: 1px;
    background: var(--line-mid);
    margin: 4px 0;
  }
  .rail-btn::after {
    content: attr(data-tip);
    position: absolute;
    left: 44px;
    top: 50%;
    transform: translateY(-50%) translateX(-4px);
    background: #1d1f1d;
    border: 1px solid var(--line-mid);
    color: var(--text);
    font-size: 11px;
    padding: 4px 8px;
    border-radius: 6px;
    white-space: nowrap;
    pointer-events: none;
    opacity: 0;
    transition: opacity 0.14s, transform 0.14s;
    box-shadow: 0 8px 24px rgba(0,0,0,0.6);
    z-index: 40;
  }
  .rail-btn:hover::after { opacity: 1; transform: translateY(-50%) translateX(0); }

  /* ========== STAGE / CANVAS ========== */
  .stage {
    position: relative;
    min-width: 0;
    min-height: 0;
    overflow: hidden;
    background:
      radial-gradient(ellipse 68% 64% at 50% 49%, #191c1a 0%, #111312 46%, #0c0d0c 100%);
  }
  #graphCanvas {
    display: block;
    width: 100%;
    height: 100%;
    cursor: grab;
  }
  #graphCanvas.dragging { cursor: grabbing; }
  #graphCanvas.pointer { cursor: pointer; }

  /* Bottom minimal legend matching reference */
  .legend-bar {
    position: absolute;
    left: 16px;
    bottom: 14px;
    display: flex;
    align-items: center;
    gap: 14px;
    padding: 6px 12px;
    border-radius: 999px;
    background: rgba(18, 20, 18, 0.72);
    border: 1px solid var(--line);
    backdrop-filter: blur(10px);
    font-size: 11px;
    color: var(--text-2);
    pointer-events: auto;
    user-select: none;
  }
  .leg-item {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    cursor: pointer;
    opacity: 0.92;
    transition: opacity 0.14s;
    background: none;
    border: none;
    padding: 0;
    font-size: 11px;
    color: var(--text-2);
  }
  .leg-item:hover { opacity: 1; color: var(--text); }
  .leg-item.off { opacity: 0.34; text-decoration: line-through; }
  .leg-dot {
    width: 7px;
    height: 7px;
    border-radius: 2px;
    flex-shrink: 0;
  }

  .zoom-pill {
    position: absolute;
    right: 16px;
    bottom: 14px;
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 4px 6px;
    border-radius: 999px;
    background: rgba(18, 20, 18, 0.72);
    border: 1px solid var(--line);
    backdrop-filter: blur(10px);
    font-size: 11px;
    font-variant-numeric: tabular-nums;
    color: var(--muted);
  }
  .zoom-mini-btn {
    width: 22px;
    height: 22px;
    border-radius: 50%;
    border: none;
    background: transparent;
    color: var(--text-2);
    display: grid;
    place-items: center;
    font-size: 13px;
    line-height: 1;
  }
  .zoom-mini-btn:hover { background: rgba(255,255,255,0.08); color: var(--text); }
  .zoom-text { min-width: 38px; text-align: center; }

  /* Minimap */
  .minimap-wrap {
    position: absolute;
    right: 16px;
    top: 14px;
    width: 146px;
    height: 102px;
    border-radius: 10px;
    background: rgba(17, 19, 17, 0.84);
    border: 1px solid var(--line-mid);
    backdrop-filter: blur(10px);
    overflow: hidden;
    display: none;
    box-shadow: 0 12px 30px rgba(0,0,0,0.48);
  }
  .minimap-wrap.show { display: block; }
  #minimapCanvas { width: 100%; height: 100%; display: block; }

  /* Hover tooltip */
  .tooltip {
    position: absolute;
    pointer-events: none;
    max-width: 280px;
    padding: 9px 11px;
    border-radius: 9px;
    background: rgba(20, 22, 20, 0.96);
    border: 1px solid var(--line-strong);
    box-shadow: 0 14px 36px rgba(0,0,0,0.68);
    font-size: 11.5px;
    line-height: 1.42;
    color: var(--text);
    z-index: 30;
    opacity: 0;
    transform: translateY(3px);
    transition: opacity 0.12s, transform 0.12s;
  }
  .tooltip.show { opacity: 1; transform: translateY(0); }
  .tt-title { font-weight: 600; color: var(--text); margin-bottom: 2px; word-break: break-word; }
  .tt-meta { font-size: 10.5px; color: var(--muted); font-variant-numeric: tabular-nums; }
  .tt-body { font-size: 11px; color: var(--text-2); margin-top: 4px; display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; }

  /* ========== TABLE / LEDGER VIEW ========== */
  .ledger-view {
    position: absolute;
    inset: 0;
    background: var(--bg);
    display: none;
    flex-direction: column;
    z-index: 12;
  }
  .ledger-view.show { display: flex; }
  .ledger-bar {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 12px 16px;
    border-bottom: 1px solid var(--line);
    background: var(--surface-0);
    flex-wrap: wrap;
  }
  .ledger-search {
    flex: 1;
    min-width: 200px;
    height: 32px;
    padding: 0 11px;
    border-radius: 8px;
    border: 1px solid var(--line-mid);
    background: var(--surface-2);
    font-size: 12px;
    color: var(--text);
  }
  .ledger-filter-chips { display: flex; gap: 5px; flex-wrap: wrap; }
  .chip-btn {
    border: 1px solid var(--line-mid);
    background: var(--surface-2);
    color: var(--text-2);
    font-size: 11px;
    padding: 4px 10px;
    border-radius: 999px;
    transition: background 0.14s, color 0.14s, border-color 0.14s;
  }
  .chip-btn:hover { background: var(--surface-3); color: var(--text); }
  .chip-btn.active {
    background: rgba(52,211,153,0.12);
    border-color: rgba(52,211,153,0.4);
    color: var(--emerald);
  }
  .ledger-scroll { flex: 1; overflow: auto; }
  table.ledger-table {
    width: 100%;
    border-collapse: collapse;
    font-size: 12px;
  }
  table.ledger-table th {
    position: sticky;
    top: 0;
    background: #131513;
    border-bottom: 1px solid var(--line-mid);
    text-align: left;
    padding: 9px 14px;
    font-size: 10.5px;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--muted);
    font-weight: 600;
    cursor: pointer;
    user-select: none;
    white-space: nowrap;
  }
  table.ledger-table th:hover { color: var(--text); }
  table.ledger-table td {
    padding: 10px 14px;
    border-bottom: 1px solid var(--line);
    color: var(--text-2);
    vertical-align: middle;
  }
  table.ledger-table tbody tr { cursor: pointer; transition: background 0.12s; }
  table.ledger-table tbody tr:hover { background: rgba(255,255,255,0.03); }
  table.ledger-table tbody tr.selected { background: rgba(52,211,153,0.08); }

  /* ========== RIGHT TELEMETRY & INSPECTOR PANEL ========== */
  .side-panel {
    background: var(--surface-0);
    border-left: 1px solid var(--line);
    display: flex;
    flex-direction: column;
    min-height: 0;
    overflow: hidden;
    padding: 12px;
  }
  .workspace.panel-collapsed .side-panel {
    padding: 0;
    border-left: none;
  }
  .panel-frame {
    flex: 1;
    min-height: 0;
    display: flex;
    flex-direction: column;
    background: var(--surface-1);
    border: 1px solid var(--line);
    border-radius: var(--radius-lg);
    overflow: hidden;
  }
  .panel-scroll {
    flex: 1;
    overflow-y: auto;
    padding: 13px;
    display: flex;
    flex-direction: column;
    gap: 11px;
  }
  .panel-top-strip {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 11px 13px 0;
  }
  .panel-heading {
    font-size: 12.5px;
    font-weight: 600;
    color: var(--text);
    letter-spacing: -0.01em;
  }
  .mini-seg-bar {
    display: flex;
    height: 6px;
    width: 110px;
    border-radius: 999px;
    overflow: hidden;
    background: #232523;
    gap: 1px;
  }
  .mini-seg-bar > span { display: block; height: 100%; }

  /* Card Grid inside right panel (matches reference rhythm) */
  .kpi-grid-2 {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 8px;
  }
  .metric-card {
    background: var(--surface-2);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    padding: 10px 11px;
    display: flex;
    flex-direction: column;
    gap: 5px;
    transition: background 0.14s, border-color 0.14s;
  }
  .metric-card.clickable { cursor: pointer; }
  .metric-card.clickable:hover {
    background: var(--surface-3);
    border-color: var(--line-mid);
  }
  .metric-card.full { grid-column: 1 / -1; }
  .mc-label {
    display: flex;
    align-items: center;
    gap: 6px;
    font-size: 10.5px;
    color: var(--muted);
    font-weight: 500;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .mc-dot {
    width: 7px;
    height: 7px;
    border-radius: 2px;
    flex-shrink: 0;
  }
  .mc-val-row {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 6px;
  }
  .mc-val {
    font-size: 15.5px;
    font-weight: 600;
    letter-spacing: -0.02em;
    color: var(--text);
    font-variant-numeric: tabular-nums;
  }
  .mc-sub {
    font-size: 10.5px;
    color: var(--muted);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }
  .mc-sub.good { color: var(--emerald); }
  .mc-sub.warn { color: var(--amber); }
  .mc-sub.bad { color: var(--pink); }
  .mc-excerpt {
    font-size: 11px;
    line-height: 1.42;
    color: var(--text-2);
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }

  .section-block {
    display: flex;
    flex-direction: column;
    gap: 7px;
    margin-top: 2px;
  }
  .section-title {
    font-size: 11.5px;
    font-weight: 600;
    color: var(--text);
    letter-spacing: -0.01em;
  }
  .wide-seg-bar {
    display: flex;
    height: 7px;
    width: 100%;
    border-radius: 999px;
    overflow: hidden;
    background: #232523;
    border: 1px solid rgba(255,255,255,0.04);
    gap: 1.5px;
    padding: 1px;
  }
  .wide-seg-bar > span {
    display: block;
    height: 100%;
    border-radius: 999px;
    min-width: 0;
  }
  .stack-pills {
    display: flex;
    flex-wrap: wrap;
    gap: 5px;
    margin-top: 2px;
  }
  .tag-pill {
    display: inline-flex;
    align-items: center;
    padding: 2px 7px;
    border-radius: 5px;
    background: rgba(255,255,255,0.05);
    border: 1px solid var(--line);
    font-size: 10.5px;
    color: var(--text-2);
    font-family: var(--mono);
  }
  .tag-pill.click { cursor: pointer; }
  .tag-pill.click:hover { background: rgba(255,255,255,0.1); color: var(--text); }

  /* Selected Node Inspector */
  .insp-back-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .btn-ghost {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    border: 1px solid var(--line-mid);
    background: var(--surface-2);
    color: var(--text-2);
    border-radius: 7px;
    padding: 4px 9px;
    font-size: 11px;
    font-weight: 500;
  }
  .btn-ghost:hover { background: var(--surface-3); color: var(--text); border-color: var(--line-strong); }
  .insp-title {
    font-size: 15px;
    font-weight: 600;
    color: var(--text);
    line-height: 1.3;
    word-break: break-word;
    letter-spacing: -0.01em;
  }
  .badge-row { display: flex; flex-wrap: wrap; gap: 5px; }
  .badge {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 2.5px 8px;
    border-radius: 999px;
    font-size: 10px;
    font-weight: 600;
    letter-spacing: 0.04em;
    text-transform: uppercase;
    border: 1px solid transparent;
  }
  .badge.verified { color: #6ee7b7; background: rgba(52,211,153,0.12); border-color: rgba(52,211,153,0.34); }
  .badge.inferred { color: #67e8f9; background: rgba(34,211,238,0.11); border-color: rgba(34,211,238,0.3); }
  .badge.decision { color: #a5b4fc; background: rgba(129,140,248,0.12); border-color: rgba(129,140,248,0.34); }
  .badge.drift, .badge.stale { color: #fcd34d; background: rgba(245,158,11,0.12); border-color: rgba(245,158,11,0.34); }
  .badge.dead_end { color: #f9a8d4; background: rgba(236,72,153,0.13); border-color: rgba(236,72,153,0.36); }
  .badge.file { color: #93c5fd; background: rgba(59,130,246,0.12); border-color: rgba(59,130,246,0.34); }
  .badge.rule { color: #d8b4fe; background: rgba(192,132,252,0.12); border-color: rgba(192,132,252,0.34); }
  .badge.core { color: #d9f99d; background: rgba(163,230,53,0.12); border-color: rgba(163,230,53,0.32); }

  .hop-bar {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 5px;
  }
  .hop-btn {
    border: 1px solid var(--line);
    background: var(--surface-2);
    color: var(--text-2);
    border-radius: 7px;
    padding: 5px 4px;
    font-size: 11px;
    font-weight: 500;
    text-align: center;
  }
  .hop-btn:hover { background: var(--surface-3); color: var(--text); }
  .hop-btn.active {
    background: rgba(52,211,153,0.12);
    border-color: rgba(52,211,153,0.42);
    color: var(--emerald);
  }

  .meter-card {
    background: var(--surface-2);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    padding: 10px 11px;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .meter-row { display: flex; flex-direction: column; gap: 4px; }
  .meter-head {
    display: flex;
    justify-content: space-between;
    font-size: 11px;
    color: var(--muted);
    font-variant-numeric: tabular-nums;
  }
  .meter-head strong { color: var(--text); font-weight: 600; }
  .meter-track {
    height: 5px;
    border-radius: 999px;
    background: #252825;
    overflow: hidden;
  }
  .meter-fill {
    height: 100%;
    border-radius: 999px;
    transition: width 0.25s ease;
  }

  .content-box {
    background: var(--surface-2);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    padding: 10px 11px;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .cb-head {
    font-size: 10px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--muted);
  }
  .cb-text {
    font-size: 11.8px;
    line-height: 1.5;
    color: var(--text-2);
    white-space: pre-wrap;
    word-break: break-word;
  }
  .cb-mono {
    font-family: var(--mono);
    font-size: 11px;
    color: var(--sky);
    word-break: break-all;
  }

  .conn-list {
    display: flex;
    flex-direction: column;
    gap: 5px;
  }
  .conn-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 7px 9px;
    border-radius: 8px;
    background: var(--surface-2);
    border: 1px solid var(--line);
    cursor: pointer;
    text-align: left;
    transition: background 0.14s, border-color 0.14s;
  }
  .conn-item:hover { background: var(--surface-3); border-color: var(--line-mid); }
  .conn-left {
    display: flex;
    align-items: center;
    gap: 7px;
    min-width: 0;
  }
  .conn-dot { width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; }
  .conn-name {
    font-size: 11.5px;
    color: var(--text);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .conn-kind {
    font-size: 9.5px;
    color: var(--muted);
    text-transform: uppercase;
    letter-spacing: 0.04em;
    white-space: nowrap;
    flex-shrink: 0;
  }

  /* ========== SPOTLIGHT SEARCH (Ctrl+K) ========== */
  .modal-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(5, 6, 5, 0.72);
    backdrop-filter: blur(6px);
    display: none;
    align-items: flex-start;
    justify-content: center;
    padding-top: 86px;
    z-index: 60;
  }
  .modal-backdrop.show { display: flex; }
  .spotlight {
    width: min(560px, 92vw);
    border-radius: 14px;
    background: #161816;
    border: 1px solid var(--line-strong);
    box-shadow: 0 28px 70px rgba(0,0,0,0.78);
    overflow: hidden;
  }
  .spot-input-row {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 13px 15px;
    border-bottom: 1px solid var(--line);
  }
  .spot-input {
    flex: 1;
    border: none;
    background: transparent;
    color: var(--text);
    font-size: 14px;
    outline: none;
  }
  .spot-kbd {
    font-size: 10px;
    font-family: var(--mono);
    color: var(--muted);
    padding: 2px 6px;
    border: 1px solid var(--line-mid);
    border-radius: 5px;
  }
  .spot-results {
    max-height: 330px;
    overflow-y: auto;
    padding: 6px;
    display: flex;
    flex-direction: column;
    gap: 2px;
  }
  .spot-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 8px 10px;
    border-radius: 8px;
    border: none;
    background: transparent;
    color: var(--text);
    text-align: left;
    width: 100%;
  }
  .spot-item:hover, .spot-item.active { background: rgba(255,255,255,0.07); }
  .spot-empty { padding: 20px; text-align: center; color: var(--muted); font-size: 12px; }

  /* Help Modal */
  .help-card {
    width: min(440px, 90vw);
    border-radius: 14px;
    background: #161816;
    border: 1px solid var(--line-strong);
    box-shadow: 0 24px 64px rgba(0,0,0,0.75);
    padding: 18px;
  }
  .help-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 7px 0;
    border-bottom: 1px solid var(--line);
    font-size: 12px;
    color: var(--text-2);
  }
  .help-row:last-child { border-bottom: none; }

  /* Responsive */
  @media (max-width: 1024px) {
    .workspace { grid-template-columns: 50px 1fr 0px; }
    .side-panel {
      position: absolute;
      right: 0;
      top: 0;
      bottom: 0;
      width: min(340px, 86vw);
      z-index: 25;
      transform: translateX(100%);
      transition: transform 0.2s ease;
    }
    .workspace.mobile-panel-open .side-panel { transform: translateX(0); }
    .stat-pill.ro-pill { display: none; }
  }
  @media (max-width: 680px) {
    .brand-title { display: none; }
    .stat-pill.hide-sm { display: none; }
  }
  @media (prefers-reduced-motion: reduce) {
    * { transition: none !important; animation: none !important; }
  }
</style>
</head>
<body>
<div class="app">
  <!-- TOP BAR -->
  <header class="topbar">
    <div class="brand-group">
      <div class="brand-shield" aria-hidden="true">
        <svg width="17" height="17" viewBox="0 0 24 24" fill="none">
          <path d="M12 2.5L4.5 5.6V11.3C4.5 16.4 7.7 20.9 12 22.3C16.3 20.9 19.5 16.4 19.5 11.3V5.6L12 2.5Z" stroke="#a3e635" stroke-width="1.9" fill="rgba(163,230,53,0.12)"/>
          <path d="M9.2 12.2L11.2 14.2L15 9.8" stroke="#6ee7b7" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/>
        </svg>
      </div>
      <span class="brand-title">Karjimut Memory</span>
      <button class="proj-pill" id="projBtn" title="Reset view &amp; open KTP Core">
        <span class="proj-dot"></span>
        <span id="projName">__KARJIMUT_PROJECT__</span>
      </button>
    </div>

    <div class="seg-switch" role="tablist" aria-label="Workspace view">
      <button class="seg-btn active" id="segMap" role="tab" aria-selected="true">Operational</button>
      <button class="seg-btn" id="segLedger" role="tab" aria-selected="false">Ledger</button>
    </div>

    <div class="top-actions">
      <button class="icon-pill-btn" id="topSearchBtn" title="Search nodes (Ctrl+K)" aria-label="Search nodes">
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
          <circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/>
        </svg>
      </button>
      <button class="stat-pill" id="driftPill" title="Drift &amp; Stale memories">
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round">
          <path d="M12 3L2.8 19h18.4L12 3z"/><path d="M12 9.5v4.5M12 16.7h.01" stroke-linecap="round"/>
        </svg>
        <span id="driftCount">0</span>
      </button>
      <button class="stat-pill" id="deadPill" title="Active Dead-Ends">
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
          <circle cx="12" cy="12" r="9"/><path d="M5.6 5.6l12.8 12.8"/>
        </svg>
        <span id="deadCount">0</span>
      </button>
      <span class="stat-pill ro-pill hide-sm" id="roPill">Read-Only</span>
    </div>
  </header>

  <!-- MAIN WORKSPACE -->
  <div class="workspace" id="workspace">
    <!-- LEFT ICON RAIL -->
    <nav class="rail" aria-label="Map tools">
      <button class="rail-btn active" id="btnRadial" data-tip="Radial Hub (1)" aria-label="Radial layout">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round">
          <circle cx="12" cy="12" r="3.2"/><circle cx="12" cy="12" r="8.2" stroke-dasharray="2.5 2.5"/>
          <path d="M12 3.8v4.8M12 15.4v4.8M3.8 12h4.8M15.4 12h4.8"/>
        </svg>
      </button>
      <button class="rail-btn" id="btnCluster" data-tip="Cluster Force (2)" aria-label="Cluster layout">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75">
          <circle cx="6.5" cy="7.5" r="2.2"/><circle cx="17.5" cy="6.5" r="2.2"/>
          <circle cx="12" cy="17.5" r="2.6"/><circle cx="18" cy="14" r="1.7"/>
          <path d="M8.5 8.5l6.8-1.5M7.5 9.6l3.3 5.8M16 8.2l-3.1 7M14.6 16.5l1.9-1.4" stroke-linecap="round"/>
        </svg>
      </button>
      <button class="rail-btn" id="btnLayers" data-tip="Layer Columns (3)" aria-label="Layers layout">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round">
          <rect x="3.5" y="5" width="4" height="14" rx="1.2"/>
          <rect x="10" y="3.5" width="4" height="17" rx="1.2"/>
          <rect x="16.5" y="7" width="4" height="10" rx="1.2"/>
        </svg>
      </button>
      <button class="rail-btn" id="btnLedger" data-tip="Ledger Table (T)" aria-label="Ledger table">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round">
          <rect x="3.5" y="4.5" width="17" height="15" rx="2"/>
          <path d="M3.5 9.5h17M9.5 9.5v10"/>
        </svg>
      </button>
      <button class="rail-btn" id="btnSearchRail" data-tip="Search (Ctrl+K)" aria-label="Search">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round">
          <circle cx="11" cy="11" r="6.8"/><path d="M19.8 19.8l-3.6-3.6"/>
        </svg>
      </button>
      <button class="rail-btn toggle-on" id="btnLabels" data-tip="Toggle Labels (L)" aria-label="Toggle labels">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">
          <path d="M20 12.2l-7.8 7.8a2 2 0 01-2.8 0L4 14.6V4h10.6l5.4 5.4a2 2 0 010 2.8z"/>
          <circle cx="8.5" cy="8.5" r="1.2" fill="currentColor" stroke="none"/>
        </svg>
      </button>
      <button class="rail-btn" id="btnMinimap" data-tip="Minimap (M)" aria-label="Toggle minimap">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75">
          <rect x="3.5" y="4.5" width="17" height="15" rx="2"/>
          <rect x="12.5" y="6.8" width="5.5" height="4.2" rx="0.8" fill="currentColor" fill-opacity="0.25"/>
        </svg>
      </button>

      <div class="rail-spacer"></div>
      <div class="rail-divider"></div>

      <button class="rail-btn" id="btnFit" data-tip="Fit View (F)" aria-label="Fit view">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round">
          <path d="M4 9V5.5A1.5 1.5 0 015.5 4H9M15 4h3.5A1.5 1.5 0 0120 5.5V9M20 15v3.5a1.5 1.5 0 01-1.5 1.5H15M9 20H5.5A1.5 1.5 0 014 18.5V15"/>
        </svg>
      </button>
      <button class="rail-btn" id="btnPhysics" data-tip="Pause / Resume Physics (Space)" aria-label="Pause or resume physics">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round">
          <rect x="7" y="5.5" width="3.5" height="13" rx="1"/><rect x="13.5" y="5.5" width="3.5" height="13" rx="1"/>
        </svg>
      </button>
      <button class="rail-btn" id="btnReset" data-tip="Reset Filters (R)" aria-label="Reset view">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">
          <path d="M4 12a8 8 0 111.9 5.2"/><path d="M4 16v-4h4"/>
        </svg>
      </button>
      <button class="rail-btn toggle-on" id="btnPanelToggle" data-tip="Toggle Inspector (I)" aria-label="Toggle right panel">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75">
          <rect x="3.5" y="4.5" width="17" height="15" rx="2"/><path d="M14.5 4.5v15"/>
        </svg>
      </button>
      <button class="rail-btn" id="btnHelp" data-tip="Shortcuts (?)" aria-label="Keyboard shortcuts">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round">
          <circle cx="12" cy="12" r="8.5"/><path d="M9.7 9.6a2.4 2.4 0 014.5 1.1c0 1.6-2.2 2-2.2 3.3M12 16.9h.01"/>
        </svg>
      </button>
    </nav>

    <!-- CENTER STAGE -->
    <main class="stage" id="stage">
      <canvas id="graphCanvas"></canvas>

      <div class="minimap-wrap" id="minimapWrap">
        <canvas id="minimapCanvas"></canvas>
      </div>

      <div class="legend-bar" id="legendBar">
        <button class="leg-item" data-group="verified"><span class="leg-dot" style="background:#34d399"></span>Verified</button>
        <button class="leg-item" data-group="decision"><span class="leg-dot" style="background:#818cf8"></span>Decisions</button>
        <button class="leg-item" data-group="inferred"><span class="leg-dot" style="background:#22d3ee"></span>Inferred</button>
        <button class="leg-item" data-group="file"><span class="leg-dot" style="background:#3b82f6"></span>Modules</button>
        <button class="leg-item" data-group="rule"><span class="leg-dot" style="background:#c084fc"></span>Rules</button>
        <button class="leg-item" data-group="alert"><span class="leg-dot" style="background:#ec4899"></span>Alert</button>
      </div>

      <div class="zoom-pill">
        <button class="zoom-mini-btn" id="zoomOutBtn" title="Zoom out">−</button>
        <span class="zoom-text" id="zoomReadout">100%</span>
        <button class="zoom-mini-btn" id="zoomInBtn" title="Zoom in">+</button>
      </div>

      <div class="tooltip" id="tooltip" role="tooltip"></div>

      <!-- LEDGER TABLE VIEW -->
      <section class="ledger-view" id="ledgerView" aria-label="Memory Ledger">
        <div class="ledger-bar">
          <input class="ledger-search" id="ledgerSearch" type="search" placeholder="Filter memories, tags, files, rules, dead-ends..." />
          <div class="ledger-filter-chips" id="ledgerFilters">
            <button class="chip-btn active" data-lt="all">All</button>
            <button class="chip-btn" data-lt="verified">Verified</button>
            <button class="chip-btn" data-lt="decision">Decisions</button>
            <button class="chip-btn" data-lt="inferred">Inferred</button>
            <button class="chip-btn" data-lt="alert">Alerts</button>
            <button class="chip-btn" data-lt="file">Modules</button>
            <button class="chip-btn" data-lt="rule">Rules</button>
          </div>
        </div>
        <div class="ledger-scroll">
          <table class="ledger-table">
            <thead>
              <tr>
                <th data-sort="type">Type</th>
                <th data-sort="label">Name</th>
                <th data-sort="status">Status</th>
                <th data-sort="score">Confidence / PR</th>
                <th data-sort="degree">Links</th>
                <th>Summary</th>
              </tr>
            </thead>
            <tbody id="ledgerBody"></tbody>
          </table>
        </div>
      </section>
    </main>

    <!-- RIGHT TELEMETRY / INSPECTOR PANEL -->
    <aside class="side-panel" id="sidePanel" aria-label="Telemetry and node inspector">
      <div class="panel-frame">
        <div class="panel-top-strip">
          <span class="panel-heading" id="panelHeading">Overview</span>
          <div class="mini-seg-bar" id="topSegBar" aria-hidden="true"></div>
        </div>
        <div class="panel-scroll" id="panelScroll"></div>
      </div>
    </aside>
  </div>
</div>

<!-- SPOTLIGHT SEARCH -->
<div class="modal-backdrop" id="searchModal" role="dialog" aria-modal="true" aria-label="Search memory graph">
  <div class="spotlight">
    <div class="spot-input-row">
      <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#767d76" stroke-width="2" stroke-linecap="round">
        <circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/>
      </svg>
      <input class="spot-input" id="spotInput" type="text" placeholder="Jump to any solution, rule, file, or dead-end..." autocomplete="off" />
      <span class="spot-kbd">ESC</span>
    </div>
    <div class="spot-results" id="spotResults"></div>
  </div>
</div>

<!-- HELP MODAL -->
<div class="modal-backdrop" id="helpModal" role="dialog" aria-modal="true" aria-label="Keyboard shortcuts">
  <div class="help-card">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
      <strong style="font-size:13.5px;">Keyboard Shortcuts</strong>
      <button class="btn-ghost" id="closeHelpBtn">Close</button>
    </div>
    <div class="help-row"><span>Spotlight Search</span><span class="spot-kbd">Ctrl+K / /</span></div>
    <div class="help-row"><span>Radial Hub Layout</span><span class="spot-kbd">1</span></div>
    <div class="help-row"><span>Cluster Force Layout</span><span class="spot-kbd">2</span></div>
    <div class="help-row"><span>Architectural Layers</span><span class="spot-kbd">3</span></div>
    <div class="help-row"><span>Ledger Table View</span><span class="spot-kbd">T</span></div>
    <div class="help-row"><span>Fit to View</span><span class="spot-kbd">F</span></div>
    <div class="help-row"><span>Toggle Labels / Minimap</span><span class="spot-kbd">L / M</span></div>
    <div class="help-row"><span>Pause / Resume Physics</span><span class="spot-kbd">Space</span></div>
    <div class="help-row"><span>Reset Filters / Clear Selection</span><span class="spot-kbd">R / Esc</span></div>
  </div>
</div>

<script>
(() => {
  "use strict";

  const DATA = __KARJIMUT_PAYLOAD__;
  const stats = DATA.stats || {};
  const rawNodes = Array.isArray(DATA.nodes) ? DATA.nodes : [];
  const rawEdges = Array.isArray(DATA.edges) ? DATA.edges : [];

  const prefersReduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // Color tokens aligned to matte obsidian radial command center
  const COL = {
    core: "#34d399",
    lime: "#a3e635",
    verified: "#34d399",
    inferred: "#22d3ee",
    decision: "#818cf8",
    file: "#3b82f6",
    sky: "#60a5fa",
    rule: "#c084fc",
    amber: "#f59e0b",
    drift: "#f59e0b",
    stale: "#eab308",
    dead_end: "#ec4899",
    mutedRing: "#3f4648",
    mutedFill: "#1a1d1c",
    text: "#f2f4f2",
    textSoft: "#c4cbc4",
    muted: "#7a827a"
  };

  function el(tag, attrs, text) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const k of Object.keys(attrs)) {
        if (k === "class") node.className = attrs[k];
        else if (k === "style") node.setAttribute("style", attrs[k]);
        else node.setAttribute(k, attrs[k]);
      }
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clearEl(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function fmtNum(n) {
    const x = Number(n || 0);
    if (!Number.isFinite(x)) return "0";
    return x.toLocaleString("en-US");
  }

  function shortLabel(str, maxLen) {
    const s = String(str || "");
    const m = maxLen || 16;
    if (s.length <= m) return s;
    const slash = s.lastIndexOf("/");
    if (slash > 0 && s.length - slash <= m - 3) {
      const file = s.slice(slash);
      const keep = Math.max(2, m - file.length - 1);
      return s.slice(0, keep) + "\u2026" + file;
    }
    const dot = s.lastIndexOf(".");
    if (dot > 0 && s.length - dot <= 5 && m >= 10) {
      const ext = s.slice(dot);
      return s.slice(0, m - ext.length - 1) + "\u2026" + ext;
    }
    return s.slice(0, m - 1) + "\u2026";
  }

  function nodeGroup(n) {
    if (n.type === "core") return "core";
    if (n.type === "rule") return "rule";
    if (n.type === "file") return "file";
    if (n.type === "dead_end") return "alert";
    if (n.status === "drift" || n.status === "stale") return "alert";
    if (n.entry_type === "DECISION" || n.status === "decision" || n.provenance === "DECISION") return "decision";
    if (n.provenance === "VERIFIED" || n.status === "verified") return "verified";
    return "inferred";
  }

  function nodeColor(n) {
    if (n.type === "core") return COL.core;
    if (n.type === "dead_end") return COL.dead_end;
    if (n.status === "drift") return COL.amber;
    if (n.status === "stale") return COL.stale;
    if (n.type === "solution") {
      if (n.entry_type === "DECISION" || n.status === "decision") return COL.decision;
      return n.provenance === "VERIFIED" ? COL.verified : COL.inferred;
    }
    if (n.type === "file") return COL.file;
    if (n.type === "rule") return COL.rule;
    return COL.muted;
  }

  function nodeStatusText(n) {
    if (n.type === "core") return n.drift_notice ? "DRIFT" : "CORE";
    if (n.type === "dead_end") return "DEAD-END";
    if (n.type === "solution") {
      if (n.has_drift) return "DRIFT";
      if (n.is_stale) return "STALE";
      if (n.entry_type === "DECISION" || n.status === "decision") return "DECISION";
      return n.provenance === "VERIFIED" ? "VERIFIED" : "INFERRED";
    }
    if (n.type === "file") return "MODULE";
    if (n.type === "rule") return "RULE";
    return String(n.status || "NODE").toUpperCase();
  }

  // Enrich nodes
  const nodes = rawNodes.map((n, idx) => ({
    ...n,
    idx,
    group: nodeGroup(n),
    color: nodeColor(n),
    x: 0,
    y: 0,
    vx: 0,
    vy: 0,
    tx: 0,
    ty: 0,
    r: n.type === "core" ? 56 : Math.max(7.5, Math.min(13, (Number(n.size) || 12) * 0.56)),
    radialTier: 0,
    radialSpoke: null
  }));
  const nodeById = new Map(nodes.map(n => [n.id, n]));
  const coreNode = nodes.find(n => n.type === "core") || null;

  const edges = rawEdges
    .filter(e => nodeById.has(e.source) && nodeById.has(e.target) && e.source !== e.target)
    .map((e, i) => ({ ...e, i, s: nodeById.get(e.source), t: nodeById.get(e.target) }));

  // Adjacency map
  const adj = new Map();
  nodes.forEach(n => adj.set(n.id, []));
  edges.forEach(e => {
    adj.get(e.source).push({ peer: e.target, edge: e, dir: "out" });
    adj.get(e.target).push({ peer: e.source, edge: e, dir: "in" });
  });

  // 6 Symmetrical radial category hubs including Architectural Decisions
  const SPOKE_DEFS = [
    { key: "verified", title: "VERIFIED",  angleDeg: -90,  color: COL.verified, emptyText: "None yet",  glyph: "shield" },
    { key: "file",     title: "MODULES",   angleDeg: -30,  color: COL.file,     emptyText: "No index",  glyph: "cube"   },
    { key: "decision", title: "DECISIONS", angleDeg: 30,   color: COL.decision, emptyText: "None yet",  glyph: "rules"  },
    { key: "inferred", title: "INFERRED",  angleDeg: 90,   color: COL.inferred, emptyText: "None yet",  glyph: "spark"  },
    { key: "alert",    title: "ALERTS",    angleDeg: 150,  color: COL.dead_end, emptyText: "All clean", glyph: "alert"  },
    { key: "rule",     title: "RULES",     angleDeg: -150, color: COL.rule,     emptyText: "None yet",  glyph: "rules"  }
  ];

  const SPOKE_RADIUS = 162;
  const spokeHubs = SPOKE_DEFS.map(def => {
    const rad = def.angleDeg * Math.PI / 180;
    const members = nodes.filter(n => n.group === def.key);
    return {
      ...def,
      rad,
      x: Math.cos(rad) * SPOKE_RADIUS,
      y: Math.sin(rad) * SPOKE_RADIUS,
      r: 23,
      members,
      count: members.length,
      empty: members.length === 0
    };
  });
  const spokeByKey = new Map(spokeHubs.map(h => [h.key, h]));

  // State
  let layout = "radial"; // default = radial command center!
  let selectedId = null;
  let selectedSpokeKey = null;
  let hoverId = null;
  let hoverSpokeKey = null;
  let hopMode = "all"; // all | 1 | 2
  let showLabels = true;
  let showMinimap = false;
  let physicsPaused = false;
  let ledgerOpen = false;
  let ledgerFilter = "all";
  let ledgerSort = { key: "type", asc: true };
  let activeGroups = new Set(["core", "verified", "decision", "inferred", "file", "rule", "alert"]);

  // Camera
  let cam = { x: 0, y: 0, scale: 1 };
  let targetCam = null;
  let didInitialFit = false;
  let ticksLeft = 0;
  let rafId = null;
  let pulsePhase = 0;

  // DOM refs
  const workspace = document.getElementById("workspace");
  const stage = document.getElementById("stage");
  const canvas = document.getElementById("graphCanvas");
  const ctx = canvas.getContext("2d");
  const miniWrap = document.getElementById("minimapWrap");
  const miniCanvas = document.getElementById("minimapCanvas");
  const miniCtx = miniCanvas.getContext("2d");
  const tooltip = document.getElementById("tooltip");
  const zoomReadout = document.getElementById("zoomReadout");
  const panelHeading = document.getElementById("panelHeading");
  const panelScroll = document.getElementById("panelScroll");
  const topSegBar = document.getElementById("topSegBar");
  const ledgerView = document.getElementById("ledgerView");
  const ledgerBody = document.getElementById("ledgerBody");
  const ledgerSearch = document.getElementById("ledgerSearch");
  const searchModal = document.getElementById("searchModal");
  const spotInput = document.getElementById("spotInput");
  const spotResults = document.getElementById("spotResults");
  const helpModal = document.getElementById("helpModal");

  let viewW = 900;
  let viewH = 700;
  let dpr = Math.min(window.devicePixelRatio || 1, 2);

  function resize() {
    const rect = stage.getBoundingClientRect();
    viewW = Math.max(300, Math.floor(rect.width));
    viewH = Math.max(240, Math.floor(rect.height));
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.floor(viewW * dpr);
    canvas.height = Math.floor(viewH * dpr);
    canvas.style.width = viewW + "px";
    canvas.style.height = viewH + "px";
    miniCanvas.width = 146 * dpr;
    miniCanvas.height = 102 * dpr;
    if (!didInitialFit) {
      fitToView(false, true);
      didInitialFit = true;
    }
    draw();
  }

  // Update top pills
  const driftTotal = Number(stats.drift_or_stale || 0);
  const deadTotal = Number(stats.dead_ends || 0);
  document.getElementById("driftCount").textContent = fmtNum(driftTotal);
  document.getElementById("deadCount").textContent = fmtNum(deadTotal);
  if (driftTotal > 0) document.getElementById("driftPill").classList.add("amber-active");
  if (deadTotal > 0) document.getElementById("deadPill").classList.add("pink-active");
  document.getElementById("roPill").textContent = DATA.generated_at ? ("Read-Only \u00b7 " + DATA.generated_at) : "Read-Only";

  // Top segmented summary bar in right panel header
  function buildTopSegBar() {
    clearEl(topSegBar);
    const items = [
      { v: Number(stats.verified || 0), c: COL.verified },
      { v: Number(stats.decisions || 0), c: COL.decision },
      { v: Number(stats.inferred || 0), c: COL.inferred },
      { v: Number(stats.files || 0), c: COL.file },
      { v: Number(stats.rules || 0), c: COL.rule },
      { v: driftTotal, c: COL.amber },
      { v: deadTotal, c: COL.dead_end }
    ];
    const sum = items.reduce((a, b) => a + b.v, 0) || 1;
    items.forEach(it => {
      if (it.v <= 0) return;
      const sp = el("span", { style: "width:" + ((it.v / sum) * 100).toFixed(2) + "%;background:" + it.c });
      topSegBar.appendChild(sp);
    });
  }
  buildTopSegBar();

  // Compute deterministic layout targets
  function computeRadialLayout() {
    if (coreNode) {
      coreNode.tx = 0;
      coreNode.ty = 0;
      coreNode.x = 0;
      coreNode.y = 0;
    }
    spokeHubs.forEach(hub => {
      const members = hub.members;
      const n = members.length;
      if (n === 0) return;
      // Distribute leaf nodes cleanly across 2 curved tiers around spoke direction
      const innerCap = n > 10 ? 6 : Math.min(n, 5);
      const tier1 = members.slice(0, innerCap);
      const tier2 = members.slice(innerCap);

      const spread1 = Math.min(1.65, 0.42 + tier1.length * 0.22);
      const r1 = n > 10 ? 128 : 114;
      tier1.forEach((m, i) => {
        const t = tier1.length === 1 ? 0 : (i / (tier1.length - 1)) - 0.5;
        const a = hub.rad + t * spread1;
        m.tx = hub.x + Math.cos(a) * r1;
        m.ty = hub.y + Math.sin(a) * r1;
        m.radialTier = 1;
        m.radialSpoke = hub.key;
      });

      if (tier2.length > 0) {
        const spread2 = Math.min(1.92, 0.55 + tier2.length * 0.16);
        const r2 = 212;
        tier2.forEach((m, i) => {
          const t = tier2.length === 1 ? 0 : (i / (tier2.length - 1)) - 0.5;
          const a = hub.rad + t * spread2;
          m.tx = hub.x + Math.cos(a) * r2;
          m.ty = hub.y + Math.sin(a) * r2;
          m.radialTier = 2;
          m.radialSpoke = hub.key;
        });
      }
    });
    // Guarantee zero orb/label overlap with anisotropic relaxation (wider vertical label clearance)
    const leaves = nodes.filter(n => n.type !== "core");
    for (let it = 0; it < 42; it++) {
      for (let i = 0; i < leaves.length; i++) {
        for (let j = i + 1; j < leaves.length; j++) {
          const a = leaves[i], b = leaves[j];
          const dx = b.tx - a.tx;
          const dy = b.ty - a.ty;
          const rx = 74, ry = 46;
          const nd = Math.hypot(dx / rx, dy / ry) || 0.01;
          if (nd < 1.0) {
            const push = (1.0 - nd) * 0.42;
            const nx = dx / (nd * rx);
            const ny = dy / (nd * ry);
            a.tx -= nx * push * rx * 0.35;
            a.ty -= ny * push * ry * 0.45;
            b.tx += nx * push * rx * 0.35;
            b.ty += ny * push * ry * 0.45;
          }
        }
      }
    }
    leaves.forEach(m => {
      // Keep clear of core and spoke hub circles
      const dCore = Math.hypot(m.tx, m.ty) || 1;
      if (dCore < 244) {
        m.tx = (m.tx / dCore) * 244;
        m.ty = (m.ty / dCore) * 244;
      }
      spokeHubs.forEach(h => {
        const dx = m.tx - h.x;
        const dy = m.ty - h.y;
        const d = Math.hypot(dx, dy) || 1;
        if (d < 78) {
          m.tx = h.x + (dx / d) * 78;
          m.ty = h.y + (dy / d) * 78;
        }
      });
    });
  }

  function computeClusterLayout() {
    // Seed around category regions for fast organic convergence
    spokeHubs.forEach(hub => {
      hub.members.forEach((m, i) => {
        const a = hub.rad + (i - hub.members.length / 2) * 0.25;
        const r = 130 + (i % 4) * 38;
        m.tx = Math.cos(a) * r;
        m.ty = Math.sin(a) * r;
        if (Math.hypot(m.x, m.y) < 1) { m.x = m.tx; m.y = m.ty; }
      });
    });
    if (coreNode) { coreNode.tx = 0; coreNode.ty = 0; }
  }

  function computeLayersLayout() {
    if (coreNode) { coreNode.tx = -370; coreNode.ty = -258; }
    const rules = nodes.filter(n => n.type === "rule");
    const sols = nodes.filter(n => n.type === "solution");
    const files = nodes.filter(n => n.type === "file");
    const alerts = nodes.filter(n => n.type === "dead_end");

    const placeCol = (list, cx, startY, endY, twoColThreshold, dx) => {
      if (list.length === 0) return;
      if (list.length > twoColThreshold) {
        const half = Math.ceil(list.length / 2);
        const left = list.slice(0, half);
        const right = list.slice(half);
        const gL = (endY - startY) / Math.max(1, left.length - 1);
        const gR = (endY - startY) / Math.max(1, right.length - 1);
        left.forEach((n, i) => { n.tx = cx - dx; n.ty = left.length === 1 ? (startY + endY) / 2 : startY + i * gL; });
        right.forEach((n, i) => { n.tx = cx + dx; n.ty = right.length === 1 ? (startY + endY) / 2 : startY + i * gR; });
      } else {
        const gap = Math.min(58, (endY - startY) / Math.max(1, list.length - 1));
        const totalH = gap * Math.max(0, list.length - 1);
        const sy = (startY + endY - totalH) / 2;
        list.forEach((n, i) => { n.tx = cx; n.ty = sy + i * gap; });
      }
    };

    placeCol(rules,  -370, -172, 270, 10, 48);
    placeCol(sols,   -120, -250, 265, 11, 52);
    placeCol(files,   185, -255, 265, 10, 68);
    placeCol(alerts,  430, -240, 240, 10, 46);
  }

  function setLayout(nextLayout) {
    layout = nextLayout;
    document.getElementById("btnRadial").classList.toggle("active", layout === "radial");
    document.getElementById("btnCluster").classList.toggle("active", layout === "cluster");
    document.getElementById("btnLayers").classList.toggle("active", layout === "layers");

    if (layout === "radial") {
      computeRadialLayout();
      nodes.forEach(n => { n.x = n.tx; n.y = n.ty; n.vx = 0; n.vy = 0; });
      ticksLeft = 0;
      fitToView(false, true);
    } else if (layout === "layers") {
      computeLayersLayout();
      nodes.forEach(n => { n.x = n.tx; n.y = n.ty; n.vx = 0; n.vy = 0; });
      ticksLeft = 0;
      fitToView(false, true);
    } else {
      computeClusterLayout();
      ticksLeft = 180;
      if (prefersReduced) {
        for (let i = 0; i < 140; i++) stepPhysics();
        ticksLeft = 0;
      }
      fitToView(false, true);
    }
    ensureLoop();
  }

  function stepPhysics() {
    if (layout !== "cluster") return;
    const len = nodes.length;
    for (let i = 0; i < len; i++) {
      const a = nodes[i];
      // Gentle pull to anchor center/sector
      a.vx += (a.tx * 0.25 - a.x) * 0.008;
      a.vy += (a.ty * 0.25 - a.y) * 0.008;
      for (let j = i + 1; j < len; j++) {
        const b = nodes[j];
        const dx = b.x - a.x;
        const dy = b.y - a.y;
        const d2 = dx * dx + dy * dy + 16;
        const minD = (a.type === "core" || b.type === "core") ? 115 : 46;
        if (d2 < 36000) {
          const d = Math.sqrt(d2);
          let rep = 1400 / d2;
          if (d < minD) rep += (minD - d) * 0.14;
          const fx = (dx / d) * rep;
          const fy = (dy / d) * rep;
          if (a.type !== "core") { a.vx -= fx; a.vy -= fy; }
          if (b.type !== "core") { b.vx += fx; b.vy += fy; }
        }
      }
    }
    for (let i = 0; i < edges.length; i++) {
      const e = edges[i];
      const dx = e.t.x - e.s.x;
      const dy = e.t.y - e.s.y;
      const d = Math.hypot(dx, dy) || 1;
      const targetLen = (e.s.type === "core" || e.t.type === "core") ? 145 : 95;
      const f = (d - targetLen) * 0.022;
      const fx = (dx / d) * f;
      const fy = (dy / d) * f;
      if (e.s.type !== "core") { e.s.vx += fx; e.s.vy += fy; }
      if (e.t.type !== "core") { e.t.vx -= fx; e.t.vy -= fy; }
    }
    for (let i = 0; i < len; i++) {
      const n = nodes[i];
      if (n.type === "core") { n.x = 0; n.y = 0; n.vx = 0; n.vy = 0; continue; }
      n.vx *= 0.80;
      n.vy *= 0.80;
      n.x += clamp(n.vx, -16, 16);
      n.y += clamp(n.vy, -16, 16);
    }
  }

  function isVisible(n) {
    if (n.type === "core") return true;
    return activeGroups.has(n.group);
  }

  function computeHopSet() {
    if (!selectedId || hopMode === "all") return null;
    const maxHops = hopMode === "1" ? 1 : 2;
    const seen = new Set([selectedId]);
    let frontier = [selectedId];
    for (let h = 0; h < maxHops; h++) {
      const next = [];
      for (const id of frontier) {
        const list = adj.get(id) || [];
        for (const item of list) {
          if (!seen.has(item.peer)) {
            seen.add(item.peer);
            next.push(item.peer);
          }
        }
      }
      frontier = next;
    }
    return seen;
  }

  function getBounds() {
    let minX = -260, maxX = 260, minY = -220, maxY = 220;
    if (layout === "radial") {
      spokeHubs.forEach(h => {
        minX = Math.min(minX, h.x - 95);
        maxX = Math.max(maxX, h.x + 95);
        minY = Math.min(minY, h.y - 80);
        maxY = Math.max(maxY, h.y + 80);
      });
    } else if (layout === "layers") {
      minX = -490;
      maxX = 530;
      minY = -360;
      maxY = 340;
    }
    nodes.forEach(n => {
      if (!isVisible(n)) return;
      minX = Math.min(minX, n.x - 68);
      maxX = Math.max(maxX, n.x + 68);
      minY = Math.min(minY, n.y - 46);
      maxY = Math.max(maxY, n.y + 46);
    });
    return { minX, maxX, minY, maxY, w: maxX - minX, h: maxY - minY };
  }

  function fitToView(animate, instant) {
    const b = getBounds();
    const padX = 56, padY = 58;
    const sx = (viewW - padX * 2) / Math.max(120, b.w);
    const sy = (viewH - padY * 2) / Math.max(120, b.h);
    const sc = clamp(Math.min(sx, sy), 0.38, 1.38);
    const cx = (b.minX + b.maxX) / 2;
    const cy = (b.minY + b.maxY) / 2;
    const goal = { x: -cx * sc, y: -cy * sc, scale: sc };
    if (instant || !animate || prefersReduced) {
      cam = goal;
      targetCam = null;
      updateZoomReadout();
      draw();
    } else {
      targetCam = goal;
      ensureLoop();
    }
  }

  function updateZoomReadout() {
    zoomReadout.textContent = Math.round(cam.scale * 100) + "%";
  }

  function worldToScreen(wx, wy) {
    return { x: viewW / 2 + cam.x + wx * cam.scale, y: viewH / 2 + cam.y + wy * cam.scale };
  }

  function screenToWorld(sx, sy) {
    return { x: (sx - viewW / 2 - cam.x) / cam.scale, y: (sy - viewH / 2 - cam.y) / cam.scale };
  }

  // Draw crisp miniature vector glyphs directly on canvas (zero external assets!)
  function drawGlyph(c, kind, x, y, r, color) {
    c.save();
    c.translate(x, y);
    c.strokeStyle = color;
    c.fillStyle = color;
    c.lineWidth = Math.max(1.2, r * 0.14);
    c.lineCap = "round";
    c.lineJoin = "round";
    const s = r * 0.48;
    if (kind === "shield") {
      c.beginPath();
      c.moveTo(0, -s * 1.1);
      c.lineTo(s * 0.9, -s * 0.65);
      c.lineTo(s * 0.9, s * 0.1);
      c.quadraticCurveTo(s * 0.8, s * 0.85, 0, s * 1.12);
      c.quadraticCurveTo(-s * 0.8, s * 0.85, -s * 0.9, s * 0.1);
      c.lineTo(-s * 0.9, -s * 0.65);
      c.closePath();
      c.stroke();
      c.beginPath();
      c.moveTo(-s * 0.36, s * 0.05);
      c.lineTo(-s * 0.08, s * 0.35);
      c.lineTo(s * 0.4, -s * 0.25);
      c.stroke();
    } else if (kind === "rules") {
      c.strokeRect(-s * 0.82, -s * 0.88, s * 1.64, s * 1.76);
      c.beginPath();
      c.moveTo(-s * 0.44, -s * 0.35); c.lineTo(s * 0.44, -s * 0.35);
      c.moveTo(-s * 0.44, 0);          c.lineTo(s * 0.44, 0);
      c.moveTo(-s * 0.44, s * 0.35);   c.lineTo(s * 0.18, s * 0.35);
      c.stroke();
    } else if (kind === "cube") {
      c.beginPath();
      c.moveTo(0, -s);
      c.lineTo(s * 0.9, -s * 0.46);
      c.lineTo(s * 0.9, s * 0.5);
      c.lineTo(0, s);
      c.lineTo(-s * 0.9, s * 0.5);
      c.lineTo(-s * 0.9, -s * 0.46);
      c.closePath();
      c.stroke();
      c.beginPath();
      c.moveTo(0, -s); c.lineTo(0, 0);
      c.lineTo(s * 0.9, -s * 0.46);
      c.moveTo(0, 0); c.lineTo(-s * 0.9, -s * 0.46);
      c.stroke();
    } else if (kind === "spark") {
      c.beginPath();
      c.moveTo(0, -s * 1.05);
      c.quadraticCurveTo(s * 0.22, -s * 0.22, s * 1.0, 0);
      c.quadraticCurveTo(s * 0.22, s * 0.22, 0, s * 1.05);
      c.quadraticCurveTo(-s * 0.22, s * 0.22, -s * 1.0, 0);
      c.quadraticCurveTo(-s * 0.22, -s * 0.22, 0, -s * 1.05);
      c.stroke();
    } else if (kind === "alert") {
      c.beginPath();
      c.moveTo(0, -s * 0.95);
      c.lineTo(s * 0.98, s * 0.8);
      c.lineTo(-s * 0.98, s * 0.8);
      c.closePath();
      c.stroke();
      c.beginPath();
      c.moveTo(0, -s * 0.25); c.lineTo(0, s * 0.28);
      c.moveTo(0, s * 0.55); c.lineTo(0, s * 0.57);
      c.stroke();
    } else if (kind === "core") {
      c.beginPath();
      c.rect(-s * 0.72, -s * 0.72, s * 1.44, s * 1.44);
      c.stroke();
      c.beginPath();
      c.arc(0, 0, s * 0.28, 0, Math.PI * 2);
      c.fill();
    }
    c.restore();
  }

  function hexAlpha(hex, a) {
    const h = hex.replace("#", "");
    const r = parseInt(h.slice(0, 2), 16);
    const g = parseInt(h.slice(2, 4), 16);
    const b = parseInt(h.slice(4, 6), 16);
    return "rgba(" + r + "," + g + "," + b + "," + a + ")";
  }

  function drawCurvedTendril(c, x1, y1, x2, y2, stroke, width, alpha, dashed) {
    c.save();
    c.globalAlpha = alpha;
    c.strokeStyle = stroke;
    c.lineWidth = width;
    if (dashed) c.setLineDash(dashed);
    const mx = (x1 + x2) / 2;
    const my = (y1 + y2) / 2;
    const dx = x2 - x1;
    const dy = y2 - y1;
    const len = Math.hypot(dx, dy) || 1;
    // Subtle perpendicular S-bend
    const px = -dy / len;
    const py = dx / len;
    const bend = Math.min(26, len * 0.17);
    const c1x = x1 + dx * 0.34 + px * bend;
    const c1y = y1 + dy * 0.34 + py * bend;
    const c2x = x1 + dx * 0.68 - px * bend * 0.65;
    const c2y = y1 + dy * 0.68 - py * bend * 0.65;
    c.beginPath();
    c.moveTo(x1, y1);
    c.bezierCurveTo(c1x, c1y, c2x, c2y, x2, y2);
    c.stroke();
    c.restore();
  }

  function drawCoreHub(c, cx, cy, sc) {
    const eff = clamp(Number(stats.token_efficiency_pct || 0), 0, 100);
    const glow = 0.24 + (prefersReduced ? 0 : Math.sin(pulsePhase * 0.03) * 0.04);

    c.save();
    c.translate(cx || 0, cy || 0);
    if (sc && sc !== 1) c.scale(sc, sc);

    // Wide ambient emerald-blue halo beneath central hub
    const halo = c.createRadialGradient(0, 0, 30, 0, 0, 132);
    halo.addColorStop(0, "rgba(45, 212, 191, " + glow.toFixed(3) + ")");
    halo.addColorStop(0.45, "rgba(56, 189, 248, 0.09)");
    halo.addColorStop(1, "rgba(0, 0, 0, 0)");
    c.fillStyle = halo;
    c.beginPath();
    c.arc(0, 0, 132, 0, Math.PI * 2);
    c.fill();

    // Subtle outer dark ring border
    c.beginPath();
    c.arc(0, 0, 62, 0, Math.PI * 2);
    c.fillStyle = "rgba(18, 22, 20, 0.92)";
    c.fill();
    c.lineWidth = 1.2;
    c.strokeStyle = "rgba(110, 231, 183, 0.28)";
    c.stroke();

    // Full background donut track
    c.beginPath();
    c.arc(0, 0, 48, 0, Math.PI * 2);
    c.lineWidth = 17;
    c.strokeStyle = "rgba(255,255,255,0.06)";
    c.stroke();

    // Luminous gradient ring (mirrors hero central ring in reference)
    const ringGrad = c.createLinearGradient(-56, -50, 56, 54);
    ringGrad.addColorStop(0, "#7ee898");
    ringGrad.addColorStop(0.48, "#34d399");
    ringGrad.addColorStop(0.78, "#2dd4bf");
    ringGrad.addColorStop(1, "#38bdf8");
    c.beginPath();
    const startA = -Math.PI * 0.5;
    const sweep = Math.max(0.28, (eff / 100) * Math.PI * 2);
    c.arc(0, 0, 48, startA, startA + sweep);
    c.lineWidth = 16.5;
    c.lineCap = "round";
    c.strokeStyle = ringGrad;
    c.stroke();

    // Soft secondary tail arc so ring reads full like reference
    c.beginPath();
    c.arc(0, 0, 48, startA + sweep, startA + Math.PI * 2);
    c.lineWidth = 16;
    c.lineCap = "butt";
    c.strokeStyle = "rgba(56, 189, 248, 0.22)";
    c.stroke();

    // Matte obsidian inner disk
    c.beginPath();
    c.arc(0, 0, 35, 0, Math.PI * 2);
    c.fillStyle = "#101211";
    c.fill();
    c.lineWidth = 1.4;
    c.strokeStyle = selectedId && coreNode && selectedId === coreNode.id ? "#a3e635" : "rgba(255,255,255,0.12)";
    c.stroke();

    // Crisp icon + token saved metric inside core
    drawGlyph(c, "core", 0, -12, 11, "#e2e8e2");
    c.fillStyle = "#f4f6f4";
    c.font = "700 13.5px " + getComputedStyle(document.body).fontFamily;
    c.textAlign = "center";
    c.textBaseline = "middle";
    c.fillText(Math.round(eff) + "%", 0, 6);
    c.fillStyle = "#8a928a";
    c.font = "600 7.2px " + getComputedStyle(document.body).fontFamily;
    c.fillText("SAVED", 0, 19);
    c.restore();
  }

  function drawRadarBackdrop(c) {
    // 4 faint concentric radar rings
    const radii = [104, 162, 232, 304];
    radii.forEach((rad, i) => {
      c.beginPath();
      c.arc(0, 0, rad, 0, Math.PI * 2);
      c.strokeStyle = i === 1 ? "rgba(255,255,255,0.065)" : "rgba(255,255,255,0.035)";
      c.lineWidth = 1;
      if (i === 2) c.setLineDash([3, 6]);
      else c.setLineDash([]);
      c.stroke();
    });
    c.setLineDash([]);

    // Faint radial crosshair ticks
    c.strokeStyle = "rgba(255,255,255,0.028)";
    c.lineWidth = 1;
    for (let i = 0; i < 8; i++) {
      const a = (i * Math.PI) / 4;
      c.beginPath();
      c.moveTo(Math.cos(a) * 66, Math.sin(a) * 66);
      c.lineTo(Math.cos(a) * 320, Math.sin(a) * 320);
      c.stroke();
    }
  }

  function drawLayerGuides(c) {
    const cols = [
      { x: -370, w: 205, label: "CORE & RULES", color: COL.rule },
      { x: -120, w: 205, label: "SOLUTIONS",    color: COL.verified },
      { x: 185,  w: 280, label: "MODULES",      color: COL.file },
      { x: 430,  w: 165, label: "ALERTS",       color: COL.dead_end }
    ];
    cols.forEach(col => {
      c.save();
      c.fillStyle = "rgba(255,255,255,0.018)";
      c.strokeStyle = "rgba(255,255,255,0.06)";
      c.lineWidth = 1;
      roundRectPath(c, col.x - col.w / 2, -315, col.w, 630, 14);
      c.fill();
      c.stroke();
      c.fillStyle = col.color;
      c.font = "600 10px " + getComputedStyle(document.body).fontFamily;
      c.textAlign = "center";
      c.fillText(col.label, col.x, -330);
      c.restore();
    });
  }

  function roundRectPath(c, x, y, w, h, r) {
    const rr = Math.max(0, Math.min(r, w / 2, h / 2));
    c.beginPath();
    c.moveTo(x + rr, y);
    c.lineTo(x + w - rr, y);
    c.quadraticCurveTo(x + w, y, x + w, y + rr);
    c.lineTo(x + w, y + h - rr);
    c.quadraticCurveTo(x + w, y + h, x + w - rr, y + h);
    c.lineTo(x + rr, y + h);
    c.quadraticCurveTo(x, y + h, x, y + h - rr);
    c.lineTo(x, y + rr);
    c.quadraticCurveTo(x, y, x + rr, y);
    c.closePath();
  }

  function draw() {
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, viewW, viewH);

    // Subtle dark vignette backdrop
    const bg = ctx.createRadialGradient(viewW * 0.5, viewH * 0.49, 20, viewW * 0.5, viewH * 0.5, Math.max(viewW, viewH) * 0.72);
    bg.addColorStop(0, "rgba(30, 36, 33, 0.34)");
    bg.addColorStop(0.5, "rgba(15, 17, 15, 0.14)");
    bg.addColorStop(1, "rgba(8, 9, 8, 0.55)");
    ctx.fillStyle = bg;
    ctx.fillRect(0, 0, viewW, viewH);

    ctx.save();
    ctx.translate(viewW / 2 + cam.x, viewH / 2 + cam.y);
    ctx.scale(cam.scale, cam.scale);

    const hopSet = computeHopSet();
    const activeFocus = hoverId || selectedId;
    const activeNeighborSet = new Set();
    if (activeFocus) {
      activeNeighborSet.add(activeFocus);
      (adj.get(activeFocus) || []).forEach(x => activeNeighborSet.add(x.peer));
    }

    if (layout === "radial") {
      drawRadarBackdrop(ctx);

      // 1. Spokes from Core Hub to 5 category icon circles
      spokeHubs.forEach(hub => {
        const isOn = activeGroups.has(hub.key);
        const startX = Math.cos(hub.rad) * 63;
        const startY = Math.sin(hub.rad) * 63;
        const endX = Math.cos(hub.rad) * (SPOKE_RADIUS - hub.r - 2);
        const endY = Math.sin(hub.rad) * (SPOKE_RADIUS - hub.r - 2);
        const spokeHi = selectedSpokeKey === hub.key || hoverSpokeKey === hub.key;

        ctx.save();
        ctx.beginPath();
        ctx.moveTo(startX, startY);
        ctx.lineTo(endX, endY);
        ctx.strokeStyle = hub.empty || !isOn
          ? "rgba(255,255,255,0.09)"
          : (spokeHi ? hexAlpha(hub.color, 0.85) : "rgba(215, 225, 220, 0.36)");
        ctx.lineWidth = spokeHi ? 2 : 1.25;
        ctx.stroke();

        // Bright tiny anchor dot on hub rim (like reference screenshot)
        ctx.beginPath();
        ctx.arc(startX, startY, 3, 0, Math.PI * 2);
        ctx.fillStyle = hub.empty || !isOn ? "rgba(255,255,255,0.22)" : "#e8f2ec";
        ctx.fill();
        ctx.restore();

        // 2. Curved tendrils from hub to each leaf (or subtle ghost branches if empty!)
        if (hub.empty) {
          [-0.45, 0, 0.45].forEach((offset, gi) => {
            const a = hub.rad + offset;
            const gx = hub.x + Math.cos(a) * (gi === 1 ? 82 : 70);
            const gy = hub.y + Math.sin(a) * (gi === 1 ? 82 : 70);
            drawCurvedTendril(ctx, hub.x + Math.cos(a) * hub.r, hub.y + Math.sin(a) * hub.r, gx, gy, "rgba(255,255,255,0.13)", 1, 0.42, [3, 3]);
            ctx.beginPath();
            ctx.arc(gx, gy, 7.5, 0, Math.PI * 2);
            ctx.fillStyle = "rgba(255,255,255,0.025)";
            ctx.fill();
            ctx.strokeStyle = "rgba(255,255,255,0.1)";
            ctx.lineWidth = 1;
            ctx.stroke();
          });
        } else if (isOn) {
          hub.members.forEach(m => {
            const isLeafHi = activeFocus ? (activeFocus === m.id || activeNeighborSet.has(m.id)) : true;
            const dimFactor = activeFocus ? (isLeafHi ? 0.92 : 0.08) : (selectedSpokeKey && selectedSpokeKey !== hub.key ? 0.14 : 0.56);
            drawCurvedTendril(ctx, hub.x, hub.y, m.x, m.y, hexAlpha(m.color, dimFactor), isLeafHi && activeFocus ? 1.7 : 1.15, 1);
          });
        }
      });

      // 3. Real graph cross-edges (only show edges touching activeFocus or within active hopSet)
      edges.forEach(e => {
        if (e.s.type === "core" || e.t.type === "core") return;
        if (!isVisible(e.s) || !isVisible(e.t)) return;
        const touching = activeFocus && (e.source === activeFocus || e.target === activeFocus);
        if (!touching) {
          if (!activeFocus || !hopSet || !(hopSet.has(e.source) && hopSet.has(e.target))) return;
        }
        const cStroke = e.kind === "DEAD_END_ON" ? COL.dead_end : (e.kind === "SUPERSEDED" ? COL.amber : COL.sky);
        drawCurvedTendril(ctx, e.s.x, e.s.y, e.t.x, e.t.y, cStroke, touching ? 1.9 : 1.1, touching ? 0.85 : 0.35);
      });
    } else {
      if (layout === "layers") drawLayerGuides(ctx);
      // Standard graph edges for Cluster / Layers
      edges.forEach(e => {
        if (!isVisible(e.s) || !isVisible(e.t)) return;
        const touching = activeFocus && (e.source === activeFocus || e.target === activeFocus);
        const inHop = !hopSet || (hopSet.has(e.source) && hopSet.has(e.target));
        const alpha = !inHop ? 0.04 : (activeFocus ? (touching ? 0.86 : 0.08) : (e.kind === "SHARED_TAG" ? 0.14 : 0.34));
        const cStroke = e.kind === "DEAD_END_ON" ? COL.dead_end : (e.kind === "SUPERSEDED" ? COL.amber : (e.s.color || COL.muted));
        drawCurvedTendril(ctx, e.s.x, e.s.y, e.t.x, e.t.y, cStroke, touching ? 1.85 : 1.05, alpha);
      });
    }

    // Draw Central Luminous Core Hub
    if (coreNode) {
      if (layout === "radial") {
        drawCoreHub(ctx, 0, 0, 1);
      } else if (layout === "layers") {
        drawCoreHub(ctx, coreNode.x, coreNode.y, 0.56);
      } else {
        drawCoreHub(ctx, coreNode.x, coreNode.y, 0.72);
      }
    }

    // Draw Spoke Category Icon Circles (Radial mode only)
    if (layout === "radial") {
      spokeHubs.forEach(hub => {
        const isOn = activeGroups.has(hub.key);
        const isSel = selectedSpokeKey === hub.key || hoverSpokeKey === hub.key;
        const hasActiveMember = hub.members.some(m => activeNeighborSet.has(m.id));
        const dimmed = activeFocus && !hasActiveMember && nodeById.get(activeFocus)?.type !== "core";
        const alpha = !isOn ? 0.28 : (dimmed ? 0.42 : 1);

        ctx.save();
        ctx.globalAlpha = alpha;

        // Soft neon halo behind active hub circle
        if (!hub.empty && isOn) {
          const g = ctx.createRadialGradient(hub.x, hub.y, hub.r * 0.4, hub.x, hub.y, hub.r * 2.2);
          g.addColorStop(0, hexAlpha(hub.color, isSel ? 0.42 : 0.24));
          g.addColorStop(1, "rgba(0,0,0,0)");
          ctx.fillStyle = g;
          ctx.beginPath();
          ctx.arc(hub.x, hub.y, hub.r * 2.2, 0, Math.PI * 2);
          ctx.fill();
        }

        // Hub outer matte ring
        ctx.beginPath();
        ctx.arc(hub.x, hub.y, hub.r, 0, Math.PI * 2);
        ctx.fillStyle = hub.empty ? "#141615" : hexAlpha(hub.color, 0.22);
        ctx.fill();
        ctx.lineWidth = isSel ? 2.4 : 1.7;
        ctx.strokeStyle = hub.empty ? COL.mutedRing : hub.color;
        ctx.stroke();

        // Inner crisp disk
        ctx.beginPath();
        ctx.arc(hub.x, hub.y, hub.r - 5, 0, Math.PI * 2);
        ctx.fillStyle = hub.empty ? "#171918" : hexAlpha(hub.color, 0.88);
        ctx.fill();

        drawGlyph(ctx, hub.glyph, hub.x, hub.y, hub.r - 5, hub.empty ? "#596062" : "#0b0d0c");

        // Label above or below hub mirroring reference typography (subtle pill backdrop prevents tendril clash)
        const placeAbove = hub.y <= 15;
        const ly = placeAbove ? hub.y - hub.r - 24 : hub.y + hub.r + 13;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.font = "600 10.5px " + getComputedStyle(document.body).fontFamily;
        const titleW = ctx.measureText(hub.title).width + 10;
        roundRectPath(ctx, hub.x - titleW / 2, ly - 7.5, titleW, 14, 4);
        ctx.fillStyle = "rgba(12, 13, 12, 0.72)";
        ctx.fill();
        ctx.fillStyle = hub.empty ? "#8a928e" : "#eef2ee";
        ctx.fillText(hub.title, hub.x, ly);

        if (hub.empty) {
          // Subtle pill badge ("None yet" / "All clean") like "Coming Soon" in reference
          const py = ly + 13;
          ctx.font = "500 8.5px " + getComputedStyle(document.body).fontFamily;
          const tw = ctx.measureText(hub.emptyText).width + 12;
          roundRectPath(ctx, hub.x - tw / 2, py - 6.5, tw, 13, 999);
          ctx.fillStyle = "#1d201f";
          ctx.fill();
          ctx.strokeStyle = "rgba(255,255,255,0.09)";
          ctx.lineWidth = 0.8;
          ctx.stroke();
          ctx.fillStyle = "#959d97";
          ctx.fillText(hub.emptyText, hub.x, py + 0.3);
        } else {
          ctx.font = "600 9.6px " + getComputedStyle(document.body).fontFamily;
          const cTxt = String(hub.count);
          const cw = ctx.measureText(cTxt).width + 10;
          const cy = ly + 12;
          roundRectPath(ctx, hub.x - cw / 2, cy - 6, cw, 11.5, 999);
          ctx.fillStyle = "rgba(12, 13, 12, 0.84)";
          ctx.fill();
          ctx.fillStyle = "#b0b8b2";
          ctx.fillText(cTxt, hub.x, cy + 0.2);
        }
        ctx.restore();
      });
    }

    // Draw Leaf Nodes
    nodes.forEach(n => {
      if (n.type === "core" || !isVisible(n)) return;
      const inHop = !hopSet || hopSet.has(n.id);
      const isHi = activeFocus === n.id || (activeFocus && activeNeighborSet.has(n.id));
      const spokeDim = layout === "radial" && selectedSpokeKey && n.group !== selectedSpokeKey && !activeFocus;
      const alpha = !inHop ? 0.10 : (activeFocus ? (isHi ? 1 : 0.16) : (spokeDim ? 0.18 : 1));
      const nr = n.id === selectedId || n.id === hoverId ? n.r + 2.4 : n.r;

      ctx.save();
      ctx.globalAlpha = alpha;

      // Soft colored glow
      if (isHi || (!activeFocus && (n.type === "dead_end" || n.status === "drift" || n.provenance === "VERIFIED"))) {
        const g = ctx.createRadialGradient(n.x, n.y, nr * 0.3, n.x, n.y, nr * 2.15);
        g.addColorStop(0, hexAlpha(n.color, isHi ? 0.45 : 0.24));
        g.addColorStop(1, "rgba(0,0,0,0)");
        ctx.fillStyle = g;
        ctx.beginPath();
        ctx.arc(n.x, n.y, nr * 2.15, 0, Math.PI * 2);
        ctx.fill();
      }

      // Matte orb circle with colored ring
      ctx.beginPath();
      ctx.arc(n.x, n.y, nr, 0, Math.PI * 2);
      ctx.fillStyle = "#141615";
      ctx.fill();
      ctx.lineWidth = (n.id === selectedId || n.id === hoverId) ? 2.2 : 1.5;
      ctx.strokeStyle = n.color;
      ctx.stroke();

      // Inner colored dot core
      ctx.beginPath();
      ctx.arc(n.x, n.y, Math.max(2.6, nr * 0.38), 0, Math.PI * 2);
      ctx.fillStyle = n.color;
      ctx.fill();

      // Leaf label (clean, compact, never overlaps aggressively)
      const showThisLabel = (showLabels && (cam.scale >= 0.62 || isHi)) || isHi || n.id === selectedId;
      if (showThisLabel) {
        const lbl = shortLabel(n.label, layout === "layers" ? 16 : 13);
        ctx.font = (isHi ? "600 " : "500 ") + "9.3px " + getComputedStyle(document.body).fontFamily;
        ctx.textAlign = "center";
        ctx.textBaseline = "top";
        const tw = ctx.measureText(lbl).width + 8;
        const ly = n.y + nr + 5;
        roundRectPath(ctx, n.x - tw / 2, ly - 1.5, tw, 13, 4);
        ctx.fillStyle = isHi ? "rgba(18, 20, 18, 0.96)" : "rgba(12, 13, 12, 0.72)";
        ctx.fill();
        ctx.fillStyle = isHi ? "#f5f7f5" : "#aeb6ae";
        ctx.fillText(lbl, n.x, ly + 0.5);
      }

      ctx.restore();
    });

    ctx.restore();

    if (showMinimap) drawMinimap();
  }

  function drawMinimap() {
    miniCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
    miniCtx.clearRect(0, 0, 146, 102);
    const b = getBounds();
    const sx = 130 / Math.max(100, b.w);
    const sy = 86 / Math.max(100, b.h);
    const sc = Math.min(sx, sy);
    const cx = (b.minX + b.maxX) / 2;
    const cy = (b.minY + b.maxY) / 2;
    nodes.forEach(n => {
      if (!isVisible(n)) return;
      const mx = 73 + (n.x - cx) * sc;
      const my = 51 + (n.y - cy) * sc;
      miniCtx.fillStyle = n.id === selectedId ? "#a3e635" : n.color;
      miniCtx.beginPath();
      miniCtx.arc(mx, my, n.type === "core" ? 4.2 : 2.1, 0, Math.PI * 2);
      miniCtx.fill();
    });
    // Viewport rectangle
    const tl = screenToWorld(0, 0);
    const br = screenToWorld(viewW, viewH);
    const rx = 73 + (tl.x - cx) * sc;
    const ry = 51 + (tl.y - cy) * sc;
    const rw = (br.x - tl.x) * sc;
    const rh = (br.y - tl.y) * sc;
    miniCtx.strokeStyle = "rgba(163, 230, 53, 0.7)";
    miniCtx.lineWidth = 1;
    miniCtx.strokeRect(rx, ry, rw, rh);
  }

  function tick() {
    rafId = null;
    pulsePhase += 1;
    let keepGoing = false;

    if (layout === "cluster" && !physicsPaused && ticksLeft > 0) {
      stepPhysics();
      ticksLeft -= 1;
      keepGoing = ticksLeft > 0;
    }

    if (targetCam) {
      const k = 0.18;
      cam.x += (targetCam.x - cam.x) * k;
      cam.y += (targetCam.y - cam.y) * k;
      cam.scale += (targetCam.scale - cam.scale) * k;
      if (Math.hypot(targetCam.x - cam.x, targetCam.y - cam.y) < 0.6 && Math.abs(targetCam.scale - cam.scale) < 0.003) {
        cam = targetCam;
        targetCam = null;
      } else {
        keepGoing = true;
      }
      updateZoomReadout();
    }

    draw();
    if (keepGoing) ensureLoop();
  }

  function ensureLoop() {
    if (rafId !== null) return;
    rafId = window.requestAnimationFrame(tick);
  }

  // Hit-testing
  function pickTarget(sx, sy) {
    const w = screenToWorld(sx, sy);
    // Core hub
    const coreR = layout === "radial" ? 58 : (layout === "layers" ? 36 : 44);
    if (coreNode && Math.hypot(w.x - (layout === "radial" ? 0 : coreNode.x), w.y - (layout === "radial" ? 0 : coreNode.y)) <= coreR) {
      return { kind: "node", node: coreNode };
    }
    // Leaf nodes (top priority)
    for (let i = nodes.length - 1; i >= 0; i--) {
      const n = nodes[i];
      if (n.type === "core" || !isVisible(n)) continue;
      if (Math.hypot(w.x - n.x, w.y - n.y) <= n.r + 7) {
        return { kind: "node", node: n };
      }
    }
    // Spoke category hubs (radial mode)
    if (layout === "radial") {
      for (const hub of spokeHubs) {
        if (Math.hypot(w.x - hub.x, w.y - hub.y) <= hub.r + 6) {
          return { kind: "spoke", hub };
        }
      }
    }
    return null;
  }

  // Pointer & wheel interaction
  let dragging = false;
  let dragMoved = false;
  let dragNode = null;
  let lastPtr = { x: 0, y: 0 };

  canvas.addEventListener("pointerdown", e => {
    const rect = canvas.getBoundingClientRect();
    const sx = e.clientX - rect.left;
    const sy = e.clientY - rect.top;
    const hit = pickTarget(sx, sy);
    dragging = true;
    dragMoved = false;
    lastPtr = { x: sx, y: sy };
    targetCam = null;
    if (hit && hit.kind === "node" && hit.node.type !== "core" && layout === "cluster") {
      dragNode = hit.node;
    } else {
      dragNode = null;
      canvas.classList.add("dragging");
    }
    canvas.setPointerCapture(e.pointerId);
  });

  canvas.addEventListener("pointermove", e => {
    const rect = canvas.getBoundingClientRect();
    const sx = e.clientX - rect.left;
    const sy = e.clientY - rect.top;
    if (dragging) {
      const dx = sx - lastPtr.x;
      const dy = sy - lastPtr.y;
      if (Math.hypot(dx, dy) > 2) dragMoved = true;
      lastPtr = { x: sx, y: sy };
      if (dragNode) {
        dragNode.x += dx / cam.scale;
        dragNode.y += dy / cam.scale;
        dragNode.tx = dragNode.x;
        dragNode.ty = dragNode.y;
        ticksLeft = Math.max(ticksLeft, 24);
      } else {
        cam.x += dx;
        cam.y += dy;
      }
      draw();
      return;
    }

    const hit = pickTarget(sx, sy);
    let nextHover = null;
    let nextSpoke = null;
    if (hit && hit.kind === "node") {
      nextHover = hit.node.id;
      showTooltip(hit.node, sx, sy);
      canvas.classList.add("pointer");
    } else if (hit && hit.kind === "spoke") {
      nextSpoke = hit.hub.key;
      showSpokeTooltip(hit.hub, sx, sy);
      canvas.classList.add("pointer");
    } else {
      tooltip.classList.remove("show");
      canvas.classList.remove("pointer");
    }
    if (nextHover !== hoverId || nextSpoke !== hoverSpokeKey) {
      hoverId = nextHover;
      hoverSpokeKey = nextSpoke;
      draw();
    }
  });

  canvas.addEventListener("pointerup", e => {
    if (!dragging) return;
    dragging = false;
    dragNode = null;
    canvas.classList.remove("dragging");
    if (!dragMoved) {
      const rect = canvas.getBoundingClientRect();
      const hit = pickTarget(e.clientX - rect.left, e.clientY - rect.top);
      if (hit && hit.kind === "node") {
        selectNode(hit.node.id, false);
      } else if (hit && hit.kind === "spoke") {
        selectSpoke(hit.hub.key);
      } else {
        selectedId = null;
        selectedSpokeKey = null;
        renderInspector();
        draw();
      }
    }
  });

  canvas.addEventListener("pointerleave", () => {
    hoverId = null;
    hoverSpokeKey = null;
    tooltip.classList.remove("show");
    draw();
  });

  canvas.addEventListener("wheel", e => {
    e.preventDefault();
    const rect = canvas.getBoundingClientRect();
    const sx = e.clientX - rect.left;
    const sy = e.clientY - rect.top;
    const before = screenToWorld(sx, sy);
    const factor = e.deltaY < 0 ? 1.12 : 0.89;
    cam.scale = clamp(cam.scale * factor, 0.25, 3.0);
    cam.x = sx - viewW / 2 - before.x * cam.scale;
    cam.y = sy - viewH / 2 - before.y * cam.scale;
    targetCam = null;
    updateZoomReadout();
    draw();
  }, { passive: false });

  function showTooltip(n, sx, sy) {
    clearEl(tooltip);
    tooltip.appendChild(el("div", { class: "tt-title" }, n.title || n.label));
    tooltip.appendChild(el("div", { class: "tt-meta" }, nodeStatusText(n) + " \u00b7 " + (n.degree || 0) + " links"));
    const bodyText = n.text || n.summary || n.error_sig || n.rel_path || "";
    if (bodyText) tooltip.appendChild(el("div", { class: "tt-body" }, bodyText));
    const tx = clamp(sx + 16, 10, viewW - 295);
    const ty = clamp(sy + 14, 10, viewH - 110);
    tooltip.style.left = tx + "px";
    tooltip.style.top = ty + "px";
    tooltip.classList.add("show");
  }

  function showSpokeTooltip(hub, sx, sy) {
    clearEl(tooltip);
    tooltip.appendChild(el("div", { class: "tt-title" }, hub.title));
    tooltip.appendChild(el("div", { class: "tt-meta" }, hub.empty ? hub.emptyText : (hub.count + " items \u00b7 Click to inspect")));
    const tx = clamp(sx + 16, 10, viewW - 220);
    const ty = clamp(sy + 14, 10, viewH - 80);
    tooltip.style.left = tx + "px";
    tooltip.style.top = ty + "px";
    tooltip.classList.add("show");
  }

  // Selection helpers
  function selectNode(id, focusCam) {
    const n = nodeById.get(id);
    if (!n) return;
    selectedId = id;
    selectedSpokeKey = null;
    if (ledgerOpen) toggleLedger(false);
    renderInspector();
    if (focusCam) {
      const sc = Math.max(cam.scale, 1.05);
      targetCam = { x: -n.x * sc, y: -n.y * sc, scale: sc };
    }
    if (window.innerWidth <= 1024) workspace.classList.add("mobile-panel-open");
    ensureLoop();
  }

  function selectSpoke(key) {
    selectedSpokeKey = key;
    selectedId = null;
    renderInspector();
    if (window.innerWidth <= 1024) workspace.classList.add("mobile-panel-open");
    draw();
  }

  // ========== RIGHT PANEL RENDERER ==========
  function makeMetricCard(label, value, dotColor, subText, subCls, onClick) {
    const card = el("div", { class: "metric-card" + (onClick ? " clickable" : "") });
    if (onClick) card.addEventListener("click", onClick);
    const lbl = el("div", { class: "mc-label" });
    if (dotColor) lbl.appendChild(el("span", { class: "mc-dot", style: "background:" + dotColor }));
    lbl.appendChild(el("span", null, label));
    card.appendChild(lbl);
    const row = el("div", { class: "mc-val-row" });
    row.appendChild(el("span", { class: "mc-val" }, value));
    if (subText) row.appendChild(el("span", { class: "mc-sub " + (subCls || "") }, subText));
    card.appendChild(row);
    return card;
  }

  function makeSegBar(segments) {
    const bar = el("div", { class: "wide-seg-bar" });
    const total = segments.reduce((a, b) => a + b.v, 0);
    if (total <= 0) {
      bar.appendChild(el("span", { style: "width:100%;background:rgba(255,255,255,0.06)" }));
      return bar;
    }
    segments.forEach(s => {
      if (s.v <= 0) return;
      bar.appendChild(el("span", { style: "width:" + ((s.v / total) * 100).toFixed(2) + "%;background:" + s.c }));
    });
    return bar;
  }

  function renderOverview() {
    panelHeading.textContent = "Overview";
    clearEl(panelScroll);

    // 2x3 KPI card grid matching reference screenshot rhythm
    const g1 = el("div", { class: "kpi-grid-2" });
    g1.appendChild(makeMetricCard(
      "Verified Fixes",
      fmtNum(stats.verified || 0),
      COL.verified,
      Number(stats.verified || 0) > 0 ? "Proven" : "None yet",
      Number(stats.verified || 0) > 0 ? "good" : "",
      () => selectSpoke("verified")
    ));
    g1.appendChild(makeMetricCard(
      "Drift Alerts",
      fmtNum(driftTotal),
      COL.amber,
      driftTotal > 0 ? "Review" : "Clean",
      driftTotal > 0 ? "warn" : "good",
      () => selectSpoke("alert")
    ));

    const eff = Number(stats.token_efficiency_pct || 0);
    const savedTok = Math.max(0, Number(stats.token_baseline || 0) - Number(stats.token_actual || 0));
    g1.appendChild(makeMetricCard(
      "Token Saved",
      eff.toFixed(1) + "%",
      null,
      savedTok > 0 ? ("\u2212" + fmtNum(savedTok) + " tok") : "0 tok",
      savedTok > 0 ? "good" : "",
      coreNode ? () => selectNode(coreNode.id, true) : null
    ));
    g1.appendChild(makeMetricCard(
      "Active Rules",
      fmtNum(stats.rules || 0),
      COL.rule,
      Number(stats.rules_total || 0) > Number(stats.rules || 0) ? ("of " + stats.rules_total) : "KTP",
      "",
      () => selectSpoke("rule")
    ));

    g1.appendChild(makeMetricCard(
      "Solutions Vault",
      fmtNum(stats.solutions || 0),
      COL.inferred,
      Number(stats.decisions || 0) > 0 ? (fmtNum(stats.decisions) + " decisions") : "Arsip",
      "",
      () => toggleLedger(true)
    ));
    g1.appendChild(makeMetricCard(
      "Dead-Ends",
      fmtNum(deadTotal),
      COL.dead_end,
      deadTotal > 0 ? "Blocked" : "0 active",
      deadTotal > 0 ? "bad" : "",
      () => selectSpoke("alert")
    ));

    // Full-width KTP Core card
    if (coreNode) {
      const coreCard = el("div", { class: "metric-card full clickable" });
      coreCard.addEventListener("click", () => selectNode(coreNode.id, true));
      const headRow = el("div", { class: "mc-val-row" });
      headRow.appendChild(el("div", { class: "mc-label" }, "KTP Core \u00b7 v" + (coreNode.versi_ktp || 0)));
      headRow.appendChild(el("span", { class: "mc-sub" }, fmtNum(coreNode.jumlah_token || 0) + " tok"));
      coreCard.appendChild(headRow);
      coreCard.appendChild(el("div", { class: "mc-excerpt" }, coreNode.summary || DATA.project));
      g1.appendChild(coreCard);
    }
    panelScroll.appendChild(g1);

    // Health Breakdown section (mirrors "Severity Breakdown")
    const healthSec = el("div", { class: "section-block" });
    healthSec.appendChild(el("div", { class: "section-title" }, "Health Breakdown"));
    healthSec.appendChild(makeSegBar([
      { v: Number(stats.verified || 0), c: COL.verified },
      { v: Number(stats.decisions || 0), c: COL.decision },
      { v: Number(stats.inferred || 0), c: COL.inferred },
      { v: driftTotal, c: COL.amber },
      { v: deadTotal, c: COL.dead_end }
    ]));
    const hg = el("div", { class: "kpi-grid-2" });
    hg.appendChild(makeMetricCard("Dead-Ends", fmtNum(deadTotal) + " active", COL.dead_end, null, null, () => selectSpoke("alert")));
    hg.appendChild(makeMetricCard("Drift / Stale", fmtNum(driftTotal) + " flagged", COL.amber, null, null, () => selectSpoke("alert")));
    hg.appendChild(makeMetricCard("Decisions", fmtNum(stats.decisions || 0) + " permanent", COL.decision, null, null, () => selectSpoke("decision")));
    hg.appendChild(makeMetricCard("Inferred Notes", fmtNum(stats.inferred || 0) + " unverified", COL.inferred, null, null, () => selectSpoke("inferred")));
    healthSec.appendChild(hg);
    panelScroll.appendChild(healthSec);

    // Category Breakdown section (mirrors "Category Breakdown")
    const catSec = el("div", { class: "section-block" });
    catSec.appendChild(el("div", { class: "section-title" }, "Category Breakdown"));
    catSec.appendChild(makeSegBar([
      { v: Number(stats.files || 0), c: COL.file },
      { v: Number(stats.total_edges || 0), c: COL.rule },
      { v: Number(stats.solutions || 0), c: COL.verified }
    ]));
    const cg = el("div", { class: "kpi-grid-2" });
    cg.appendChild(makeMetricCard("Code Modules", fmtNum(stats.files || 0) + " files", COL.file, null, null, () => selectSpoke("file")));
    cg.appendChild(makeMetricCard("Graph Links", fmtNum(stats.total_edges || 0) + " edges", COL.rule, null, null, () => toggleLedger(true)));

    const stackCard = el("div", { class: "metric-card full" });
    stackCard.appendChild(el("div", { class: "mc-label" }, "Tech Stack"));
    const stackWrap = el("div", { class: "stack-pills" });
    const stackArr = (coreNode && Array.isArray(coreNode.stack)) ? coreNode.stack : [];
    if (stackArr.length === 0) {
      stackWrap.appendChild(el("span", { class: "mc-sub" }, "No stack metadata recorded"));
    } else {
      stackArr.slice(0, 10).forEach(st => stackWrap.appendChild(el("span", { class: "tag-pill" }, st)));
    }
    stackCard.appendChild(stackWrap);
    cg.appendChild(stackCard);
    catSec.appendChild(cg);
    panelScroll.appendChild(catSec);
  }

  function renderSpokeInspector(hub) {
    panelHeading.textContent = hub.title;
    clearEl(panelScroll);

    const backRow = el("div", { class: "insp-back-row" });
    const backBtn = el("button", { class: "btn-ghost" }, "\u2190 Overview");
    backBtn.addEventListener("click", () => { selectedSpokeKey = null; renderInspector(); draw(); });
    backRow.appendChild(backBtn);
    backRow.appendChild(el("span", { class: "mc-sub" }, hub.count + " items"));
    panelScroll.appendChild(backRow);

    if (hub.empty) {
      const box = el("div", { class: "content-box" });
      box.appendChild(el("div", { class: "cb-head" }, hub.title));
      box.appendChild(el("div", { class: "cb-text" }, hub.key === "verified"
        ? "No VERIFIED solutions yet. Call nilai_solusi(..., berhasil=True) when a fix works to promote an INFERRED memory into VERIFIED."
        : hub.key === "alert"
        ? "All clear! No drift flags, stale notes, or active dead-ends detected."
        : "No items in this category yet."));
      panelScroll.appendChild(box);
      return;
    }

    const list = el("div", { class: "conn-list" });
    hub.members.forEach(m => {
      const btn = el("button", { class: "conn-item" });
      btn.addEventListener("click", () => selectNode(m.id, true));
      const left = el("div", { class: "conn-left" });
      left.appendChild(el("span", { class: "conn-dot", style: "background:" + m.color }));
      left.appendChild(el("span", { class: "conn-name" }, m.label || m.title));
      btn.appendChild(left);
      btn.appendChild(el("span", { class: "conn-kind" }, nodeStatusText(m)));
      list.appendChild(btn);
    });
    panelScroll.appendChild(list);
  }

  function addMeter(parent, label, valueText, pct, color) {
    const row = el("div", { class: "meter-row" });
    const head = el("div", { class: "meter-head" });
    head.appendChild(el("span", null, label));
    head.appendChild(el("strong", null, valueText));
    row.appendChild(head);
    const track = el("div", { class: "meter-track" });
    track.appendChild(el("div", { class: "meter-fill", style: "width:" + clamp(pct, 0, 100).toFixed(1) + "%;background:" + color }));
    row.appendChild(track);
    parent.appendChild(row);
  }

  function renderNodeInspector(n) {
    panelHeading.textContent = "Node Inspector";
    clearEl(panelScroll);

    const backRow = el("div", { class: "insp-back-row" });
    const backBtn = el("button", { class: "btn-ghost" }, "\u2190 Overview");
    backBtn.addEventListener("click", () => { selectedId = null; renderInspector(); draw(); });
    backRow.appendChild(backBtn);

    const copyBtn = el("button", { class: "btn-ghost" }, "Copy");
    copyBtn.addEventListener("click", () => {
      const txt = n.text || n.summary || n.rel_path || n.error_sig || n.title || n.label;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(String(txt)).then(() => {
          copyBtn.textContent = "Copied";
          setTimeout(() => { copyBtn.textContent = "Copy"; }, 1200);
        }).catch(() => {});
      }
    });
    backRow.appendChild(copyBtn);
    panelScroll.appendChild(backRow);

    panelScroll.appendChild(el("div", { class: "insp-title" }, n.title || n.label));

    const bRow = el("div", { class: "badge-row" });
    const stText = nodeStatusText(n);
    const isDecNode = n.type === "solution" && (n.entry_type === "DECISION" || n.status === "decision" || n.provenance === "DECISION");
    const bCls = n.type === "dead_end" ? "dead_end" : (n.has_drift || n.drift_notice ? "drift" : (n.is_stale ? "stale" : (n.type === "solution" ? (isDecNode ? "decision" : (n.provenance === "VERIFIED" ? "verified" : "inferred")) : n.type)));
    bRow.appendChild(el("span", { class: "badge " + bCls }, stText));
    bRow.appendChild(el("span", { class: "badge", style: "background:rgba(255,255,255,0.05);color:#b4bab4;border-color:rgba(255,255,255,0.1)" }, (n.degree || 0) + " links"));
    panelScroll.appendChild(bRow);

    // Hop scope buttons
    const hopBar = el("div", { class: "hop-bar" });
    [["all", "All"], ["1", "1-Hop"], ["2", "2-Hop"], ["fit", "Focus"]].forEach(([mode, lbl]) => {
      const hb = el("button", { class: "hop-btn" + (hopMode === mode ? " active" : "") }, lbl);
      hb.addEventListener("click", () => {
        if (mode === "fit") {
          const sc = Math.max(cam.scale, 1.15);
          targetCam = { x: -n.x * sc, y: -n.y * sc, scale: sc };
          ensureLoop();
          return;
        }
        hopMode = mode;
        renderInspector();
        draw();
      });
      hopBar.appendChild(hb);
    });
    panelScroll.appendChild(hopBar);

    // Type-specific meters & details
    if (n.type === "solution") {
      if (!isDecNode) {
        const mCard = el("div", { class: "meter-card" });
        const conf = Number(n.confidence || 0);
        const sal = Number(n.salience || 1);
        const stab = Number(n.stability || 0);
        addMeter(mCard, "Confidence", (conf * 100).toFixed(0) + "%", conf * 100, n.provenance === "VERIFIED" ? COL.verified : COL.inferred);
        addMeter(mCard, "Salience", sal.toFixed(2) + "x", clamp((sal / 2.0) * 100, 10, 100), COL.amber);
        addMeter(mCard, "Ebbinghaus Stability", stab.toFixed(1) + "x", clamp((stab / 4.0) * 100, 10, 100), COL.sky);
        const hm = el("div", { class: "meter-head" });
        hm.appendChild(el("span", null, "Usage Feedback"));
        hm.appendChild(el("strong", null, (n.hit_count || 0) + " hits \u00b7 " + (n.miss_count || 0) + " misses"));
        mCard.appendChild(hm);
        panelScroll.appendChild(mCard);
      }

      const cBox = el("div", { class: "content-box" });
      cBox.appendChild(el("div", { class: "cb-head" }, isDecNode ? "Architectural Decision (Exempt from Decay)" : (n.provenance === "VERIFIED" ? "Verified Solution" : "Inferred Solution (Unverified)")));
      cBox.appendChild(el("div", { class: "cb-text" }, n.text || ""));
      if (n.eval_note) {
        cBox.appendChild(el("div", { class: "cb-head", style: "margin-top:6px;" }, "Evaluation Note"));
        cBox.appendChild(el("div", { class: "cb-text", style: "color:#fcd34d;" }, n.eval_note));
      }
      panelScroll.appendChild(cBox);

      if (Array.isArray(n.tags) && n.tags.length > 0) {
        const tw = el("div", { class: "stack-pills" });
        n.tags.forEach(tg => {
          const tp = el("span", { class: "tag-pill click" }, tg);
          tp.addEventListener("click", () => { openSpotlight(tg); });
          tw.appendChild(tp);
        });
        panelScroll.appendChild(tw);
      }
    } else if (n.type === "file") {
      const mCard = el("div", { class: "meter-card" });
      addMeter(mCard, "PageRank", Number(n.pagerank || 0).toFixed(4), clamp(Number(n.pagerank || 0) * 500, 4, 100), COL.file);
      const degRow = el("div", { class: "meter-head" });
      degRow.appendChild(el("span", null, "Imports / Imported By"));
      degRow.appendChild(el("strong", null, (n.out_degree || 0) + " out \u00b7 " + (n.in_degree || 0) + " in"));
      mCard.appendChild(degRow);
      panelScroll.appendChild(mCard);

      const cBox = el("div", { class: "content-box" });
      cBox.appendChild(el("div", { class: "cb-head" }, "Relative Path"));
      cBox.appendChild(el("div", { class: "cb-mono" }, n.rel_path || n.title));
      panelScroll.appendChild(cBox);
    } else if (n.type === "dead_end") {
      const cBox = el("div", { class: "content-box" });
      cBox.appendChild(el("div", { class: "cb-head" }, "Error Signature"));
      cBox.appendChild(el("div", { class: "cb-mono", style: "color:#f9a8d4;" }, n.error_sig || ""));
      if (n.approach) {
        cBox.appendChild(el("div", { class: "cb-head", style: "margin-top:6px;" }, "Failed Approach"));
        cBox.appendChild(el("div", { class: "cb-text" }, n.approach));
      }
      if (n.reason) {
        cBox.appendChild(el("div", { class: "cb-head", style: "margin-top:6px;" }, "Why Blocked"));
        cBox.appendChild(el("div", { class: "cb-text" }, n.reason));
      }
      if (n.git_branch || n.target_path) {
        cBox.appendChild(el("div", { class: "cb-head", style: "margin-top:6px;" }, "Context"));
        cBox.appendChild(el("div", { class: "cb-mono" }, (n.git_branch ? "branch=" + n.git_branch + " " : "") + (n.target_path ? "file=" + n.target_path : "")));
      }
      panelScroll.appendChild(cBox);
    } else if (n.type === "rule") {
      const cBox = el("div", { class: "content-box" });
      cBox.appendChild(el("div", { class: "cb-head" }, "Architecture Rule"));
      cBox.appendChild(el("div", { class: "cb-text" }, n.text || ""));
      panelScroll.appendChild(cBox);
    } else if (n.type === "core") {
      const mCard = el("div", { class: "meter-card" });
      const eff = Number(stats.token_efficiency_pct || 0);
      addMeter(mCard, "Token Efficiency", eff.toFixed(1) + "%", eff, COL.emerald);
      const vr = el("div", { class: "meter-head" });
      vr.appendChild(el("span", null, "KTP Version / Size"));
      vr.appendChild(el("strong", null, "v" + (n.versi_ktp || 0) + " \u00b7 " + fmtNum(n.jumlah_token || 0) + " tok"));
      mCard.appendChild(vr);
      panelScroll.appendChild(mCard);

      const cBox = el("div", { class: "content-box" });
      cBox.appendChild(el("div", { class: "cb-head" }, "Identity Summary"));
      cBox.appendChild(el("div", { class: "cb-text" }, n.summary || ""));
      if (n.drift_notice) {
        cBox.appendChild(el("div", { class: "cb-head", style: "margin-top:6px;color:#fcd34d;" }, "Drift Notice"));
        cBox.appendChild(el("div", { class: "cb-text", style: "color:#fcd34d;" }, n.drift_notice));
      }
      panelScroll.appendChild(cBox);
    }

    // Connections
    const neighbors = adj.get(n.id) || [];
    const sec = el("div", { class: "section-block" });
    sec.appendChild(el("div", { class: "section-title" }, "Connections (" + neighbors.length + ")"));
    if (neighbors.length === 0) {
      sec.appendChild(el("div", { class: "mc-sub" }, "No linked nodes."));
    } else {
      const list = el("div", { class: "conn-list" });
      neighbors.slice(0, 24).forEach(nb => {
        const peer = nodeById.get(nb.peer);
        if (!peer) return;
        const btn = el("button", { class: "conn-item" });
        btn.addEventListener("click", () => selectNode(peer.id, true));
        const left = el("div", { class: "conn-left" });
        left.appendChild(el("span", { class: "conn-dot", style: "background:" + peer.color }));
        left.appendChild(el("span", { class: "conn-name" }, peer.label || peer.title));
        btn.appendChild(left);
        const relLbl = nb.edge.kind === "SUPERSEDED" ? (nb.dir === "out" ? "replaces" : "replaced by") : (nb.edge.label || nb.edge.kind);
        btn.appendChild(el("span", { class: "conn-kind" }, relLbl));
        list.appendChild(btn);
      });
      sec.appendChild(list);
    }
    panelScroll.appendChild(sec);
  }

  function renderInspector() {
    if (selectedId && nodeById.has(selectedId)) {
      renderNodeInspector(nodeById.get(selectedId));
    } else if (selectedSpokeKey && spokeByKey.has(selectedSpokeKey)) {
      renderSpokeInspector(spokeByKey.get(selectedSpokeKey));
    } else {
      renderOverview();
    }
  }

  // ========== LEDGER TABLE ==========
  function renderLedger() {
    clearEl(ledgerBody);
    const q = ledgerSearch.value.trim().toLowerCase();
    const list = nodes.filter(n => {
      if (ledgerFilter !== "all" && n.group !== ledgerFilter) return false;
      if (!q) return true;
      const hay = [n.label, n.title, n.text, n.summary, n.rel_path, n.error_sig, (n.tags || []).join(" ")].join(" ").toLowerCase();
      return hay.includes(q);
    });
    list.sort((a, b) => {
      let va = "", vb = "";
      if (ledgerSort.key === "score") {
        va = a.type === "solution" ? Number(a.confidence || 0) : Number(a.pagerank || 0);
        vb = b.type === "solution" ? Number(b.confidence || 0) : Number(b.pagerank || 0);
        return ledgerSort.asc ? va - vb : vb - va;
      }
      if (ledgerSort.key === "degree") {
        return ledgerSort.asc ? (a.degree || 0) - (b.degree || 0) : (b.degree || 0) - (a.degree || 0);
      }
      va = String(a[ledgerSort.key] || "");
      vb = String(b[ledgerSort.key] || "");
      return ledgerSort.asc ? va.localeCompare(vb) : vb.localeCompare(va);
    });
    list.forEach(n => {
      const tr = el("tr", { class: n.id === selectedId ? "selected" : "" });
      tr.addEventListener("click", () => {
        selectedId = n.id;
        if (window.innerWidth <= 1024) workspace.classList.add("mobile-panel-open");
        renderInspector();
        renderLedger();
      });
      const tdType = el("td");
      tdType.appendChild(el("span", { style: "display:inline-flex;align-items:center;gap:6px;" }));
      tdType.firstChild.appendChild(el("span", { class: "conn-dot", style: "background:" + n.color }));
      tdType.firstChild.appendChild(el("span", null, n.type));
      tr.appendChild(tdType);
      tr.appendChild(el("td", { style: "color:#f2f4f2;font-weight:500;" }, n.label || n.title));
      const tdSt = el("td");
      const isDecRow = n.type === "solution" && (n.entry_type === "DECISION" || n.status === "decision" || n.provenance === "DECISION");
      const rowBadgeCls = n.type === "dead_end" ? "dead_end" : (n.has_drift ? "drift" : (n.is_stale ? "stale" : (n.type === "solution" ? (isDecRow ? "decision" : (n.provenance === "VERIFIED" ? "verified" : "inferred")) : n.type)));
      tdSt.appendChild(el("span", { class: "badge " + rowBadgeCls }, nodeStatusText(n)));
      tr.appendChild(tdSt);
      const scText = n.type === "solution" ? (isDecRow ? "DECISION" : (Math.round((n.confidence || 0) * 100) + "%")) : (n.type === "file" ? Number(n.pagerank || 0).toFixed(4) : "\u2014");
      tr.appendChild(el("td", { style: "font-variant-numeric:tabular-nums;" }, scText));
      tr.appendChild(el("td", { style: "font-variant-numeric:tabular-nums;" }, String(n.degree || 0)));
      const sum = shortLabel(n.text || n.summary || n.error_sig || n.rel_path || "", 72);
      tr.appendChild(el("td", { style: "color:#8a928a;" }, sum));
      ledgerBody.appendChild(tr);
    });
  }

  function toggleLedger(open) {
    ledgerOpen = open;
    ledgerView.classList.toggle("show", ledgerOpen);
    document.getElementById("segMap").classList.toggle("active", !ledgerOpen);
    document.getElementById("segMap").setAttribute("aria-selected", String(!ledgerOpen));
    document.getElementById("segLedger").classList.toggle("active", ledgerOpen);
    document.getElementById("segLedger").setAttribute("aria-selected", String(ledgerOpen));
    document.getElementById("btnLedger").classList.toggle("active", ledgerOpen);
    document.getElementById("btnRadial").classList.toggle("active", !ledgerOpen && layout === "radial");
    document.getElementById("btnCluster").classList.toggle("active", !ledgerOpen && layout === "cluster");
    document.getElementById("btnLayers").classList.toggle("active", !ledgerOpen && layout === "layers");
    if (ledgerOpen) renderLedger();
    else draw();
  }

  // Spotlight search
  let spotIdx = 0;
  let spotList = [];

  function openSpotlight(prefill) {
    searchModal.classList.add("show");
    spotInput.value = prefill || "";
    spotIdx = 0;
    renderSpotlight();
    setTimeout(() => spotInput.focus(), 10);
  }

  function closeSpotlight() {
    searchModal.classList.remove("show");
  }

  function renderSpotlight() {
    clearEl(spotResults);
    const q = spotInput.value.trim().toLowerCase();
    spotList = nodes.filter(n => {
      if (!q) return true;
      return [n.label, n.title, n.text, n.summary, n.rel_path, n.error_sig, (n.tags || []).join(" ")].join(" ").toLowerCase().includes(q);
    }).slice(0, 14);
    if (spotList.length === 0) {
      spotResults.appendChild(el("div", { class: "spot-empty" }, "No matching memories or modules."));
      return;
    }
    spotList.forEach((n, i) => {
      const btn = el("button", { class: "spot-item" + (i === spotIdx ? " active" : "") });
      btn.addEventListener("click", () => { closeSpotlight(); selectNode(n.id, true); });
      const left = el("div", { class: "conn-left" });
      left.appendChild(el("span", { class: "conn-dot", style: "background:" + n.color }));
      left.appendChild(el("span", { class: "conn-name" }, n.title || n.label));
      btn.appendChild(left);
      btn.appendChild(el("span", { class: "conn-kind" }, nodeStatusText(n)));
      spotResults.appendChild(btn);
    });
  }

  // Wire UI controls
  document.getElementById("segMap").addEventListener("click", () => toggleLedger(false));
  document.getElementById("segLedger").addEventListener("click", () => toggleLedger(true));
  document.getElementById("btnRadial").addEventListener("click", () => { toggleLedger(false); setLayout("radial"); });
  document.getElementById("btnCluster").addEventListener("click", () => { toggleLedger(false); setLayout("cluster"); });
  document.getElementById("btnLayers").addEventListener("click", () => { toggleLedger(false); setLayout("layers"); });
  document.getElementById("btnLedger").addEventListener("click", () => toggleLedger(!ledgerOpen));
  document.getElementById("btnSearchRail").addEventListener("click", () => openSpotlight(""));
  document.getElementById("topSearchBtn").addEventListener("click", () => openSpotlight(""));
  document.getElementById("btnLabels").addEventListener("click", e => {
    showLabels = !showLabels;
    e.currentTarget.classList.toggle("toggle-on", showLabels);
    draw();
  });
  document.getElementById("btnMinimap").addEventListener("click", e => {
    showMinimap = !showMinimap;
    e.currentTarget.classList.toggle("toggle-on", showMinimap);
    miniWrap.classList.toggle("show", showMinimap);
    draw();
  });
  document.getElementById("btnFit").addEventListener("click", () => fitToView(true, false));
  document.getElementById("btnPhysics").addEventListener("click", e => {
    physicsPaused = !physicsPaused;
    e.currentTarget.classList.toggle("toggle-on", physicsPaused);
    if (!physicsPaused && layout === "cluster") { ticksLeft = Math.max(ticksLeft, 60); ensureLoop(); }
  });
  document.getElementById("btnReset").addEventListener("click", () => {
    activeGroups = new Set(["core", "verified", "inferred", "file", "rule", "alert"]);
    document.querySelectorAll(".leg-item").forEach(b => b.classList.remove("off"));
    selectedId = null;
    selectedSpokeKey = null;
    hopMode = "all";
    renderInspector();
    fitToView(true, false);
  });
  document.getElementById("btnPanelToggle").addEventListener("click", e => {
    if (window.innerWidth <= 1024) {
      workspace.classList.toggle("mobile-panel-open");
    } else {
      const collapsed = workspace.classList.toggle("panel-collapsed");
      e.currentTarget.classList.toggle("toggle-on", !collapsed);
      setTimeout(resize, 20);
    }
  });
  document.getElementById("btnHelp").addEventListener("click", () => helpModal.classList.add("show"));
  document.getElementById("closeHelpBtn").addEventListener("click", () => helpModal.classList.remove("show"));
  helpModal.addEventListener("click", e => { if (e.target === helpModal) helpModal.classList.remove("show"); });
  searchModal.addEventListener("click", e => { if (e.target === searchModal) closeSpotlight(); });
  document.getElementById("projBtn").addEventListener("click", () => {
    toggleLedger(false);
    if (coreNode) selectNode(coreNode.id, false);
    fitToView(true, false);
  });
  document.getElementById("driftPill").addEventListener("click", () => { toggleLedger(false); selectSpoke("alert"); });
  document.getElementById("deadPill").addEventListener("click", () => { toggleLedger(false); selectSpoke("alert"); });

  document.getElementById("zoomInBtn").addEventListener("click", () => {
    cam.scale = clamp(cam.scale * 1.18, 0.25, 3.0);
    targetCam = null;
    updateZoomReadout();
    draw();
  });
  document.getElementById("zoomOutBtn").addEventListener("click", () => {
    cam.scale = clamp(cam.scale * 0.85, 0.25, 3.0);
    targetCam = null;
    updateZoomReadout();
    draw();
  });

  document.querySelectorAll(".leg-item").forEach(btn => {
    btn.addEventListener("click", () => {
      const g = btn.getAttribute("data-group");
      if (activeGroups.has(g)) {
        activeGroups.delete(g);
        btn.classList.add("off");
      } else {
        activeGroups.add(g);
        btn.classList.remove("off");
      }
      draw();
    });
  });

  ledgerSearch.addEventListener("input", renderLedger);
  document.querySelectorAll("#ledgerFilters .chip-btn").forEach(btn => {
    btn.addEventListener("click", () => {
      ledgerFilter = btn.getAttribute("data-lt");
      document.querySelectorAll("#ledgerFilters .chip-btn").forEach(b => b.classList.toggle("active", b === btn));
      renderLedger();
    });
  });
  document.querySelectorAll(".ledger-table th[data-sort]").forEach(th => {
    th.addEventListener("click", () => {
      const key = th.getAttribute("data-sort");
      if (ledgerSort.key === key) ledgerSort.asc = !ledgerSort.asc;
      else ledgerSort = { key, asc: true };
      renderLedger();
    });
  });

  spotInput.addEventListener("input", () => { spotIdx = 0; renderSpotlight(); });
  spotInput.addEventListener("keydown", e => {
    if (e.key === "ArrowDown") { e.preventDefault(); spotIdx = Math.min(spotList.length - 1, spotIdx + 1); renderSpotlight(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); spotIdx = Math.max(0, spotIdx - 1); renderSpotlight(); }
    else if (e.key === "Enter" && spotList[spotIdx]) { e.preventDefault(); closeSpotlight(); selectNode(spotList[spotIdx].id, true); }
  });

  window.addEventListener("keydown", e => {
    const tag = document.activeElement && document.activeElement.tagName;
    const typing = tag === "INPUT" || tag === "TEXTAREA";
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      openSpotlight("");
      return;
    }
    if (e.key === "Escape") {
      if (searchModal.classList.contains("show")) closeSpotlight();
      else if (helpModal.classList.contains("show")) helpModal.classList.remove("show");
      else if (selectedId || selectedSpokeKey) { selectedId = null; selectedSpokeKey = null; renderInspector(); draw(); }
      return;
    }
    if (typing) return;
    const k = e.key.toLowerCase();
    if (k === "/") { e.preventDefault(); openSpotlight(""); }
    else if (k === "1") { toggleLedger(false); setLayout("radial"); }
    else if (k === "2") { toggleLedger(false); setLayout("cluster"); }
    else if (k === "3") { toggleLedger(false); setLayout("layers"); }
    else if (k === "t") toggleLedger(!ledgerOpen);
    else if (k === "f") fitToView(true, false);
    else if (k === "l") document.getElementById("btnLabels").click();
    else if (k === "m") document.getElementById("btnMinimap").click();
    else if (k === "i") document.getElementById("btnPanelToggle").click();
    else if (k === "r") document.getElementById("btnReset").click();
    else if (k === " ") { e.preventDefault(); document.getElementById("btnPhysics").click(); }
    else if (e.key === "?") helpModal.classList.add("show");
  });

  window.addEventListener("resize", resize);

  // Boot directly into Radial Command Center
  computeRadialLayout();
  nodes.forEach(n => { n.x = n.tx; n.y = n.ty; });
  renderInspector();
  resize();
  ensureLoop();
})();
</script>
</body>
</html>
"""
    return re.sub(
        r"__KARJIMUT_(PROJECT|PAYLOAD)__",
        lambda m: proj_safe if m.group(1) == "PROJECT" else payload_js,
        html,
    )


def ekspor_peta_memori(
    *,
    db_path: str | Path | None = None,
    kode_proyek: str | None = None,
    workspace: str | Path | None = None,
    out_path: str | Path | None = None,
    as_json: bool = False,
) -> dict[str, Any]:
    """Menghasilkan file peta memori (`memory_map.html` atau `.json`) dari DB secara read-only."""
    data = kumpulkan_data_peta_memori(db_path=db_path, kode_proyek=kode_proyek, workspace=workspace)
    ws_base = Path(workspace).resolve() if workspace else Path.cwd().resolve()
    if out_path is not None and str(out_path).strip():
        target = Path(str(out_path).strip()).expanduser().resolve()
    else:
        ext = "json" if as_json else "html"
        target = ws_base / ".karjimut" / f"memory_map.{ext}"
    if target.exists() and target.is_dir():
        raise ValueError(f"Path output mengarah ke direktori, bukan file: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if as_json:
        target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        target.write_text(render_html_peta_memori(data), encoding="utf-8")
    return {
        "output_path": str(target),
        "project": data["project"],
        "stats": data["stats"],
        "sidecar_available": data["sidecar_available"],
    }


def main(argv: list[str] | None = None) -> int:
    """CLI handler untuk `karjimut map`."""
    parser = argparse.ArgumentParser(
        prog="karjimut map",
        description="Ekspor peta memori interaktif Karjimut (100% read-only & offline).",
    )
    parser.add_argument("--project", "-p", type=str, default=None, help="Kode proyek (default: deteksi dari workspace)")
    parser.add_argument("--workspace", "-w", type=str, default=None, help="Path folder workspace (default: direktori saat ini)")
    parser.add_argument("--db", type=str, default=None, help="Path eksplisit database Karjimut (opsional)")
    parser.add_argument("--out", "-o", type=str, default=None, help="Path file output HTML/JSON (default: <workspace>/.karjimut/memory_map.html)")
    parser.add_argument("--json", action="store_true", help="Ekspor data graf mentah dalam format JSON")
    parser.add_argument("--open", action="store_true", help="Buka hasil HTML langsung di browser default")
    args = parser.parse_args(argv)

    try:
        res = ekspor_peta_memori(
            db_path=args.db,
            kode_proyek=args.project,
            workspace=args.workspace,
            out_path=args.out,
            as_json=args.json,
        )
    except (FileNotFoundError, ValueError, OSError, sqlite3.Error) as exc:
        print(f"[Karjimut Map] Gagal membuat peta memori: {exc}")
        return 1

    st = res["stats"]
    print(f"[Karjimut Map] Proyek '{res['project']}' berhasil diekspor (read-only):")
    print(
        f"  Nodes: {st['total_nodes']} (Solusi: {st['solutions']} | Verified: {st['verified']} | "
        f"Inferred: {st['inferred']} | Drift/Stale: {st['drift']}/{st['stale']} | "
        f"Dead-Ends: {st['dead_ends']} | Files: {st['files']}) | Edges: {st['total_edges']}"
    )
    print(f"  Output: {res['output_path']}")
    if args.open and not args.json:
        try:
            webbrowser.open(Path(res["output_path"]).resolve().as_uri())
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
