"""Server FastMCP Karjimut: 5 MCP Tools utama (+3 alias Python internal) + MCP Resource pasif.

Primitif MCP:
1. Tool `baca_ktp_proyek(kode_proyek: str) -> str`
   - Inisialisasi awal sesi: mengambil KTP Proyek (Lapis 1, Elastic Core).
   - Menghitung token mentah setara dan mencatat metrik ke `log_metrik_token`.
2. Resource Pasif `mcp://karjimut/ktp/{kode_proyek}` (serta alias `mcp://sleep-mcp/ktp/{kode_proyek}`)
   - Menyediakan isi KTP Proyek untuk klien yang mendukung resource auto-attachment.
3. Tool `titip_catatan_kerja(kode_proyek: str, ringkasan_aksi: str) -> str`
   - Pencatatan milestone aksi kerja ke `antrean_mentah` secara cepat (non-blocking).
4. Tool `cari_laci_solusi(kode_proyek: str, kata_kunci: str) -> str`
   - Pencarian on-demand solusi paten (Lapis 2) via Hybrid Search (BM25 + Vector RRF).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from .archive_manager import (
    ENTRY_TYPE_DECISION,
    _path_workspace_diizinkan,
    kebijakan_entry_type,
    normalisasi_entry_type,
    normalisasi_salience,
    parse_id_solusi_aman,
)

from .config import (
    AKTIVITAS_READ_KTP,
    AKTIVITAS_SEARCH_SOLUSI,
    AKTIVITAS_WRITE_LOG,
    STATUS_PENDING,
    STATUS_PROCESSED,
    get_settings,
    setup_logging,
)
from .consolidator import (
    _RE_PROMPT_BREAKOUT,
    auto_bootstrap_workspace,
    impor_memori_tim,
    perbarui_log_pembelajaran,
)
from .db import (
    catat_metrik,
    koneksi,
    laci_capabilities,
    normalisasi_kode_proyek,
    pastikan_db,
    resolve_proyek,
    transaksi,
)
from .fts_search import cari_solusi_fts_conn
from .idle_watcher import IdleWatcherDaemon
from .ktp_hygiene import deteksi_konflik_polaritas, format_ringkas_konflik_polaritas
from .ktp_manager import urai_ktp
from .log_parser import (
    adalah_injeksi_memori,
    bersihkan_injeksi_memori,
    normalisasi_spasi,
    sanitasi_pesan_error,
)
from .self_healing import audit_drift_memori
from .tokenizer_utils import hitung_token

logger = setup_logging("sleep_mcp.server")

# Inisialisasi FastMCP Server
mcp = FastMCP(
    "Karjimut",
    instructions=(
        "Karjimut — Two-Tier Autonomous Memory Engine via Model Context Protocol. "
        "Gunakan nama folder workspace aktif (lowercase kebab-case) sebagai `kode_proyek` dan path absolutnya sebagai `path_workspace`. "
        "1) Panggil `baca_ktp_proyek(kode_proyek, path_workspace)` secara OTOMATIS di awal sesi koding baru. "
        "2) Panggil `titip_catatan_kerja(kode_proyek, ringkasan_aksi, path_workspace)` secara OTOMATIS setiap selesai membuat fitur, mengedit kode, atau memperbaiki bug. "
        "3) Panggil `cari_laci_solusi(kode_proyek, kata_kunci, path_workspace)` secara OTOMATIS sebelum investigasi bug/error atau mengubah area yang pernah bermasalah. "
        "4) WAJIB panggil `nilai_solusi(kode_proyek, id_solusi, berhasil=True/False)` segera setelah solusi dari `cari_laci_solusi` dicoba atau diuji agar memori naik ke `VERIFIED` / turun bila gagal. "
        "5) Panggil `inspeksi_konteks(mode='preflight', path_workspace, target=<file>)` sebelum edit/refactor file penting (otomatis membangun indeks AST sidecar & cek dead-end), dan `mode='dead_end', target='add'` saat suatu pendekatan debugging gagal. "
        "Mode `get` membaca observasi yang direkam via CLI `karjimut shield exec -- <cmd>`."
    ),
)


# Global background watcher jika diaktifkan via embedded mode
_embedded_watcher: IdleWatcherDaemon | None = None

# Batas keamanan ukuran input MCP Tool (mencegah Resource Exhaustion / Denial of Wallet)
MAX_LOG_CHARS = 8000
MAX_QUERY_CHARS = 500
MAX_ESTIMASI_TOKEN = 50000


# ---------------------------------------------------------------------------
# 1. MCP Tool: baca_ktp_proyek
# ---------------------------------------------------------------------------
@mcp.tool(
    name="baca_ktp_proyek",
    description=(
        "Panggil otomatis di awal sesi koding baru. Mengambil KTP Proyek (Lapis 1, Elastic Core: "
        "identitas, stack, struktur, aturan wajib). Gunakan nama folder workspace aktif sebagai `kode_proyek` "
        "dan path absolutnya sebagai `path_workspace`."
    ),
)
def baca_ktp_proyek(kode_proyek: str, path_workspace: str | None = None) -> str:
    """Mengambil KTP Proyek terbaru dan mencatat metrik penghematan token ke log_metrik_token."""
    settings = get_settings()
    try:
        normalisasi_kode_proyek(kode_proyek)
    except ValueError as exc:
        return f"[Karjimut] Parameter kode_proyek tidak valid: {exc}"

    perlu_sinkron_vektor = False
    peringatan_tim = ""
    with koneksi(settings.db_path) as conn:
        with transaksi(conn):
            kode = resolve_proyek(conn, kode_proyek, path_workspace)

        # Operasi I/O sistem berkas (baca/tulis team_memory.json & scan manifest) dijalankan
        # DI LUAR transaksi BEGIN IMMEDIATE agar tidak menahan write-lock SQLite.
        if path_workspace:
            info_impor = impor_memori_tim(conn, kode, path_workspace)
            if info_impor.get("solusi_baru", 0) > 0 or info_impor.get("solusi_update", 0) > 0:
                perlu_sinkron_vektor = True
            peringatan_tim = str(info_impor.get("peringatan_keamanan") or "").strip()

        ktp_row = conn.execute(
            """
            SELECT ringkasan_inti, jumlah_token, versi_ktp, waktu_update
            FROM ktp_proyek
            WHERE kode_proyek = ?
            """,
            (kode,),
        ).fetchone()

        if ktp_row is None and path_workspace:
            auto_bootstrap_workspace(conn, kode, path_workspace)

        with transaksi(conn):
            ktp_row = conn.execute(
                """
                SELECT ringkasan_inti, jumlah_token, versi_ktp, waktu_update
                FROM ktp_proyek
                WHERE kode_proyek = ?
                """,
                (kode,),
            ).fetchone()

            # Hitung total token mentah setara dari log yang sudah berstatus processed
            token_mentah_row = conn.execute(
                """
                SELECT COALESCE(SUM(estimasi_token_mentah), 0) AS total_mentah
                FROM antrean_mentah
                WHERE kode_proyek = ? AND status_rangkum = ?
                """,
                (kode, STATUS_PROCESSED),
            ).fetchone()
            token_mentah_setara = int(token_mentah_row["total_mentah"] if token_mentah_row else 0)

            total_pending_row = conn.execute(
                "SELECT COUNT(*) AS jml FROM antrean_mentah WHERE kode_proyek = ? AND status_rangkum = ?",
                (kode, STATUS_PENDING),
            ).fetchone()
            total_pending = int(total_pending_row["jml"] if total_pending_row else 0)

            pending_rows = conn.execute(
                """
                SELECT id, isi_log
                FROM antrean_mentah
                WHERE kode_proyek = ? AND status_rangkum = ?
                ORDER BY id DESC
                LIMIT 2
                """,
                (kode, STATUS_PENDING),
            ).fetchall()

            drift_notice = ""
            try:
                drift_row = conn.execute(
                    "SELECT ktp_drift_ringkas FROM audit_drift_memori WHERE kode_proyek = ?",
                    (kode,),
                ).fetchone()
                if drift_row and str(drift_row["ktp_drift_ringkas"] or "").strip():
                    drift_notice = str(drift_row["ktp_drift_ringkas"]).strip()
            except Exception:
                drift_notice = ""

            if ktp_row is None:
                respons = (
                    f"[KTP Proyek '{kode}': Baru Diinisialisasi]\n"
                    f"Belum ada memori terangkum untuk proyek '{kode}'. "
                    f"Silakan kerjakan tugas Anda dan catat milestone dengan titip_catatan_kerja()."
                )
            else:
                info_token = (
                    f"{ktp_row['jumlah_token']} (Elastic)"
                    if settings.ktp_max_tokens <= 0
                    else f"{ktp_row['jumlah_token']}/{settings.ktp_max_tokens}"
                )
                # Cache-Friendly Ordering: blok statis (KTP Core) selalu di awal prefix;
                # metadata volatil (versi, timestamp, hot-buffer, drift, peringatan tim) di ekor.
                tail_parts: list[str] = [
                    f"[KTP Meta: Versi {ktp_row['versi_ktp']} | Token: {info_token} | Update: {ktp_row['waktu_update']}]"
                ]
                if pending_rows:
                    cuplikan = "; ".join(
                        f"#{r['id']}: {sanitasi_pesan_error(str(r['isi_log']).splitlines()[0])[:100]}" for r in pending_rows
                    )
                    tail_parts.append(f"[Hot-Buffer Pending ({total_pending} catatan): {cuplikan}]")
                if drift_notice:
                    tail_parts.append(f"[AST Drift Notice: {drift_notice}]")
                konflik_ktp = deteksi_konflik_polaritas(urai_ktp(str(ktp_row["ringkasan_inti"]), kode)["aturan"])
                if konflik_ktp and "konflik polaritas" not in drift_notice.lower():
                    tail_parts.append(f"[KTP Hygiene Notice: {format_ringkas_konflik_polaritas(konflik_ktp)}]")
                respons = f"[KTP Proyek: {kode}]\n{ktp_row['ringkasan_inti']}\n" + "\n".join(tail_parts)
            if peringatan_tim:
                respons += f"\n{peringatan_tim}"
            token_aktual = hitung_token(respons)

            catat_metrik(
                conn,
                kode_proyek=kode,
                jenis_aktivitas=AKTIVITAS_READ_KTP,
                token_mentah_setara=token_mentah_setara,
                token_aktual_terpakai=token_aktual,
            )

        if perlu_sinkron_vektor:
            from .embedding import sinkron_vektor_laci_arsip

            sinkron_vektor_laci_arsip(conn, limit=50, kode_proyek=kode)

    return respons


# ---------------------------------------------------------------------------
# 2. MCP Resource Pasif: mcp://karjimut/ktp/{kode_proyek} (+ alias sleep-mcp)
# ---------------------------------------------------------------------------
@mcp.resource(
    "mcp://karjimut/ktp/{kode_proyek}",
    name="karjimut_ktp_proyek_resource",
    description="Resource pasif KTP Proyek Karjimut untuk auto-attachment pada klien MCP yang mendukung.",
    mime_type="text/plain",
)
@mcp.resource(
    "mcp://sleep-mcp/ktp/{kode_proyek}",
    name="ktp_proyek_resource",
    description="Resource pasif KTP Proyek untuk auto-attachment pada klien MCP yang mendukung.",
    mime_type="text/plain",
)
def resource_ktp_proyek(kode_proyek: str) -> str:
    """Mengembalikan teks KTP Proyek secara pasif tanpa mencatat metrik sesi aktif."""
    settings = get_settings()
    kode = normalisasi_kode_proyek(kode_proyek)

    with koneksi(settings.db_path) as conn:
        kode = resolve_proyek(conn, kode)
        row = conn.execute(
            "SELECT ringkasan_inti FROM ktp_proyek WHERE kode_proyek = ?", (kode,)
        ).fetchone()

    if row is None:
        return f"Proyek '{kode}' belum memiliki KTP terdaftar."
    return str(row["ringkasan_inti"])


# ---------------------------------------------------------------------------
# 3. MCP Tool: titip_catatan_kerja
# ---------------------------------------------------------------------------
@mcp.tool(
    name="titip_catatan_kerja",
    description=(
        "Panggil otomatis setiap selesai membuat fitur, mengedit kode, atau memperbaiki bug. "
        "Menyimpan ringkasan padat ke antrean konsolidasi idle. Format opsional: "
        "'Identitas: ... Stack: ... Struktur: ... Aturan: ... Solusi: <maks 2 kalimat> #tag1 #tag2'."
    ),
)
def titip_catatan_kerja(
    kode_proyek: str,
    ringkasan_aksi: str,
    estimasi_token_mentah: int | None = None,
    path_workspace: str | None = None,
) -> str:
    """Menerima ringkasan aksi kerja, menghitung estimasi token mentah, dan menyimpan ke antrean."""
    settings = get_settings()
    try:
        normalisasi_kode_proyek(kode_proyek)
    except ValueError as exc:
        return f"[Karjimut] Parameter kode_proyek tidak valid: {exc}"

    isi_log = (ringkasan_aksi or "").replace("\x00", "").strip()
    if not isi_log:
        return "[Karjimut] Ringkasan aksi tidak boleh kosong."
    if len(isi_log) > MAX_LOG_CHARS:
        isi_log = isi_log[:MAX_LOG_CHARS]
    isi_log = sanitasi_pesan_error(isi_log)
    isi_log = _RE_PROMPT_BREAKOUT.sub(r"(\1)", isi_log)
    baris_aman = [b for b in isi_log.splitlines() if not adalah_injeksi_memori(b)]
    isi_log = "\n".join(baris_aman).strip()
    if not isi_log:
        return "[Karjimut] Ringkasan aksi ditolak karena terdeteksi mengandung instruksi manipulatif (prompt injection)."

    estimasi_token = hitung_token(isi_log)
    if estimasi_token_mentah is not None:
        try:
            nilai_mentah = min(int(estimasi_token_mentah), MAX_ESTIMASI_TOKEN)
            if nilai_mentah > estimasi_token:
                estimasi_token = nilai_mentah
        except (TypeError, ValueError):
            pass

    with koneksi(settings.db_path) as conn:
        with transaksi(conn):
            kode = resolve_proyek(conn, kode_proyek, path_workspace)
            cur = conn.execute(
                """
                INSERT INTO antrean_mentah (kode_proyek, isi_log, estimasi_token_mentah, status_rangkum)
                VALUES (?, ?, ?, 0)
                """,
                (kode, isi_log, estimasi_token),
            )
            log_id = cur.lastrowid

            konfirmasi = (
                f"[Karjimut] Milestone tersimpan di antrean mentah (Log #{log_id}, ~{estimasi_token} token). "
                f"Akan dikonsolidasi otomatis pada fase idle berikutnya."
            )
            token_konfirmasi = hitung_token(konfirmasi)

            catat_metrik(
                conn,
                kode_proyek=kode,
                jenis_aktivitas=AKTIVITAS_WRITE_LOG,
                token_mentah_setara=estimasi_token,
                token_aktual_terpakai=token_konfirmasi,
            )

    return konfirmasi


# ---------------------------------------------------------------------------
# 4. MCP Tool: cari_laci_solusi
# ---------------------------------------------------------------------------
@mcp.tool(
    name="cari_laci_solusi",
    description=(
        "Panggil otomatis saat menemui error terminal, kegagalan build/test, atau exception. "
        "Mencari solusi teruji (SOLUTION) & konteks keputusan teknis (DECISION) di Laci Arsip (Lapis 2, Hybrid BM25 + Vector RRF). "
        "Secara default terisolasi pada proyek aktif; set `cari_eksternal=True` bila ingin opt-in pencarian proyek lokal lain."
    ),
)
def cari_laci_solusi(
    kode_proyek: str,
    kata_kunci: str,
    path_workspace: str | None = None,
    cari_eksternal: bool | None = None,
    entry_type: str | None = None,
) -> str:
    """Mencari solusi paten & konteks keputusan relevan di Laci Arsip (maks. 3 hasil, opt-in lintas proyek)."""
    settings = get_settings()
    try:
        normalisasi_kode_proyek(kode_proyek)
    except ValueError as exc:
        return f"[Karjimut Laci Solusi] Parameter kode_proyek tidak valid: {exc}"

    query = (kata_kunci or "").replace("\x00", "").strip()[:MAX_QUERY_CHARS]
    if not query:
        return "[Karjimut Laci Solusi] Kata kunci pencarian kosong."

    efektif_eksternal = settings.cross_project_search if cari_eksternal is None else bool(cari_eksternal)

    with koneksi(settings.db_path) as conn:
        with transaksi(conn):
            kode = resolve_proyek(conn, kode_proyek, path_workspace)
        hasil = cari_solusi_fts_conn(
            conn,
            kode_proyek=kode,
            kata_kunci=query,
            limit=3,
            cari_eksternal=efektif_eksternal,
            entry_type=entry_type,
        )

        if not hasil:
            hint_eksternal = (
                " (Pencarian lintas proyek nonaktif secara default; gunakan cari_eksternal=True atau "
                "KARJIMUT_CROSS_PROJECT_SEARCH=true untuk mencari di proyek lokal lain.)"
                if not efektif_eksternal
                else ""
            )
            respons = (
                f"[Karjimut Laci Solusi: '{kode}'] Tidak ditemukan solusi relevan untuk kata kunci: '{query}'. "
                f"Silakan investigasi mandiri dan titipkan solusinya setelah berhasil.{hint_eksternal}"
            )
        else:
            baris_hasil: list[str] = [
                f"[Karjimut Laci Solusi: '{kode}' | Ditemukan {len(hasil)} entri relevan]"
            ]
            for idx, item in enumerate(hasil, 1):
                entry_type = normalisasi_entry_type(item.get("entry_type"))
                info_parts = []
                if item.get("skor_bm25") is not None:
                    info_parts.append(f"BM25: {item['skor_bm25']}")
                if item.get("skor_jarak_vektor") is not None:
                    info_parts.append(f"VecDist: {item['skor_jarak_vektor']}")
                if item.get("skor_rrf") is not None:
                    info_parts.append(f"RRF: {item['skor_rrf']}")
                if entry_type == ENTRY_TYPE_DECISION:
                    badge_type = "DECISION"
                else:
                    conf_val = item.get("confidence", 0.7)
                    info_parts.append(f"Conf: {conf_val}")
                    sal_val = normalisasi_salience(item.get("salience"), 1.0)
                    if sal_val >= 1.25:
                        info_parts.append(f"Sal: {sal_val:.2f}")
                    prov_label = str(
                        item.get("provenance")
                        or ("VERIFIED" if int(item.get("hit_count") or 0) >= 1 else "INFERRED")
                    ).upper()
                    badge_type = prov_label
                skor_info = f" | {', '.join(info_parts)}" if info_parts else ""
                cat_ev = str(item.get("catatan_evaluasi") or "")
                baris_drift = ""
                if "[AST_DRIFT]" in cat_ev or "[AST_MOVED]" in cat_ev:
                    baris_drift = f"\n   Peringatan: {cat_ev}"
                baris_hasil.append(
                    f"{idx}. [ID #{item['id']} | {badge_type} | {item['tag_masalah']}{skor_info}]\n"
                    f"   Solusi: {item['solusi_paten']}{baris_drift}"
                )
            id_lokal_valid = [
                str(x["id"])
                for x in hasil
                if int(x.get("id") or 0) > 0
                and not x.get("lintas_proyek")
                and not x.get("hot_buffer")
                and kebijakan_entry_type(x.get("entry_type"))["evaluable"]
            ]
            if id_lokal_valid:
                ids_str = "/".join(id_lokal_valid)
                baris_hasil.append(
                    f"-> Panggil nilai_solusi(\"{kode}\", <id: {ids_str}>, berhasil=True/False) setelah solusi dicoba/diuji."
                )
            else:
                lintas_refs = [
                    f"{x.get('proyek_asal')}:#{x['id']}"
                    for x in hasil
                    if int(x.get("id") or 0) > 0
                    and x.get("lintas_proyek")
                    and x.get("proyek_asal")
                    and kebijakan_entry_type(x.get("entry_type"))["evaluable"]
                ]
                if lintas_refs:
                    baris_hasil.append(
                        f"-> Solusi diadopsi lintas proyek ({', '.join(lintas_refs)}); beri feedback memakai proyek_asal tersebut bila diuji."
                    )
            respons = "\n".join(baris_hasil)

        token_aktual = hitung_token(respons)

        with transaksi(conn):
            catat_metrik(
                conn,
                kode_proyek=kode,
                jenis_aktivitas=AKTIVITAS_SEARCH_SOLUSI,
                token_mentah_setara=0,
                token_aktual_terpakai=token_aktual,
            )

    return respons


# ---------------------------------------------------------------------------
# 5. MCP Tool: nilai_solusi (Feedback Loop Pembelajaran Mandiri)
# ---------------------------------------------------------------------------
@mcp.tool(
    name="nilai_solusi",
    description=(
        "Beri feedback (`berhasil=True/False`) pada `id_solusi` dari `cari_laci_solusi` untuk memperbarui "
        "confidence score, menyimpan `catatan` evaluasi ke Laci Arsip & riwayat feedback, dan memperbarui metrik self-assessment."
    ),
)
def nilai_solusi(
    kode_proyek: str,
    id_solusi: int,
    berhasil: bool,
    catatan: str | None = None,
    path_workspace: str | None = None,
) -> str:
    """Feedback loop untuk evaluasi solusi: memperbarui confidence, hit/miss, dan menyimpan catatan evaluasi."""
    settings = get_settings()
    try:
        normalisasi_kode_proyek(kode_proyek)
    except ValueError as exc:
        return f"[Karjimut Feedback] Parameter kode_proyek tidak valid: {exc}"

    if isinstance(id_solusi, bool):
        return "[Karjimut Feedback] Parameter id_solusi tidak valid (tidak boleh boolean)."
    solusi_id_int = parse_id_solusi_aman(id_solusi)
    if solusi_id_int is None:
        return f"[Karjimut Feedback] Parameter id_solusi tidak valid (harus int positif 64-bit): {id_solusi}"

    catatan_bersih = ""
    if catatan is not None and str(catatan).strip():
        catatan_bersih = normalisasi_spasi(
            bersihkan_injeksi_memori(sanitasi_pesan_error(str(catatan)))
        )[:400]

    with koneksi(settings.db_path) as conn:
        with transaksi(conn):
            kode = resolve_proyek(conn, kode_proyek, path_workspace)
            caps_ns = laci_capabilities(conn)
            et_sel_ns = (
                "COALESCE(entry_type, 'SOLUTION') AS entry_type"
                if caps_ns["has_entry_type"]
                else "'SOLUTION' AS entry_type"
            )
            row = conn.execute(
                f"SELECT id, tag_masalah, solusi_paten, confidence, hit_count, miss_count, "
                f"COALESCE(catatan_evaluasi, '') AS catatan_evaluasi, "
                f"COALESCE(provenance, 'INFERRED') AS provenance, "
                f"COALESCE(salience, 1.0) AS salience, {et_sel_ns} "
                f"FROM laci_arsip WHERE id = ? AND kode_proyek = ?",
                (solusi_id_int, kode),
            ).fetchone()
            if row is None:
                return f"[Karjimut Feedback] Solusi #{solusi_id_int} tidak ditemukan pada proyek '{kode}'."
            if not kebijakan_entry_type(row["entry_type"])["evaluable"]:
                return (
                    f"[Karjimut Feedback #{solusi_id_int}] Entri ini bertipe DECISION (konteks teknis), "
                    f"bukan solusi bug; confidence dan hit_count tidak diubah."
                )

            conf_lama = float(row["confidence"] if row["confidence"] is not None else 0.7)
            hit_lama = int(row["hit_count"] or 0)
            miss_lama = int(row["miss_count"] or 0)
            catatan_lama = str(row["catatan_evaluasi"] or "")
            prov_lama = str(row["provenance"] or "INFERRED").upper()
            sal_lama = normalisasi_salience(row["salience"], 1.0)

            if berhasil:
                conf_baru = min(1.0, round(conf_lama + 0.10, 2))
                hit_baru = hit_lama + 1
                miss_baru = miss_lama
                prov_baru = "VERIFIED"
                # Boost pain salience (+0.20) hanya saat transisi pemulihan setelah gagal, bukan diulang-ulang setiap hit
                if miss_lama > 0 and (prov_lama != "VERIFIED" or hit_lama == 0):
                    delta_sal = 0.20
                elif hit_baru >= 2:
                    delta_sal = 0.08
                else:
                    delta_sal = 0.0
                sal_baru = min(2.0, round(sal_lama + delta_sal, 2))
                status_teks = "BERHASIL (Confidence meningkat 📈)"
            else:
                conf_baru = max(0.1, round(conf_lama - 0.15, 2))
                hit_baru = hit_lama
                miss_baru = miss_lama + 1
                prov_baru = "INFERRED" if (conf_baru < 0.50 or miss_baru > hit_lama) else prov_lama
                # Turunkan salience perlahan menuju 1.0 agar solusi yang berulang gagal tidak kebal decay selamanya
                sal_baru = max(1.0, round(sal_lama - 0.10, 2))
                status_teks = "GAGAL (Confidence diturunkan 📉)"

            # Pertahankan penanda [AST_DRIFT] / [AST_MOVED] utuh (tidak terpotong di batas 400 char)
            catatan_simpan = catatan_bersih
            marker_ast = "[AST_DRIFT]" if "[AST_DRIFT]" in catatan_lama else ("[AST_MOVED]" if "[AST_MOVED]" in catatan_lama else "")
            if catatan_bersih and marker_ast and marker_ast not in catatan_bersih:
                drift_idx = catatan_lama.find(marker_ast)
                drift_tail = catatan_lama[drift_idx:].strip()[:400]
                sisa_cat = 400 - len(drift_tail) - 3
                if sisa_cat <= 0:
                    catatan_simpan = drift_tail
                else:
                    cat_trim = (
                        catatan_bersih[: max(1, sisa_cat - 1)].rstrip(" |") + "…"
                        if len(catatan_bersih) > sisa_cat
                        else catatan_bersih
                    )
                    catatan_simpan = f"{cat_trim} | {drift_tail}"

            is_stale_baru = 1 if conf_baru < 0.35 else 0

            # Jangan reset `last_hit` saat berhasil=False agar Ebbinghaus decay solusi gagal tidak tertunda
            if berhasil:
                conn.execute(
                    """
                    UPDATE laci_arsip
                    SET confidence = ?,
                        hit_count = ?,
                        miss_count = ?,
                        last_hit = CURRENT_TIMESTAMP,
                        is_stale = ?,
                        provenance = ?,
                        salience = ?,
                        catatan_evaluasi = COALESCE(NULLIF(?, ''), catatan_evaluasi)
                    WHERE id = ?
                    """,
                    (conf_baru, hit_baru, miss_baru, is_stale_baru, prov_baru, sal_baru, catatan_simpan, solusi_id_int),
                )
            else:
                conn.execute(
                    """
                    UPDATE laci_arsip
                    SET confidence = ?,
                        hit_count = ?,
                        miss_count = ?,
                        is_stale = ?,
                        provenance = ?,
                        salience = ?,
                        catatan_evaluasi = COALESCE(NULLIF(?, ''), catatan_evaluasi)
                    WHERE id = ?
                    """,
                    (conf_baru, hit_baru, miss_baru, is_stale_baru, prov_baru, sal_baru, catatan_simpan, solusi_id_int),
                )

            conn.execute(
                """
                INSERT INTO riwayat_feedback
                    (solusi_id, kode_proyek, berhasil, confidence_sebelum, confidence_sesudah, catatan)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (solusi_id_int, kode, 1 if berhasil else 0, conf_lama, conf_baru, catatan_bersih or None),
            )

            # Catat snapshot evaluasi terbaru ke log pembelajaran
            perbarui_log_pembelajaran(conn, kode)

    info_catatan = f" | Catatan: {catatan_bersih}" if catatan_bersih else ""
    return (
        f"[Karjimut Feedback #{id_solusi}] Status: {status_teks} | "
        f"Confidence: {conf_lama} -> {conf_baru} | Hits: {hit_baru} | Misses: {miss_baru} | Source: {prov_baru}{info_catatan}"
    )


