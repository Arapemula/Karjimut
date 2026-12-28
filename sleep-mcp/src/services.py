"""Lapisan layanan data Sleep-MCP (tanpa dependensi GUI sehingga mudah diuji).

Dipakai oleh Aplikasi Desktop (CustomTkinter) untuk:
  * Dual Sustainability Card (Metrik A & B),
  * CRUD Laci Arsip Solusi dan update KTP manual,
  * Manajemen proyek: ganti nama / gabung / hapus (dengan alias otomatis agar
    nama folder lama tetap diarahkan ke memori yang benar).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .archive_manager import (
    ENTRY_TYPE_DECISION,
    ENTRY_TYPE_SOLUTION,
    ambil_team_secret,
    ekspor_memori_tim,
    normalisasi_entry_type,
)
from .config import (
    AKTIVITAS_READ_KTP,
    AKTIVITAS_SEARCH_SOLUSI,
    AKTIVITAS_SLEEP,
    AKTIVITAS_WRITE_LOG,
    STATUS_PROCESSING,
    get_settings,
    setup_logging,
)
from .consolidator import terapkan_ktp_baru
from .db import koneksi, laci_capabilities, normalisasi_kode_proyek, transaksi
from .fts_search import normalisasi_tag
from .ktp_hygiene import format_ringkas_konflik_polaritas, rapikan_komponen_ktp
from .ktp_manager import susun_ktp_terbatas, urai_ktp
from .log_parser import _batas_aturan_aktif, bersihkan_klausa_efemeral, klasifikasi_entri_laci
from .self_healing import _bersihkan_catatan_ast
from .tokenizer_utils import batasi_kalimat, normalisasi_spasi

logger = setup_logging("sleep_mcp.services")

# ---------------------------------------------------------------------------
# Query Statis Bebas f-string SQL (Aman terhadap Static Analysis / Bandit B608)
# ---------------------------------------------------------------------------
_SQL_METRIK_AGREGAT_ALL = """
    SELECT jenis_aktivitas,
           COUNT(*) AS jumlah_panggilan,
           COALESCE(SUM(token_mentah_setara), 0) AS total_mentah,
           COALESCE(SUM(token_aktual_terpakai), 0) AS total_aktual
    FROM log_metrik_token
    GROUP BY jenis_aktivitas
"""

_SQL_METRIK_AGREGAT_BY_PROYEK = """
    SELECT jenis_aktivitas,
           COUNT(*) AS jumlah_panggilan,
           COALESCE(SUM(token_mentah_setara), 0) AS total_mentah,
           COALESCE(SUM(token_aktual_terpakai), 0) AS total_aktual
    FROM log_metrik_token
    WHERE kode_proyek = ?
    GROUP BY jenis_aktivitas
"""

_SQL_METRIK_HISTORY_ALL = """
    SELECT id, kode_proyek, jenis_aktivitas, token_mentah_setara, token_aktual_terpakai, waktu_catat
    FROM log_metrik_token
    ORDER BY id DESC LIMIT 30
"""

_SQL_METRIK_HISTORY_BY_PROYEK = """
    SELECT id, kode_proyek, jenis_aktivitas, token_mentah_setara, token_aktual_terpakai, waktu_catat
    FROM log_metrik_token
    WHERE kode_proyek = ?
    ORDER BY id DESC LIMIT 30
