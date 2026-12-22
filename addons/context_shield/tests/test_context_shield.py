"""Unit test komprehensif untuk Karjimut Context Shield v0.2.0 (stdlib unittest, kompatibel pytest)."""

from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from addons.context_shield.bridge import (
    baca_ktp_terpisah_ro,
    buka_karjimut_ro,
    cari_solusi_ro,
    hitung_token,
)
from addons.context_shield.cli import main as cli_main
from addons.context_shield.indexer import build_index, mine_git_cochanges
from addons.context_shield.observer import retrieve_observation, run_and_observe, store_raw_observation
from addons.context_shield.preflight import compute_env_fingerprint, generate_preflight, get_git_context
from addons.context_shield.store import (
    add_dead_end,
    get_sidecar_db_path,
    get_stats,
    init_sidecar_db,
    resolve_dead_end,
    sidecar_conn,
)


def _buat_mock_karjimut_db(db_path: Path) -> Path:
    """Membuat database mock dengan skema inti Karjimut termasuk `relasi_solusi`."""
    conn = sqlite3.connect(str(db_path))
    try:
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
            CREATE TABLE antrean_mentah (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kode_proyek TEXT NOT NULL,
                isi_log TEXT NOT NULL,
                estimasi_token_mentah INTEGER NOT NULL DEFAULT 0,
                status_rangkum INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE alias_proyek (
                alias TEXT PRIMARY KEY,
                kode_proyek TEXT NOT NULL
            );
            CREATE TABLE laci_arsip (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kode_proyek TEXT NOT NULL,
                tag_masalah TEXT NOT NULL,
                solusi_paten TEXT NOT NULL,
                confidence REAL NOT NULL DEFAULT 0.7,
                hit_count INTEGER NOT NULL DEFAULT 0,
                miss_count INTEGER NOT NULL DEFAULT 0,
                is_stale INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE relasi_solusi (
                source_id INTEGER NOT NULL,
                target_id INTEGER NOT NULL,
                relasi TEXT NOT NULL,
                PRIMARY KEY (source_id, target_id, relasi)
            );
            CREATE VIRTUAL TABLE laci_arsip_fts USING fts5(
                kode_proyek, tag_masalah, solusi_paten,
                content='laci_arsip', content_rowid='id',
                tokenize="unicode61 tokenchars '#-'"
            );
            CREATE TRIGGER laci_arsip_ai AFTER INSERT ON laci_arsip BEGIN
                INSERT INTO laci_arsip_fts(rowid, kode_proyek, tag_masalah, solusi_paten)
                VALUES (new.id, new.kode_proyek, new.tag_masalah, new.solusi_paten);
            END;
            """
        )
        conn.execute(
            """
            INSERT INTO ktp_proyek (kode_proyek, ringkasan_inti, jumlah_token, versi_ktp, waktu_update)
            VALUES ('demo-app', 'Proyek demo-app: API pembayaran Python. Aturan: (1) Wajib BEGIN IMMEDIATE.', 22, 1, '2026-12-01 10:00:00')
            """
        )
        conn.execute("INSERT INTO alias_proyek (alias, kode_proyek) VALUES ('demo-lama', 'demo-app')")
        conn.execute(
            """
            INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten, confidence, hit_count, is_stale)
            VALUES
              (1, 'demo-app', '#koneksi-db, #terkunci, #payment_service',
               'Pindahkan operasi file I/O di luar transaksi BEGIN IMMEDIATE untuk mencegah SQLITE_BUSY.', 0.92, 5, 0),
              (2, 'demo-app', '#timeout, #http',
               'Solusi lama: naikkan timeout ke 10 detik.', 0.75, 1, 0),
              (3, 'demo-app', '#payment_service, #old',
               'Solusi lama yang sudah usang.', 0.20, 0, 1),
              (4, 'demo-app', '#timeout, #http, #retry',
               'Solusi terbaru: gunakan connect timeout 5s + exponential backoff pada httpx.', 0.94, 4, 0)
            """
        )
        # Solusi #4 menggantikan (SUPERSEDED) solusi #2
        conn.execute(
            "INSERT INTO relasi_solusi (source_id, target_id, relasi) VALUES (4, 2, 'SUPERSEDED')"
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


class TestContextShield(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = self.root / "demo-app"
        self.ws.mkdir(parents=True)
        self.core_db = _buat_mock_karjimut_db(self.root / "core_karjimut.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_mini_workspace(self) -> None:
        (self.ws / "pkg").mkdir(exist_ok=True)
        (self.ws / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (self.ws / "pkg" / "settings.py").write_text(
            '''"""Konfigurasi dasar aplikasi."""
from dataclasses import dataclass

MAX_RETRY: int = 3
DEFAULT_CURRENCY = "IDR"

@dataclass(frozen=True)
class AppCfg:
    timeout_s: float = 5.0
''',
            encoding="utf-8",
        )
        (self.ws / "pkg" / "payment_service.py").write_text(
            '''"""Layanan transaksi pembayaran inti."""
from .settings import DEFAULT_CURRENCY, MAX_RETRY

FEE_RATE = 0.02

class PaymentProcessor:
    """Memproses mutasi saldo; WAJIB dipanggil di luar transaksi file I/O."""

    def charge(self, amount: int, currency: str = DEFAULT_CURRENCY, retries: int = MAX_RETRY) -> bool:
        """Jalankan penagihan saldo."""
        return amount > 0 and retries > 0


def calculate_fee(amount: int) -> int:
    """Hitung biaya layanan 2 persen."""
    return max(1, int(amount * FEE_RATE))
''',
            encoding="utf-8",
        )
        (self.ws / "pkg" / "hub.py").write_text(
            '''"""Facade re-export hub seperti consolidator.py."""
from .payment_service import PaymentProcessor, calculate_fee

__all__ = ["PaymentProcessor", "calculate_fee"]
''',
            encoding="utf-8",
        )
        (self.ws / "pkg" / "api.py").write_text(
            '''"""Endpoint HTTP pembayaran (mengimpor lewat re-export hub)."""
from .hub import PaymentProcessor, calculate_fee

def handle_checkout(total: int) -> dict:
    fee = calculate_fee(total)
    ok = PaymentProcessor().charge(total + fee)
    return {"ok": ok, "fee": fee}
''',
            encoding="utf-8",
        )
        (self.ws / "web.ts").write_text(
            '''export const API_VERSION = "v2";
export interface Invoice { id: string; }
export async function fetchInvoice(id: string) { return { id }; }
''',
            encoding="utf-8",
        )

    # 1. Strict Read-Only + SUPERSEDED redirect + ID-EN bilingual synonyms
    def test_bridge_read_only_superseded_and_bilingual_synonyms(self) -> None:
        with buka_karjimut_ro(self.core_db) as conn:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute(
                    "INSERT INTO antrean_mentah (kode_proyek, isi_log) VALUES ('demo-app', 'ilegal')"
                )

        ktp = baca_ktp_terpisah_ro(self.core_db, "demo-lama")
        self.assertIsNotNone(ktp)
        assert ktp is not None
        self.assertEqual(ktp["kode_proyek"], "demo-app")

        # Query Inggris ("connection locked") harus cocok dengan tag Indonesia (#koneksi-db, #terkunci)
        hits_bi = cari_solusi_ro(self.core_db, "demo-app", "database connection locked", limit=3)
        self.assertTrue(any(h["id"] == 1 for h in hits_bi))

        # Query timeout harus mengarahkan #2 (SUPERSEDED) ke penggantinya #4, bukan mengembalikan #2
        hits_sup = cari_solusi_ro(self.core_db, "demo-app", "http timeout", limit=3)
        ids_sup = [h["id"] for h in hits_sup]
        self.assertIn(4, ids_sup)
        self.assertNotIn(2, ids_sup)

        # Uji batas kata: token generik pendek ("run") tidak boleh memicu false positive pada teks "running"/"prune"
        hits_fp = cari_solusi_ro(self.core_db, "demo-app", "run", limit=3)
        self.assertEqual(hits_fp, [])

    # 2. Incremental AST + Constants + Decorators + PageRank
    def test_incremental_ast_constants_decorators_and_pagerank(self) -> None:
        self._write_mini_workspace()

        res1 = build_index(self.ws, mine_git=False)
        self.assertEqual(res1["files_total"], 6)
        self.assertEqual(res1["files_updated"], 6)
        self.assertGreaterEqual(res1["reexports_total"], 2)

        # Re-index tanpa perubahan -> semua dilewati
        res2 = build_index(self.ws, mine_git=False)
        self.assertEqual(res2["files_updated"], 0)
        self.assertEqual(res2["files_skipped"], 6)

        # Verifikasi konstanta, dekorator, dan file_ranks tersimpan
        sidecar_db = get_sidecar_db_path(self.ws)
        with sidecar_conn(sidecar_db) as conn:
            consts = [
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM symbols WHERE rel_path = 'pkg/settings.py' AND kind = 'const'"
                ).fetchall()
            ]
            self.assertIn("MAX_RETRY", consts)
            self.assertIn("DEFAULT_CURRENCY", consts)

            dec_row = conn.execute(
                "SELECT decorators FROM symbols WHERE rel_path = 'pkg/settings.py' AND name = 'AppCfg'"
            ).fetchone()
            self.assertIn("@dataclass(frozen=True)", str(dec_row["decorators"]))

            pr_row = conn.execute(
                "SELECT pagerank, in_degree FROM file_ranks WHERE rel_path = 'pkg/payment_service.py'"
            ).fetchone()
            self.assertGreater(float(pr_row["pagerank"]), 0.0)
            self.assertGreaterEqual(int(pr_row["in_degree"]), 1)

            # Distribusi PageRank wajib berjumlah 1.0
            total_pr = float(conn.execute("SELECT SUM(pagerank) FROM file_ranks").fetchone()[0])
            self.assertAlmostEqual(total_pr, 1.0, places=3)

        # Hapus 1 file -> bersih otomatis
        (self.ws / "web.ts").unlink()
        res3 = build_index(self.ws, mine_git=False)
        self.assertEqual(res3["files_removed"], 1)

    # 3. Re-Export Hub Transitive Blast Radius
    def test_reexport_hub_transitive_blast_radius(self) -> None:
        self._write_mini_workspace()
        build_index(self.ws, mine_git=False)

        card = generate_preflight(
            self.ws,
            "pkg/payment_service.py",
            karjimut_db_path=str(self.core_db),
            kode_proyek="demo-app",
        )
        # Direct caller: pkg/hub.py; Transitive caller via re-export: pkg/api.py!
        self.assertIn("pkg/hub.py", card["all_caller_paths"])
        self.assertIn("pkg/api.py", card["all_caller_paths"])
        self.assertGreaterEqual(card["direct_callers_count"], 1)
        self.assertGreaterEqual(card["transitive_callers_count"], 1)
        self.assertIn("REEXPORTED_BY: pkg/hub.py", card["static_prefix"])
        self.assertIn("[via pkg/hub.py:", card["static_prefix"])
        # Konstanta publik & constraint docstring kritis harus terlihat
        self.assertIn("FEE_RATE", card["static_prefix"])
        self.assertIn("WAJIB dipanggil di luar transaksi", card["static_prefix"])
        # Grounding & accuracy badges wajib ada
        self.assertIn("[CODE > MEMORY]", card["static_prefix"])
        self.assertIn("parser=EXACT_AST", card["static_prefix"])
        self.assertIn("scope=NAVIGATE_ONLY", card["static_prefix"])

        # Bahasa non-Python harus menampilkan PARTIAL_REGEX
        card_ts = generate_preflight(self.ws, "web.ts", karjimut_db_path=str(self.core_db), kode_proyek="demo-app")
        self.assertIn("parser=PARTIAL_REGEX", card_ts["static_prefix"])
        self.assertIn("API_VERSION", card_ts["static_prefix"])

    # 4. Git Co-Change Mining + Bulk Commit Filter
    def test_git_cochange_mining_and_bulk_filter(self) -> None:
        self._write_mini_workspace()
        git_env = {
            "GIT_AUTHOR_NAME": "Tester",
            "GIT_AUTHOR_EMAIL": "tester@example.com",
            "GIT_COMMITTER_NAME": "Tester",
            "GIT_COMMITTER_EMAIL": "tester@example.com",
        }

        def _git(*args: str) -> None:
            proc = subprocess.run(
                ["git", "-C", str(self.ws), *args],
                capture_output=True,
                text=True,
                env={**dict(**subprocess.os.environ), **git_env},
                check=False,
            )
            if proc.returncode != 0:
                self.skipTest(f"git tidak dapat dijalankan: {proc.stderr}")

        _git("init")
        bulk_dir = self.ws / "bulk"
        bulk_dir.mkdir()
        for i in range(28):
            (bulk_dir / f"f{i}.py").write_text(f"X = {i}\n", encoding="utf-8")
        _git("add", ".")
        _git("commit", "-m", "chore: initial bulk")

        for idx in range(3):
            p1 = self.ws / "pkg" / "payment_service.py"
            p2 = self.ws / "pkg" / "api.py"
            p1.write_text(p1.read_text(encoding="utf-8") + f"\n# rev {idx}\n", encoding="utf-8")
            p2.write_text(p2.read_text(encoding="utf-8") + f"\n# rev {idx}\n", encoding="utf-8")
            _git("add", "pkg/payment_service.py", "pkg/api.py")
            _git("commit", "-m", f"feat: sync payment rev {idx}")

        sidecar_db = get_sidecar_db_path(self.ws)
        with sidecar_conn(sidecar_db) as conn:
            info = mine_git_cochanges(conn, self.ws, force=True)
            self.assertFalse(info["skipped"])
            rows = conn.execute(
                "SELECT file_b FROM co_changes WHERE file_a = 'pkg/payment_service.py'"
            ).fetchall()
            targets = [str(r["file_b"]) for r in rows]
            self.assertIn("pkg/api.py", targets)
            self.assertFalse(any(t.startswith("bulk/") for t in targets))

    # 5. Cache Prefix Stability + Branch-Aware Dead-End + Imported-File Invalidation
    def test_preflight_cache_branch_and_dependency_invalidation(self) -> None:
        self._write_mini_workspace()
        build_index(self.ws, mine_git=False)

        sidecar_db = get_sidecar_db_path(self.ws)
        git_ctx = get_git_context(self.ws)
        fp_exact = compute_env_fingerprint(
            self.ws, "pkg/payment_service.py", imported_files=["pkg/settings.py"], git_ctx=git_ctx
        )
        with sidecar_conn(sidecar_db) as conn:
            add_dead_end(
                conn,
                error_sig="SQLITE_BUSY",
                approach="Naikkan timeout saja",
                reason="I/O masih di dalam transaksi",
                target_path="pkg/payment_service.py",
                env_fingerprint=fp_exact,
                git_branch=git_ctx["branch"],
                commit_sha=git_ctx["head"],
            )
            # Tambahkan dead-end dari branch eksperimen lain
            add_dead_end(
                conn,
                error_sig="LegacySchemaError",
                approach="Rollback kolom v1",
                reason="Hanya gagal di branch migrasi lama",
                target_path="pkg/payment_service.py",
                env_fingerprint=fp_exact,
                git_branch="feature/old-migration",
                commit_sha="deadbeef1234",
            )

        card1 = generate_preflight(
            self.ws,
            "payment_service.py",
            karjimut_db_path=str(self.core_db),
            kode_proyek="demo-app",
            include_ktp=True,
        )
        self.assertIn("⛔ JANGAN ULANGI (branch & env sama)", card1["volatile_tail"])
        self.assertIn("PERNAH GAGAL di branch 'feature/old-migration'", card1["volatile_tail"])

        # Ubah metadata volatil di core DB -> STATIC_PREFIX WAJIB identik byte-for-byte
        conn_core = sqlite3.connect(str(self.core_db))
        try:
            conn_core.execute(
                "UPDATE ktp_proyek SET versi_ktp = 9, waktu_update = '2026-12-22 23:59:59' WHERE kode_proyek = 'demo-app'"
            )
            conn_core.commit()
        finally:
            conn_core.close()

        card2 = generate_preflight(
            self.ws,
            "pkg/payment_service.py",
            karjimut_db_path=str(self.core_db),
            kode_proyek="demo-app",
            include_ktp=True,
        )
        self.assertEqual(card1["static_prefix"], card2["static_prefix"])

        # Ubah FILE IMPOR LANGSUNG (`pkg/settings.py`), BUKAN `payment_service.py` -> dead-end HARUS melunak!
        settings_fp = self.ws / "pkg" / "settings.py"
        settings_fp.write_text(settings_fp.read_text(encoding="utf-8") + "\n# changed dep\n", encoding="utf-8")
        card3 = generate_preflight(
            self.ws,
            "pkg/payment_service.py",
            karjimut_db_path=str(self.core_db),
            kode_proyek="demo-app",
        )
        self.assertNotIn("⛔ JANGAN ULANGI", card3["volatile_tail"])
        self.assertIn("⚠️ PERNAH GAGAL (env/dependensi berubah", card3["volatile_tail"])

    # 6. AUTO_RAW Threshold & Warning Detection on exit_code == 0
    def test_observer_auto_raw_and_warning_detection_on_success(self) -> None:
        self._write_mini_workspace()

        # Output pendek (<= 400 token) -> AUTO_RAW (0% pemotongan!)
        short_out = "Ran 6 tests in 0.12s\nOK\nAll invariants verified."
        res_short = store_raw_observation(self.ws, "unittest", exit_code=0, raw_output=short_out)
        self.assertTrue(res_short["was_auto_raw"])
        self.assertIn("AUTO_RAW", res_short["stub_output"])
        self.assertIn("All invariants verified.", res_short["stub_output"])
        # File log `tee` harus ada di disk
        log_fp = self.ws / res_short["raw_log_path"]
        self.assertTrue(log_fp.is_file())

        # Output besar exit=0 tapi ada SyntaxWarning + skipped -> TIDAK boleh disembunyikan!
        big_pass = [f"tests/test_suite.py::test_item_{i:03d} PASSED [{i}%]" for i in range(1, 130)]
        big_pass.insert(20, "sleep-mcp/src/foo.py:42: SyntaxWarning: invalid escape sequence '\\d'")
        big_pass.append("========================= 127 passed, 2 skipped in 3.1s =========================")
        res_warn = store_raw_observation(self.ws, "pytest -v", exit_code=0, raw_output="\n".join(big_pass))
        self.assertFalse(res_warn["was_auto_raw"])
        self.assertGreaterEqual(res_warn["warnings_count"], 1)
        self.assertIn("WARNINGS/SKIPS", res_warn["stub_output"])
        self.assertIn("SyntaxWarning", res_warn["stub_output"])
        self.assertIn("2 skipped", res_warn["stub_output"])

    # 7. Full Assertion Block Preservation (±3 padding) without needing `get`
    def test_observer_preserves_full_assertion_diff_and_context(self) -> None:
        self._write_mini_workspace()
        lines = [f"tests/test_api.py::test_ok_{i:03d} PASSED" for i in range(1, 130)]
        lines.extend(
            [
                "=================================== FAILURES ===================================",
                "_____________________________ test_fee_calculation _____________________________",
                "    def test_fee_calculation():",
                "        payload = {'amount': 10000, 'currency': 'IDR'}",
                "        result = calculate_fee(payload['amount'])",
                ">       assert result == 250",
                "E       AssertionError: Expected 250 != Actual 200",
                "E       assert 200 == 250",
                "pkg/payment_service.py:16: AssertionError",
                "========================= 1 failed, 129 passed in 2.4s =========================",
            ]
        )
        res = store_raw_observation(
            self.ws,
            "pytest -v",
            exit_code=1,
            raw_output="\n".join(lines),
            karjimut_db_path=str(self.core_db),
            kode_proyek="demo-app",
        )
        self.assertFalse(res["was_auto_raw"])
        self.assertLess(res["stub_tokens"], res["raw_tokens"] * 0.45)
        # Seluruh konteks penyebab error wajib hadir utuh pada Turn 1!
        self.assertIn("payload = {'amount': 10000", res["stub_output"])
        self.assertIn("assert result == 250", res["stub_output"])
        self.assertIn("Expected 250 != Actual 200", res["stub_output"])
        self.assertIn("pkg/payment_service.py:16", res["stub_output"])

    # 8. Secret Redaction on BOTH SQLite & Disk `tee` Log + Lossless Retrieval
    def test_observer_secret_redaction_disk_and_retrieval(self) -> None:
        self._write_mini_workspace()
        build_index(self.ws, mine_git=False)
        sidecar_db = get_sidecar_db_path(self.ws)
        git_ctx = get_git_context(self.ws)
        fp = compute_env_fingerprint(
            self.ws, "pkg/payment_service.py", imported_files=["pkg/settings.py"], git_ctx=git_ctx
        )
        with sidecar_conn(sidecar_db) as conn:
            de_id = add_dead_end(
                conn,
                error_sig="OperationalError: database is locked",
                approach="Matikan WAL mode",
                reason="Tetap SQLITE_BUSY",
                target_path="pkg/payment_service.py",
                env_fingerprint=fp,
                git_branch=git_ctx["branch"],
                commit_sha=git_ctx["head"],
            )

        fake_log_lines = [f"INFO: processing batch item {i} for payment pipeline" for i in range(120)]
        fake_log_lines.extend(
            [
                "DEBUG: Authorization: Bearer SuperSecretToken_99887766",
                "DEBUG: key=AIzaSyDummySecretKey12345678901234567890",
                "Traceback (most recent call last):",
                '  File "pkg/payment_service.py", line 14, in charge',
                "    conn.execute('UPDATE saldo ...')",
                "sqlite3.OperationalError: database is locked (SQLITE_BUSY in payment_service)",
                "FAILED tests/test_pay.py::test_charge - sqlite3.OperationalError: database is locked",
            ]
        )
        res = store_raw_observation(
            self.ws,
            "pytest tests/test_pay.py",
            exit_code=1,
            raw_output="\n".join(fake_log_lines),
            karjimut_db_path=str(self.core_db),
            kode_proyek="demo-app",
            target_path="pkg/payment_service.py",
        )
        # Cek redaksi di DB, stub, DAN file tee di disk
        disk_text = (self.ws / res["raw_log_path"]).read_text(encoding="utf-8")
        for blob in (res["raw_output"], res["stub_output"], disk_text):
            self.assertNotIn("SuperSecretToken_99887766", blob)
            self.assertNotIn("AIzaSyDummySecretKey12345678901234567890", blob)
        self.assertIn("[KARJIMUT_VAULT #1", res["stub_output"])
        self.assertIn(f"[DEAD_END #{de_id}]", res["stub_output"])

        got = retrieve_observation(res["obs_id"], self.ws, grep="FAILED")
        self.assertEqual(got["matched_lines"], 1)
        self.assertIn("test_charge", got["content"])

        with sidecar_conn(sidecar_db) as conn:
            self.assertTrue(resolve_dead_end(conn, de_id))
            st = get_stats(conn)
            self.assertEqual(st["dead_ends_resolved"], 1)

    # 9. Idempotent v0.1.0 -> v0.2.0 Sidecar DB Schema Migration
    def test_sidecar_v1_to_v2_schema_migration(self) -> None:
        legacy_db = self.root / "legacy_v1.db"
        conn = sqlite3.connect(str(legacy_db))
        try:
            conn.executescript(
                """
                CREATE TABLE files (rel_path TEXT PRIMARY KEY, content_hash TEXT NOT NULL, mtime REAL NOT NULL, line_count INTEGER NOT NULL DEFAULT 0, lang TEXT NOT NULL DEFAULT 'python', indexed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
                CREATE TABLE symbols (id INTEGER PRIMARY KEY AUTOINCREMENT, rel_path TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, parent TEXT NOT NULL DEFAULT '', start_line INTEGER NOT NULL, end_line INTEGER NOT NULL, signature TEXT NOT NULL DEFAULT '', doc_summary TEXT NOT NULL DEFAULT '', body_hash TEXT NOT NULL DEFAULT '');
                CREATE TABLE dead_ends (id INTEGER PRIMARY KEY AUTOINCREMENT, error_sig TEXT NOT NULL, target_path TEXT NOT NULL DEFAULT '', approach TEXT NOT NULL, reason TEXT NOT NULL, env_fingerprint TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'ACTIVE', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, expires_at TIMESTAMP NULL);
                CREATE TABLE observations (obs_id TEXT PRIMARY KEY, command TEXT NOT NULL, exit_code INTEGER NOT NULL, raw_output TEXT NOT NULL, stub_output TEXT NOT NULL, raw_tokens INTEGER NOT NULL DEFAULT 0, stub_tokens INTEGER NOT NULL DEFAULT 0, raw_lines INTEGER NOT NULL DEFAULT 0, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
                INSERT INTO dead_ends (error_sig, approach, reason) VALUES ('OldErr', 'OldTry', 'OldReason');
                """
            )
            conn.commit()
        finally:
            conn.close()

        init_sidecar_db(legacy_db)
        with sidecar_conn(legacy_db) as conn2:
            de_cols = {r["name"] for r in conn2.execute("PRAGMA table_info(dead_ends)").fetchall()}
            self.assertIn("git_branch", de_cols)
            self.assertIn("commit_sha", de_cols)
            sym_cols = {r["name"] for r in conn2.execute("PRAGMA table_info(symbols)").fetchall()}
            self.assertIn("decorators", sym_cols)
            obs_cols = {r["name"] for r in conn2.execute("PRAGMA table_info(observations)").fetchall()}
            self.assertIn("raw_log_path", obs_cols)
            self.assertIn("was_auto_raw", obs_cols)
            # Baris lama tetap utuh
            row = conn2.execute("SELECT error_sig FROM dead_ends WHERE error_sig = 'OldErr'").fetchone()
            self.assertIsNotNone(row)

    # 10. CLI End-to-End (index, exec, get, dead-end, stats)
    def test_cli_end_to_end(self) -> None:
        self._write_mini_workspace()

        buf_out = io.StringIO()
        buf_err = io.StringIO()
        with redirect_stdout(buf_out), redirect_stderr(buf_err):
            rc = cli_main(["index", "--workspace", str(self.ws), "--no-git", "--json"])
        self.assertEqual(rc, 0)
        idx_json = json.loads(buf_out.getvalue())
        self.assertEqual(idx_json["files_total"], 6)

        obs = run_and_observe(
            [sys.executable, "-c", "for i in range(120): print(f'row {i} processing pipeline ok'); print('Ran 120 tests OK')"],
            self.ws,
        )
        self.assertEqual(obs["exit_code"], 0)
        self.assertFalse(obs["was_auto_raw"])
        self.assertLess(obs["stub_tokens"], obs["raw_tokens"])
        self.assertGreater(hitung_token(obs["raw_output"]), 400)

        buf_get = io.StringIO()
        with redirect_stdout(buf_get):
            rc_get = cli_main(["get", obs["obs_id"], "--workspace", str(self.ws), "--lines", "1:3"])
        self.assertEqual(rc_get, 0)
        self.assertIn("L0001: row 0", buf_get.getvalue())

        buf_de = io.StringIO()
        with redirect_stdout(buf_de):
            rc_de = cli_main(
                [
                    "dead-end",
                    "add",
                    "--workspace",
                    str(self.ws),
                    "--file",
                    "pkg/payment_service.py",
                    "--error",
                    "ValueError",
                    "--approach",
                    "Ignore negative",
                    "--reason",
                    "Breaks refund test",
                ]
            )
        self.assertEqual(rc_de, 0)
        self.assertIn("branch=", buf_de.getvalue())

        buf_stats = io.StringIO()
        with redirect_stdout(buf_stats):
            rc_st = cli_main(["stats", "--workspace", str(self.ws), "--json"])
        self.assertEqual(rc_st, 0)
        st_json = json.loads(buf_stats.getvalue())
        self.assertEqual(st_json["observations_count"], 1)
        self.assertGreaterEqual(st_json["reexports_indexed"], 2)

    # 11. Regresi Audit: Error Flood Cap, Exact Header Token, Invalid Regex Grep, Cross-Dir Dead-End
    def test_audit_regressions_error_flood_regex_and_isolation(self) -> None:
        self._write_mini_workspace()
        (self.ws / "other_pkg").mkdir(exist_ok=True)
        (self.ws / "other_pkg" / "__init__.py").write_text("X = 1\n", encoding="utf-8")

        # 1. Error flood 300 baris ERROR berturut-turut tidak boleh meledakkan ukuran stub
        flood = "\n".join(f"ERROR: compiler failed on token_{i} in module_alpha.py:{i}" for i in range(1, 301))
        res_flood = store_raw_observation(self.ws, "build", exit_code=1, raw_output=flood, error_budget_tokens=450)
        self.assertTrue(res_flood["truncated_failures"])
        self.assertLess(res_flood["stub_tokens"], 700)
        self.assertIn(f"-> {res_flood['stub_tokens']} tok", res_flood["stub_output"])

        # 2. Invalid regex di `--grep` harus jatuh aman ke literal substring tanpa crash
        got_lit = retrieve_observation(res_flood["obs_id"], self.ws, grep="token_15[unclosed(")
        self.assertEqual(got_lit["matched_lines"], 0)
        got_ok = retrieve_observation(res_flood["obs_id"], self.ws, grep="token_150")
        self.assertEqual(got_ok["matched_lines"], 1)

        # 3. Dead-end pada pkg/__init__.py TIDAK boleh bocor ke other_pkg/__init__.py
        sidecar_db = get_sidecar_db_path(self.ws)
        with sidecar_conn(sidecar_db) as conn:
            add_dead_end(
                conn,
                error_sig="CircularImportError",
                approach="Import eager di pkg",
                reason="Hanya gagal di pkg",
                target_path="pkg/__init__.py",
                env_fingerprint="fp1",
            )
            from addons.context_shield.store import find_matching_dead_ends

            matched_other = find_matching_dead_ends(conn, target_path="other_pkg/__init__.py")
            self.assertEqual(matched_other, [])
            matched_exact = find_matching_dead_ends(conn, target_path="pkg/__init__.py")
            self.assertEqual(len(matched_exact), 1)

        # 4. AUTO_RAW overhead footer harus ultra-tipis (<= 18 token) & savings_pct jujur
        short_res = store_raw_observation(self.ws, "echo hi", exit_code=0, raw_output="hello world ok")
        self.assertTrue(short_res["was_auto_raw"])
        self.assertLessEqual(short_res["stub_tokens"] - short_res["raw_tokens"], 18)
        self.assertLessEqual(short_res["savings_pct"], 0.0)

    # 12. Regresi Deep Audit: URI karakter `#`, summary+error-flood, `--verbose` full, wildcard re-export, CLI range
    def test_deep_audit_uri_multiblock_verbose_wildcard_and_cli_range(self) -> None:
        self._write_mini_workspace()

        # 1. SQLite RO URI dengan `#` & spasi pada nama folder wajib tetap membuka DB & strict read-only
        special_dir = self.root / "proj #1 space"
        special_dir.mkdir()
        special_db = _buat_mock_karjimut_db(special_dir / "core.db")
        with buka_karjimut_ro(special_db) as conn:
            row = conn.execute("SELECT kode_proyek FROM ktp_proyek WHERE kode_proyek = 'demo-app'").fetchone()
            self.assertIsNotNone(row)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM ktp_proyek")

        # 2. Multi-block: error flood (block 0) + jeda + summary 1 baris (block 1) -> error block TIDAK boleh hilang!
        flood_then_summary = (
            [f"ERROR: build_step_{i} failed in payment_service.py:{i}" for i in range(1, 180)]
            + [f"tests/test_ok.py::test_pass_{i} PASSED" for i in range(1, 12)]
            + ["========================= 1 failed, 11 passed in 1.2s ========================="]
        )
        res_mb = store_raw_observation(
            self.ws, "pytest", exit_code=1, raw_output="\n".join(flood_then_summary), error_budget_tokens=450
        )
        self.assertTrue(res_mb["truncated_failures"])
        self.assertIn("build_step_179", res_mb["stub_output"])
        self.assertIn("1 failed, 11 passed", res_mb["stub_output"])

        # 3. Wildcard re-export (`from .hub import *`) harus terdeteksi di transitive blast radius
        (self.ws / "pkg" / "wildcard_consumer.py").write_text(
            "from .hub import *\nRESULT = calculate_fee(5000)\n", encoding="utf-8"
        )
        build_index(self.ws, mine_git=False)
        card_wc = generate_preflight(self.ws, "pkg/payment_service.py", karjimut_db_path=str(self.core_db))
        self.assertIn("pkg/wildcard_consumer.py", card_wc["all_caller_paths"])

        # 4. `--verbose` harus membersihkan status `truncated=no` meski batas default kecil
        card_small = generate_preflight(
            self.ws, "pkg/payment_service.py", max_callers=1, max_symbols=1, verbose=False
        )
        self.assertIn("truncated=yes(", card_small["static_prefix"])
        card_full = generate_preflight(
            self.ws, "pkg/payment_service.py", max_callers=1, max_symbols=1, verbose=True
        )
        self.assertIn("truncated=no", card_full["static_prefix"])
        self.assertEqual(len(card_full["callers"]), card_full["callers_count"])

        # 5. CLI `_parse_line_range` menolak angka negatif & format rusak
        from addons.context_shield.cli import _parse_line_range

        for bad in ("-5", "0:10", "10:5", "1:5:9", ":"):
            with self.assertRaises(ValueError):
                _parse_line_range(bad)
        self.assertEqual(_parse_line_range("10-20"), (10, 20))

    # 13. Regresi Red-Team Deep: ANSI stripping, obs_id burst uniqueness, deep relative import, syntax error badge, deleted file
    def test_redteam_ansi_burst_relimport_syntax_and_deleted_file(self) -> None:
        import concurrent.futures
        from addons.context_shield.indexer import _resolve_python_import
        from addons.context_shield.observer import build_observation_stub

        self._write_mini_workspace()

        # 1. ANSI color escape codes pada pytest harus bersih & tidak memecah kompresi
        ansi_lines = [f"tests/test_x.py::test_ok_{i:03d} \x1b[32mPASSED\x1b[0m" for i in range(1, 140)]
        ansi_lines.extend(
            [
                "\x1b[31mFAILED\x1b[0m tests/test_x.py::test_charge - ValueError: bad",
                "\x1b[1;31mE       AssertionError: expected 10 != 20\x1b[0m",
                "\x1b[31m=================== 1 failed, 139 passed in 1.5s ===================\x1b[0m",
            ]
        )
        stub = build_observation_stub(
            obs_id="obs_ansi99", command_str="pytest --color=yes", exit_code=1, raw_output="\n".join(ansi_lines)
        )
        self.assertNotIn("\x1b[", stub["stub_output"])
        self.assertIn("AssertionError: expected 10 != 20", stub["stub_output"])
        self.assertLess(stub["stub_tokens"], stub["raw_tokens"] * 0.45)

        # 2. Burst 24 thread paralel dengan command & output identik -> 24/24 obs_id unik (0 collision!)
        def _mk(_i: int) -> str:
            return store_raw_observation(self.ws, "same_cmd", exit_code=0, raw_output="same ok")["obs_id"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            obs_ids = list(ex.map(_mk, range(24)))
        self.assertEqual(len(set(obs_ids)), 24)

        # 3. Relative import melampaui kedalaman direktori (`from ....foo` di root) wajib mengembalikan None
        self.assertIsNone(_resolve_python_import("a.py", "foo", 4, {"a.py", "foo.py"}, {"foo": ["foo.py"]}))

        # 4. File Python dengan SyntaxError wajib melaporkan parser=SYNTAX_ERROR_AST (bukan EXACT_AST)
        broken_fp = self.ws / "pkg" / "broken_syn.py"
        broken_fp.write_text("def oops(:\n    return 1\n", encoding="utf-8")
        build_index(self.ws, mine_git=False)
        card_broken = generate_preflight(self.ws, "pkg/broken_syn.py", auto_index=False)
        self.assertIn("parser=SYNTAX_ERROR_AST", card_broken["static_prefix"])

        # 5. File yang sudah dihapus dari disk -> auto_index=True wajib menolak (FileNotFoundError), bukan kartu basi
        broken_fp.unlink()
        with self.assertRaises(FileNotFoundError):
            generate_preflight(self.ws, "pkg/broken_syn.py", auto_index=True)


if __name__ == "__main__":
    unittest.main()