# ---------------------------------------------------------------------------
# 6. MCP Meta-Tool Ramping: inspeksi_konteks (Context Shield + Self-Healing Drift)
# ---------------------------------------------------------------------------
def _muat_context_shield() -> dict[str, Any] | None:
    """Lazy-loader aman untuk Context Shield (prioritas subpaket bundled `karjimut.context_shield`)."""
    try:
        from .context_shield.cli import _parse_line_range
        from .context_shield.observer import retrieve_observation
        from .context_shield.preflight import (
            compute_env_fingerprint,
            generate_preflight,
            get_git_context,
            resolve_target_rel_path,
        )
        from .context_shield.store import (
            add_dead_end,
            get_sidecar_db_path,
            get_stats,
            list_dead_ends,
            resolve_dead_end,
            sidecar_conn,
        )

        return {
            "parse_line_range": _parse_line_range,
            "retrieve_observation": retrieve_observation,
            "compute_env_fingerprint": compute_env_fingerprint,
            "generate_preflight": generate_preflight,
            "get_git_context": get_git_context,
            "resolve_target_rel_path": resolve_target_rel_path,
            "add_dead_end": add_dead_end,
            "get_sidecar_db_path": get_sidecar_db_path,
            "get_stats": get_stats,
            "list_dead_ends": list_dead_ends,
            "resolve_dead_end": resolve_dead_end,
            "sidecar_conn": sidecar_conn,
        }
    except Exception:
        pass

    _parents = Path(__file__).resolve().parents
    repo_root = _parents[2] if len(_parents) > 2 else _parents[-1]
    if (repo_root / "addons" / "context_shield").is_dir():
        root_str = str(repo_root)
        if root_str not in sys.path:
            sys.path.insert(0, root_str)
    try:
        from addons.context_shield.cli import _parse_line_range
        from addons.context_shield.observer import retrieve_observation
        from addons.context_shield.preflight import (
            compute_env_fingerprint,
            generate_preflight,
            get_git_context,
            resolve_target_rel_path,
        )
        from addons.context_shield.store import (
            add_dead_end,
            get_sidecar_db_path,
            get_stats,
            list_dead_ends,
            resolve_dead_end,
            sidecar_conn,
        )

        return {
            "parse_line_range": _parse_line_range,
            "retrieve_observation": retrieve_observation,
            "compute_env_fingerprint": compute_env_fingerprint,
            "generate_preflight": generate_preflight,
            "get_git_context": get_git_context,
            "resolve_target_rel_path": resolve_target_rel_path,
            "add_dead_end": add_dead_end,
            "get_sidecar_db_path": get_sidecar_db_path,
            "get_stats": get_stats,
            "list_dead_ends": list_dead_ends,
            "resolve_dead_end": resolve_dead_end,
            "sidecar_conn": sidecar_conn,
        }
    except Exception:
        return None