"""


# ---------------------------------------------------------------------------
# Metrik Keberlanjutan Dua Lapis
# ---------------------------------------------------------------------------
def hitung_metrik_proyek(conn: sqlite3.Connection, kode_proyek: str) -> dict[str, Any]:
    """Menghitung Dual Sustainability Card (Metrik A & Metrik B) langsung dari SQLite."""
    kode_filter: str | None = None
    if kode_proyek:
        try:
            kode_filter = normalisasi_kode_proyek(kode_proyek)
        except ValueError:
            kode_filter = None

    if kode_filter is not None:
        rows = conn.execute(_SQL_METRIK_AGREGAT_BY_PROYEK, (kode_filter,)).fetchall()
        history_rows = conn.execute(_SQL_METRIK_HISTORY_BY_PROYEK, (kode_filter,)).fetchall()
    else:
        rows = conn.execute(_SQL_METRIK_AGREGAT_ALL).fetchall()
        history_rows = conn.execute(_SQL_METRIK_HISTORY_ALL).fetchall()

    breakdown: dict[str, dict[str, int]] = {
        a: {"count": 0, "mentah": 0, "aktual": 0}
        for a in (AKTIVITAS_READ_KTP, AKTIVITAS_WRITE_LOG, AKTIVITAS_SEARCH_SOLUSI, AKTIVITAS_SLEEP)
    }
    t_read_mentah = t_write_mentah = t_search_mentah = t_aktif_mcp = t_sleep_llm = 0
    for r in rows:
        akt = r["jenis_aktivitas"]
        if akt in breakdown:
            breakdown[akt] = {
                "count": int(r["jumlah_panggilan"]),
                "mentah": int(r["total_mentah"]),
                "aktual": int(r["total_aktual"]),
            }
        if akt == AKTIVITAS_READ_KTP:
            t_read_mentah += int(r["total_mentah"])
            t_aktif_mcp += int(r["total_aktual"])
        elif akt == AKTIVITAS_WRITE_LOG:
            t_write_mentah += int(r["total_mentah"])
            t_aktif_mcp += int(r["total_aktual"])
        elif akt == AKTIVITAS_SEARCH_SOLUSI:
            t_search_mentah += int(r["total_mentah"])
            t_aktif_mcp += int(r["total_aktual"])
        elif akt == AKTIVITAS_SLEEP:
            t_sleep_llm += int(r["total_aktual"])

    # Hindari double-counting: TOOL_READ_KTP sudah menjumlah ulang log mentah processed per sesi,
    # jadi jangan dijumlahkan lagi dengan TOOL_WRITE_LOG pada t_baseline.
    t_baseline = (t_read_mentah if t_read_mentah > 0 else t_write_mentah) + t_search_mentah
    if t_baseline == 0 and breakdown[AKTIVITAS_SLEEP]["mentah"] > 0:
        t_baseline = breakdown[AKTIVITAS_SLEEP]["mentah"]

    efisiensi = max(0.0, ((t_baseline - t_aktif_mcp) / t_baseline) * 100.0) if t_baseline > 0 else 0.0
    t_total_mcp = t_aktif_mcp + t_sleep_llm
    net = t_baseline - t_total_mcp
    net_persen = (net / t_baseline) * 100.0 if t_baseline > 0 else 0.0
    return {
        "t_baseline": t_baseline,
        "t_aktif_mcp": t_aktif_mcp,
        "t_sleep_llm": t_sleep_llm,
        "t_total_mcp": t_total_mcp,
        "efisiensi_aktif_persen": round(efisiensi, 2),
        "metrik_a_tercapai": efisiensi > 60.0,
        "net_savings_tokens": net,
        "net_savings_persen": round(net_persen, 2),
        "bep_tercapai": net > 0,
        "status_bep": "SURPLUS (BEP Tercapai)" if net > 0 else "INVESTASI (Pra-BEP)",
        "breakdown": breakdown,
        "history": [dict(hr) for hr in history_rows],
    }


# ---------------------------------------------------------------------------
# KTP Proyek
# ---------------------------------------------------------------------------
def simpan_ktp_manual(conn: sqlite3.Connection, kode_proyek: str, teks: str, max_tokens: int | None = 0) -> dict[str, Any]:
    """Menyimpan KTP hasil suntingan manual (Elastic Core / bounded token + snapshot rollback + sinkronisasi tim)."""
    kode = normalisasi_kode_proyek(kode_proyek)
    with transaksi(conn):
        info = terapkan_ktp_baru(conn, kode, teks, max_tokens)
        try:
            conn.execute(
                "UPDATE audit_drift_memori SET ktp_drift_ringkas = '', jumlah_ktp_drift = 0 WHERE kode_proyek = ?",
                (kode,),
            )
        except sqlite3.Error:
            pass
    ekspor_memori_tim(conn, kode)
    return info


# ---------------------------------------------------------------------------
# Laci Arsip Solusi (CRUD) dengan Sinkronisasi Vektor & Pembelajaran
# ---------------------------------------------------------------------------
def tambah_solusi(
    conn: sqlite3.Connection,
    kode_proyek: str,
    tag_masalah: str,
    solusi_paten: str,
    *,
    entry_type: str = ENTRY_TYPE_SOLUTION,
) -> int:
    from .log_parser import bersihkan_injeksi_memori

    kode = normalisasi_kode_proyek(kode_proyek)
    tags = normalisasi_tag(tag_masalah)
    sol_bersih = bersihkan_injeksi_memori(solusi_paten)
    solusi = batasi_kalimat(sol_bersih, 3 if "`" in sol_bersih else 2)
    if not tags or not solusi:
        raise ValueError("Tag masalah dan isi solusi wajib diisi.")
    tipe = normalisasi_entry_type(entry_type)
    tag_str = ", ".join(tags)
    pre_vec = None
    aktif_backend = None
    try:
        from .embedding import generate_embedding_with_backend, simpan_vektor_solusi
        pre_vec, aktif_backend = generate_embedding_with_backend(f"{tag_str} {solusi}")
    except Exception as exc:
        logger.debug("Precompute embedding tambah_solusi dilewati: %s", exc)
    caps = laci_capabilities(conn)
    with transaksi(conn):
        if caps["has_entry_type"]:
            cur = conn.execute(
                "INSERT INTO laci_arsip (kode_proyek, tag_masalah, solusi_paten, provenance, entry_type) VALUES (?, ?, ?, 'VERIFIED', ?)",
                (kode, tag_str, solusi, tipe),
            )
        else:
            cur = conn.execute(
                "INSERT INTO laci_arsip (kode_proyek, tag_masalah, solusi_paten, provenance) VALUES (?, ?, ?, 'VERIFIED')",
                (kode, tag_str, solusi),
            )
        new_id = int(cur.lastrowid)
        if pre_vec is not None:
            try:
                simpan_vektor_solusi(conn, new_id, tag_str, solusi, precomputed_vec=pre_vec, backend=aktif_backend)
            except (sqlite3.Error, RuntimeError, ValueError, OSError) as exc:
                logger.warning("Gagal menyinkronkan vektor untuk solusi baru #%d: %s", new_id, exc)
    ekspor_memori_tim(conn, kode)
    return new_id


def perbarui_solusi(
    conn: sqlite3.Connection,
    kode_proyek: str,
    solusi_id: int,
    tag_masalah: str,
    solusi_paten: str,
    *,
    entry_type: str | None = None,
) -> dict[str, Any]:
    from .log_parser import bersihkan_injeksi_memori

    kode = normalisasi_kode_proyek(kode_proyek)
    tags = normalisasi_tag(tag_masalah)
    sol_bersih = bersihkan_injeksi_memori(solusi_paten)
    solusi = batasi_kalimat(sol_bersih, 3 if "`" in sol_bersih else 2)
    if not tags or not solusi:
        raise ValueError("Tag masalah dan isi solusi wajib diisi.")
    tag_str = ", ".join(tags)
    sid = int(solusi_id)
    pre_vec = None
    aktif_backend = None
    try:
        from .embedding import generate_embedding_with_backend, simpan_vektor_solusi
        pre_vec, aktif_backend = generate_embedding_with_backend(f"{tag_str} {solusi}")
    except Exception as exc:
        logger.debug("Precompute embedding perbarui_solusi dilewati: %s", exc)
    caps = laci_capabilities(conn)
    with transaksi(conn):
        et_sel = ", COALESCE(entry_type, 'SOLUTION') AS entry_type" if caps["has_entry_type"] else ""
        row_old = conn.execute(
            f"SELECT COALESCE(catatan_evaluasi, '') AS catatan_evaluasi{et_sel} FROM laci_arsip WHERE id = ? AND kode_proyek = ?",
            (sid, kode),
        ).fetchone()
        if row_old is None:
            raise LookupError(f"Solusi #{solusi_id} tidak ditemukan pada proyek '{kode}'.")
        cat_bersih = _bersihkan_catatan_ast(str(row_old["catatan_evaluasi"] or ""))
        tipe_final = (
            normalisasi_entry_type(entry_type)
            if entry_type is not None
            else normalisasi_entry_type(row_old["entry_type"] if caps["has_entry_type"] else ENTRY_TYPE_SOLUTION)
        )
        if caps["has_entry_type"]:
            conn.execute(
                """
                UPDATE laci_arsip
                SET tag_masalah = ?, solusi_paten = ?, provenance = 'VERIFIED',
                    entry_type = ?, embedding_backend = NULL,
                    catatan_evaluasi = NULLIF(?, ''), waktu_dibuat = CURRENT_TIMESTAMP
                WHERE id = ? AND kode_proyek = ?
                """,
                (tag_str, solusi, tipe_final, cat_bersih, sid, kode),
            )
        else:
            conn.execute(
                """
                UPDATE laci_arsip
                SET tag_masalah = ?, solusi_paten = ?, provenance = 'VERIFIED',
                    embedding_backend = NULL,
                    catatan_evaluasi = NULLIF(?, ''), waktu_dibuat = CURRENT_TIMESTAMP
                WHERE id = ? AND kode_proyek = ?
                """,
                (tag_str, solusi, cat_bersih, sid, kode),
            )
        if pre_vec is not None:
            try:
                simpan_vektor_solusi(conn, sid, tag_str, solusi, precomputed_vec=pre_vec, backend=aktif_backend)
            except (sqlite3.Error, RuntimeError, ValueError, OSError) as exc:
                logger.warning("Gagal memperbarui vektor untuk solusi #%d: %s", sid, exc)
    ekspor_memori_tim(conn, kode)
    return {"id": sid, "kode_proyek": kode, "tag_masalah": tag_str, "solusi_paten": solusi, "entry_type": tipe_final}


def hapus_solusi(conn: sqlite3.Connection, kode_proyek: str, solusi_id: int) -> None:
    kode = normalisasi_kode_proyek(kode_proyek)
    sid = int(solusi_id)
    with transaksi(conn):
        cur = conn.execute("DELETE FROM laci_arsip WHERE id = ? AND kode_proyek = ?", (sid, kode))
        if cur.rowcount == 0:
            raise LookupError(f"Solusi #{solusi_id} tidak ditemukan pada proyek '{kode}'.")
        try:
            from .embedding import hapus_vektor_solusi
            hapus_vektor_solusi(conn, sid)
        except (sqlite3.Error, RuntimeError, ValueError, OSError) as exc:
            logger.warning("Gagal menghapus vektor untuk solusi #%d: %s", sid, exc)
    ekspor_memori_tim(conn, kode)


def hitung_self_assessment_proyek(conn: sqlite3.Connection, kode_proyek: str) -> dict[str, Any]:
    """Menghitung metrik evaluasi pembelajaran mandiri (khusus entri SOLUTION) untuk tab Dashboard GUI."""
    kode = normalisasi_kode_proyek(kode_proyek)
    caps = laci_capabilities(conn)
    type_clause = (
        f"AND COALESCE(entry_type, '{ENTRY_TYPE_SOLUTION}') = '{ENTRY_TYPE_SOLUTION}'"
        if caps["has_entry_type"]
        else ""
    )
    row_stats = conn.execute(
        f"""
        SELECT 
            COUNT(*) AS total_solusi,
            COALESCE(AVG(confidence), 0.7) AS avg_conf,
            COALESCE(SUM(hit_count), 0) AS total_hit,
            COALESCE(SUM(miss_count), 0) AS total_miss,
            COALESCE(SUM(CASE WHEN confidence >= 0.85 THEN 1 ELSE 0 END), 0) AS total_proven,
            COALESCE(SUM(CASE WHEN is_stale = 1 THEN 1 ELSE 0 END), 0) AS total_stale,
            COALESCE(SUM(CASE WHEN COALESCE(NULLIF(provenance, ''), CASE WHEN COALESCE(hit_count, 0) >= 1 THEN 'VERIFIED' ELSE 'INFERRED' END) = 'VERIFIED' THEN 1 ELSE 0 END), 0) AS total_verified
        FROM laci_arsip
        WHERE kode_proyek = ? {type_clause}
        """,
        (kode,),
    ).fetchone()

    total_solusi = int(row_stats["total_solusi"])
    avg_conf = round(float(row_stats["avg_conf"]), 3)
    total_hit = int(row_stats["total_hit"])
    total_miss = int(row_stats["total_miss"])
    total_proven = int(row_stats["total_proven"])
    total_stale = int(row_stats["total_stale"])
    total_verified = int(row_stats["total_verified"])
    total_eval = total_hit + total_miss

    hit_rate = round((total_hit / total_eval) * 100.0, 1) if total_eval > 0 else 0.0
    success_rate = round((total_proven / max(1, total_solusi)) * 100.0, 1)

    history_logs = conn.execute(
        """
        SELECT id, total_pencarian, total_hit, total_sukses, total_gagal, confidence_rata2, waktu_catat
        FROM log_pembelajaran
        WHERE kode_proyek = ?
        ORDER BY id DESC LIMIT 20
        """,
        (kode,),
    ).fetchall()

    tren_positif = True
    if len(history_logs) >= 2:
        conf_now = float(history_logs[0]["confidence_rata2"])
        conf_prev = float(history_logs[1]["confidence_rata2"])
        tren_positif = conf_now >= conf_prev

    return {
        "kode_proyek": kode,
        "total_solusi": total_solusi,
        "avg_confidence": avg_conf,
        "avg_conf": avg_conf,
        "total_hit": total_hit,
        "total_miss": total_miss,
        "hit_rate_persen": hit_rate,
        "hit_rate": hit_rate,
        "success_rate_persen": success_rate,
        "total_proven": total_proven,
        "total_stale": total_stale,
        "total_verified": total_verified,
        "tren_positif": tren_positif,
        "riwayat": [dict(r) for r in history_logs],
    }


# ---------------------------------------------------------------------------
# Manajemen Proyek (Query Statis Terpetakan per Tabel)
# ---------------------------------------------------------------------------
_TABEL_PROYEK = (
    "antrean_mentah",
    "ktp_proyek",
    "laci_arsip",
    "log_metrik_token",
    "peta_workspace",
    "log_pembelajaran",
    "riwayat_feedback",
)

_SQL_COUNT_BY_PROYEK: dict[str, str] = {
    "antrean_mentah": "SELECT COUNT(*) FROM antrean_mentah WHERE kode_proyek = ?",
    "ktp_proyek": "SELECT COUNT(*) FROM ktp_proyek WHERE kode_proyek = ?",
    "laci_arsip": "SELECT COUNT(*) FROM laci_arsip WHERE kode_proyek = ?",
    "log_metrik_token": "SELECT COUNT(*) FROM log_metrik_token WHERE kode_proyek = ?",
    "peta_workspace": "SELECT COUNT(*) FROM peta_workspace WHERE kode_proyek = ?",
    "log_pembelajaran": "SELECT COUNT(*) FROM log_pembelajaran WHERE kode_proyek = ?",
    "riwayat_feedback": "SELECT COUNT(*) FROM riwayat_feedback WHERE kode_proyek = ?",
}

_SQL_UPDATE_KODE_PROYEK: dict[str, str] = {
    "antrean_mentah": "UPDATE antrean_mentah SET kode_proyek = ? WHERE kode_proyek = ?",
    "ktp_proyek": "UPDATE ktp_proyek SET kode_proyek = ? WHERE kode_proyek = ?",
    "laci_arsip": "UPDATE laci_arsip SET kode_proyek = ? WHERE kode_proyek = ?",
    "log_metrik_token": "UPDATE log_metrik_token SET kode_proyek = ? WHERE kode_proyek = ?",
    "peta_workspace": "UPDATE peta_workspace SET kode_proyek = ? WHERE kode_proyek = ?",
    "log_pembelajaran": "UPDATE log_pembelajaran SET kode_proyek = ? WHERE kode_proyek = ?",
    "riwayat_feedback": "UPDATE riwayat_feedback SET kode_proyek = ? WHERE kode_proyek = ?",
}

_SQL_DELETE_BY_PROYEK: dict[str, str] = {
    "antrean_mentah": "DELETE FROM antrean_mentah WHERE kode_proyek = ?",
    "ktp_proyek": "DELETE FROM ktp_proyek WHERE kode_proyek = ?",
    "laci_arsip": "DELETE FROM laci_arsip WHERE kode_proyek = ?",
    "log_metrik_token": "DELETE FROM log_metrik_token WHERE kode_proyek = ?",
    "peta_workspace": "DELETE FROM peta_workspace WHERE kode_proyek = ?",
    "log_pembelajaran": "DELETE FROM log_pembelajaran WHERE kode_proyek = ?",
    "riwayat_feedback": "DELETE FROM riwayat_feedback WHERE kode_proyek = ?",
}


def _ada_batch_aktif(conn: sqlite3.Connection, kode: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM antrean_mentah WHERE kode_proyek = ? AND status_rangkum = ? LIMIT 1",
        (kode, STATUS_PROCESSING),
    ).fetchone() is not None


def ringkasan_proyek(conn: sqlite3.Connection, kode_proyek: str) -> dict[str, Any]:
    """Jumlah baris data per tabel untuk satu proyek (dipakai dialog konfirmasi hapus)."""
    kode = normalisasi_kode_proyek(kode_proyek)
    counts = {
        tabel: int(conn.execute(_SQL_COUNT_BY_PROYEK[tabel], (kode,)).fetchone()[0])
        for tabel in _TABEL_PROYEK
    }
    return {
        **counts,
        "ada_ktp": counts["ktp_proyek"] > 0,
        "jumlah_solusi": counts["laci_arsip"],
        "jumlah_log": counts["antrean_mentah"],
        "jumlah_metrik": counts["log_metrik_token"],
    }


def gabung_atau_ganti_nama_proyek(conn: sqlite3.Connection, sumber: str, target: str) -> dict[str, Any]:
    """Mengganti nama proyek ``sumber`` menjadi ``target`` (atau menggabungkannya bila target sudah ada).

    Seluruh data (antrean, arsip, metrik, peta workspace) dipindahkan. KTP sumber
    dipindahkan hanya bila target belum punya KTP; jika target sudah punya KTP,
    KTP target dipertahankan. Alias ``sumber -> target`` dicatat sehingga agent
    yang masih memakai nama folder lama tetap diarahkan ke memori yang benar.
    """
    src = normalisasi_kode_proyek(sumber)
    dst = normalisasi_kode_proyek(target)
    if src == dst:
        raise ValueError("Nama proyek sumber dan tujuan sama.")
    with transaksi(conn):
        if _ada_batch_aktif(conn, src) or _ada_batch_aktif(conn, dst):
            raise RuntimeError("Sleep Cycle sedang berjalan pada proyek ini. Coba lagi beberapa saat.")
        ktp_target_ada = conn.execute("SELECT 1 FROM ktp_proyek WHERE kode_proyek = ?", (dst,)).fetchone() is not None
        ktp_dibuang = False
        if ktp_target_ada:
            ktp_dibuang = conn.execute("SELECT 1 FROM ktp_proyek WHERE kode_proyek = ?", (src,)).fetchone() is not None
            conn.execute("DELETE FROM ktp_proyek WHERE kode_proyek = ?", (src,))
        dipindah: dict[str, int] = {}
        for tabel in _TABEL_PROYEK:
            cur = conn.execute(_SQL_UPDATE_KODE_PROYEK[tabel], (dst, src))
            dipindah[tabel] = cur.rowcount or 0
        conn.execute("UPDATE alias_proyek SET kode_proyek = ? WHERE kode_proyek = ?", (dst, src))
        conn.execute("DELETE FROM alias_proyek WHERE alias = ?", (dst,))
        conn.execute("INSERT OR REPLACE INTO alias_proyek (alias, kode_proyek) VALUES (?, ?)", (src, dst))
        try:
            drift_dst = conn.execute("SELECT 1 FROM audit_drift_memori WHERE kode_proyek = ?", (dst,)).fetchone()
            if drift_dst is not None:
                conn.execute("DELETE FROM audit_drift_memori WHERE kode_proyek = ?", (src,))
            else:
                conn.execute("UPDATE audit_drift_memori SET kode_proyek = ? WHERE kode_proyek = ?", (dst, src))
        except sqlite3.Error:
            pass
    ekspor_memori_tim(conn, dst)
    return {
        "sumber": src,
        "target": dst,
        "kode_asal": src,
        "kode_tujuan": dst,
        "dipindah": dipindah,
        "ktp_sumber_dibuang": ktp_dibuang,
    }


def hapus_proyek(conn: sqlite3.Connection, kode_proyek: str) -> dict[str, int]:
    """Menghapus PERMANEN seluruh data satu proyek. Pemanggil wajib meminta konfirmasi pengguna."""
    kode = normalisasi_kode_proyek(kode_proyek)
    solusi_ids = [
        int(r["id"])
        for r in conn.execute("SELECT id FROM laci_arsip WHERE kode_proyek = ?", (kode,)).fetchall()
    ]
    with transaksi(conn):
        if _ada_batch_aktif(conn, kode):
            raise RuntimeError("Sleep Cycle sedang berjalan pada proyek ini. Coba lagi beberapa saat.")
        terhapus: dict[str, int] = {}
        for tabel in _TABEL_PROYEK:
            cur = conn.execute(_SQL_DELETE_BY_PROYEK[tabel], (kode,))
            terhapus[tabel] = cur.rowcount or 0
        conn.execute("DELETE FROM alias_proyek WHERE alias = ? OR kode_proyek = ?", (kode, kode))
        try:
            conn.execute("DELETE FROM audit_drift_memori WHERE kode_proyek = ?", (kode,))
        except sqlite3.Error:
            pass
    if solusi_ids:
        from .embedding import hapus_vektor_solusi
        for sid in solusi_ids:
            try:
                hapus_vektor_solusi(conn, sid)
            except (sqlite3.Error, RuntimeError, ValueError, OSError) as exc:
                logger.warning("Gagal menghapus vektor untuk solusi #%d pada hapus_proyek: %s", sid, exc)
    return terhapus


# ---------------------------------------------------------------------------
# Elastic Memory Hygiene Cleanup (Dry-Run + WAL-Safe Backup + Soft-Quarantine)
# ---------------------------------------------------------------------------
def _resolusi_workspace_cleanup(
    conn: sqlite3.Connection, kode: str, path_workspace: str | None = None
) -> Path | None:
    ws_raw = path_workspace
    if not ws_raw:
        try:
            row_ws = conn.execute(
                "SELECT path_workspace FROM peta_workspace WHERE kode_proyek = ? ORDER BY waktu_dibuat DESC LIMIT 1",
                (kode,),
            ).fetchone()
            if row_ws and row_ws["path_workspace"]:
                ws_raw = str(row_ws["path_workspace"])
        except sqlite3.Error:
            ws_raw = None
    if not ws_raw:
        return None
    cand = Path(str(ws_raw).strip())
    return cand.resolve() if cand.is_dir() else None


def _backup_sqlite_wal_aman(src_conn: sqlite3.Connection, backup_dir: Path, db_name: str = "sleep_mcp.db") -> Path:
    """Membuat cadangan atomik WAL-safe memakai `sqlite3.Connection.backup()`."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    stem = Path(db_name).stem or "sleep_mcp"
    dst_path = backup_dir / f"{stem}.{ts}.bak.db"
    idx = 1
    while dst_path.exists():
        dst_path = backup_dir / f"{stem}.{ts}-{idx}.bak.db"
        idx += 1
    dst_conn = sqlite3.connect(str(dst_path), timeout=5.0)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
    return dst_path


