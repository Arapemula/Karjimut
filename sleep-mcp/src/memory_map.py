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
import sqlite3
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .archive_manager import (
    _path_workspace_diizinkan,
    hitung_stabilitas_ebbinghaus,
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


def _resolve_file_match(
    fref: str,
    known_files_lower: dict[str, str],
    by_basename: dict[str, list[str]],
) -> str:
    """Mencocokkan referensi file dari teks memori ke path kanonik bila tersedia."""
    norm = str(fref or "").replace("\\", "/").lstrip("./")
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

    def add_edge(src: str, dst: str, kind: str, label: str = "", weight: float = 1.0) -> None:
        if src == dst or src not in node_ids or dst not in node_ids:
            return
        key = (src, dst, kind)
        if key in edge_keys:
            return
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
            rows_raw = conn.execute(
                f"""
                SELECT id, tag_masalah, solusi_paten,
                       COALESCE(confidence, 0.7) AS confidence,
                       COALESCE(hit_count, 0) AS hit_count,
                       COALESCE(miss_count, 0) AS miss_count,
                       COALESCE(is_stale, 0) AS is_stale,
                       {cat_sel}, {prov_sel}, {sal_sel},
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
            t_base = t_akt = t_sleep_base = 0
            for mr in m_rows:
                ja = str(mr["jenis_aktivitas"])
                if ja in ("TOOL_READ_KTP", "TOOL_WRITE_LOG", "TOOL_SEARCH_SOLUSI"):
                    t_base += int(mr["mentah"])
                    t_akt += int(mr["aktual"])
                elif ja == "SLEEP_CONSOLIDATION":
                    t_sleep_base += int(mr["mentah"])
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
                        rel = str(fr["rel_path"]).replace("\\", "/").lstrip("./")
                        sidecar_files[rel] = {
                            "rel_path": rel,
                            "pagerank": round(float(fr["pagerank"] or 0.0), 4),
                            "in_degree": int(fr["in_degree"] or 0),
                            "out_degree": int(fr["out_degree"] or 0),
                        }
                elif _table_exists(sconn, "files"):
                    for fr in sconn.execute("SELECT rel_path FROM files LIMIT 200").fetchall():
                        rel = str(fr["rel_path"]).replace("\\", "/").lstrip("./")
                        sidecar_files[rel] = {"rel_path": rel, "pagerank": 0.0, "in_degree": 0, "out_degree": 0}

                if _table_exists(sconn, "edges"):
                    for er in sconn.execute(
                        "SELECT source_path, target_path, edge_type FROM edges LIMIT 300"
                    ).fetchall():
                        s_p = str(er["source_path"]).replace("\\", "/").lstrip("./")
                        t_p = str(er["target_path"]).replace("\\", "/").lstrip("./")
                        sidecar_edges.append((s_p, t_p, str(er["edge_type"] or "IMPORTS").upper(), 1.0))

                if _table_exists(sconn, "co_changes"):
                    for cr in sconn.execute(
                        "SELECT file_a, file_b, weight FROM co_changes WHERE weight >= 0.4 ORDER BY weight DESC LIMIT 100"
                    ).fetchall():
                        fa = str(cr["file_a"]).replace("\\", "/").lstrip("./")
                        fb = str(cr["file_b"]).replace("\\", "/").lstrip("./")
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
    count_drift = 0
    count_stale = 0
    count_drift_or_stale = 0
    sol_tags_map: dict[str, set[str]] = {}

    for r in solusi_rows:
        sid = int(r["id"])
        nid = f"sol:{sid}"
        conf = round(float(r["confidence"]), 2)
        hits = int(r["hit_count"])
        misses = int(r["miss_count"])
        stale = int(r["is_stale"]) == 1
        cat_ev = str(r["catatan_evaluasi"] or "")
        has_drift = "[AST_DRIFT]" in cat_ev
        prov = normalisasi_provenance(r.get("provenance"), hits)
        sal = normalisasi_salience(r.get("salience"))
        stab = hitung_stabilitas_ebbinghaus(hits, sal)

        if prov == "VERIFIED":
            count_verified += 1
        else:
            count_inferred += 1
        if has_drift:
            count_drift += 1
        if stale:
            count_stale += 1
        if has_drift or stale:
            count_drift_or_stale += 1

        if has_drift:
            status = "drift"
        elif stale:
            status = "stale"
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
                "status": status,
                "provenance": prov,
                "label": f"#{sid} {first_tag}",
                "title": f"Solusi #{sid}",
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
        tp = str(de.get("target_path") or "").replace("\\", "/").lstrip("./")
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

    code_edges_added = 0
    for s_p, t_p, etype, w in sidecar_edges:
        if code_edges_added >= _MAX_CODE_EDGES:
            break
        sf = f"file:{s_p}"
        tf = f"file:{t_p}"
        if sf in node_ids and tf in node_ids:
            add_edge(sf, tf, etype, etype.lower().replace("_", " "), w)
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
    """Menghasilkan 1 berkas HTML interaktif mandiri (0 CDN, 100% offline, XSS-safe)."""
    payload_js = _safe_json_for_script(graph_data)
    proj_safe = (
        str(graph_data.get("project") or "karjimut")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Karjimut Memory Map — {proj_safe}</title>
<style>
  :root {{
    --bg0: #050813;
    --bg1: #0b1330;
    --panel: rgba(11, 18, 42, 0.92);
    --card: rgba(15, 25, 58, 0.85);
    --border: rgba(148, 163, 184, 0.18);
    --text: #f1f5f9;
    --muted: #94a3b8;
    --indigo: #6798ff;
    --violet: #a78bfa;
    --cyan: #22d3ee;
    --green: #34d399;
    --amber: #fbbf24;
    --red: #f87171;
  }}
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0; height: 100%; overflow: hidden;
    background: radial-gradient(circle at 30% 10%, #16225a 0%, var(--bg1) 42%, var(--bg0) 100%);
    color: var(--text);
    font-family: 'Segoe UI', system-ui, -apple-system, sans-serif;
  }}
  .app {{ display: flex; flex-direction: column; height: 100vh; }}
  header {{
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; padding: 12px 18px;
    background: var(--panel); border-bottom: 1px solid var(--border);
    backdrop-filter: blur(8px); z-index: 10;
  }}
  .brand {{ display: flex; align-items: center; gap: 10px; }}
  .brand-title {{
    font-weight: 800; font-size: 17px; letter-spacing: -0.3px;
    background: linear-gradient(90deg, #9fc0ff, #c4adff, #6ff3dc);
    -webkit-background-clip: text; color: transparent;
  }}
  .proj-pill {{
    padding: 3px 10px; border-radius: 999px; font-size: 12px; font-weight: 700;
    background: rgba(103, 152, 255, 0.14); border: 1px solid rgba(103, 152, 255, 0.4);
    color: #c7dbff;
  }}
  .controls {{ display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }}
  .btn {{
    border: 1px solid var(--border); background: var(--card); color: var(--muted);
    padding: 5px 10px; border-radius: 999px; font-size: 12px; font-weight: 600;
    cursor: pointer; transition: 0.15s ease;
  }}
  .btn:hover {{ color: var(--text); border-color: rgba(148, 163, 184, 0.45); }}
  .btn.active {{ color: #050813; background: var(--indigo); border-color: var(--indigo); }}
  .search {{
    background: #070d22; border: 1px solid var(--border); color: var(--text);
    padding: 6px 12px; border-radius: 999px; font-size: 12px; width: 190px; outline: none;
  }}
  .search:focus {{ border-color: var(--cyan); }}
  .workspace {{ flex: 1; display: flex; position: relative; min-height: 0; }}
  .stage {{ flex: 1; position: relative; min-width: 0; }}
  canvas {{ width: 100%; height: 100%; display: block; cursor: grab; }}
  canvas:active {{ cursor: grabbing; }}
  .stats-bar {{
    position: absolute; left: 14px; bottom: 14px; display: flex; flex-wrap: wrap; gap: 8px;
    pointer-events: none;
  }}
  .stat-chip {{
    background: rgba(7, 13, 34, 0.86); border: 1px solid var(--border);
    padding: 6px 11px; border-radius: 12px; font-size: 12px; color: var(--muted);
  }}
  .stat-chip strong {{ color: var(--text); margin-right: 4px; }}
  .legend {{
    position: absolute; left: 14px; top: 14px; display: flex; flex-wrap: wrap; gap: 10px;
    background: rgba(7, 13, 34, 0.82); border: 1px solid var(--border);
    padding: 7px 12px; border-radius: 12px; font-size: 11px; color: var(--muted);
  }}
  .leg-item {{ display: inline-flex; align-items: center; gap: 5px; }}
  .dot {{ width: 9px; height: 9px; border-radius: 50%; display: inline-block; }}
  aside {{
    width: 350px; max-width: 40vw; background: var(--panel);
    border-left: 1px solid var(--border); padding: 18px; overflow-y: auto;
    display: flex; flex-direction: column; gap: 12px;
  }}
  .panel-title {{ font-size: 16px; font-weight: 800; margin: 0; word-break: break-word; }}
  .badge-row {{ display: flex; flex-wrap: wrap; gap: 6px; }}
  .badge {{
    font-size: 11px; font-weight: 700; padding: 3px 9px; border-radius: 999px;
    border: 1px solid var(--border); background: rgba(255,255,255,0.04);
  }}
  .b-verified {{ color: var(--green); border-color: rgba(52,211,153,0.45); background: rgba(52,211,153,0.12); }}
  .b-inferred {{ color: var(--cyan); border-color: rgba(34,211,238,0.45); background: rgba(34,211,238,0.10); }}
  .b-drift {{ color: var(--amber); border-color: rgba(251,191,36,0.5); background: rgba(251,191,36,0.12); }}
  .b-dead {{ color: var(--red); border-color: rgba(248,113,113,0.5); background: rgba(248,113,113,0.12); }}
  .b-core {{ color: var(--violet); border-color: rgba(167,139,250,0.5); background: rgba(167,139,250,0.12); }}
  .box {{
    background: var(--card); border: 1px solid var(--border); border-radius: 12px;
    padding: 11px 12px; font-size: 13px; line-height: 1.5; color: #dbe5f4; white-space: pre-wrap;
    word-break: break-word;
  }}
  .kv-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }}
  .kv {{
    background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 8px 10px;
  }}
  .kv-k {{ font-size: 11px; color: var(--muted); }}
  .kv-v {{ font-size: 15px; font-weight: 800; margin-top: 2px; }}
  .sec-hdr {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.9px; color: var(--muted); font-weight: 700; margin-top: 4px; }}
  .conn-list {{ display: flex; flex-direction: column; gap: 6px; }}
  .conn-item {{
    text-align: left; width: 100%; background: var(--card); border: 1px solid var(--border);
    color: var(--text); padding: 7px 10px; border-radius: 10px; font-size: 12px; cursor: pointer;
    display: flex; justify-content: space-between; align-items: center; gap: 8px;
  }}
  .conn-item:hover {{ border-color: var(--indigo); }}
  .conn-kind {{ font-size: 10px; color: var(--muted); text-transform: uppercase; }}
  .empty {{ color: var(--muted); font-size: 13px; line-height: 1.55; }}
</style>
</head>
<body>
<div class="app">
  <header>
    <div class="brand">
      <span class="brand-title">Karjimut Memory Map</span>
      <span class="proj-pill" id="projName"></span>
      <span style="font-size:11px;color:#64748b" id="genTime"></span>
    </div>
    <div class="controls">
      <input class="search" id="searchBox" type="search" placeholder="Filter tag, file, solusi..." />
      <button class="btn active" data-filter="all">All</button>
      <button class="btn" data-filter="verified">Verified</button>
      <button class="btn" data-filter="inferred">Inferred</button>
      <button class="btn" data-filter="drift">Drift / Stale</button>
      <button class="btn" data-filter="dead_end">Dead-Ends</button>
      <button class="btn" data-filter="file">Files</button>
      <button class="btn" id="resetBtn">Reset View</button>
    </div>
  </header>
  <div class="workspace">
    <div class="stage">
      <canvas id="graphCanvas"></canvas>
      <div class="legend">
        <span class="leg-item"><i class="dot" style="background:#a78bfa"></i>Core &amp; Rules</span>
        <span class="leg-item"><i class="dot" style="background:#34d399"></i>Verified</span>
        <span class="leg-item"><i class="dot" style="background:#22d3ee"></i>Inferred</span>
        <span class="leg-item"><i class="dot" style="background:#fbbf24"></i>Drift / Stale</span>
        <span class="leg-item"><i class="dot" style="background:#f87171"></i>Dead-End</span>
        <span class="leg-item"><i class="dot" style="background:#6798ff"></i>Code File</span>
      </div>
      <div class="stats-bar" id="statsBar"></div>
    </div>
    <aside id="inspector"></aside>
  </div>
</div>
<script id="karjimut-data" type="application/json">{payload_js}</script>
<script>
(function() {{
  const DATA = JSON.parse(document.getElementById("karjimut-data").textContent);
  document.getElementById("projName").textContent = DATA.project;
  document.getElementById("genTime").textContent = "Read-Only Snapshot · " + DATA.generated_at;

  const COLORS = {{
    core: "#a78bfa",
    rule: "#818cf8",
    verified: "#34d399",
    inferred: "#22d3ee",
    drift: "#fbbf24",
    stale: "#f59e0b",
    dead_end: "#f87171",
    file: "#6798ff"
  }};
  const EDGE_COLORS = {{
    SUPERSEDED: "#fbbf24",
    CAUSED_BY: "#f87171",
    DEAD_END_ON: "rgba(248,113,113,0.65)",
    REFERENCES: "rgba(52,211,153,0.45)",
    IMPORTS: "rgba(103,152,255,0.34)",
    CO_CHANGE: "rgba(167,139,250,0.34)",
    SHARED_TAG: "rgba(34,211,238,0.22)",
    HAS_RULE: "rgba(167,139,250,0.42)",
    HAS_SOLUTION: "rgba(148,163,184,0.22)",
    CORE_HUB: "rgba(103,152,255,0.24)"
  }};

  // Render stats chips safely via textContent
  const st = DATA.stats || {{}};
  const statsBar = document.getElementById("statsBar");
  const statItems = [
    [String(st.solutions || 0), "Solutions"],
    [String(st.verified || 0), "Verified"],
    [String(st.inferred || 0), "Inferred"],
    [String(st.drift_or_stale !== undefined ? st.drift_or_stale : ((st.drift || 0) + (st.stale || 0))), "Drift/Stale"],
    [String(st.dead_ends || 0), "Dead-Ends"],
    [String(st.files || 0), "Files"],
    [(st.token_efficiency_pct || 0) + "%", "Token Saved"]
  ];
  statItems.forEach(([v, k]) => {{
    const chip = document.createElement("div");
    chip.className = "stat-chip";
    const strong = document.createElement("strong");
    strong.textContent = v;
    chip.appendChild(strong);
    chip.appendChild(document.createTextNode(k));
    statsBar.appendChild(chip);
  }});

  const canvas = document.getElementById("graphCanvas");
  const ctx = canvas.getContext("2d");
  let W = 800, H = 600, dpr = window.devicePixelRatio || 1;
  let cam = {{ x: 0, y: 0, scale: 1 }};

  // Deterministic circular-layered initial positions
  const nodes = DATA.nodes.map((n, i) => {{
    let ring = 220;
    if (n.type === "core") ring = 0;
    else if (n.type === "rule") ring = 140;
    else if (n.type === "file") ring = 250;
    else if (n.type === "solution") ring = 340;
    else if (n.type === "dead_end") ring = 400;
    const angle = (i * 2.3999632297) % (Math.PI * 2);
    return Object.assign({{}}, n, {{
      x: Math.cos(angle) * ring,
      y: Math.sin(angle) * ring,
      vx: 0,
      vy: 0
    }});
  }});
  const nodeById = new Map(nodes.map(n => [n.id, n]));
  const edges = DATA.edges
    .map(e => ({{
      source: nodeById.get(e.source),
      target: nodeById.get(e.target),
      kind: e.kind,
      label: e.label,
      weight: e.weight || 1
    }}))
    .filter(e => e.source && e.target);

  let activeFilter = "all";
  let searchQuery = "";
  let selectedId = null;
  let hoverId = null;
  let dragNode = null;
  let isPanning = false;
  let panStart = {{ x: 0, y: 0 }};
  let ticksLeft = 240;

  function matchesFilter(n) {{
    if (searchQuery) {{
      const hay = [n.label, n.title, n.text, n.summary, n.rel_path, n.error_sig, (n.tags || []).join(" ")]
        .filter(Boolean).join(" ").toLowerCase();
      if (!hay.includes(searchQuery)) return false;
    }}
    if (activeFilter === "all") return true;
    if (activeFilter === "verified") return n.type === "core" || (n.type === "solution" && n.provenance === "VERIFIED");
    if (activeFilter === "inferred") return n.type === "core" || (n.type === "solution" && n.provenance === "INFERRED");
    if (activeFilter === "drift") return n.status === "drift" || n.status === "stale" || Boolean(n.has_drift) || Boolean(n.is_stale);
    if (activeFilter === "dead_end") return n.type === "dead_end";
    if (activeFilter === "file") return n.type === "file";
    return true;
  }}

  function resize() {{
    const rect = canvas.parentElement.getBoundingClientRect();
    W = Math.max(300, rect.width);
    H = Math.max(300, rect.height);
    dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(W * dpr);
    canvas.height = Math.round(H * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    draw();
  }}
  window.addEventListener("resize", resize);

  function screenToWorld(sx, sy) {{
    return {{
      x: (sx - W / 2 - cam.x) / cam.scale,
      y: (sy - H / 2 - cam.y) / cam.scale
    }};
  }}

  function stepPhysics() {{
    const N = nodes.length;
    const repulse = 4600;
    for (let i = 0; i < N; i++) {{
      const a = nodes[i];
      a.vx *= 0.84; a.vy *= 0.84;
      // Soft gravity toward center
      a.vx -= a.x * 0.0018;
      a.vy -= a.y * 0.0018;
      for (let j = i + 1; j < N; j++) {{
        const b = nodes[j];
        let dx = a.x - b.x, dy = a.y - b.y;
        let d2 = dx * dx + dy * dy + 24;
        if (d2 > 220000) continue;
        const f = repulse / d2;
        const d = Math.sqrt(d2);
        const fx = (dx / d) * f, fy = (dy / d) * f;
        a.vx += fx; a.vy += fy;
        b.vx -= fx; b.vy -= fy;
      }}
    }}
    for (const e of edges) {{
      const dx = e.target.x - e.source.x;
      const dy = e.target.y - e.source.y;
      const d = Math.sqrt(dx * dx + dy * dy) || 1;
      const desired = e.kind === "HAS_RULE" ? 165 : e.kind === "SHARED_TAG" ? 210 : 185;
      const pull = (d - desired) * 0.014 * Math.min(1.5, e.weight);
      const fx = (dx / d) * pull, fy = (dy / d) * pull;
      e.source.vx += fx; e.source.vy += fy;
      e.target.vx -= fx; e.target.vy -= fy;
    }}
    for (const n of nodes) {{
      if (n === dragNode) continue;
      if (n.type === "core" && !dragNode) {{
        n.x *= 0.9; n.y *= 0.9; continue;
      }}
      n.x += Math.max(-14, Math.min(14, n.vx));
      n.y += Math.max(-14, Math.min(14, n.vy));
    }}
  }}

  function fitToView() {{
    const vis = nodes.filter(matchesFilter);
    if (!vis.length) {{ cam = {{ x: 0, y: 0, scale: 1 }}; return; }}
    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    for (const n of vis) {{
      if (n.x < minX) minX = n.x;
      if (n.x > maxX) maxX = n.x;
      if (n.y < minY) minY = n.y;
      if (n.y > maxY) maxY = n.y;
    }}
    const bw = Math.max(200, maxX - minX + 160);
    const bh = Math.max(200, maxY - minY + 180);
    const sc = Math.max(0.45, Math.min(1.15, Math.min((W - 40) / bw, (H - 80) / bh)));
    const cx = (minX + maxX) / 2;
    const cy = (minY + maxY) / 2;
    cam = {{ x: -cx * sc, y: -cy * sc, scale: sc }};
  }}

  function neighborSet(nid) {{
    const s = new Set();
    if (!nid) return s;
    s.add(nid);
    for (const e of edges) {{
      if (e.source.id === nid) s.add(e.target.id);
      if (e.target.id === nid) s.add(e.source.id);
    }}
    return s;
  }}

  function draw() {{
    ctx.clearRect(0, 0, W, H);
    // Subtle blueprint grid
    ctx.save();
    ctx.strokeStyle = "rgba(255,255,255,0.025)";
    ctx.lineWidth = 1;
    const step = 48 * cam.scale;
    if (step >= 16) {{
      const ox = (W / 2 + cam.x) % step;
      const oy = (H / 2 + cam.y) % step;
      ctx.beginPath();
      for (let x = ox; x < W; x += step) {{ ctx.moveTo(x, 0); ctx.lineTo(x, H); }}
      for (let y = oy; y < H; y += step) {{ ctx.moveTo(0, y); ctx.lineTo(W, y); }}
      ctx.stroke();
    }}
    ctx.restore();

    ctx.save();
    ctx.translate(W / 2 + cam.x, H / 2 + cam.y);
    ctx.scale(cam.scale, cam.scale);

    const visibleIds = new Set(nodes.filter(matchesFilter).map(n => n.id));
    const focusSet = selectedId ? neighborSet(selectedId) : null;

    for (const e of edges) {{
      if (!visibleIds.has(e.source.id) || !visibleIds.has(e.target.id)) continue;
      const hi = !focusSet || (e.source.id === selectedId || e.target.id === selectedId);
      ctx.save();
      ctx.globalAlpha = hi ? 0.92 : 0.14;
      ctx.strokeStyle = EDGE_COLORS[e.kind] || "rgba(148,163,184,0.3)";
      ctx.lineWidth = hi ? 1.8 : 1.0;
      if (e.kind === "SHARED_TAG" || e.kind === "CO_CHANGE") ctx.setLineDash([4, 4]);
      ctx.beginPath();
      ctx.moveTo(e.source.x, e.source.y);
      ctx.lineTo(e.target.x, e.target.y);
      ctx.stroke();
      ctx.restore();
    }}

    for (const n of nodes) {{
      if (!visibleIds.has(n.id)) continue;
      const hi = !focusSet || focusSet.has(n.id);
      const isSel = n.id === selectedId;
      const isHov = n.id === hoverId;
      const col = COLORS[n.status] || COLORS[n.type] || "#6798ff";
      const r = n.size || 13;

      ctx.save();
      ctx.globalAlpha = hi ? 1.0 : 0.2;

      if (isSel || isHov || n.type === "core") {{
        ctx.beginPath();
        ctx.arc(n.x, n.y, r + 7, 0, Math.PI * 2);
        ctx.fillStyle = col + "33";
        ctx.fill();
      }}

      ctx.beginPath();
      ctx.arc(n.x, n.y, r, 0, Math.PI * 2);
      ctx.fillStyle = "#0b1330";
      ctx.fill();
      ctx.lineWidth = isSel ? 3.2 : 2.1;
      ctx.strokeStyle = col;
      if (n.status === "inferred") ctx.setLineDash([4, 3]);
      ctx.stroke();
      ctx.setLineDash([]);

      // Inner accent dot
      ctx.beginPath();
      ctx.arc(n.x, n.y, Math.max(3, r * 0.38), 0, Math.PI * 2);
      ctx.fillStyle = col;
      ctx.fill();

      // Label
      if (cam.scale >= 0.55 || isSel || isHov || n.type === "core") {{
        ctx.font = (isSel || n.type === "core" ? "700 " : "600 ") + "12px 'Segoe UI', system-ui, sans-serif";
        ctx.textAlign = "center";
        ctx.fillStyle = isSel ? "#ffffff" : "#cbd5e1";
        const lbl = (n.label || n.id).slice(0, 26);
        ctx.fillText(lbl, n.x, n.y + r + 15);
      }}
      ctx.restore();
    }}
    ctx.restore();
  }}

  let didInitialFit = false;
  function animate() {{
    if (ticksLeft > 0) {{
      stepPhysics();
      ticksLeft--;
      if (!didInitialFit && ticksLeft === 140) {{
        fitToView();
        didInitialFit = true;
      }}
      draw();
      requestAnimationFrame(animate);
    }} else if (!didInitialFit) {{
      fitToView();
      didInitialFit = true;
      draw();
    }}
  }}

  function makeBadge(text, cls) {{
    const s = document.createElement("span");
    s.className = "badge " + (cls || "");
    s.textContent = text;
    return s;
  }}

  function addKV(grid, k, v) {{
    const box = document.createElement("div");
    box.className = "kv";
    const dk = document.createElement("div"); dk.className = "kv-k"; dk.textContent = k;
    const dv = document.createElement("div"); dv.className = "kv-v"; dv.textContent = String(v);
    box.appendChild(dk); box.appendChild(dv);
    grid.appendChild(box);
  }}

  function renderInspector() {{
    const aside = document.getElementById("inspector");
    aside.replaceChildren();
    const n = selectedId ? nodeById.get(selectedId) : (nodes.length ? nodes[0] : null);
    if (!n) {{
      const p = document.createElement("p");
      p.className = "empty";
      p.textContent = "Klik salah satu node pada graf untuk melihat detail memori, status bukti (VERIFIED/INFERRED), skor salience, dan koneksinya.";
      aside.appendChild(p);
      return;
    }}
    if (!selectedId) {{
      const hint = document.createElement("div");
      hint.className = "empty";
      hint.style.fontSize = "12px";
      hint.textContent = "Overview aktif — klik node mana pun untuk fokus koneksi 1-hop (klik area kosong untuk kembali).";
      aside.appendChild(hint);
    }}

    const h = document.createElement("h2");
    h.className = "panel-title";
    h.textContent = n.title || n.label;
    aside.appendChild(h);

    const br = document.createElement("div");
    br.className = "badge-row";
    if (n.type === "solution") {{
      br.appendChild(makeBadge(n.provenance || "INFERRED", n.provenance === "VERIFIED" ? "b-verified" : "b-inferred"));
      if (n.has_drift) br.appendChild(makeBadge("AST DRIFT", "b-drift"));
      if (n.is_stale) br.appendChild(makeBadge("STALE", "b-drift"));
    }} else if (n.type === "dead_end") {{
      br.appendChild(makeBadge("DEAD-END", "b-dead"));
      if (n.git_branch) br.appendChild(makeBadge("branch: " + n.git_branch, ""));
    }} else if (n.type === "core" || n.type === "rule") {{
      br.appendChild(makeBadge(n.type.toUpperCase(), "b-core"));
    }} else {{
      br.appendChild(makeBadge("CODE FILE", ""));
    }}
    aside.appendChild(br);

    if (n.type === "solution") {{
      const grid = document.createElement("div");
      grid.className = "kv-grid";
      addKV(grid, "Confidence", n.confidence);
      addKV(grid, "Salience", n.salience);
      addKV(grid, "Stability (Ebbinghaus)", n.stability + "x");
      addKV(grid, "Hits / Misses", n.hit_count + " / " + n.miss_count);
      aside.appendChild(grid);

      if (n.tags && n.tags.length) {{
        const th = document.createElement("div"); th.className = "sec-hdr"; th.textContent = "Tags";
        const tb = document.createElement("div"); tb.className = "badge-row";
        n.tags.forEach(t => tb.appendChild(makeBadge(t, "")));
        aside.appendChild(th); aside.appendChild(tb);
      }}
      const sh = document.createElement("div"); sh.className = "sec-hdr"; sh.textContent = "Solusi Paten";
      const sb = document.createElement("div"); sb.className = "box"; sb.textContent = n.text || "";
      aside.appendChild(sh); aside.appendChild(sb);

      if (n.eval_note) {{
        const eh = document.createElement("div"); eh.className = "sec-hdr"; eh.textContent = "Catatan Evaluasi / Drift";
        const eb = document.createElement("div"); eb.className = "box"; eb.textContent = n.eval_note;
        aside.appendChild(eh); aside.appendChild(eb);
      }}
    }} else if (n.type === "core") {{
      const grid = document.createElement("div");
      grid.className = "kv-grid";
      addKV(grid, "KTP Version", "v" + (n.versi_ktp || 0));
      addKV(grid, "KTP Tokens", n.jumlah_token || 0);
      aside.appendChild(grid);

      const sb = document.createElement("div"); sb.className = "box"; sb.textContent = n.summary || "";
      aside.appendChild(sb);

      if (n.stack && n.stack.length) {{
        const sh = document.createElement("div"); sh.className = "sec-hdr"; sh.textContent = "Tech Stack";
        const sr = document.createElement("div"); sr.className = "badge-row";
        n.stack.forEach(s => sr.appendChild(makeBadge(s, "")));
        aside.appendChild(sh); aside.appendChild(sr);
      }}
      if (n.drift_notice) {{
        const dh = document.createElement("div"); dh.className = "sec-hdr"; dh.textContent = "AST Drift Notice";
        const db = document.createElement("div"); db.className = "box"; db.textContent = n.drift_notice;
        aside.appendChild(dh); aside.appendChild(db);
      }}
    }} else if (n.type === "rule") {{
      const rb = document.createElement("div"); rb.className = "box"; rb.textContent = n.text || "";
      aside.appendChild(rb);
    }} else if (n.type === "dead_end") {{
      const b1 = document.createElement("div"); b1.className = "box";
      b1.textContent = "Error: " + (n.error_sig || "-") + "\\nPendekatan gagal: " + (n.approach || "-") + "\\nAlasan: " + (n.reason || "-");
      aside.appendChild(b1);
    }} else if (n.type === "file") {{
      const grid = document.createElement("div");
      grid.className = "kv-grid";
      addKV(grid, "PageRank", n.pagerank || 0);
      addKV(grid, "Callers (In-Deg)", n.in_degree || 0);
      aside.appendChild(grid);
      const fb = document.createElement("div"); fb.className = "box"; fb.textContent = n.rel_path || n.title;
      aside.appendChild(fb);
    }}

    // Connected nodes
    const conns = edges.filter(e => e.source.id === n.id || e.target.id === n.id);
    if (conns.length) {{
      const ch = document.createElement("div");
      ch.className = "sec-hdr";
      ch.textContent = "Koneksi (" + conns.length + ")";
      aside.appendChild(ch);
      const list = document.createElement("div");
      list.className = "conn-list";
      conns.slice(0, 20).forEach(e => {{
        const other = e.source.id === n.id ? e.target : e.source;
        const btn = document.createElement("button");
        btn.className = "conn-item";
        const sp = document.createElement("span");
        sp.textContent = other.label || other.title;
        const sk = document.createElement("span");
        sk.className = "conn-kind";
        sk.textContent = e.kind;
        btn.appendChild(sp);
        btn.appendChild(sk);
        btn.addEventListener("click", () => {{
          selectedId = other.id;
          renderInspector();
          draw();
        }});
        list.appendChild(btn);
      }});
      aside.appendChild(list);
    }}
  }}

  function pickNode(wx, wy) {{
    for (let i = nodes.length - 1; i >= 0; i--) {{
      const n = nodes[i];
      if (!matchesFilter(n)) continue;
      const dx = wx - n.x, dy = wy - n.y;
      const r = (n.size || 13) + 5;
      if (dx * dx + dy * dy <= r * r) return n;
    }}
    return null;
  }}

  canvas.addEventListener("mousedown", (ev) => {{
    const rect = canvas.getBoundingClientRect();
    const w = screenToWorld(ev.clientX - rect.left, ev.clientY - rect.top);
    const hit = pickNode(w.x, w.y);
    if (hit) {{
      dragNode = hit;
      selectedId = hit.id;
      renderInspector();
      draw();
    }} else {{
      if (selectedId !== null) {{
        selectedId = null;
        renderInspector();
        draw();
      }}
      isPanning = true;
      panStart = {{ x: ev.clientX - cam.x, y: ev.clientY - cam.y }};
    }}
  }});

  window.addEventListener("mousemove", (ev) => {{
    const rect = canvas.getBoundingClientRect();
    const sx = ev.clientX - rect.left, sy = ev.clientY - rect.top;
    if (dragNode) {{
      const w = screenToWorld(sx, sy);
      dragNode.x = w.x; dragNode.y = w.y;
      draw();
      return;
    }}
    if (isPanning) {{
      cam.x = ev.clientX - panStart.x;
      cam.y = ev.clientY - panStart.y;
      draw();
      return;
    }}
    const w = screenToWorld(sx, sy);
    const hit = pickNode(w.x, w.y);
    const nextHover = hit ? hit.id : null;
    if (nextHover !== hoverId) {{
      hoverId = nextHover;
      draw();
    }}
  }});

  window.addEventListener("mouseup", () => {{ dragNode = null; isPanning = false; }});

  canvas.addEventListener("wheel", (ev) => {{
    ev.preventDefault();
    const factor = ev.deltaY < 0 ? 1.12 : 0.89;
    cam.scale = Math.max(0.28, Math.min(3.0, cam.scale * factor));
    draw();
  }}, {{ passive: false }});

  document.querySelectorAll(".btn[data-filter]").forEach(btn => {{
    btn.addEventListener("click", () => {{
      document.querySelectorAll(".btn[data-filter]").forEach(b => b.classList.remove("active"));
      btn.classList.add("active");
      activeFilter = btn.dataset.filter;
      draw();
    }});
  }});

  document.getElementById("searchBox").addEventListener("input", (ev) => {{
    searchQuery = (ev.target.value || "").trim().toLowerCase();
    draw();
  }});

  document.getElementById("resetBtn").addEventListener("click", () => {{
    selectedId = null;
    fitToView();
    renderInspector();
    draw();
  }});

  resize();
  renderInspector();
  animate();
}})();
</script>
</body>
</html>
"""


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