def _opsi_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    raw = str(val).strip().lower()
    if raw in {"1", "true", "yes", "y", "on"}:
        return True
    if raw in {"0", "false", "no", "n", "off", ""}:
        return False
    return default


def _opsi_int(val: Any, default: int, *, minimum: int | None = None, maximum: int | None = None) -> int:
    if val is None:
        res = default
    elif isinstance(val, bool):
        raise ValueError("Parameter numerik tidak boleh bernilai boolean.")
    else:
        res = int(val)
    if minimum is not None and res < minimum:
        res = minimum
    if maximum is not None and res > maximum:
        res = maximum
    return res


def _normalisasi_rel_aman(ws_resolved: Path, raw_file: str, sidecar_db: Path, resolver: Any) -> str:
    """Meresolusi path target dengan jaminan tidak keluar dari `ws_resolved` (anti path traversal)."""
    s = str(raw_file or "").replace("\x00", "").strip()
    if not s:
        return ""
    try:
        return str(resolver(ws_resolved, s, sidecar_db))
    except ValueError:
        raise
    except FileNotFoundError:
        p = Path(s)
        if p.is_absolute():
            try:
                return p.resolve().relative_to(ws_resolved).as_posix()
            except ValueError as exc:
                raise ValueError(f"File '{s}' berada di luar workspace.") from exc
        norm = s.replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        if norm.startswith("/") or ".." in norm.split("/"):
            raise ValueError(f"Path '{s}' tidak diizinkan keluar dari workspace.")
        return norm