def _cek_peringatan_hmac_team(ws: Path | None) -> str:
    """Memberi peringatan bila `team_memory.json` bertanda tangan HMAC namun secret lokal tidak ada."""
    if ws is None:
        return ""
    secret = ambil_team_secret(str(ws))
    if secret:
        return ""
    for fp in (ws / ".karjimut" / "team_memory.json", ws / ".sleep-mcp" / "team_memory.json"):
        if not fp.is_file() or fp.is_symlink():
            continue
        try:
            data = json.loads(fp.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(data, dict) and data.get("signature"):
                return (
                    f"[Peringatan HMAC] {fp} bertanda tangan HMAC dan KARJIMUT_TEAM_SECRET belum tersedia; "
                    f"ekspor ulang dilewati. Jalankan `karjimut team-key` setelah mengatur secret agar "
                    f"baca_ktp_proyek() tidak mengimpor balik data lama."
                )
        except (OSError, json.JSONDecodeError):
            pass
    return ""


def rencanakan_cleanup_proyek(
    conn: sqlite3.Connection,
    kode_proyek: str,
    path_workspace: str | None = None,
) -> dict[str, Any]:
    """Menganalisis KTP & `laci_arsip` proyek secara read-only tanpa mengubah database."""
    kode = normalisasi_kode_proyek(kode_proyek)
    settings = get_settings()
    ws = _resolusi_workspace_cleanup(conn, kode, path_workspace)

    ktp_row = conn.execute(
        "SELECT ringkasan_inti, jumlah_token, versi_ktp FROM ktp_proyek WHERE kode_proyek = ?",
        (kode,),
    ).fetchone()

    ktp_plan: dict[str, Any] = {
        "exists": ktp_row is not None,
        "changed": False,
        "versi_ktp": int(ktp_row["versi_ktp"]) if ktp_row else 0,
        "rules_before": 0,
        "rules_after": 0,
        "rules_merged": 0,
        "changelog_dropped": 0,
        "struktur_pruned": [],
        "polarity_conflicts": [],
        "ktp_before": str(ktp_row["ringkasan_inti"]) if ktp_row else "",
        "ktp_after": str(ktp_row["ringkasan_inti"]) if ktp_row else "",
    }

    if ktp_row and str(ktp_row["ringkasan_inti"] or "").strip():
        ktp_lama = str(ktp_row["ringkasan_inti"])
        parsed = urai_ktp(ktp_lama, kode)
        rapi = rapikan_komponen_ktp(
            kode,
            parsed["identitas"],
            parsed["stack"],
            parsed["struktur"],
            parsed["aturan"],
            max_aturan=_batas_aturan_aktif(settings.ktp_max_tokens),
            workspace=ws,
            identitas_lama=parsed["identitas"],
        )
        ktp_baru = susun_ktp_terbatas(
            kode,
            rapi["identitas"],
            rapi["stack"],
            rapi["struktur"],
            rapi["aturan"],
            settings.ktp_max_tokens,
        )
        ktp_plan.update(
            {
                "changed": normalisasi_spasi(ktp_baru) != normalisasi_spasi(ktp_lama),
                "rules_before": len(parsed["aturan"]),
                "rules_after": len(rapi["aturan"]),
                "rules_merged": int(rapi["stats"]["rules_merged"]),
                "changelog_dropped": int(rapi["stats"]["changelog_dropped"]),
                "struktur_pruned": list(rapi["stats"]["struktur_pruned_items"]),
                "polarity_conflicts": list(rapi["stats"]["polarity_conflicts"]),
                "ktp_after": ktp_baru,
            }
        )

    caps = laci_capabilities(conn)
    et_sel = "COALESCE(entry_type, 'SOLUTION') AS entry_type" if caps["has_entry_type"] else "'SOLUTION' AS entry_type"
    prov_sel = "COALESCE(provenance, 'INFERRED') AS provenance" if caps["has_cognitive"] else "'INFERRED' AS provenance"
    rows = conn.execute(
        f"""
        SELECT id, tag_masalah, solusi_paten, COALESCE(is_stale, 0) AS is_stale,
               COALESCE(hit_count, 0) AS hit_count, {prov_sel}, {et_sel}
        FROM laci_arsip
        WHERE kode_proyek = ? AND COALESCE(is_stale, 0) = 0
        ORDER BY id ASC
        """,
        (kode,),
    ).fetchall()

    laci_to_stale: list[dict[str, Any]] = []
    laci_to_decision: list[dict[str, Any]] = []
    laci_text_cleaned: list[dict[str, Any]] = []

    for r in rows:
        sid = int(r["id"])
        tags = str(r["tag_masalah"] or "")
        teks_lama = str(r["solusi_paten"] or "")
        et_lama = normalisasi_entry_type(r["entry_type"])
        prov_lama = str(r["provenance"] or "INFERRED").upper()
        hits_lama = int(r["hit_count"] or 0)
        klas = klasifikasi_entri_laci(teks_lama, tags)
        if klas is None:
            # Lindungi entri terverifikasi manual/terbukti (VERIFIED / hit_count>=1) agar tidak salah di-stale
            # kecuali bila teksnya memang murni status rilis/changelog tanpa nilai teknis.
            if prov_lama == "VERIFIED" and hits_lama >= 1 and et_lama == ENTRY_TYPE_DECISION:
                continue
            laci_to_stale.append({"id": sid, "tag_masalah": tags, "preview": teks_lama[:120]})
            continue
        teks_bersih = bersihkan_klausa_efemeral(teks_lama)
        # Hanya promosikan SOLUTION -> DECISION; JANGAN menurunkan DECISION eksplisit kembali ke SOLUTION
        if et_lama == ENTRY_TYPE_SOLUTION and klas == ENTRY_TYPE_DECISION:
            laci_to_decision.append(
                {"id": sid, "tag_masalah": tags, "from_type": et_lama, "to_type": klas, "preview": teks_bersih[:120]}
            )
        if teks_bersih and normalisasi_spasi(teks_bersih) != normalisasi_spasi(teks_lama):
            laci_text_cleaned.append(
                {"id": sid, "tag_masalah": tags, "before": teks_lama, "after": teks_bersih}
            )

    return {
        "kode_proyek": kode,
        "workspace": str(ws) if ws else "",
        "active_sleep_cycle": _ada_batch_aktif(conn, kode),
        "ktp": ktp_plan,
        "laci_scanned": len(rows),
        "laci_to_stale": laci_to_stale,
        "laci_to_decision": laci_to_decision,
        "laci_text_cleaned": laci_text_cleaned,
        "has_changes": bool(ktp_plan["changed"] or laci_to_stale or laci_to_decision or laci_text_cleaned),
        "team_sync_warning": _cek_peringatan_hmac_team(ws),
    }


def eksekusi_cleanup_proyek(
    db_path: str | None,
    kode_proyek: str,
    path_workspace: str | None = None,
    *,
    backup_dir: str | Path | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Menjalankan `karjimut cleanup` (default dry-run; `--apply` dengan backup WAL & lock guard)."""
    settings = get_settings()
    resolved_db = db_path or settings.db_path
    kode = normalisasi_kode_proyek(kode_proyek)

    with koneksi(resolved_db) as conn:
        plan = rencanakan_cleanup_proyek(conn, kode, path_workspace=path_workspace)
        if not apply or not plan["has_changes"]:
            return {
                **plan,
                "applied": False,
                "backup_path": "",
                "team_exported_path": "",
            }

        # 1. Cek kunci Sleep Cycle aktif di dalam transaksi singkat sebelum backup
        with transaksi(conn):
            if _ada_batch_aktif(conn, kode):
                raise RuntimeError(
                    f"Sleep Cycle sedang berjalan pada proyek '{kode}' (status_rangkum=1). "
                    f"Tunggu selesai sebelum menjalankan cleanup --apply."
                )

        # 2. Backup WAL-safe via sqlite3.Connection.backup()
        if resolved_db != ":memory:":
            bdir = Path(backup_dir).resolve() if backup_dir else (Path(resolved_db).resolve().parent / "backups")
            backup_fp = _backup_sqlite_wal_aman(conn, bdir, Path(resolved_db).name)
            backup_path_str = str(backup_fp)
        else:
            backup_path_str = ""

        # 3. Terapkan mutasi atomik di dalam BEGIN IMMEDIATE (re-check lock)
        caps = laci_capabilities(conn)
        cleaned_map = {int(x["id"]): str(x["after"]) for x in plan["laci_text_cleaned"]}
        retype_map = {int(x["id"]): str(x["to_type"]) for x in plan["laci_to_decision"]}
        stale_ids = [int(x["id"]) for x in plan["laci_to_stale"]]

        with transaksi(conn):
            if _ada_batch_aktif(conn, kode):
                raise RuntimeError(
                    f"Sleep Cycle baru saja dimulai pada proyek '{kode}'; cleanup dibatalkan secara aman."
                )
            if plan["ktp"]["changed"]:
                terapkan_ktp_baru(
                    conn,
                    kode,
                    plan["ktp"]["ktp_after"],
                    settings.ktp_max_tokens,
                    simpan_snapshot=True,
                    terapkan_higienitas=False,
                )
            for sid in stale_ids:
                conn.execute(
                    "UPDATE laci_arsip SET is_stale = 1 WHERE id = ? AND kode_proyek = ?",
                    (sid, kode),
                )
            for sid, new_type in retype_map.items():
                if caps["has_entry_type"]:
                    conn.execute(
                        "UPDATE laci_arsip SET entry_type = ?, embedding_backend = NULL WHERE id = ? AND kode_proyek = ?",
                        (new_type, sid, kode),
                    )
            for sid, new_text in cleaned_map.items():
                conn.execute(
                    "UPDATE laci_arsip SET solusi_paten = ?, embedding_backend = NULL WHERE id = ? AND kode_proyek = ?",
                    (new_text, sid, kode),
                )
            konflik = plan["ktp"]["polarity_conflicts"]
            ringkas_konflik = format_ringkas_konflik_polaritas(konflik)
            try:
                ada_audit = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_drift_memori'"
                ).fetchone()
                if ada_audit:
                    existing_audit = conn.execute(
                        "SELECT ktp_drift_ringkas, jumlah_solusi_drift, jumlah_ktp_drift, sumber_indeks "
                        "FROM audit_drift_memori WHERE kode_proyek = ?",
                        (kode,),
                    ).fetchone()
                    if ringkas_konflik:
                        # Jangan menimpa/menghapus temuan AST drift yang sudah ada!
                        if existing_audit is not None and str(existing_audit["sumber_indeks"] or "").upper() != "HYGIENE":
                            prev_txt = str(existing_audit["ktp_drift_ringkas"] or "").strip()
                            prev_clean = prev_txt.split("Indikasi konflik polaritas")[0].strip()
                            gab_txt = f"{prev_clean} {ringkas_konflik}".strip() if prev_clean else ringkas_konflik
                            conn.execute(
                                """
                                UPDATE audit_drift_memori
                                SET ktp_drift_ringkas = ?, waktu_audit = CURRENT_TIMESTAMP
                                WHERE kode_proyek = ?
                                """,
                                (gab_txt, kode),
                            )
                        else:
                            conn.execute(
                                """
                                INSERT OR REPLACE INTO audit_drift_memori
                                    (kode_proyek, ktp_drift_ringkas, jumlah_solusi_drift, jumlah_ktp_drift, sumber_indeks, waktu_audit)
                                VALUES (?, ?, 0, ?, 'HYGIENE', CURRENT_TIMESTAMP)
                                """,
                                (kode, ringkas_konflik, len(konflik)),
                            )
                    elif existing_audit is not None and str(existing_audit["sumber_indeks"] or "").upper() == "HYGIENE":
                        conn.execute("DELETE FROM audit_drift_memori WHERE kode_proyek = ?", (kode,))
            except sqlite3.Error:
                pass

        # 4. Operasi berat (vektor & ekspor tim) di luar transaksi BEGIN IMMEDIATE
        try:
            from .embedding import sinkron_vektor_laci_arsip

            sinkron_vektor_laci_arsip(conn, limit=200, kode_proyek=kode)
        except Exception as exc_vec:
            logger.debug("Sinkron vektor pasca cleanup dilewati: %s", exc_vec)

        ws_eff = plan["workspace"] or path_workspace
        # Hanya ekspor ulang team_memory.json bila workspace memang sudah mengaktifkan Team Sync
        exported_path = ""
        if ws_eff:
            ws_p = Path(str(ws_eff))
            team_aktif = (
                (ws_p / ".karjimut" / "team_memory.json").is_file()
                or (ws_p / ".sleep-mcp" / "team_memory.json").is_file()
                or bool(ambil_team_secret(str(ws_p)))
            )
            if team_aktif:
                exported_path = ekspor_memori_tim(conn, kode, str(ws_p), sinkron_legacy=False) or ""
        return {
            **plan,
            "applied": True,
            "backup_path": backup_path_str,
            "team_exported_path": exported_path,
        }
