"""Unit & integration test komprehensif untuk Stage 1 + 1b:
Elastic Memory Hygiene, Typed Layer 2 (SOLUTION vs DECISION),
Cross-Project Search Opt-In, Safe Cleanup CLI, & Elastic LLM Budgets.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src.archive_manager import (  # noqa: E402
    _MAX_TEAM_KTP_CHARS,
    ENTRY_TYPE_DECISION,
    ENTRY_TYPE_SOLUTION,
    ekspor_memori_tim,
    hitung_signature_tim,
    perbarui_log_pembelajaran,
    simpan_arsip_deduplikasi,
    sinkron_salience_pagerank,
    terapkan_memory_decay,
    validasi_skema_team_memory,
)
from src.config import get_settings  # noqa: E402
from src.context_shield.bridge import cari_solusi_ro  # noqa: E402
from src.db import init_db, koneksi, laci_capabilities, transaksi  # noqa: E402
from src.fts_search import cari_solusi_fts, cari_solusi_fts_conn  # noqa: E402
from src.ktp_hygiene import (  # noqa: E402
    bersihkan_struktur,
    deteksi_konflik_polaritas,
    deteksi_polaritas_aturan,
    gabung_aturan_higienis,
    pilih_identitas_aman,
)
from src.ktp_manager import rollback_ktp, terapkan_ktp_baru, urai_ktp  # noqa: E402
from src.llm_distiller import panggil_llm_json  # noqa: E402
from src.log_parser import (  # noqa: E402
    bersihkan_klausa_efemeral,
    deteksi_direktori,
    klasifikasi_entri_laci,
    layak_masuk_laci_arsip,
)
from src.mcp_server import baca_ktp_proyek, cari_laci_solusi, nilai_solusi  # noqa: E402
from src.memory_map import kumpulkan_data_peta_memori  # noqa: E402
from src.run import jalankan_cleanup_cli  # noqa: E402
from src.self_healing import audit_drift_memori  # noqa: E402
from src.services import eksekusi_cleanup_proyek, hitung_self_assessment_proyek, rencanakan_cleanup_proyek  # noqa: E402


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text or json.dumps(payload)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}: {self.text}")

    def json(self) -> dict:
        return self._payload


class TestElasticMemoryHygieneAndIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.db_path = str(self.tmp_path / "hygiene.db")
        init_db(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # 1. KTP Hygiene: Polarity, Bidirectional Subsumption, Struktur, Identitas
    # ------------------------------------------------------------------
    def test_polarity_safe_merge_and_bidirectional_subsumption(self) -> None:
        self.assertEqual(deteksi_polaritas_aturan("Wajib memakai SQLite WAL mode"), "MANDATORY")
        self.assertEqual(deteksi_polaritas_aturan("Dilarang memakai SQLite WAL mode"), "PROHIBITIVE")

        # 1a. Polaritas berlawanan TIDAK BOLEH saling menimpa & wajib dilaporkan sebagai konflik
        aturan_awal = ["Wajib menggunakan SQLite WAL mode untuk seluruh transaksi database"]
        aturan_konflik = ["Dilarang menggunakan SQLite WAL mode untuk seluruh transaksi database"]
        hasil, stats = gabung_aturan_higienis(aturan_awal, aturan_konflik, max_aturan=0)
        self.assertEqual(len(hasil), 2)
        self.assertEqual(stats["polarity_conflicts_count"], 1)

        # 1b. Bidirectional subsumption: aturan singkat TIDAK boleh menimpa aturan yang lebih rinci
        rinci = "Default KTP_MAX_TOKENS wajib tetap 0 (Elastic Core) agar tidak ada aturan wajib proyek yang terpotong"
        singkat = "Default KTP_MAX_TOKENS tetap 0"
        hasil_sub, stats_sub = gabung_aturan_higienis([rinci], [singkat], max_aturan=0)
        self.assertEqual(len(hasil_sub), 1)
        self.assertIn("Elastic Core", hasil_sub[0])
        self.assertEqual(stats_sub["rules_merged"], 1)

        # 1c. Sebaliknya, aturan baru yang memperluas aturan lama (superset) menggantikan versi singkat
        hasil_exp, stats_exp = gabung_aturan_higienis([singkat], [rinci], max_aturan=0)
        self.assertEqual(len(hasil_exp), 1)
        self.assertIn("Elastic Core", hasil_exp[0])
        self.assertEqual(stats_exp["rules_merged"], 1)

        # 1d. Self-dedup pada aturan_lama saat Elastic Core (max_aturan=0, nol pemotongan aturan unik)
        aturan_duplikat = [
            "Tetap 100% offline tanpa CDN dan zero innerHTML di kode JS",
            "100% offline tanpa CDN, zero innerHTML",
            "Jangan force-push karjimut karena menyimpan official-site/ dan publish.yml",
            "Jangan force-push karjimut",
            "Secret wajib diredaksi sebelum simpan/egress LLM/ekspor tim",
        ]
        hasil_dedup, stats_dedup = gabung_aturan_higienis(aturan_duplikat, [], max_aturan=0)
        self.assertEqual(len(hasil_dedup), 3)
        self.assertGreaterEqual(stats_dedup["rules_merged"], 2)

    def test_struktur_git_ref_filter_and_identitas_release_guard(self) -> None:
        raw_items = [
            "sleep-mcp",
            "sleep-mcp/",
            "sleep-mcp/src/",
            "origin/",
            "origin/main (316e3cb)",
            "karjimut/main (3716e75)",
            "tag v2.2.1",
            "tag v2.2.2",
            "https://github.com/Arapemula/Karjimut",
        ]
        kept, pruned = bersihkan_struktur(raw_items)
        self.assertEqual(kept, ["sleep-mcp/", "sleep-mcp/src/"])
        self.assertGreaterEqual(len(pruned), 6)

        # URL di log tidak boleh menangkap org GitHub sebagai folder
        dirs = deteksi_direktori("Push ke https://github.com/Arapemula/Karjimut dan edit sleep-mcp/src/db.py")
        self.assertIn("sleep-mcp/src/", dirs)
        self.assertFalse(any("arapemula" in d.lower() for d in dirs))

        # Identitas bermakna tidak boleh ditimpa string rilis singkat
        self.assertEqual(
            pilih_identitas_aman("Autonomous Long-Term Memory Engine", "Karjimut v2.2.2 release", "karjimut"),
            "Autonomous Long-Term Memory Engine",
        )
        self.assertEqual(
            pilih_identitas_aman("", "Karjimut v2.2.2 release", "karjimut"),
            "Karjimut v2.2.2 release",
        )

    def test_terapkan_ktp_baru_sanitizes_llm_output_and_keeps_flags_out_of_band(self) -> None:
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                terapkan_ktp_baru(
                    conn,
                    "demo-app",
                    "Proyek demo-app: Mesin Memori MCP. Stack: Python, SQLite. Struktur: src/. "
                    "Aturan: (1) Wajib menggunakan WAL mode untuk database; (2) Dilarang menggunakan WAL mode untuk database.",
                    max_tokens=0,
                )
            row = conn.execute("SELECT ringkasan_inti FROM ktp_proyek WHERE kode_proyek = 'demo-app'").fetchone()
            assert row is not None
            # Konflik polaritas tidak ditulis inline di ringkasan_inti, tetapi terdeteksi di ekor baca_ktp_proyek
            self.assertNotIn("KTP Hygiene Notice", row["ringkasan_inti"])
            parsed = urai_ktp(row["ringkasan_inti"], "demo-app")
            self.assertEqual(len(parsed["aturan"]), 2)
            self.assertEqual(len(deteksi_konflik_polaritas(parsed["aturan"])), 1)

            # Update LLM membawa Identitas rilis + Struktur git ref -> dibersihkan otomatis
            with transaksi(conn):
                info = terapkan_ktp_baru(
                    conn,
                    "demo-app",
                    "Proyek demo-app: demo-app v2.2.2 release. Stack: Python, SQLite. "
                    "Struktur: src, src/, origin/main (bd4c027), tag v2.2.2. "
                    "Aturan: (1) Wajib menggunakan WAL mode untuk database; (2) Wajib pakai WAL mode.",
                    max_tokens=0,
                )
            self.assertIn("Mesin Memori MCP", info["ringkasan_inti"])
            self.assertNotIn("origin/main", info["ringkasan_inti"])
            self.assertNotIn("tag v2.2.2", info["ringkasan_inti"])
            self.assertEqual(len(urai_ktp(info["ringkasan_inti"], "demo-app")["aturan"]), 1)

        with patch.dict("os.environ", {"KARJIMUT_DB_PATH": self.db_path}):
            with koneksi(self.db_path) as conn:
                with transaksi(conn):
                    terapkan_ktp_baru(
                        conn,
                        "konflik-app",
                        "Proyek konflik-app: API. Stack: Python. "
                        "Aturan: (1) Wajib pakai PostgreSQL pool asyncpg; (2) Dilarang pakai PostgreSQL pool asyncpg.",
                        max_tokens=0,
                    )
            ktp_out = baca_ktp_proyek("konflik-app")
            self.assertIn("[KTP Hygiene Notice:", ktp_out)

    # ------------------------------------------------------------------
    # 2. Two-Stage Ephemeral Noise Gate & Typed Layer 2 (SOLUTION vs DECISION)
    # ------------------------------------------------------------------
    def test_ephemeral_noise_gate_and_classification_matrix(self) -> None:
        # Pure ephemeral git/release/audit noise -> ditolak (None)
        rejected_cases = [
            ("Workspace kosong, jadi pakai git clone ke root (branch main, HEAD ef91e37).", "#git, #clone"),
            (
                "Menjalankan 2 suite adversarial red-team + stress test konkurensi 8 thread, lulus 63/63 test, push commit b84fbdf ke origin/main.",
                "#redteam, #hardening",
            ),
            (
                "Menambal 5 temuan audit ronde-3 (total 16 bug dari 3 ronde audit), lulus 71/71 test, lalu push ke origin (82a9f51).",
                "#release-ready, #audit, #push",
            ),
            (
                "Seluruh perbaikan wiring telah dicommit, dipush ke kedua remote, dirilis ke PyPI v2.2.2 (run 51776006389 success).",
                "#release, #v2, #pypi",
            ),
        ]
        for teks, tags in rejected_cases:
            self.assertIsNone(klasifikasi_entri_laci(teks, tags), f"Harus ditolak: {teks}")
            self.assertFalse(layak_masuk_laci_arsip(teks, tags))

        # Solusi bug yang menyebut git worktree / Python 3.11 / klausa push di ekor -> tetap SOLUTION
        sol_git = "Perbaiki error git worktree saat resolve_proyek dengan membaca root commit via `git rev-parse --git-common-dir`."
        self.assertEqual(klasifikasi_entri_laci(sol_git, "#git-worktree, #bugfix"), ENTRY_TYPE_SOLUTION)

        sol_with_tail = (
            "Menambahkan helper parse_id_solusi_aman di archive_manager.py untuk menutup crash OverflowError pada inf/-inf, "
            "lalu memverifikasi 0 error runtime JS dan 72/72 tes lulus."
        )
        self.assertEqual(klasifikasi_entri_laci(sol_with_tail, "#overflow-guard"), ENTRY_TYPE_SOLUTION)
        cleaned_tail = bersihkan_klausa_efemeral(sol_with_tail)
        self.assertNotIn("72/72", cleaned_tail)
        self.assertIn("OverflowError", cleaned_tail)

        # Keputusan arsitektur non-bug -> DECISION
        dec_text = (
            "Mengembalikan default KTP_MAX_TOKENS ke 0 pada config.py untuk mempertahankan arsitektur Elastic Core "
            "tanpa pemotongan aturan wajib."
        )
        self.assertEqual(klasifikasi_entri_laci(dec_text, "#elastic-core, #ktp-limit"), ENTRY_TYPE_DECISION)

    def test_typed_layer2_lifecycle_isolation_and_v1_hmac_compat(self) -> None:
        ws = self.tmp_path / "repo-typed"
        (ws / ".karjimut").mkdir(parents=True)
        (ws / "src").mkdir()
        (ws / "src" / "auth.py").write_text("def verify_jwt():\n    return True\n", encoding="utf-8")
        (ws / "src" / "core.py").write_text("from .auth import verify_jwt\n", encoding="utf-8")
        secret = "secret-hmac-typed-test-123456"
        (ws / ".env").write_text(f"KARJIMUT_TEAM_SECRET={secret}\n", encoding="utf-8")

        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                terapkan_ktp_baru(
                    conn,
                    "typed-app",
                    "Proyek typed-app: Layanan Auth. Stack: Python, SQLite. Struktur: src/.",
                    max_tokens=0,
                )
                r_sol = simpan_arsip_deduplikasi(
                    conn,
                    "typed-app",
                    {
                        "entry_type": ENTRY_TYPE_SOLUTION,
                        "tag_masalah": "#sqlite, #wal",
                        "solusi_paten": "Perbaiki OperationalError database is locked dengan PRAGMA busy_timeout=5000 pada SQLite WAL.",
                    },
                    sync_vektor=False,
                )
                # DECISION dengan tag identik (#sqlite, #wal) TIDAK BOLEH merge ke SOLUTION!
                r_dec = simpan_arsip_deduplikasi(
                    conn,
                    "typed-app",
                    {
                        "entry_type": ENTRY_TYPE_DECISION,
                        "tag_masalah": "#sqlite, #wal",
                        "solusi_paten": "Memisahkan sidecar workspace_index.db dari sleep_mcp.db dengan arsitektur read-only untuk isolasi lock.",
                    },
                    sync_vektor=False,
                )
                self.assertEqual(r_sol["aksi"], "INSERT")
                self.assertEqual(r_dec["aksi"], "INSERT")
                self.assertNotEqual(r_sol["id"], r_dec["id"])

                # Set usia 60 hari untuk uji Ebbinghaus decay: SOLUTION meluruh, DECISION kebal!
                conn.execute(
                    "UPDATE laci_arsip SET waktu_dibuat = datetime('now', '-60 days') WHERE kode_proyek = 'typed-app'"
                )
                decayed = terapkan_memory_decay(conn, "typed-app", hari_threshold=14, faktor_decay=0.90)
                self.assertEqual(decayed, 1)

                row_s = conn.execute("SELECT confidence FROM laci_arsip WHERE id = ?", (r_sol["id"],)).fetchone()
                row_d = conn.execute("SELECT confidence, is_stale FROM laci_arsip WHERE id = ?", (r_dec["id"],)).fetchone()
                self.assertLess(float(row_s["confidence"]), 0.70)
                self.assertEqual(float(row_d["confidence"]), 0.70)
                self.assertEqual(int(row_d["is_stale"]), 0)

                # Reset confidence SOLUTION >= 0.70 agar ikut ekspor team_memory.json
                conn.execute("UPDATE laci_arsip SET confidence = 0.80 WHERE id = ?", (r_sol["id"],))
                perbarui_log_pembelajaran(conn, "typed-app")
                sa = hitung_self_assessment_proyek(conn, "typed-app")
                # Self-Assessment hanya menghitung 1 SOLUTION (bukan 2)
                self.assertEqual(sa["total_solusi"], 1)

            # Ekspor team_memory.json v1 hanya mengekspor SOLUTION (100% kompatibel HMAC v1)
            exported = ekspor_memori_tim(conn, "typed-app", str(ws))
            assert exported is not None
            payload = json.loads(Path(exported).read_text(encoding="utf-8"))
            self.assertEqual(validasi_skema_team_memory(payload), [])
            self.assertEqual(len(payload["arsip_solusi"]), 1)
            self.assertIn("busy_timeout", payload["arsip_solusi"][0]["solusi_paten"])
            self.assertNotIn("entry_type", payload["arsip_solusi"][0])

            # Context Shield LANDMINES (?mode=ro) hanya menampilkan SOLUTION, bukan DECISION
            lm = cari_solusi_ro(Path(self.db_path), "typed-app", "sqlite wal sidecar", limit=5)
            self.assertEqual(len(lm), 1)
            self.assertEqual(lm[0]["id"], r_sol["id"])

            # Salience skip DECISION
            sinkron_salience_pagerank(conn, "typed-app", str(ws))
            # Self-healing pada DECISION: beri catatan drift tanpa penalti confidence/is_stale
            with transaksi(conn):
                r_dec_drift = simpan_arsip_deduplikasi(
                    conn,
                    "typed-app",
                    {
                        "entry_type": ENTRY_TYPE_DECISION,
                        "tag_masalah": "#arsitektur, #legacy",
                        "solusi_paten": "Memindahkan logika modul dari src/deleted_module.py menuju arsitektur baru.",
                    },
                    sync_vektor=False,
                )
            audit_drift_memori(conn, "typed-app", str(ws), refresh_sidecar=False)
            row_dd = conn.execute(
                "SELECT confidence, is_stale, catatan_evaluasi FROM laci_arsip WHERE id = ?",
                (r_dec_drift["id"],),
            ).fetchone()
            self.assertIn("[AST_DRIFT]", str(row_dd["catatan_evaluasi"] or ""))
            self.assertEqual(float(row_dd["confidence"]), 0.70)
            self.assertEqual(int(row_dd["is_stale"]), 0)

        # MCP cari_laci_solusi menampilkan DECISION dengan badge [DECISION], tanpa ID DECISION di footer nilai_solusi
        with patch.dict("os.environ", {"KARJIMUT_DB_PATH": self.db_path}):
            out_cari = cari_laci_solusi("typed-app", "sidecar workspace_index")
            self.assertIn("| DECISION |", out_cari)
            self.assertNotIn("-> Panggil nilai_solusi", out_cari)

            # nilai_solusi menolak mutasi pada DECISION dengan pesan diagnostik jelas
            out_nilai = nilai_solusi("typed-app", r_dec["id"], berhasil=True)
            self.assertIn("DECISION", out_nilai)
            with koneksi(self.db_path) as conn:
                chk = conn.execute("SELECT hit_count, confidence FROM laci_arsip WHERE id = ?", (r_dec["id"],)).fetchone()
                self.assertEqual(int(chk["hit_count"]), 0)
                self.assertEqual(float(chk["confidence"]), 0.70)

        # memory_map memisahkan count decisions dari count inferred/verified
        mdata = kumpulkan_data_peta_memori(db_path=self.db_path, kode_proyek="typed-app", workspace=ws)
        self.assertGreaterEqual(mdata["stats"]["decisions"], 1)
        self.assertEqual(mdata["stats"]["verified"] + mdata["stats"]["inferred"], 1)

    def test_ro_backward_compat_on_unmigrated_v22_db(self) -> None:
        """Memastikan pembaca `?mode=ro` (fts_search, bridge, memory_map) aman pada DB v2.2 tanpa kolom entry_type."""
        legacy_db = self.tmp_path / "legacy_v22.db"
        conn = sqlite3.connect(str(legacy_db))
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE ktp_proyek (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kode_proyek TEXT NOT NULL UNIQUE,
                ringkasan_inti TEXT NOT NULL,
                ringkasan_sebelumnya TEXT NULL,
                jumlah_token INTEGER NOT NULL,
                versi_ktp INTEGER NOT NULL DEFAULT 1,
                waktu_update TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE laci_arsip (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kode_proyek TEXT NOT NULL,
                tag_masalah TEXT NOT NULL,
                solusi_paten TEXT NOT NULL,
                confidence REAL NOT NULL DEFAULT 0.7,
                hit_count INTEGER NOT NULL DEFAULT 0,
                miss_count INTEGER NOT NULL DEFAULT 0,
                last_hit TIMESTAMP NULL,
                last_decay TIMESTAMP NULL,
                is_stale INTEGER NOT NULL DEFAULT 0,
                embedding_backend TEXT NULL,
                catatan_evaluasi TEXT NULL,
                provenance TEXT NOT NULL DEFAULT 'INFERRED',
                salience REAL NOT NULL DEFAULT 1.0,
                waktu_dibuat TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE VIRTUAL TABLE laci_arsip_fts USING fts5(
                kode_proyek, tag_masalah, solusi_paten,
                content='laci_arsip', content_rowid='id',
                tokenize="unicode61 tokenchars '#-'"
            );
            INSERT INTO ktp_proyek (kode_proyek, ringkasan_inti, jumlah_token) VALUES ('old-proj', 'Proyek old-proj: API. Stack: Python.', 15);
            INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten) VALUES (1, 'old-proj', '#cors, #fastapi', 'Pasang CORSMiddleware pada FastAPI.');
            INSERT INTO laci_arsip_fts (rowid, kode_proyek, tag_masalah, solusi_paten) VALUES (1, 'old-proj', '#cors, #fastapi', 'Pasang CORSMiddleware pada FastAPI.');
            """
        )
        conn.commit()
        conn.close()

        ro_conn = sqlite3.connect(f"{legacy_db.resolve().as_uri()}?mode=ro", uri=True)
        ro_conn.row_factory = sqlite3.Row
        try:
            ro_conn.execute("PRAGMA query_only=ON;")
            caps = laci_capabilities(ro_conn)
            self.assertTrue(caps["has_cognitive"])
            self.assertFalse(caps["has_entry_type"])

            hits = cari_solusi_fts_conn(ro_conn, "old-proj", "cors fastapi", limit=3)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["entry_type"], ENTRY_TYPE_SOLUTION)
        finally:
            ro_conn.close()

        lm = cari_solusi_ro(legacy_db, "old-proj", "cors fastapi", limit=3)
        self.assertEqual(len(lm), 1)

        mdata = kumpulkan_data_peta_memori(db_path=legacy_db, kode_proyek="old-proj")
        self.assertEqual(mdata["stats"]["solutions"], 1)
        self.assertEqual(mdata["stats"]["decisions"], 0)

    # ------------------------------------------------------------------
    # 3. Cross-Project Isolation (Stage 1b)
    # ------------------------------------------------------------------
    def test_cross_project_isolation_default_off_and_explicit_opt_in(self) -> None:
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                conn.execute(
                    "INSERT INTO ktp_proyek (kode_proyek, ringkasan_inti, jumlah_token) VALUES "
                    "('client-nda', 'Proyek client-nda: API Rahasia. Stack: Python, FastAPI, PostgreSQL.', 20),"
                    "('public-oss', 'Proyek public-oss: API Publik. Stack: Python, FastAPI, Redis.', 20),"
                    "('go-service', 'Proyek go-service: Worker. Stack: Go, Docker.', 20)"
                )
                conn.execute(
                    "INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten) VALUES "
                    "(201, 'client-nda', '#jwt-auth, #token-expired', 'Gunakan rotasi refresh token pada cookie HttpOnly untuk FastAPI.')"
                )

            # Default OFF: 0 hasil di public-oss (tidak bocor dari client-nda)
            with patch.dict("os.environ", {"KARJIMUT_CROSS_PROJECT_SEARCH": "false"}):
                self.assertEqual(cari_solusi_fts_conn(conn, "public-oss", "#jwt-auth"), [])
                self.assertEqual(cari_solusi_fts("public-oss", "#jwt-auth", db_path=self.db_path), [])

                # Explicit opt-in pada stack serupa -> ditemukan
                hits_opt = cari_solusi_fts_conn(conn, "public-oss", "#jwt-auth", cari_eksternal=True)
                self.assertEqual(len(hits_opt), 1)
                self.assertTrue(hits_opt[0].get("lintas_proyek"))

                # Stack berbeda total (Go vs Python/FastAPI) -> tetap 0 walau opt-in!
                hits_disjoint = cari_solusi_fts_conn(conn, "go-service", "#jwt-auth", cari_eksternal=True)
                self.assertEqual(hits_disjoint, [])

        # MCP cari_laci_solusi default OFF -> hint privasi-aman (tidak membocorkan 'client-nda')
        with patch.dict("os.environ", {"KARJIMUT_DB_PATH": self.db_path, "KARJIMUT_CROSS_PROJECT_SEARCH": "false"}):
            out_miss = cari_laci_solusi("public-oss", "#jwt-auth")
            self.assertIn("cari_eksternal=True", out_miss)
            self.assertNotIn("client-nda", out_miss)

            out_opt = cari_laci_solusi("public-oss", "#jwt-auth", cari_eksternal=True)
            self.assertIn("client-nda", out_opt)

    # ------------------------------------------------------------------
    # 4. Safe Cleanup CLI: Dry-Run, Lock Guard, WAL Backup, Soft-Stale, Team Sync
    # ------------------------------------------------------------------
    def test_cleanup_dry_run_lock_guard_wal_backup_and_apply(self) -> None:
        ws = self.tmp_path / "repo-clean"
        (ws / ".karjimut").mkdir(parents=True)
        dirty_ktp = (
            "Proyek clean-app: Engine Memori. Stack: Python, SQLite. "
            "Struktur: src, src/, origin/main (316e3cb), tag v2.2.2. "
            "Aturan: (1) Default KTP_MAX_TOKENS wajib tetap 0 (Elastic Core) agar aturan tidak terpotong; "
            "(2) Default KTP_MAX_TOKENS tetap 0; "
            "(3) Wajib gunakan WAL mode untuk database; "
            "(4) Dilarang gunakan WAL mode untuk database."
        )
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                conn.execute(
                    "INSERT INTO ktp_proyek (kode_proyek, ringkasan_inti, jumlah_token, versi_ktp) VALUES ('clean-app', ?, 90, 5)",
                    (dirty_ktp,),
                )
                conn.execute(
                    "INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten) VALUES "
                    "(301, 'clean-app', '#git, #clone', 'Workspace kosong, jadi pakai git clone ke root (branch main, HEAD ef91e37).'),"
                    "(302, 'clean-app', '#elastic-core, #ktp-limit', 'Mengembalikan default KTP_MAX_TOKENS ke 0 pada config.py untuk arsitektur Elastic Core.'),"
                    "(303, 'clean-app', '#overflow-guard', 'Menambahkan parse_id_solusi_aman untuk menutup crash OverflowError, lalu push ke origin (82a9f51).')"
                )

            # Dry-run: tidak mengubah DB sama sekali
            plan = rencanakan_cleanup_proyek(conn, "clean-app", str(ws))
            self.assertTrue(plan["has_changes"])
            self.assertEqual(plan["ktp"]["rules_before"], 4)
            self.assertEqual(plan["ktp"]["rules_after"], 3)  # #2 dilebur ke #1; #3 & #4 berlawanan polaritas tetap utuh
            self.assertEqual(len(plan["ktp"]["polarity_conflicts"]), 1)
            self.assertEqual(len(plan["laci_to_stale"]), 1)
            self.assertEqual(plan["laci_to_stale"][0]["id"], 301)
            self.assertEqual(len(plan["laci_to_decision"]), 1)
            self.assertEqual(plan["laci_to_decision"][0]["id"], 302)
            self.assertEqual(len(plan["laci_text_cleaned"]), 1)

            # Lock guard: gagal aman saat status_rangkum = 1 aktif
            with transaksi(conn):
                conn.execute(
                    "INSERT INTO antrean_mentah (kode_proyek, isi_log, estimasi_token_mentah, status_rangkum) "
                    "VALUES ('clean-app', 'sedang diproses', 10, 1)"
                )
            with self.assertRaises(RuntimeError):
                eksekusi_cleanup_proyek(self.db_path, "clean-app", str(ws), apply=True)

            # Lepas lock -> apply berhasil + backup WAL valid + re-export team_memory.json
            with transaksi(conn):
                conn.execute("UPDATE antrean_mentah SET status_rangkum = 2 WHERE kode_proyek = 'clean-app'")

        backup_dir = self.tmp_path / "backups"
        res = eksekusi_cleanup_proyek(self.db_path, "clean-app", str(ws), backup_dir=backup_dir, apply=True)
        self.assertTrue(res["applied"])
        self.assertTrue(Path(res["backup_path"]).is_file())

        # Verifikasi backup WAL bisa dibuka dan masih menyimpan data pra-cleanup
        bconn = sqlite3.connect(res["backup_path"])
        try:
            old_ktp_bak = bconn.execute("SELECT ringkasan_inti FROM ktp_proyek WHERE kode_proyek = 'clean-app'").fetchone()[0]
            self.assertIn("origin/main (316e3cb)", old_ktp_bak)
        finally:
            bconn.close()

        # Verifikasi DB pasca cleanup
        with koneksi(self.db_path) as conn:
            r301 = conn.execute("SELECT is_stale FROM laci_arsip WHERE id = 301").fetchone()
            r302 = conn.execute("SELECT entry_type, is_stale FROM laci_arsip WHERE id = 302").fetchone()
            r303 = conn.execute("SELECT entry_type, solusi_paten FROM laci_arsip WHERE id = 303").fetchone()
            self.assertEqual(int(r301["is_stale"]), 1)
            self.assertEqual(r302["entry_type"], ENTRY_TYPE_DECISION)
            self.assertEqual(int(r302["is_stale"]), 0)
            self.assertEqual(r303["entry_type"], ENTRY_TYPE_SOLUTION)
            self.assertNotIn("82a9f51", r303["solusi_paten"])

            # Rollback KTP tetap berfungsi 1-klik
            rb = rollback_ktp(conn, "clean-app")
            self.assertIn("origin/main (316e3cb)", rb["ringkasan_inti"])

        # CLI dry-run smoke test
        rc = jalankan_cleanup_cli(["--project", "clean-app", "--db-path", self.db_path, "--workspace", str(ws), "--json"])
        self.assertEqual(rc, 0)

    # ------------------------------------------------------------------
    # 5. Elastic Core Downstream Ceilings & .env.example Parity
    # ------------------------------------------------------------------
    def test_anthropic_dynamic_max_tokens_and_truncation_detection(self) -> None:
        self.assertGreaterEqual(_MAX_TEAM_KTP_CHARS, 32000)

        captured_bodies: list[dict] = []

        class _FakeClient:
            def __init__(self, *args, **kwargs) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, url, headers=None, json=None):
                captured_bodies.append(dict(json or {}))
                # Simulasi penolakan >4096 pada percobaan pertama, sukses pada 4096
                if (json or {}).get("max_tokens", 0) > 4096:
                    return _FakeResponse(400, {"error": "max_tokens exceeds model limit"}, "max_tokens too high")
                return _FakeResponse(
                    200,
                    {
                        "stop_reason": "end_turn",
                        "content": [{"text": '{"ktp_proyek_baru":"Proyek x: OK","arsip_solusi":[]}'}],
                        "usage": {"input_tokens": 100, "output_tokens": 30},
                    },
                )

        with patch.dict(
            "os.environ",
            {
                "LLM_PROVIDER": "anthropic",
                "LLM_API_KEY": "sk-ant-test-key-000000000",
                "LLM_MAX_OUTPUT_TOKENS": "6000",
            },
        ):
            s = get_settings()
            self.assertEqual(s.llm_max_output_tokens, 6000)
            with patch("src.llm_distiller.httpx.Client", _FakeClient):
                teks, tp, tc = panggil_llm_json("sys", "usr", s, min_output_tokens=5000)
                self.assertIn("ktp_proyek_baru", teks)
                self.assertEqual(captured_bodies[0]["max_tokens"], 6000)
                self.assertEqual(captured_bodies[1]["max_tokens"], 4096)

        # Deteksi stop_reason == "max_tokens" wajib raise ValueError eksplisit
        class _TruncatedClient(_FakeClient):
            def post(self, url, headers=None, json=None):
                return _FakeResponse(
                    200,
                    {
                        "stop_reason": "max_tokens",
                        "content": [{"text": '{"ktp_proyek_baru":"terpotong...'}],
                    },
                )

        with patch.dict("os.environ", {"LLM_PROVIDER": "anthropic", "LLM_API_KEY": "sk-ant-test-key-000000000"}):
            with patch("src.llm_distiller.httpx.Client", _TruncatedClient):
                with self.assertRaises(ValueError) as ctx:
                    panggil_llm_json("sys", "usr", get_settings())
                self.assertIn("max_tokens", str(ctx.exception))

    def test_env_example_byte_identical_and_hmac_large_ktp(self) -> None:
        env_root = (BASE_DIR / ".env.example").read_bytes()
        env_pkg = (BASE_DIR / "src" / ".env.example").read_bytes()
        self.assertEqual(env_root, env_pkg)
        self.assertIn(b"KARJIMUT_CROSS_PROJECT_SEARCH=false", env_root)
        self.assertIn(b"LLM_MAX_OUTPUT_TOKENS=4096", env_root)

        # KTP Elastic > 8000 char tetap valid pada skema team_memory.json
        long_ktp = "Proyek big: Sistem Enterprise. Stack: Python. Aturan: " + "; ".join(
            f"({i}) Wajib validasi aturan modul ke-{i} secara konsisten" for i in range(1, 200)
        )
        self.assertGreater(len(long_ktp), 8500)
        payload = {
            "schema_version": 1,
            "kode_proyek": "big",
            "versi_ktp": 10,
            "ringkasan_inti": long_ktp,
            "arsip_solusi": [],
        }
        payload["signature"] = hitung_signature_tim(payload, "rahasia-panjang-123")
        self.assertEqual(validasi_skema_team_memory(payload), [])

    # ------------------------------------------------------------------
    # 6. Perbaikan Minor & Upgrade GUI Desktop (v2.3.1)
    # ------------------------------------------------------------------
    def test_bridge_superseded_chain_excludes_decision_replacement(self) -> None:
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                conn.execute(
                    "INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten, entry_type) "
                    "VALUES (601, 'br-app', '#timeout, #http', 'Setel read timeout httpx 30 detik.', 'SOLUTION')"
                )
                conn.execute(
                    "INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten, entry_type) "
                    "VALUES (602, 'br-app', '#timeout, #arsitektur', 'Diputuskan migrasi penuh ke klien async httpx untuk timeout stabil.', 'DECISION')"
                )
                conn.execute(
                    "INSERT INTO relasi_solusi (source_id, target_id, relasi) VALUES (602, 601, 'SUPERSEDED')"
                )

        hits = cari_solusi_ro(Path(self.db_path), "br-app", "timeout httpx")
        hit_ids = [int(h["id"]) for h in hits]
        self.assertNotIn(602, hit_ids)
        self.assertNotIn(601, hit_ids)

    def test_services_crud_entry_type_and_gui_snapshot_v23(self) -> None:
        from src.gui.app_gui import kumpulkan_snapshot_gui
        from src.services import perbarui_solusi, tambah_solusi

        with koneksi(self.db_path) as conn:
            sid_sol = tambah_solusi(
                conn,
                "gui-v23",
                "#sqlite, #wal",
                "Gunakan busy_timeout=5000 untuk mencegah database is locked.",
                entry_type="SOLUTION",
            )
            sid_dec = tambah_solusi(
                conn,
                "gui-v23",
                "#arsitektur, #ktp",
                "Diputuskan Elastic Core KTP_MAX_TOKENS=0 tetap default fleksibel.",
                entry_type="DECISION",
            )
            upd = perbarui_solusi(
                conn,
                "gui-v23",
                sid_sol,
                "#sqlite, #wal, #lock",
                "Gunakan WAL mode dan busy_timeout=5000 agar transaksi paralel aman.",
                entry_type="SOLUTION",
            )
            self.assertEqual(upd["entry_type"], ENTRY_TYPE_SOLUTION)

            with transaksi(conn):
                conn.execute(
                    "INSERT OR REPLACE INTO ktp_proyek (kode_proyek, ringkasan_inti, jumlah_token, versi_ktp) "
                    "VALUES ('gui-v23', ?, 40, 1)",
                    (
                        "Proyek gui-v23: Desktop Hub. Stack: Python, SQLite. "
                        "Aturan: (1) Wajib pakai ORM SQLAlchemy; (2) Dilarang pakai ORM SQLAlchemy.",
                    ),
                )

        snap = kumpulkan_snapshot_gui(self.db_path, "gui-v23", "", "id_desc", cari_eksternal=False)
        self.assertEqual(snap["total_solusi"], 2)
        self.assertEqual(snap["total_solutions"], 1)
        self.assertEqual(snap["total_decisions"], 1)
        self.assertEqual(len(snap["ktp_conflicts"]), 1)
        self.assertFalse(snap["cari_eksternal"])
        by_id = {int(r["id"]): r for r in snap["solusi_rows"]}
        self.assertEqual(by_id[sid_sol]["entry_type"], ENTRY_TYPE_SOLUTION)
        self.assertEqual(by_id[sid_dec]["entry_type"], ENTRY_TYPE_DECISION)

    def test_gui_memory_settings_sync_and_cleanup_formatter(self) -> None:
        from src.gui.cleanup_dialog import format_ringkasan_rencana_cleanup
        from src.gui.key_detector import simpan_pengaturan_memori

        tmp_env = self.tmp_path / ".env.test"
        with patch.dict("os.environ", {}, clear=False):
            saved = simpan_pengaturan_memori(
                cross_project_search=True,
                llm_max_output_tokens=100,  # harus diklamp minimal 512
                ktp_max_tokens=-50,  # harus diklamp minimal 0
                env_path=tmp_env,
            )
            self.assertTrue(saved["cross_project_search"])
            self.assertEqual(saved["llm_max_output_tokens"], 512)
            self.assertEqual(saved["ktp_max_tokens"], 0)
            isi_env = tmp_env.read_text(encoding="utf-8")
            self.assertIn("KARJIMUT_CROSS_PROJECT_SEARCH=true", isi_env)
            self.assertIn("LLM_MAX_OUTPUT_TOKENS=512", isi_env)
            self.assertIn("KTP_MAX_TOKENS=0", isi_env)

            # Kembalikan ke default aman
            saved2 = simpan_pengaturan_memori(
                cross_project_search=False,
                llm_max_output_tokens=4096,
                ktp_max_tokens=0,
                env_path=tmp_env,
            )
            self.assertFalse(saved2["cross_project_search"])

        teks_plan = format_ringkasan_rencana_cleanup(
            {
                "ktp": {
                    "exists": True,
                    "rules_before": 5,
                    "rules_after": 4,
                    "rules_merged": 1,
                    "changelog_dropped": 0,
                    "struktur_pruned": ["tag v2.2.2"],
                    "polarity_conflicts": [
                        {"index_a": 1, "index_b": 2, "rule_a": "Wajib pakai X", "rule_b": "Dilarang pakai X"}
                    ],
                },
                "laci_to_stale": [{"id": 10, "tag_masalah": "#release", "preview": "Sudah dipush"}],
                "laci_to_decision": [],
                "laci_text_cleaned": [],
                "has_changes": True,
                "team_sync_warning": "",
            }
        )
        self.assertIn("tag v2.2.2", teks_plan)
        self.assertIn("KONFLIK ATURAN", teks_plan)
        self.assertIn("SOFT-STALE", teks_plan)


if __name__ == "__main__":
    unittest.main()