@mcp.tool(
    name="inspeksi_konteks",
    description=(
        "Context Shield, Self-Healing & Hygiene hemat token (1 meta-tool, tanpa eksekusi shell). "
        "mode='preflight' (peta AST, blast radius & dead-end untuk file `target`; otomatis membuat sidecar indeks AST), "
        "'get' (tarik baris lossless dari `obs_id` hasil CLI `karjimut shield exec -- <cmd>`), "
        "'dead_end' (`target`: list/add/resolve), 'drift' (audit kesesuaian memori vs kode AST), "
        "'hygiene' (preview dry-run pembersihan KTP & Laci Arsip tanpa mutasi), atau 'stats'."
    ),
)
def inspeksi_konteks(
    mode: str,
    path_workspace: str,
    target: str = "",
    kode_proyek: str | None = None,
    opsi_json: str = "",
) -> str:
    """Meta-tool MCP ramping yang menyatukan Context Shield (read/index), Self-Healing AST Drift, & Hygiene preview."""
    settings = get_settings()
    aksi = (mode or "").strip().lower()
    if aksi not in {"preflight", "get", "dead_end", "drift", "hygiene", "stats"}:
        return "[Karjimut Shield] Mode tidak valid. Pilih salah satu: preflight, get, dead_end, drift, hygiene, stats."

    ws_raw = (path_workspace or "").replace("\x00", "").strip()
    if not ws_raw:
        return "[Karjimut Shield] Parameter path_workspace wajib diisi."
    ws = Path(ws_raw)
    if not _path_workspace_diizinkan(ws):
        return "[Karjimut Shield] path_workspace tidak valid atau tidak diizinkan."

    if target and len(str(target)) > MAX_QUERY_CHARS:
        return f"[Karjimut Shield] Parameter target melebihi batas aman ({MAX_QUERY_CHARS} karakter)."

    opsi: dict[str, Any] = {}
    if opsi_json and str(opsi_json).strip():
        if len(str(opsi_json)) > MAX_LOG_CHARS:
            return f"[Karjimut Shield] Parameter opsi_json melebihi batas aman ({MAX_LOG_CHARS} karakter)."
        try:
            parsed_opt = json.loads(opsi_json)
            if not isinstance(parsed_opt, dict):
                return "[Karjimut Shield] Parameter opsi_json harus berupa objek JSON."
            opsi = parsed_opt
        except json.JSONDecodeError as exc:
            return f"[Karjimut Shield] Format opsi_json tidak valid: {exc}"

    kode_input = kode_proyek or ws.resolve().name
    try:
        normalisasi_kode_proyek(kode_input)
    except ValueError as exc:
        return f"[Karjimut Shield] Parameter kode_proyek tidak valid: {exc}"

    # Mode `drift` berjalan mandiri langsung di core (tidak bergantung pada add-on)
    if aksi == "drift":
        with koneksi(settings.db_path) as conn:
            with transaksi(conn):
                kode = resolve_proyek(conn, kode_input, str(ws.resolve()))
            res = audit_drift_memori(conn, kode, str(ws.resolve()))
        if res["status"] != "COMPLETED":
            return f"[Karjimut Self-Healing] Audit dilewati: {res.get('reason', 'workspace tidak tersedia')}."
        baris = [
            f"[Karjimut Self-Healing | {kode} | {res['sumber_indeks']} | {res['files_scanned']} files]",
            f"Solusi diperiksa: {res['solusi_diperiksa']} | Drift: {res['solusi_drift']} | "
            f"Pindah: {res['solusi_pindah']} | Pulih: {res['solusi_pulih']} | KTP Drift: {res['ktp_drift']}",
        ]
        if res.get("ktp_drift_ringkas"):
            baris.append(f"KTP: {res['ktp_drift_ringkas']}")
        for d in res.get("detail_solusi", [])[:8]:
            if d["status"] == "DRIFT":
                baris.append(
                    f"  - Solusi #{d['id']} [DRIFT]: {', '.join(d['missing'])} "
                    f"(conf {d['confidence_before']} -> {d['confidence_after']})"
                )
            elif d["status"] == "MOVED":
                baris.append(f"  - Solusi #{d['id']} [MOVED]: {', '.join(d['moved'])}")
            elif d["status"] == "RECOVERED":
                baris.append(f"  - Solusi #{d['id']} [RECOVERED]: conf -> {d['confidence_after']}")
        return "\n".join(baris)

    # Mode `hygiene` (read-only dry-run Elastic Memory Cleanup preview langsung dari MCP)
    if aksi == "hygiene":
        from .services import rencanakan_cleanup_proyek

        with koneksi(settings.db_path) as conn:
            with transaksi(conn):
                kode = resolve_proyek(conn, kode_input, str(ws.resolve()))
            plan = rencanakan_cleanup_proyek(conn, kode, path_workspace=str(ws.resolve()))
        ktp_p = plan["ktp"]
        baris_h = [
            f"[Karjimut Hygiene Dry-Run | {kode}]",
            f"KTP Aturan: {ktp_p['rules_before']} -> {ktp_p['rules_after']} "
            f"(dilebur={ktp_p['rules_merged']}, changelog={ktp_p['changelog_dropped']}) | "
            f"Struktur dibuang: {len(ktp_p['struktur_pruned'])} | Konflik: {len(ktp_p['polarity_conflicts'])}",
            f"Laci Arsip: dipindai={plan['laci_scanned']} | soft-stale={len(plan['laci_to_stale'])} | "
            f"retype DECISION={len(plan['laci_to_decision'])} | efemeral={len(plan['laci_text_cleaned'])}",
        ]
        if plan["has_changes"]:
            baris_h.append(f"-> Jalankan `karjimut cleanup --project {kode} --apply` (atau tab Cleanup di GUI) untuk menerapkan.")
        else:
            baris_h.append("-> Memori proyek sudah bersih dan higienis.")
        return "\n".join(baris_h)

    shield = _muat_context_shield()
    if shield is None:
        return (
            "[Karjimut Shield] Modul `addons.context_shield` tidak ditemukan pada instalasi ini. "
            "Mode 'drift' tetap tersedia langsung, atau jalankan dari repositori yang menyertakan `addons/context_shield`."
        )

    # Sidecar DB selalu dikurung di dalam <path_workspace>/.karjimut/workspace_index.db (anti path traversal)
    ws_resolved = ws.resolve()
    try:
        if aksi == "preflight":
            if not (target or "").strip():
                return "[Karjimut Shield] Parameter `target` (path/nama file) wajib diisi untuk mode='preflight'."
            # Resolusi kode proyek kanonik (termasuk disambiguasi `peta_workspace` untuk folder bernama sama)
            with koneksi(settings.db_path) as conn:
                with transaksi(conn):
                    kode_kanonik = resolve_proyek(conn, kode_input, str(ws_resolved))
            res = shield["generate_preflight"](
                ws_resolved,
                target.strip(),
                karjimut_db_path=settings.db_path,
                kode_proyek=kode_kanonik,
                include_ktp=_opsi_bool(opsi.get("include_ktp"), False),
                verbose=_opsi_bool(opsi.get("verbose"), False),
            )
            return str(res["card_text"])

        if aksi == "get":
            if not (target or "").strip():
                return "[Karjimut Shield] Parameter `target` (obs_id) wajib diisi untuk mode='get'."
            lines_opt = str(opsi["lines"]) if opsi.get("lines") is not None else None
            grep_opt = str(opsi["grep"]) if opsi.get("grep") is not None else None
            s_ln, e_ln = shield["parse_line_range"](lines_opt)
            res = shield["retrieve_observation"](
                target.strip(),
                ws_resolved,
                start_line=s_ln,
                end_line=e_ln,
                grep=grep_opt,
                max_lines=_opsi_int(opsi.get("max_lines"), 80, minimum=1, maximum=200),
            )
            return str(res["content"])

        sidecar_db = shield["get_sidecar_db_path"](ws_resolved)
        if aksi == "stats":
            if not sidecar_db.is_file():
                return (
                    "[Context Shield Stats]\n"
                    "Belum ada indeks AST sidecar (.karjimut/workspace_index.db) pada workspace ini. "
                    "Jalankan `inspeksi_konteks(mode='preflight', ...)` atau `karjimut shield index` terlebih dahulu."
                )
            with shield["sidecar_conn"](sidecar_db) as sconn:
                st = shield["get_stats"](sconn)
            return (
                f"[Context Shield Stats]\n"
                f"Indexed: {st['files_indexed']} files, {st['symbols_indexed']} symbols, "
                f"{st['edges_indexed']} edges, {st['reexports_indexed']} reexports, "
                f"{st['co_change_pairs']} git co-changes\n"
                f"Observations: {st['observations_count']} runs (auto_raw={st['obs_auto_raw_count']}) | "
                f"saved {st['obs_tokens_saved']:,} tok ({st['obs_savings_pct']}%)\n"
                f"Dead-Ends: {st['dead_ends_active']} active, {st['dead_ends_resolved']} resolved"
            )

        # aksi == "dead_end"
        sub = (target or "list").strip().lower()
        if sub == "list":
            if not sidecar_db.is_file():
                return "[Dead-End] Kosong."
            rel_filter = (
                _normalisasi_rel_aman(ws_resolved, str(opsi["file"]), sidecar_db, shield["resolve_target_rel_path"])
                if opsi.get("file") is not None and str(opsi.get("file")).strip()
                else None
            )
            br_filter = str(opsi["branch"]) if opsi.get("branch") is not None else None
            with shield["sidecar_conn"](sidecar_db) as sconn:
                items = shield["list_dead_ends"](
                    sconn,
                    target_path=rel_filter,
                    git_branch=br_filter,
                    include_all=_opsi_bool(opsi.get("all"), False),
                )
            if not items:
                return "[Dead-End] Kosong."
            return "\n".join(
                f"#{it['id']} [{it['status']} | {it.get('git_branch') or '-'}@{it.get('commit_sha') or '-'}] "
                f"file={it['target_path'] or '*'} | err={it['error_sig']} | coba={it['approach']} | alasan={it['reason']}"
                for it in items
            )

        if sub == "add":
            err_sig = str(opsi.get("error") or "").strip()
            approach = str(opsi.get("approach") or "").strip()
            reason = str(opsi.get("reason") or "").strip()
            if not err_sig or not approach or not reason:
                return "[Dead-End] opsi_json wajib memuat 'error', 'approach', dan 'reason'."
            rel = (
                _normalisasi_rel_aman(ws_resolved, str(opsi["file"]), sidecar_db, shield["resolve_target_rel_path"])
                if opsi.get("file") is not None and str(opsi.get("file")).strip()
                else ""
            )
            git_ctx = shield["get_git_context"](ws_resolved)
            deps: list[str] = []
            if rel and sidecar_db.is_file():
                with shield["sidecar_conn"](sidecar_db) as sconn:
                    deps = [
                        str(r["target_path"])
                        for r in sconn.execute(
                            "SELECT DISTINCT target_path FROM edges WHERE source_path = ? AND edge_type = 'IMPORT' LIMIT 8",
                            (rel,),
                        ).fetchall()
                    ]
            fp = shield["compute_env_fingerprint"](ws_resolved, rel, imported_files=deps, git_ctx=git_ctx)
            ttl_val = _opsi_int(opsi.get("ttl_days"), 7, minimum=0, maximum=365)
            with shield["sidecar_conn"](sidecar_db) as sconn:
                de_id = shield["add_dead_end"](
                    sconn,
                    error_sig=err_sig,
                    approach=approach,
                    reason=reason,
                    target_path=rel,
                    env_fingerprint=fp,
                    git_branch=git_ctx["branch"],
                    commit_sha=git_ctx["head"],
                    ttl_days=ttl_val,
                )
            return f"[Dead-End #{de_id}] Tersimpan (file={rel or '*'}, branch={git_ctx['branch']}@{git_ctx['head']}, fp={fp})."

        if sub == "resolve":
            de_id_raw = opsi.get("id")
            if de_id_raw is None:
                return "[Dead-End] opsi_json wajib memuat 'id' untuk resolve."
            de_id_int = _opsi_int(de_id_raw, 0, minimum=1)
            with shield["sidecar_conn"](sidecar_db) as sconn:
                ok = shield["resolve_dead_end"](sconn, de_id_int)
            return f"[Dead-End #{de_id_int}] Ditandai RESOLVED." if ok else f"[Dead-End #{de_id_int}] Tidak ditemukan."

        return "[Dead-End] Target tidak valid. Gunakan 'list', 'add', atau 'resolve'."
    except (FileNotFoundError, LookupError, ValueError, TypeError, OverflowError) as exc:
        return f"[Karjimut Shield Error] {exc}"


