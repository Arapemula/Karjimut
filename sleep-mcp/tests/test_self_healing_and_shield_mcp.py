"""Unit test untuk Self-Healing AST Drift, Cache-Friendly KTP Core, & MCP Context Shield Bridge.

Menggunakan stdlib `unittest` sehingga dapat dijalankan langsung lewat `python -m unittest`
maupun `pytest` tanpa dependensi tambahan.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_SLEEP_MCP_DIR = Path(__file__).resolve().parents[1]
_REPO_ROOT = _SLEEP_MCP_DIR.parent
for _p in (str(_SLEEP_MCP_DIR), str(_REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from src.consolidator import jalankan_sleep_cycle  # noqa: E402
from src.db import init_db, koneksi, resolve_proyek, transaksi  # noqa: E402
from src.mcp_server import (  # noqa: E402
    baca_ktp_proyek,
    cari_laci_solusi,
    inspeksi_konteks,
    titip_catatan_kerja,
)
from src.self_healing import audit_drift_memori, evaluasi_drift_teks, kumpulkan_peta_kode_workspace  # noqa: E402


class TestSelfHealingAndShieldMCP(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = self.root / "fintech-app"
        self.ws.mkdir(parents=True)
        self.db_path = str(self.root / "karjimut_test.db")
        init_db(self.db_path)

        self._old_env = {
            "KARJIMUT_DB_PATH": os.environ.get("KARJIMUT_DB_PATH"),
            "SLEEP_MCP_DB_PATH": os.environ.get("SLEEP_MCP_DB_PATH"),
            "USE_LOCAL_FALLBACK": os.environ.get("USE_LOCAL_FALLBACK"),
        }
        os.environ["KARJIMUT_DB_PATH"] = self.db_path
        os.environ["SLEEP_MCP_DB_PATH"] = self.db_path
        os.environ["USE_LOCAL_FALLBACK"] = "true"

        self._write_sample_repo()

    def tearDown(self) -> None:
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _write_sample_repo(self) -> None:
        (self.ws / "pkg").mkdir(exist_ok=True)
        (self.ws / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (self.ws / "pkg" / "payment_service.py").write_text(
            '''"""Layanan transaksi inti."""
FEE_RATE = 0.02

def charge_v2(amount: int) -> bool:
    """Jalankan penagihan v2."""
    return amount > 0
''',
            encoding="utf-8",
        )
        (self.ws / "pkg" / "hub.py").write_text(
            '''from .payment_service import charge_v2
__all__ = ["charge_v2"]
''',
            encoding="utf-8",
        )
        (self.ws / "pkg" / "api.py").write_text(
            '''from .hub import charge_v2

def checkout(amount: int) -> bool:
    return charge_v2(amount)
''',
            encoding="utf-8",
        )

    # 1. Deteksi missing file, missing symbol, moved file, zero false positive, idempotensi, & self-recovery
    def test_self_healing_drift_idempotency_anti_fp_and_recovery(self) -> None:
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                kode = resolve_proyek(conn, "fintech-app", str(self.ws))
                conn.execute(
                    """
                    INSERT INTO ktp_proyek (kode_proyek, ringkasan_inti, jumlah_token, versi_ktp)
                    VALUES (?, ?, 40, 1)
                    """,
                    (
                        kode,
                        "Proyek fintech-app: API pembayaran. Aturan: (1) Jangan ubah `legacy_billing.py` tanpa migrasi.",
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten, confidence, catatan_evaluasi)
                    VALUES
                      (1, ?, '#billing-old', 'Perbaiki lock pada `legacy_billing.py` dengan retry.', 0.80, 'Catatan manual awal'),
                      (2, ?, '#charge-bug', 'Pada `payment_service.py`, fungsi `charge_v1()` wajib validasi saldo.', 0.75, NULL),
                      (3, ?, '#moved-ref', 'Sesuaikan fee di `old_pkg/payment_service.py`.', 0.85, NULL),
                      (4, ?, '#hmac-auth', 'Gunakan `hmac.compare_digest()` dan `sqlite3.connect()` pada `foo.py` dengan `CORSMiddleware`.', 0.90, NULL)
                    """,
                    (kode, kode, kode, kode),
                )

            # Audit pertama (STDLIB_AST fallback karena belum ada sidecar DB)
            res1 = audit_drift_memori(conn, kode, str(self.ws))
            self.assertEqual(res1["status"], "COMPLETED")
            self.assertEqual(res1["sumber_indeks"], "STDLIB_AST")
            self.assertEqual(res1["solusi_drift"], 2)  # #1 missing file, #2 missing symbol
            self.assertEqual(res1["solusi_pindah"], 1)  # #3 moved file
            self.assertEqual(res1["ktp_drift"], 1)  # legacy_billing.py di KTP

            rows = {
                int(r["id"]): dict(r)
                for r in conn.execute(
                    "SELECT id, confidence, is_stale, catatan_evaluasi FROM laci_arsip WHERE kode_proyek = ?",
                    (kode,),
                ).fetchall()
            }
            # #1: confidence diturunkan sekali (0.80 * 0.65 = 0.52), catatan manual awal TETAP terjaga
            self.assertAlmostEqual(float(rows[1]["confidence"]), 0.52, places=2)
            self.assertIn("Catatan manual awal", rows[1]["catatan_evaluasi"])
            self.assertIn("[AST_DRIFT]", rows[1]["catatan_evaluasi"])
            self.assertIn("legacy_billing.py", rows[1]["catatan_evaluasi"])

            # #2: simbol charge_v1() hilang di payment_service.py
            self.assertAlmostEqual(float(rows[2]["confidence"]), 0.49, places=2)
            self.assertIn("charge_v1()", rows[2]["catatan_evaluasi"])

            # #3: hanya pindah folder -> confidence TIDAK dipenalti!
            self.assertAlmostEqual(float(rows[3]["confidence"]), 0.85, places=2)
            self.assertIn("[AST_MOVED]", rows[3]["catatan_evaluasi"])
            self.assertIn("pkg/payment_service.py", rows[3]["catatan_evaluasi"])

            # #4: library/stdlib/placeholder -> 0 false positive!
            self.assertAlmostEqual(float(rows[4]["confidence"]), 0.90, places=2)
            self.assertIsNone(rows[4]["catatan_evaluasi"])

            # Audit kedua (Idempotensi): confidence TIDAK boleh meluruh dua kali!
            res2 = audit_drift_memori(conn, kode, str(self.ws))
            self.assertEqual(res2["solusi_drift"], 2)
            conf1_after = float(
                conn.execute("SELECT confidence FROM laci_arsip WHERE id = 1").fetchone()["confidence"]
            )
            self.assertAlmostEqual(conf1_after, 0.52, places=2)

            # Simulasikan file legacy_billing.py kembali muncul (mis. pindah branch Git) -> Self-Recovery!
            (self.ws / "pkg" / "legacy_billing.py").write_text("def run_bill():\n    return True\n", encoding="utf-8")
            res3 = audit_drift_memori(conn, kode, str(self.ws))
            self.assertEqual(res3["solusi_pulih"], 1)
            self.assertEqual(res3["ktp_drift"], 0)
            row1_rec = conn.execute(
                "SELECT confidence, is_stale, catatan_evaluasi FROM laci_arsip WHERE id = 1"
            ).fetchone()
            self.assertGreaterEqual(float(row1_rec["confidence"]), 0.55)
            self.assertEqual(int(row1_rec["is_stale"]), 0)
            self.assertEqual(row1_rec["catatan_evaluasi"], "Catatan manual awal")

    # 2. Integrasi otomatis pada Sleep Cycle + tampilan peringatan di baca_ktp_proyek & cari_laci_solusi
    def test_sleep_cycle_triggers_self_healing_and_surfaces_warnings(self) -> None:
        titip_catatan_kerja(
            "fintech-app",
            "Identitas: Fintech API. Stack: Python. "
            "Aturan: Wajib menjaga `deleted_ledger.py` tetap sinkron. "
            "Solusi: Atasi error timeout pada `deleted_ledger.py` dengan backoff (#ledger-timeout, #retry).",
            path_workspace=str(self.ws),
        )
        hasil = jalankan_sleep_cycle("fintech-app", db_path=self.db_path, paksa_lokal=True)
        self.assertEqual(hasil.status, "SUCCESS")
        self.assertEqual(hasil.drift_audit.get("status"), "COMPLETED")
        self.assertGreaterEqual(int(hasil.drift_audit.get("solusi_drift", 0)), 1)
        self.assertGreaterEqual(int(hasil.drift_audit.get("ktp_drift", 0)), 1)
        self.assertIn("Self-Healing AST", hasil.pesan)

        # baca_ktp_proyek menampilkan AST Drift Notice di ekor volatil
        ktp_resp = baca_ktp_proyek("fintech-app", path_workspace=str(self.ws))
        self.assertIn("[AST Drift Notice:", ktp_resp)
        self.assertIn("deleted_ledger.py", ktp_resp)

        # cari_laci_solusi menampilkan Peringatan [AST_DRIFT] langsung di bawah solusi
        sol_resp = cari_laci_solusi("fintech-app", "ledger timeout", path_workspace=str(self.ws))
        self.assertIn("[AST_DRIFT]", sol_resp)

    # 3. Cache-Friendly KTP Prefix Ordering (ringkasan_inti statis di awal, metadata volatil di ekor)
    def test_baca_ktp_cache_friendly_prefix_stability(self) -> None:
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                kode = resolve_proyek(conn, "fintech-app", str(self.ws))
                conn.execute(
                    """
                    INSERT INTO ktp_proyek (kode_proyek, ringkasan_inti, jumlah_token, versi_ktp, waktu_update)
                    VALUES (?, 'Proyek fintech-app: Core pembayaran. Stack: Python.', 12, 1, '2026-12-01 08:00:00')
                    """,
                    (kode,),
                )

        resp1 = baca_ktp_proyek("fintech-app", path_workspace=str(self.ws))
        prefix1, meta1 = resp1.split("\n[KTP Meta:", 1)

        # Ubah versi_ktp, waktu_update, dan tambahkan pending log (metadata volatil berubah)
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                conn.execute(
                    "UPDATE ktp_proyek SET versi_ktp = 7, waktu_update = '2026-12-22 12:00:00' WHERE kode_proyek = 'fintech-app'"
                )
        titip_catatan_kerja("fintech-app", "Tambah unit test baru untuk refund.", path_workspace=str(self.ws))

        resp2 = baca_ktp_proyek("fintech-app", path_workspace=str(self.ws))
        prefix2, meta2 = resp2.split("\n[KTP Meta:", 1)

        # Prefix statis wajib IDENTIK byte-for-byte demi LLM Prompt Caching!
        self.assertEqual(prefix1, prefix2)
        self.assertNotEqual(meta1, meta2)
        self.assertIn("Hot-Buffer Pending", meta2)

    # 4. Meta-Tool MCP `inspeksi_konteks` (preflight, get, dead_end, drift, stats, & security guardrails)
    def test_mcp_inspeksi_konteks_modes_and_security(self) -> None:
        # 1. Mode preflight (membentuk sidecar AST + transitive re-export blast radius)
        pre = inspeksi_konteks(
            mode="preflight",
            path_workspace=str(self.ws),
            target="pkg/payment_service.py",
            kode_proyek="fintech-app",
        )
        self.assertIn("[STATIC_PREFIX]", pre)
        self.assertIn("FEE_RATE", pre)
        self.assertIn("pkg/api.py", pre)  # transitive via pkg/hub.py!
        self.assertIn("[via pkg/hub.py:", pre)

        # 2. Sekarang sidecar DB sudah ada -> Self-Healing wajib memakainya (`SIDECAR_AST`)!
        snap = kumpulkan_peta_kode_workspace(self.ws, refresh_sidecar=False)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.source, "SIDECAR_AST")

        # 3. Mode dead_end (add -> list -> resolve)
        de_add = inspeksi_konteks(
            mode="dead_end",
            path_workspace=str(self.ws),
            target="add",
            opsi_json=json.dumps(
                {
                    "file": "pkg/payment_service.py",
                    "error": "TimeoutError",
                    "approach": "Naikkan timeout 60s",
                    "reason": "Worker tetap macet",
                }
            ),
        )
        self.assertIn("[Dead-End #1]", de_add)
        de_list = inspeksi_konteks(mode="dead_end", path_workspace=str(self.ws), target="list")
        self.assertIn("TimeoutError", de_list)
        de_res = inspeksi_konteks(
            mode="dead_end", path_workspace=str(self.ws), target="resolve", opsi_json='{"id": 1}'
        )
        self.assertIn("RESOLVED", de_res)

        # 4. Mode get (simpan 1 observasi lalu tarik lossless lewat MCP)
        from addons.context_shield.observer import store_raw_observation

        obs = store_raw_observation(self.ws, "pytest", exit_code=1, raw_output="line1\nERROR: boom\nline3")
        got = inspeksi_konteks(
            mode="get",
            path_workspace=str(self.ws),
            target=obs["obs_id"],
            opsi_json='{"grep": "boom"}',
        )
        self.assertIn("ERROR: boom", got)

        # 5. Mode drift & stats
        drift_out = inspeksi_konteks(mode="drift", path_workspace=str(self.ws), kode_proyek="fintech-app")
        self.assertIn("SIDECAR_AST", drift_out)
        stats_out = inspeksi_konteks(mode="stats", path_workspace=str(self.ws))
        self.assertIn("[Context Shield Stats]", stats_out)

        # 6. Security: tolak mode `exec` (tidak ada shell execution via MCP!), mode ilegal, & JSON rusak
        bad_exec = inspeksi_konteks(mode="exec", path_workspace=str(self.ws), target="whoami")
        self.assertIn("Mode tidak valid", bad_exec)
        bad_json = inspeksi_konteks(mode="stats", path_workspace=str(self.ws), opsi_json="{broken")
        self.assertIn("opsi_json tidak valid", bad_json)
        # Cek evaluasi_drift_teks tidak salah mendeteksi path absolut Windows
        ev_win = evaluasi_drift_teks(r"Log tersimpan di C:\Users\Dev\temp_script.py", snap)
        self.assertEqual(ev_win["missing_files"], [])

    # 5. Regresi Bug Hunt: prosa ID/EN, path traversal, tipe opsi JSON, orphan audit_drift, & double penalty
    def test_bug_hunt_regressions_prose_traversal_types_and_lifecycle(self) -> None:
        from src.mcp_server import nilai_solusi
        from src.services import gabung_atau_ganti_nama_proyek, hapus_proyek, perbarui_solusi, simpan_ktp_manual

        snap = kumpulkan_peta_kode_workspace(self.ws, refresh_sidecar=False)
        assert snap is not None

        # 1. Prosa alami ID/EN + path "../" & "./.py" TIDAK boleh memicu false positive!
        prosa = (
            "Pada `payment_service.py`, fungsi tersebut dan fungsi utama wajib cepat; "
            "function must handle retry, method yang dipakai aman; hindari ../../luar/foo.py dan ./.py."
        )
        ev_prosa = evaluasi_drift_teks(prosa, snap)
        self.assertEqual(ev_prosa["missing_files"], [])
        self.assertEqual(ev_prosa["missing_symbols"], [])

        # 2. Tipe opsi JSON non-standar (int lines, int branch, string "false", huge ttl_days) & path traversal
        from addons.context_shield.observer import store_raw_observation

        obs = store_raw_observation(self.ws, "pytest", exit_code=0, raw_output="l1\nl2\nl3")
        got_int = inspeksi_konteks(
            mode="get", path_workspace=str(self.ws), target=obs["obs_id"], opsi_json='{"lines": 2}'
        )
        self.assertIn("L0002: l2", got_int)

        pre_str_bool = inspeksi_konteks(
            mode="preflight",
            path_workspace=str(self.ws),
            target="pkg/payment_service.py",
            opsi_json='{"include_ktp": "false", "verbose": "false"}',
        )
        self.assertIn("[STATIC_PREFIX]", pre_str_bool)
        self.assertNotIn("KTP_CORE", pre_str_bool)

        de_trav = inspeksi_konteks(
            mode="dead_end",
            path_workspace=str(self.ws),
            target="add",
            opsi_json=json.dumps(
                {"file": "../../etc/passwd", "error": "E", "approach": "A", "reason": "R"}
            ),
        )
        self.assertIn("Karjimut Shield Error", de_trav)

        de_huge_ttl = inspeksi_konteks(
            mode="dead_end",
            path_workspace=str(self.ws),
            target="add",
            opsi_json=json.dumps(
                {"error": "HugeTTL", "approach": "Try", "reason": "Fail", "ttl_days": 999999999}
            ),
        )
        self.assertIn("[Dead-End #", de_huge_ttl)

        de_int_br = inspeksi_konteks(
            mode="dead_end", path_workspace=str(self.ws), target="list", opsi_json='{"branch": 123}'
        )
        self.assertNotIn("Traceback", de_int_br)

        # 3. nilai_solusi(berhasil=False, catatan=...) tidak boleh menghapus [AST_DRIFT] -> mencegah penalti ganda!
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                kode = resolve_proyek(conn, "fintech-app", str(self.ws))
                conn.execute(
                    "INSERT INTO ktp_proyek (kode_proyek, ringkasan_inti, jumlah_token, versi_ktp) VALUES (?, 'Aturan: jaga `hilang_x.py`.', 10, 1)",
                    (kode,),
                )
                conn.execute(
                    "INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten, confidence) VALUES (10, ?, '#x', 'Cek `hilang_x.py`.', 0.80)",
                    (kode,),
                )
            audit_drift_memori(conn, kode, str(self.ws))
            c_after_1 = float(conn.execute("SELECT confidence FROM laci_arsip WHERE id = 10").fetchone()["confidence"])
            self.assertAlmostEqual(c_after_1, 0.52, places=2)

        nilai_solusi("fintech-app", 10, berhasil=False, catatan="Gagal di prod", path_workspace=str(self.ws))
        with koneksi(self.db_path) as conn:
            c_after_fb = float(conn.execute("SELECT confidence FROM laci_arsip WHERE id = 10").fetchone()["confidence"])
            audit_drift_memori(conn, "fintech-app", str(self.ws))
            c_after_2 = float(conn.execute("SELECT confidence FROM laci_arsip WHERE id = 10").fetchone()["confidence"])
            self.assertAlmostEqual(c_after_2, c_after_fb, places=2)

            # 4. simpan_ktp_manual & perbarui_solusi membersihkan penanda drift lama; rename & hapus membersihkan audit_drift_memori
            simpan_ktp_manual(conn, "fintech-app", "Proyek fintech-app: KTP bersih baru. Stack: Python.")
            dr_clean = conn.execute(
                "SELECT ktp_drift_ringkas FROM audit_drift_memori WHERE kode_proyek = 'fintech-app'"
            ).fetchone()
            self.assertEqual(dr_clean["ktp_drift_ringkas"], "")

            perbarui_solusi(conn, "fintech-app", 10, "#x", "Cek `payment_service.py` terbaru.")
            cat_ed = conn.execute("SELECT catatan_evaluasi FROM laci_arsip WHERE id = 10").fetchone()["catatan_evaluasi"]
            self.assertNotIn("[AST_DRIFT]", cat_ed or "")
            self.assertIn("Gagal di prod", cat_ed or "")

            gabung_atau_ganti_nama_proyek(conn, "fintech-app", "fintech-v2")
            self.assertIsNone(
                conn.execute("SELECT 1 FROM audit_drift_memori WHERE kode_proyek = 'fintech-app'").fetchone()
            )
            self.assertIsNotNone(
                conn.execute("SELECT 1 FROM audit_drift_memori WHERE kode_proyek = 'fintech-v2'").fetchone()
            )

            hapus_proyek(conn, "fintech-v2")
            self.assertIsNone(
                conn.execute("SELECT 1 FROM audit_drift_memori WHERE kode_proyek = 'fintech-v2'").fetchone()
            )

    # 6. Regresi Round-2: multi-workspace preflight isolation, bool-as-int, DoS cap, rollback drift, CLI traversal, & nilai_solusi(True)
    def test_round2_multi_workspace_isolation_bool_dos_rollback_and_cli_traversal(self) -> None:
        from addons.context_shield.cli import main as shield_cli_main
        from src.ktp_manager import rollback_ktp, terapkan_ktp_baru
        from src.mcp_server import nilai_solusi

        # 1. Dua folder berbeda dengan NAMA SAMA (`backend`) -> preflight tidak boleh salah baca KTP tenant lain!
        ws_a = self.root / "client-a" / "backend"
        ws_b = self.root / "client-b" / "backend"
        ws_a.mkdir(parents=True)
        ws_b.mkdir(parents=True)
        (ws_a / "svc.py").write_text("def run_a():\n    return 'A'\n", encoding="utf-8")
        (ws_b / "svc.py").write_text("def run_b():\n    return 'B'\n", encoding="utf-8")

        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                kode_a = resolve_proyek(conn, "backend", str(ws_a))
                kode_b = resolve_proyek(conn, "backend", str(ws_b))
                self.assertNotEqual(kode_a, kode_b)
                terapkan_ktp_baru(conn, kode_a, "Proyek client-a: Rahasia Alfa.", 0)
                terapkan_ktp_baru(conn, kode_b, "Proyek client-b: Rahasia Beta.", 0)

        pre_b = inspeksi_konteks(
            mode="preflight",
            path_workspace=str(ws_b),
            target="svc.py",
            kode_proyek="backend",
            opsi_json='{"include_ktp": true}',
        )
        self.assertIn("Rahasia Beta", pre_b)
        self.assertNotIn("Rahasia Alfa", pre_b)

        # 2. Tolak boolean sebagai int (`{"id": true}`) & tolak opsi_json/target over-limit
        bad_bool = inspeksi_konteks(
            mode="dead_end", path_workspace=str(self.ws), target="resolve", opsi_json='{"id": true}'
        )
        self.assertIn("Karjimut Shield Error", bad_bool)
        bad_big = inspeksi_konteks(
            mode="stats", path_workspace=str(self.ws), opsi_json="{" + "a" * 8100 + "}"
        )
        self.assertIn("melebihi batas aman", bad_big)

        # 3. CLI `dead-end add --file ../../etc/passwd` wajib ditolak (exit 1)
        rc_cli = shield_cli_main(
            [
                "dead-end",
                "add",
                "--workspace",
                str(self.ws),
                "--file",
                "../../etc/passwd",
                "--error",
                "E",
                "--approach",
                "A",
                "--reason",
                "R",
            ]
        )
        self.assertEqual(rc_cli, 1)

        # 4. nilai_solusi(berhasil=True, catatan=...) tidak boleh memicu re-penalti drift pada Sleep Cycle berikutnya
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                kode = resolve_proyek(conn, "fintech-app", str(self.ws))
                terapkan_ktp_baru(conn, kode, "Proyek fintech-app: versi 1 bersih.", 0)
                terapkan_ktp_baru(conn, kode, "Proyek fintech-app: rujuk `hilang_z.py`.", 0)
                conn.execute(
                    "INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten, confidence) VALUES (20, ?, '#z', 'Cek `hilang_z.py`.', 0.80)",
                    (kode,),
                )
            audit_drift_memori(conn, kode, str(self.ws))

        nilai_solusi("fintech-app", 20, berhasil=True, catatan="Masih relevan via wrapper", path_workspace=str(self.ws))
        with koneksi(self.db_path) as conn:
            c_ok = float(conn.execute("SELECT confidence FROM laci_arsip WHERE id = 20").fetchone()["confidence"])
            audit_drift_memori(conn, "fintech-app", str(self.ws))
            c_after = float(conn.execute("SELECT confidence FROM laci_arsip WHERE id = 20").fetchone()["confidence"])
            self.assertAlmostEqual(c_after, c_ok, places=2)

            # 5. rollback_ktp membersihkan `ktp_drift_ringkas` lama dari KTP yang di-rollback
            with transaksi(conn):
                rollback_ktp(conn, "fintech-app")
            dr_row = conn.execute(
                "SELECT ktp_drift_ringkas FROM audit_drift_memori WHERE kode_proyek = 'fintech-app'"
            ).fetchone()
            self.assertEqual(dr_row["ktp_drift_ringkas"], "")

    # 7. Regresi Red-Team Deep: batas 400-char catatan_evaluasi, alias modul pada SIDECAR_AST, & nilai_solusi panjang
    def test_redteam_long_catatan_no_infinite_decay_and_module_alias_zero_fp(self) -> None:
        from addons.context_shield.indexer import build_index
        from src.mcp_server import nilai_solusi

        # Tambahkan alias modul lowercase (seperti `_tentukan_project_root = tentukan_project_root` di config.py)
        p_svc = self.ws / "pkg" / "payment_service.py"
        p_svc.write_text(p_svc.read_text(encoding="utf-8") + "\n_charge_alias = charge_v2\n", encoding="utf-8")
        build_index(self.ws, mine_git=False)

        long_note = "M" * 395
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                kode = resolve_proyek(conn, "fintech-app", str(self.ws))
                conn.execute(
                    """
                    INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten, confidence, catatan_evaluasi)
                    VALUES
                      (30, ?, '#long', 'Cek `hilang_long.py` segera.', 0.80, ?),
                      (31, ?, '#alias', 'Pada `payment_service.py`, panggil `_charge_alias()`.', 0.85, NULL)
                    """,
                    (kode, long_note, kode),
                )
            # 1. Audit #1 & #2 pada catatan manual 395 char -> [AST_DRIFT] tidak boleh terpotong & tidak boleh meluruh 2x
            audit_drift_memori(conn, kode, str(self.ws))
            r1 = conn.execute("SELECT confidence, catatan_evaluasi FROM laci_arsip WHERE id = 30").fetchone()
            self.assertIn("[AST_DRIFT]", r1["catatan_evaluasi"])
            self.assertLessEqual(len(r1["catatan_evaluasi"]), 400)
            c1 = float(r1["confidence"])
            self.assertAlmostEqual(c1, 0.52, places=2)

            audit_drift_memori(conn, kode, str(self.ws))
            c2 = float(conn.execute("SELECT confidence FROM laci_arsip WHERE id = 30").fetchone()["confidence"])
            self.assertAlmostEqual(c2, c1, places=2)

            # 2. Alias modul `_charge_alias` pada SIDECAR_AST tidak boleh dianggap drift (0% false positive!)
            r_alias = conn.execute("SELECT confidence, catatan_evaluasi FROM laci_arsip WHERE id = 31").fetchone()
            self.assertAlmostEqual(float(r_alias["confidence"]), 0.85, places=2)
            self.assertIsNone(r_alias["catatan_evaluasi"])

        # 3. nilai_solusi dengan catatan baru 390 char tetap melestarikan [AST_DRIFT] utuh (anti re-decay!)
        nilai_solusi("fintech-app", 30, berhasil=False, catatan="X" * 390, path_workspace=str(self.ws))
        with koneksi(self.db_path) as conn:
            r3 = conn.execute("SELECT confidence, catatan_evaluasi FROM laci_arsip WHERE id = 30").fetchone()
            self.assertIn("[AST_DRIFT]", r3["catatan_evaluasi"])
            self.assertLessEqual(len(r3["catatan_evaluasi"]), 400)
            c3 = float(r3["confidence"])
            audit_drift_memori(conn, "fintech-app", str(self.ws))
            c4 = float(conn.execute("SELECT confidence FROM laci_arsip WHERE id = 30").fetchone()["confidence"])
            self.assertAlmostEqual(c4, c3, places=2)


if __name__ == "__main__":
    unittest.main()