# ---------------------------------------------------------------------------
# 7. Fungsi Alias Python Internal (Tanpa duplikasi skema @mcp.tool agar hemat token konteks)
# ---------------------------------------------------------------------------
def baca_core_proyek(kode_proyek: str, path_workspace: str | None = None) -> str:
    """Customer-friendly alias untuk membaca Core Proyek (Lapis 1)."""
    return baca_ktp_proyek(kode_proyek=kode_proyek, path_workspace=path_workspace)


def simpan_catatan_kerja(
    kode_proyek: str,
    ringkasan_aksi: str,
    estimasi_token_mentah: int | None = None,
    path_workspace: str | None = None,
) -> str:
    """Customer-friendly alias untuk menyimpan catatan kerja ke antrean konsolidasi."""
    return titip_catatan_kerja(
        kode_proyek=kode_proyek,
        ringkasan_aksi=ringkasan_aksi,
        estimasi_token_mentah=estimasi_token_mentah,
        path_workspace=path_workspace,
    )


def cari_solusi(
    kode_proyek: str,
    kata_kunci: str,
    path_workspace: str | None = None,
    cari_eksternal: bool | None = None,
) -> str:
    """Customer-friendly alias untuk mencari solusi paten di Bank Solusi."""
    return cari_laci_solusi(
        kode_proyek=kode_proyek,
        kata_kunci=kata_kunci,
        path_workspace=path_workspace,
        cari_eksternal=cari_eksternal,
    )


def start_server(transport: str = "stdio") -> None:
    """Menjalankan server FastMCP."""
    settings = get_settings()
    pastikan_db(settings.db_path)

    global _embedded_watcher
    if settings.embedded_watcher_mcp:
        _embedded_watcher = IdleWatcherDaemon(db_path=settings.db_path)
        _embedded_watcher.start(daemon=True)
        logger.info("Embedded IdleWatcher berjalan di background.")

    logger.info("Memulai Karjimut FastMCP server (transport=%s)...", transport)
    mcp.run(transport=transport)


def main() -> None:
    """CLI runner untuk server MCP."""
    parser = argparse.ArgumentParser(description="Karjimut MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse"],
        default="stdio",
        help="Transport protokol MCP (default: stdio)",
    )
    args = parser.parse_args()
    start_server(transport=args.transport)


if __name__ == "__main__":
    main()
