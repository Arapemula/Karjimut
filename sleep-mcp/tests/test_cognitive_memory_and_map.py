"""Unit test untuk fitur memori kognitif v2.2 (Ebbinghaus Spacing, Source Monitoring,
Salience Weighting) & Peta Memori Visual Read-Only (`karjimut map`).

Menggunakan stdlib `unittest` sehingga kompatibel penuh dengan `pytest` maupun `python -m unittest`.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

_SLEEP_MCP_DIR = Path(__file__).resolve().parents[1]
_REPO_ROOT = _SLEEP_MCP_DIR.parent
for _p in (str(_SLEEP_MCP_DIR), str(_REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from src.archive_manager import (  # noqa: E402
    hitung_stabilitas_ebbinghaus,
    simpan_arsip_deduplikasi,
    sinkron_salience_pagerank,
    terapkan_memory_decay,
)
from src.consolidator import jalankan_sleep_cycle  # noqa: E402
from src.db import init_db, koneksi, resolve_proyek, transaksi  # noqa: E402
from src.fts_search import cari_solusi_fts_conn  # noqa: E402
from src.mcp_server import cari_laci_solusi, nilai_solusi, titip_catatan_kerja  # noqa: E402
from src.memory_map import ekspor_peta_memori, kumpulkan_data_peta_memori, main as map_cli_main  # noqa: E402
from src.services import tambah_solusi  # noqa: E402


class TestCognitiveMemoryAndMap(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = self.root / "brain-app"
        self.ws.mkdir(parents=True)
        self.db_path = str(self.root / "karjimut_v22.db")
        init_db(self.db_path)

        self._old_env = {
            "KARJIMUT_DB_PATH": os.environ.get("KARJIMUT_DB_PATH"),
            "SLEEP_MCP_DB_PATH": os.environ.get("SLEEP_MCP_DB_PATH"),
            "USE_LOCAL_FALLBACK": os.environ.get("USE_LOCAL_FALLBACK"),
        }
        os.environ["KARJIMUT_DB_PATH"] = self.db_path
        os.environ["SLEEP_MCP_DB_PATH"] = self.db_path
        os.environ["USE_LOCAL_FALLBACK"] = "true"

    def tearDown(self) -> None:
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    # 1. Uji Migrasi Idempoten pada Database Lama (v2.0.x / v2.1.0 tanpa kolom provenance & salience)
    def test_legacy_db_migration_adds_provenance_and_salience_safely(self) -> None:
        legacy_db = str(self.root / "legacy_v210.db")
        conn_raw = sqlite3.connect(legacy_db)
        try:
            conn_raw.executescript(
                """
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
                    waktu_dibuat TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten, confidence, hit_count)
                VALUES
                  (1, 'legacy-proj', '#db-lock', 'Aktifkan WAL mode SQLite untuk concurrency.', 0.90, 3),
                  (2, 'legacy-proj', '#cors-err', 'Tambahkan allow_origins pada middleware.', 0.70, 0);
                """
            )
            conn_raw.commit()
        finally:
            conn_raw.close()

        # Jalankan init_db 2x (uji idempotensi migrasi)
        init_db(legacy_db)
        init_db(legacy_db)

        with koneksi(legacy_db) as conn:
            r1 = conn.execute("SELECT provenance, salience FROM laci_arsip WHERE id = 1").fetchone()
            r2 = conn.execute("SELECT provenance, salience FROM laci_arsip WHERE id = 2").fetchone()
            self.assertEqual(r1["provenance"], "VERIFIED")
            self.assertAlmostEqual(float(r1["salience"]), 1.0, places=2)
            self.assertEqual(r2["provenance"], "INFERRED")
            self.assertAlmostEqual(float(r2["salience"]), 1.0, places=2)

            # Pastikan pencarian & decay berjalan normal pada DB hasil migrasi
            conn.execute("INSERT INTO laci_arsip_fts(laci_arsip_fts) VALUES ('rebuild');")
            res = cari_solusi_fts_conn(conn, "legacy-proj", "WAL mode SQLite", limit=2)
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["provenance"], "VERIFIED")

    # 2. Uji Spacing Effect / Kurva Lupa Ebbinghaus berbasis hit_count & salience
    def test_ebbinghaus_spacing_effect_slows_decay_for_proven_and_salient_memories(self) -> None:
        self.assertEqual(hitung_stabilitas_ebbinghaus(0, 1.0), 1.0)
        self.assertGreater(hitung_stabilitas_ebbinghaus(3, 1.0), 2.0)
        self.assertGreater(hitung_stabilitas_ebbinghaus(3, 1.5), hitung_stabilitas_ebbinghaus(3, 1.0))

        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                conn.execute(
                    """
                    INSERT INTO laci_arsip
                        (id, kode_proyek, tag_masalah, solusi_paten, confidence, hit_count, salience, last_hit)
                    VALUES
                      (1, 'eb-proj', '#once', 'Catatan sekali lewat.', 0.80, 0, 1.0, datetime('now', '-20 days')),
                      (2, 'eb-proj', '#proven', 'Solusi teruji 3x.', 0.80, 3, 1.0, datetime('now', '-20 days')),
                      (3, 'eb-proj', '#painful-old', 'Solusi teruji & penting lama.', 0.80, 3, 1.5, datetime('now', '-60 days')),
                      (4, 'eb-proj', '#weak-old', 'Solusi biasa lama.', 0.80, 0, 1.0, datetime('now', '-60 days'))
                    """
                )

            decayed = terapkan_memory_decay(conn, "eb-proj", hari_threshold=14, faktor_decay=0.90)
            # #1 (20d >= 14d), #3 (60d >= 14*2.7=37.8d), #4 (60d >= 14d) meluruh; #2 (20d < 30.8d) terlindungi!
            self.assertEqual(decayed, 3)

            confs = {
                int(r["id"]): float(r["confidence"])
                for r in conn.execute("SELECT id, confidence FROM laci_arsip WHERE kode_proyek = 'eb-proj'").fetchall()
            }
            self.assertAlmostEqual(confs[1], 0.72, places=2)  # 0.80 * 0.90
            self.assertAlmostEqual(confs[2], 0.80, places=2)  # Belum lewat ambang Ebbinghaus!
            self.assertGreater(confs[3], confs[4])  # Solusi proven+salient meluruh jauh lebih lambat dari biasa
            self.assertLess(confs[3], 0.80)

            # Cooldown idempoten pada siklus yang sama
            self.assertEqual(terapkan_memory_decay(conn, "eb-proj", hari_threshold=14, faktor_decay=0.90), 0)

    # 3. Uji Source Monitoring (VERIFIED vs INFERRED), downgrade saat gagal, & ranking tie-break
    def test_source_monitoring_lifecycle_downgrade_and_search_output(self) -> None:
        # 1. Solusi dari Sleep Cycle lahir sebagai INFERRED
        titip_catatan_kerja(
            "brain-app",
            "Solusi: Atasi error timeout koneksi Redis dengan socket_timeout=5 pada klien (#redis-timeout, #cache).",
            path_workspace=str(self.ws),
        )
        hasil_sc = jalankan_sleep_cycle("brain-app", db_path=self.db_path, paksa_lokal=True)
        self.assertEqual(hasil_sc.status, "SUCCESS")

        out_inferred = cari_laci_solusi("brain-app", "redis socket_timeout", path_workspace=str(self.ws))
        self.assertIn("| INFERRED |", out_inferred)

        with koneksi(self.db_path) as conn:
            sid = int(
                conn.execute("SELECT id FROM laci_arsip WHERE kode_proyek = 'brain-app' LIMIT 1").fetchone()["id"]
            )
            # Solusi manual dari tambah_solusi otomatis VERIFIED
            sid_manual = tambah_solusi(
                conn, "brain-app", "#manual-fix", "Gunakan connection pooling max_connections=10 pada client."
            )
            prov_manual = conn.execute("SELECT provenance FROM laci_arsip WHERE id = ?", (sid_manual,)).fetchone()[0]
            self.assertEqual(prov_manual, "VERIFIED")

        # 2. Feedback berhasil -> naik jadi VERIFIED
        fb_ok = nilai_solusi("brain-app", sid, berhasil=True, path_workspace=str(self.ws))
        self.assertIn("Source: VERIFIED", fb_ok)
        out_verified = cari_laci_solusi("brain-app", "redis socket_timeout", path_workspace=str(self.ws))
        self.assertIn("| VERIFIED |", out_verified)

        # 3. Feedback gagal berulang (miss > hit) -> turun kembali ke INFERRED & TIDAK boleh ditimpa balik oleh hit_count!
        nilai_solusi("brain-app", sid, berhasil=False, path_workspace=str(self.ws))
        fb_fail2 = nilai_solusi("brain-app", sid, berhasil=False, path_workspace=str(self.ws))
        self.assertIn("Source: INFERRED", fb_fail2)

        with koneksi(self.db_path) as conn:
            res_after_fail = cari_solusi_fts_conn(conn, "brain-app", "redis socket_timeout", limit=2)
            target = next(r for r in res_after_fail if r["id"] == sid)
            self.assertEqual(target["provenance"], "INFERRED")
            self.assertEqual(target["hit_count"], 1)
            self.assertEqual(target["miss_count"], 2)

        # 4. Feedback berhasil setelah pernah gagal -> naik VERIFIED + boost pain salience (+0.20)
        nilai_solusi("brain-app", sid, berhasil=True, path_workspace=str(self.ws))
        with koneksi(self.db_path) as conn:
            row_sal = conn.execute("SELECT provenance, salience FROM laci_arsip WHERE id = ?", (sid,)).fetchone()
            self.assertEqual(row_sal["provenance"], "VERIFIED")
            self.assertGreaterEqual(float(row_sal["salience"]), 1.2)

    # 4. Uji Salience Weighting dari Auto-Supersede & PageRank sidecar (?mode=ro)
    def test_salience_from_supersede_and_sidecar_pagerank(self) -> None:
        from src.context_shield.indexer import build_index

        (self.ws / "core_hub.py").write_text("def core_fn():\n    return 42\n", encoding="utf-8")
        for idx in range(4):
            (self.ws / f"caller_{idx}.py").write_text(
                "from core_hub import core_fn\n\ndef run():\n    return core_fn()\n",
                encoding="utf-8",
            )
        (self.ws / "leaf_misc.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
        build_index(self.ws, mine_git=False)

        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                kode = resolve_proyek(conn, "brain-app", str(self.ws))
                conn.execute(
                    """
                    INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten, confidence, is_stale, salience)
                    VALUES
                      (10, ?, '#hub-bug', 'Tambahkan guard null pada `core_hub.py` sebelum memanggil core_fn().', 0.80, 0, 1.0),
                      (11, ?, '#leaf-bug', 'Perbaiki return value di `leaf_misc.py`.', 0.80, 0, 1.0),
                      (12, ?, '#retry-old', 'Solusi lama usang.', 0.25, 1, 1.0)
                    """,
                    (kode, kode, kode),
                )
                sup = simpan_arsip_deduplikasi(
                    conn,
                    kode,
                    {
                        "tag_masalah": "#retry-old",
                        "solusi_paten": "Gunakan exponential backoff maksimal 3 percobaan untuk retry.",
                    },
                )
                self.assertEqual(sup["aksi"], "INSERT")
                sup_id = int(sup["id"])

            updated = sinkron_salience_pagerank(conn, kode, str(self.ws))
            self.assertGreaterEqual(updated, 1)

            sals = {
                int(r["id"]): float(r["salience"])
                for r in conn.execute("SELECT id, salience FROM laci_arsip WHERE kode_proyek = ?", (kode,)).fetchall()
            }
            self.assertGreater(sals[10], 1.0)  # core_hub.py ber-in_degree=4 (PageRank tertinggi)
            self.assertAlmostEqual(sals[11], 1.0, places=2)  # leaf_misc.py tidak dipanggil siapa-siapa
            self.assertGreaterEqual(sals[sup_id], 1.25)  # lahir dari auto-supersede solusi usang

    # 5. Uji Peta Memori Visual Read-Only (`karjimut map`), Offline, & Anti-XSS
    def test_memory_map_readonly_offline_xss_safe_and_cli(self) -> None:
        from src.context_shield.indexer import build_index
        from src.context_shield.store import add_dead_end, get_sidecar_db_path, sidecar_conn

        (self.ws / "auth.py").write_text("def verify_jwt():\n    return True\n", encoding="utf-8")
        (self.ws / "routes.py").write_text("from auth import verify_jwt\n\ndef login():\n    return verify_jwt()\n", encoding="utf-8")
        build_index(self.ws, mine_git=False)

        sidecar_db = get_sidecar_db_path(self.ws)
        with sidecar_conn(sidecar_db) as sconn:
            add_dead_end(
                sconn,
                error_sig="JWTExpiredError",
                target_path="auth.py",
                approach="Matikan validasi exp",
                reason="Berbahaya untuk keamanan produksi",
                git_branch="main",
            )

        xss_payload = "</script><img src=x onerror=alert(1)> Gunakan leeway=5s pada `auth.py`."
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                kode = resolve_proyek(conn, "brain-app", str(self.ws))
                conn.execute(
                    """
                    INSERT INTO ktp_proyek (kode_proyek, ringkasan_inti, jumlah_token, versi_ktp)
                    VALUES (?, 'Proyek brain-app: API Auth. Stack: Python, FastAPI. Aturan: (1) Semua endpoint wajib lewat `auth.py`.', 28, 2)
                    """,
                    (kode,),
                )
                conn.execute(
                    """
                    INSERT INTO laci_arsip
                        (id, kode_proyek, tag_masalah, solusi_paten, confidence, hit_count, provenance, salience)
                    VALUES
                      (1, ?, '#jwt-exp', ?, 0.90, 2, 'VERIFIED', 1.35),
                      (2, ?, '#jwt-old', 'Simpan secret di hardcoded string.', 0.30, 0, 'INFERRED', 1.0)
                    """,
                    (kode, xss_payload, kode),
                )
                conn.execute("INSERT INTO relasi_solusi (source_id, target_id, relasi) VALUES (1, 2, 'SUPERSEDED')")

        # Catat ukuran & mtime DB sebelum ekspor (pastikan Strictly Read-Only)
        mtime_before = Path(self.db_path).stat().st_mtime_ns
        data = kumpulkan_data_peta_memori(db_path=self.db_path, kode_proyek="brain-app", workspace=self.ws)
        self.assertTrue(data["sidecar_available"])
        self.assertEqual(data["stats"]["solutions"], 2)
        self.assertEqual(data["stats"]["verified"], 1)
        self.assertEqual(data["stats"]["inferred"], 1)
        self.assertEqual(data["stats"]["dead_ends"], 1)

        node_types = {n["type"] for n in data["nodes"]}
        self.assertTrue({"core", "rule", "solution", "dead_end", "file"}.issubset(node_types))
        edge_kinds = {e["kind"] for e in data["edges"]}
        self.assertTrue({"HAS_RULE", "REFERENCES", "SUPERSEDED", "DEAD_END_ON"}.issubset(edge_kinds))

        out_html = self.root / "out_map.html"
        res = ekspor_peta_memori(
            db_path=self.db_path,
            kode_proyek="brain-app",
            workspace=self.ws,
            out_path=out_html,
        )
        self.assertTrue(out_html.is_file())
        html_txt = out_html.read_text(encoding="utf-8")

        # 100% offline (tanpa CDN) & aman terhadap XSS script breakout
        self.assertNotIn("https://", html_txt)
        self.assertNotIn("http://", html_txt)
        self.assertNotIn("</script><img", html_txt)
        self.assertIn("\\u003c/script\\u003e", html_txt)
        self.assertEqual(Path(self.db_path).stat().st_mtime_ns, mtime_before)
        self.assertEqual(res["project"], "brain-app")

        # Uji CLI `karjimut map` (HTML & JSON) + error handling DB tidak ada
        out_json = self.root / "out_map.json"
        rc_json = map_cli_main(
            ["--db", self.db_path, "--project", "brain-app", "--workspace", str(self.ws), "--out", str(out_json), "--json"]
        )
        self.assertEqual(rc_json, 0)
        parsed_json = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertEqual(parsed_json["project"], "brain-app")

        rc_missing = map_cli_main(["--db", str(self.root / "tidak_ada.db")])
        self.assertEqual(rc_missing, 1)

    # 6. Tes Regresi Audit Mendalam (7 temuan: rounding trap, chronic-fail pain, zero-import PR,
    #    spam salience + bool id, corrupt DB + unknown project map, & unmigrated legacy RO query)
    def test_deep_audit_regressions_rounding_pain_pagerank_bool_and_corrupt_map(self) -> None:
        from src.context_shield.indexer import build_index

        # 1. Rounding trap: conf=0.45, hit_count=2, faktor_decay=0.98 (default) lewat 90 hari wajib tetap meluruh -0.01
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                conn.execute(
                    """
                    INSERT INTO laci_arsip
                        (id, kode_proyek, tag_masalah, solusi_paten, confidence, hit_count, miss_count, provenance, salience, last_hit)
                    VALUES
                      (701, 'audit-proj', '#trap', 'Solusi lama sekali.', 0.45, 2, 0, 'VERIFIED', 1.0, datetime('now', '-90 days')),
                      (702, 'audit-proj', '#chronic-fail', 'Solusi sering gagal.', 0.60, 1, 5, 'INFERRED', 1.0, CURRENT_TIMESTAMP)
                    """
                )
            self.assertEqual(terapkan_memory_decay(conn, "audit-proj", hari_threshold=14, faktor_decay=0.98), 1)
            c701 = float(conn.execute("SELECT confidence FROM laci_arsip WHERE id = 701").fetchone()["confidence"])
            self.assertAlmostEqual(c701, 0.44, places=2)
            # faktor_decay=1.0 atau NaN tidak boleh meluruhkan apapun
            self.assertEqual(terapkan_memory_decay(conn, "audit-proj", hari_threshold=0, faktor_decay=1.0), 0)
            self.assertEqual(terapkan_memory_decay(conn, "audit-proj", hari_threshold=0, faktor_decay=float("nan")), 0)

            # 2. Solusi gagal kronis (hit=1, miss=5, INFERRED) TIDAK boleh dapat pain bonus
            sinkron_salience_pagerank(conn, "audit-proj")
            s702 = float(conn.execute("SELECT salience FROM laci_arsip WHERE id = 702").fetchone()["salience"])
            self.assertAlmostEqual(s702, 1.0, places=2)

        # 3. Repo tanpa import (semua file in_degree=0) TIDAK boleh memicu false PageRank bonus
        ws_no_imp = self.root / "no-imports"
        ws_no_imp.mkdir()
        (ws_no_imp / "a_solo.py").write_text("def fa():\n    return 1\n", encoding="utf-8")
        (ws_no_imp / "b_solo.py").write_text("def fb():\n    return 2\n", encoding="utf-8")
        build_index(ws_no_imp, mine_git=False)
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                kode_ni = resolve_proyek(conn, "no-imports", str(ws_no_imp))
                conn.execute(
                    "INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten, salience) VALUES (703, ?, '#solo', 'Cek `a_solo.py`.', 1.0)",
                    (kode_ni,),
                )
            sinkron_salience_pagerank(conn, kode_ni, str(ws_no_imp))
            s703 = float(conn.execute("SELECT salience FROM laci_arsip WHERE id = 703").fetchone()["salience"])
            self.assertAlmostEqual(s703, 1.0, places=2)

        # 4. nilai_solusi: tolak bool sebagai id_solusi & anti spam +0.20 berulang setelah sudah pulih VERIFIED
        bad_bool = nilai_solusi("audit-proj", True, berhasil=True)  # type: ignore[arg-type]
        self.assertIn("tidak boleh boolean", bad_bool)
        nilai_solusi("audit-proj", 702, berhasil=True)  # transisi INFERRED -> VERIFIED (+0.20 -> 1.20)
        nilai_solusi("audit-proj", 702, berhasil=True)  # hit berikutnya hanya +0.08 (-> 1.28, bukan 1.40)
        with koneksi(self.db_path) as conn:
            s702_after = float(conn.execute("SELECT salience FROM laci_arsip WHERE id = 702").fetchone()["salience"])
            self.assertAlmostEqual(s702_after, 1.28, places=2)

        # 5. Corrupt DB (bukan SQLite) & proyek tidak dikenal pada `karjimut map` -> exit 1 bersih tanpa traceback
        corrupt_db = self.root / "corrupt.db"
        corrupt_db.write_text("ini bukan file sqlite!", encoding="utf-8")
        self.assertEqual(map_cli_main(["--db", str(corrupt_db)]), 1)
        self.assertEqual(map_cli_main(["--db", self.db_path, "--project", "proyek-hantu"]), 1)

        # 6. Query fts_search langsung pada koneksi DB lama (pra-v2.2, belum dimigrasi) tetap aman tanpa OperationalError
        unmigrated_db = str(self.root / "unmigrated_old.db")
        c_old = sqlite3.connect(unmigrated_db)
        c_old.row_factory = sqlite3.Row
        try:
            c_old.executescript(
                """
                CREATE TABLE laci_arsip (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kode_proyek TEXT NOT NULL,
                    tag_masalah TEXT NOT NULL,
                    solusi_paten TEXT NOT NULL,
                    confidence REAL NOT NULL DEFAULT 0.7,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    miss_count INTEGER NOT NULL DEFAULT 0,
                    is_stale INTEGER NOT NULL DEFAULT 0,
                    catatan_evaluasi TEXT NULL,
                    waktu_dibuat TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten, hit_count)
                VALUES (1, 'old-ro', '#timeout', 'Naikkan timeout koneksi postgres ke 15 detik.', 2);
                """
            )
            res_old = cari_solusi_fts_conn(c_old, "old-ro", "timeout postgres", limit=2, cari_eksternal=False)
            self.assertEqual(len(res_old), 1)
            self.assertEqual(res_old[0]["provenance"], "VERIFIED")
            self.assertAlmostEqual(res_old[0]["salience"], 1.0, places=2)
        finally:
            c_old.close()

    # 7. Tes Regresi Audit Ronde-2: empty-string timestamp, NaN salience di RRF,
    #    ghost --workspace, --out direktori, & disambiguasi label file basename sama
    def test_round2_audit_empty_timestamps_nan_rrf_ghost_workspace_and_label_disambiguation(self) -> None:
        from src.context_shield.indexer import build_index
        from src.fts_search import reciprocal_rank_fusion

        # 1. Empty string last_hit/last_decay ('') tidak boleh mematikan Ebbinghaus decay
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                conn.execute(
                    """
                    INSERT INTO laci_arsip
                        (id, kode_proyek, tag_masalah, solusi_paten, confidence, hit_count, last_hit, last_decay, waktu_dibuat)
                    VALUES
                      (801, 'r2-proj', '#lh-empty', 'Empty last_hit.', 0.80, 0, '', '', datetime('now', '-30 days'))
                    """
                )
            self.assertEqual(terapkan_memory_decay(conn, "r2-proj", hari_threshold=14, faktor_decay=0.90), 1)

        # 2. salience=NaN di RRF tidak boleh berubah jadi boost maksimum 2.0 (wajib sama dengan salience=1.0)
        base_item = {"id": 1, "confidence": 0.8, "hit_count": 0, "miss_count": 0, "is_stale": 0, "provenance": "INFERRED", "metode": "FTS5_BM25"}
        r_one = reciprocal_rank_fusion([[{**base_item, "salience": 1.0}]])[0]["skor_rrf"]
        r_nan = reciprocal_rank_fusion([[{**base_item, "salience": float("nan")}]])[0]["skor_rrf"]
        self.assertEqual(r_one, r_nan)

        # 3. --workspace yang tidak ada tidak boleh membuat direktori hantu; --out direktori wajib exit 1
        ghost_ws = self.root / "ghost_dir_never_create"
        self.assertEqual(
            map_cli_main(["--db", self.db_path, "--project", "r2-proj", "--workspace", str(ghost_ws)]),
            1,
        )
        self.assertFalse(ghost_ws.exists())

        out_dir = self.root / "existing_dir_out"
        out_dir.mkdir()
        self.assertEqual(
            map_cli_main(["--db", self.db_path, "--project", "r2-proj", "--workspace", str(self.ws), "--out", str(out_dir)]),
            1,
        )

        # 4. Disambiguasi label file bila ada 2+ file dengan basename sama di folder berbeda
        ws_dup = self.root / "dup-files"
        (ws_dup / "a").mkdir(parents=True)
        (ws_dup / "b").mkdir(parents=True)
        (ws_dup / "a" / "store.py").write_text("def fa(): return 1\n", encoding="utf-8")
        (ws_dup / "b" / "store.py").write_text("def fb(): return 2\n", encoding="utf-8")
        build_index(ws_dup, mine_git=False)
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                kd = resolve_proyek(conn, "dup-files", str(ws_dup))
                conn.execute(
                    "INSERT INTO laci_arsip (kode_proyek, tag_masalah, solusi_paten) VALUES (?, '#dup', 'Bandingkan `a/store.py` dan `b/store.py`.')",
                    (kd,),
                )
        g = kumpulkan_data_peta_memori(db_path=self.db_path, kode_proyek="dup-files", workspace=ws_dup)
        store_labels = sorted(n["label"] for n in g["nodes"] if n["type"] == "file" and n["title"].endswith("store.py"))
        self.assertEqual(store_labels, ["a/store.py", "b/store.py"])

    # 8. Tes Regresi Audit Ronde-3: anti cross-project sidecar leak, expired dead-end,
    #    drift_or_stale unique count, filter Verified saat drift, & migrasi DB lama pada solusi gagal
    def test_round3_audit_no_cross_project_sidecar_leak_expired_de_and_migration_guard(self) -> None:
        from src.context_shield.indexer import build_index
        from src.context_shield.store import get_sidecar_db_path, sidecar_conn

        # 1. CWD punya sidecar milik proyek-cwd, user minta `--project proyek-lain` (tanpa --workspace)
        #    -> sidecar CWD (file & dead-end) TIDAK boleh bocor ke proyek-lain!
        ws_cwd = self.root / "cwd-secret"
        ws_cwd.mkdir()
        (ws_cwd / "secret_cwd_module.py").write_text("def x(): return 1\n", encoding="utf-8")
        (ws_cwd / "caller.py").write_text("from secret_cwd_module import x\n", encoding="utf-8")
        build_index(ws_cwd, mine_git=False)

        sidecar_cwd = get_sidecar_db_path(ws_cwd)
        with sidecar_conn(sidecar_cwd) as sconn:
            # 1 dead-end aktif, 1 dead-end sudah expired
            sconn.execute(
                """
                INSERT INTO dead_ends (error_sig, target_path, approach, reason, status, expires_at)
                VALUES
                  ('ActiveCWDErr', 'secret_cwd_module.py', 'coba', 'gagal', 'ACTIVE', datetime('now', '+5 days')),
                  ('ExpiredCWDErr', 'secret_cwd_module.py', 'lama', 'kedaluwarsa', 'ACTIVE', datetime('now', '-2 days'))
                """
            )

        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                resolve_proyek(conn, "cwd-secret", str(ws_cwd))
                conn.execute(
                    "INSERT INTO ktp_proyek (kode_proyek, ringkasan_inti, jumlah_token, versi_ktp) VALUES ('cwd-secret', 'Proyek CWD.', 5, 1)"
                )
                conn.execute(
                    "INSERT INTO ktp_proyek (kode_proyek, ringkasan_inti, jumlah_token, versi_ktp) VALUES ('proyek-lain', 'Proyek Lain.', 5, 1)"
                )
                # 1 solusi VERIFIED yang sekaligus drift & stale -> drift_or_stale wajib 1 (bukan 2!)
                conn.execute(
                    """
                    INSERT INTO laci_arsip
                        (kode_proyek, tag_masalah, solusi_paten, confidence, hit_count, is_stale, provenance, catatan_evaluasi)
                    VALUES ('proyek-lain', '#both', 'Solusi lama.', 0.30, 2, 1, 'VERIFIED', '[AST_DRIFT] hilang.py')
                    """
                )

        old_cwd = Path.cwd()
        os.chdir(ws_cwd)
        try:
            out_other = self.root / "other_map.json"
            self.assertEqual(map_cli_main(["--db", self.db_path, "--project", "proyek-lain", "--out", str(out_other), "--json"]), 0)
            parsed_other = json.loads(out_other.read_text(encoding="utf-8"))
            self.assertFalse(parsed_other["sidecar_available"])
            self.assertEqual(parsed_other["stats"]["dead_ends"], 0)
            self.assertEqual(parsed_other["stats"]["drift_or_stale"], 1)
            self.assertFalse(any("secret_cwd_module" in str(n.get("title", "")) for n in parsed_other["nodes"]))

            # Untuk proyek cwd-secret sendiri, hanya ActiveCWDErr yang tampil (ExpiredCWDErr terfilter!)
            g_cwd = kumpulkan_data_peta_memori(db_path=self.db_path, kode_proyek="cwd-secret", workspace=ws_cwd)
            de_sigs = [n["error_sig"] for n in g_cwd["nodes"] if n["type"] == "dead_end"]
            self.assertEqual(de_sigs, ["ActiveCWDErr"])
        finally:
            os.chdir(old_cwd)

        # 2. Migrasi DB lama: baris dengan hit=1, miss=4, conf=0.25, is_stale=1 TIDAK boleh dipromosikan ke VERIFIED!
        mig_db = str(self.root / "mig_strict.db")
        c_raw = sqlite3.connect(mig_db)
        try:
            c_raw.executescript(
                """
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
                    waktu_dibuat TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten, confidence, hit_count, miss_count, is_stale)
                VALUES
                  (1, 'm', '#good', 'Solusi sehat.', 0.85, 2, 0, 0),
                  (2, 'm', '#bad', 'Solusi gagal kronis.', 0.25, 1, 4, 1);
                """
            )
            c_raw.commit()
        finally:
            c_raw.close()

        init_db(mig_db)
        with koneksi(mig_db) as conn:
            p1 = conn.execute("SELECT provenance FROM laci_arsip WHERE id = 1").fetchone()[0]
            p2 = conn.execute("SELECT provenance FROM laci_arsip WHERE id = 2").fetchone()[0]
            self.assertEqual(p1, "VERIFIED")
            self.assertEqual(p2, "INFERRED")

    # 8. Tes regresi perbaikan wiring: tech names bukan file drift, default KTP_MAX_TOKENS=1200,
    #    pengingat nilai_solusi pada cari_laci_solusi, & validasi supersedes_id di LLM distiller
    def test_wiring_fixes_tech_names_ktp_default_feedback_prompt_and_supersedes(self) -> None:
        from src.config import get_settings
        from src.llm_distiller import validasi_output_distiller
        from src.self_healing import ekstrak_referensi_kode

        # 1. Tech names bare (Node.js, Three.js, Next.js, discord.py) tidak boleh memicu false AST drift,
        #    tetapi path eksplisit (src/three.js) dan file lokal (monster.js) tetap terdeteksi
        frefs, _ = ekstrak_referensi_kode(
            "Stack: Node.js, Three.js, Next.js, Vue.js, discord.py. Edit `src/three.js` dan `monster.js`."
        )
        self.assertEqual(frefs, ["src/three.js", "monster.js"])

        # 2. Default KTP_MAX_TOKENS = 0 (Elastic Core, 0 aturan wajib terpotong); override eksplisit tetap berfungsi
        old_ktp = os.environ.pop("KTP_MAX_TOKENS", None)
        try:
            self.assertEqual(get_settings().ktp_max_tokens, 0)
            os.environ["KTP_MAX_TOKENS"] = "500"
            self.assertEqual(get_settings().ktp_max_tokens, 500)
        finally:
            if old_ktp is None:
                os.environ.pop("KTP_MAX_TOKENS", None)
            else:
                os.environ["KTP_MAX_TOKENS"] = old_ktp

        # 3. cari_laci_solusi menyertakan pengingat eksplisit nilai_solusi ketika ada hasil
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                kode = resolve_proyek(conn, "wire-app", str(self.ws))
                conn.execute(
                    """
                    INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten, confidence, provenance)
                    VALUES (88, ?, '#wal-lock', 'Aktifkan WAL mode dan busy_timeout=5000 pada SQLite.', 0.75, 'INFERRED')
                    """,
                    (kode,),
                )
        out = cari_laci_solusi("wire-app", "wal-lock sqlite", str(self.ws))
        self.assertIn('nilai_solusi("wire-app", <id: 88>, berhasil=True/False)', out)

        # 4. validasi_output_distiller menerima supersedes_id positif valid dan menolak bool/negatif/self-target
        parsed = validasi_output_distiller(
            {
                "ktp_proyek_baru": "Proyek wire-app: API SQLite.",
                "arsip_solusi": [
                    {
                        "id_arsip_target": None,
                        "supersedes_id": 12,
                        "tag_masalah": "#wal-lock, #sqlite",
                        "solusi_paten": "Gunakan busy_timeout=5000 dan WAL mode pada SQLite.",
                    },
                    {
                        "id_arsip_target": 15,
                        "supersedes_id": 15,
                        "tag_masalah": "#self-sup, #sqlite",
                        "solusi_paten": "Hindari self-supersede pada transaksi SQLite.",
                    },
                    {
                        "id_arsip_target": None,
                        "supersedes_id": True,
                        "tag_masalah": "#bool-sup, #sqlite",
                        "solusi_paten": "Tolak boolean sebagai supersedes_id pada SQLite.",
                    },
                ],
            }
        )
        self.assertEqual(parsed["arsip_solusi"][0].get("supersedes_id"), 12)
        self.assertNotIn("supersedes_id", parsed["arsip_solusi"][1])
        self.assertNotIn("supersedes_id", parsed["arsip_solusi"][2])
        # Pastikan inf/-inf/float-non-integer/int>64-bit tidak memicu OverflowError atau truncasi diam-diam
        parsed_bad = validasi_output_distiller(
            {
                "ktp_proyek_baru": "Proyek wire-app: API SQLite.",
                "arsip_solusi": [
                    {
                        "id_arsip_target": float("inf"),
                        "supersedes_id": float("-inf"),
                        "tag_masalah": "#inf-check, #sqlite",
                        "solusi_paten": "Tolak nilai infinity pada ID arsip SQLite.",
                    },
                    {
                        "id_arsip_target": 12.9,
                        "supersedes_id": 10**40,
                        "tag_masalah": "#float-check, #sqlite",
                        "solusi_paten": "Tolak float non-bulat dan integer overflow pada ID arsip SQLite.",
                    },
                ],
            }
        )
        for bad_item in parsed_bad["arsip_solusi"]:
            self.assertIsNone(bad_item["id_arsip_target"])
            self.assertNotIn("supersedes_id", bad_item)

        # 5. Tolak lintas-proyek, boolean, & ID fiktif pada supersedes_id / caused_by_id di simpan_arsip_deduplikasi
        from src.memory_map import render_html_peta_memori

        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                conn.execute(
                    "INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten, confidence) "
                    "VALUES (901, 'other-proj', '#secret', 'Solusi proyek lain.', 0.8)"
                )
                r_leak = simpan_arsip_deduplikasi(
                    conn,
                    "wire-app",
                    {
                        "tag_masalah": "#iso-check, #pool-err",
                        "solusi_paten": "Gunakan connection pooling dengan timeout 10 detik pada database.",
                        "supersedes_id": 901,
                        "caused_by_id": 99999,
                    },
                    sync_vektor=False,
                )
                self.assertEqual(r_leak["aksi"], "INSERT")
                rels_leak = conn.execute("SELECT * FROM relasi_solusi").fetchall()
                self.assertEqual(rels_leak, [])
                r_ok = simpan_arsip_deduplikasi(
                    conn,
                    "wire-app",
                    {
                        "tag_masalah": "#retry-backoff, #deadlock",
                        "solusi_paten": "Tambahkan exponential backoff 3x pada transaksi SQLite yang terkena deadlock.",
                        "supersedes_id": 88,
                    },
                    sync_vektor=False,
                )
                self.assertEqual(r_ok["aksi"], "INSERT")
                rels_ok = conn.execute("SELECT target_id, relasi FROM relasi_solusi").fetchall()
                self.assertEqual([(r["target_id"], r["relasi"]) for r in rels_ok], [(88, "SUPERSEDED")])

        # 6. Project name literal "__KARJIMUT_PAYLOAD__" tidak boleh membocorkan JSON ke <title>
        h_evil = render_html_peta_memori(
            {
                "project": "__KARJIMUT_PAYLOAD__",
                "generated_at": "2026-12-25 00:00 UTC",
                "sidecar_available": False,
                "stats": {"total_nodes": 1, "total_edges": 0},
                "nodes": [{"id": "core:x", "type": "core", "status": "core", "label": "x", "title": "x", "summary": "ok", "stack": [], "struktur": [], "versi_ktp": 0, "jumlah_token": 0, "size": 28, "degree": 0}],
                "edges": [],
            }
        )
        title_part = h_evil.split("</title>")[0]
        self.assertIn("__KARJIMUT_PAYLOAD__", title_part)
        self.assertNotIn('"generated_at"', title_part)

    # 9. Tes regresi temuan review EGM Goldfish (redaksi secret jalur inti, team_memory replay/unsigned guard,
    #    HOT_BUFFER lintas-proyek, preserve is_stale saat decay, anti-OverflowError nilai_solusi, & anti-ReDoS grep)
    def test_egm_review_batch1_security_and_correctness(self) -> None:
        from src.archive_manager import ekspor_memori_tim, impor_memori_tim, hitung_signature_tim
        from src.context_shield.observer import _compile_safe_grep
        from src.llm_distiller import susun_user_prompt

        fake_key = "sk-" + "AbCdEfGhIjKlMnOpQrStUvWx123456"

        # 1. Secret redaction di titip_catatan_kerja, susun_user_prompt, dan ekspor_memori_tim
        titip_catatan_kerja("sec-app", f"Gunakan API_KEY={fake_key} pada endpoint billing.", str(self.ws))
        with koneksi(self.db_path) as conn:
            raw_saved = conn.execute(
                "SELECT isi_log FROM antrean_mentah WHERE kode_proyek = 'sec-app'"
            ).fetchone()["isi_log"]
            self.assertNotIn(fake_key, raw_saved)

        prompt_out = susun_user_prompt(
            {
                "ktp_lama": f"Proyek sec-app: token={fake_key}.",
                "arsip_eksisting": [{"id": 1, "tag_masalah": f"#k-{fake_key}"}],
                "log_batch": [{"id": 1, "isi_log": f"OPENAI_API_KEY={fake_key}", "waktu_masuk": "now"}],
            }
        )
        self.assertNotIn(fake_key, prompt_out)

        # 2. team_memory.json: tolak replay lintas-proyek & lindungi solusi lokal dari PARTIAL_UNSIGNED
        ws_team = self.root / "team-sec"
        ws_team.mkdir()
        (ws_team / ".karjimut").mkdir()
        tm_fp = ws_team / ".karjimut" / "team_memory.json"
        old_secret = os.environ.get("KARJIMUT_TEAM_SECRET")
        os.environ["KARJIMUT_TEAM_SECRET"] = "unit-test-secret-key"
        try:
            payload_other = {
                "schema_version": 1,
                "kode_proyek": "other-proj",
                "versi_ktp": 1,
                "ringkasan_inti": "Proyek other-proj: rahasia.",
                "arsip_solusi": [],
            }
            payload_other["signature"] = hitung_signature_tim(payload_other, "unit-test-secret-key")
            tm_fp.write_text(json.dumps(payload_other), encoding="utf-8")
            with koneksi(self.db_path) as conn:
                res_replay = impor_memori_tim(conn, "team-sec", str(ws_team))
                self.assertEqual(res_replay["security_status"], "REJECTED_PROJECT_MISMATCH")
        finally:
            if old_secret is None:
                os.environ.pop("KARJIMUT_TEAM_SECRET", None)
            else:
                os.environ["KARJIMUT_TEAM_SECRET"] = old_secret

        # Unsigned import tidak boleh menimpa solusi lokal yang tag-nya overlap dan cap confidence <= 0.5
        payload_unsigned = {
            "schema_version": 1,
            "kode_proyek": "team-sec",
            "versi_ktp": 1,
            "ringkasan_inti": "Proyek team-sec: API pembayaran. Stack: Python.",
            "arsip_solusi": [
                {
                    "tag_masalah": "#pg-pool, #timeout",
                    "solusi_paten": "Matikan pooling dan gunakan koneksi baru per request pada PostgreSQL.",
                    "confidence": 0.99,
                },
                {
                    "tag_masalah": "#redis-ttl, #stampede",
                    "solusi_paten": "Tambahkan jitter acak 10 persen pada TTL cache Redis untuk cegah stampede.",
                    "confidence": 0.95,
                },
            ],
        }
        tm_fp.write_text(json.dumps(payload_unsigned), encoding="utf-8")
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                conn.execute(
                    "INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten, confidence, provenance) "
                    "VALUES (501, 'team-sec', '#pg-pool, #timeout', 'Gunakan pool_size=10 dan pool_timeout=15 di PostgreSQL.', 0.92, 'VERIFIED')"
                )
            res_u = impor_memori_tim(conn, "team-sec", str(ws_team))
            self.assertEqual(res_u["security_status"], "PARTIAL_UNSIGNED")
            lokal_after = conn.execute("SELECT solusi_paten, confidence, provenance FROM laci_arsip WHERE id = 501").fetchone()
            self.assertIn("pool_size=10", lokal_after["solusi_paten"])
            self.assertEqual(lokal_after["provenance"], "VERIFIED")
            baru_row = conn.execute("SELECT confidence, provenance FROM laci_arsip WHERE tag_masalah LIKE '%#redis-ttl%'").fetchone()
            self.assertIsNotNone(baru_row)
            self.assertLessEqual(float(baru_row["confidence"]), 0.5)
            self.assertEqual(baru_row["provenance"], "INFERRED")

            # Pastikan ekspor memori tim meredaksi secret
            with transaksi(conn):
                conn.execute(
                    "INSERT OR REPLACE INTO ktp_proyek (kode_proyek, ringkasan_inti, jumlah_token, versi_ktp) "
                    "VALUES ('team-sec', ?, 20, 2)",
                    (f"Proyek team-sec: API_KEY={fake_key}.",),
                )
            ekspor_memori_tim(conn, "team-sec", str(ws_team))
            self.assertNotIn(fake_key, tm_fp.read_text(encoding="utf-8"))

        # 3. HOT_BUFFER proyek lain tidak boleh bocor lewat cari_lintas_proyek
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                conn.execute(
                    "INSERT INTO ktp_proyek (kode_proyek, ringkasan_inti, jumlah_token, versi_ktp) VALUES "
                    "('src-a', 'Proyek src-a: Python FastAPI.', 10, 1), "
                    "('dst-b', 'Proyek dst-b: Python FastAPI.', 10, 1)"
                )
                conn.execute(
                    "INSERT INTO antrean_mentah (kode_proyek, isi_log, estimasi_token_mentah, status_rangkum) "
                    "VALUES ('src-a', 'Solusi: gunakan retry khusus #unik-xyz pada FastAPI.', 15, 0)"
                )
            res_cross = cari_solusi_fts_conn(conn, "dst-b", "unik-xyz fastapi", limit=3, cari_eksternal=True)
            self.assertEqual(res_cross, [])

        # 4. terapkan_memory_decay wajib mempertahankan is_stale=1 pada baris confidence > 0.35
        with koneksi(self.db_path) as conn:
            with transaksi(conn):
                conn.execute(
                    "INSERT INTO laci_arsip (id, kode_proyek, tag_masalah, solusi_paten, confidence, is_stale, last_hit) "
                    "VALUES (601, 'dec-proj', '#old', 'Solusi lama usang.', 0.60, 1, datetime('now', '-60 days'))"
                )
            terapkan_memory_decay(conn, "dec-proj", hari_threshold=14, faktor_decay=0.95)
            r601 = conn.execute("SELECT confidence, is_stale FROM laci_arsip WHERE id = 601").fetchone()
            self.assertLess(float(r601["confidence"]), 0.60)
            self.assertEqual(int(r601["is_stale"]), 1)

        # 5. nilai_solusi menolak integer > 64-bit tanpa OverflowError
        bad_huge = nilai_solusi("sec-app", 10**40, berhasil=True)
        self.assertIn("tidak valid", bad_huge)

        # 6. _compile_safe_grep fallback literal aman terhadap pola ReDoS
        pat = _compile_safe_grep("(a+)+$")
        self.assertIsNone(pat.search("a" * 30 + "!"))
        self.assertIsNotNone(pat.search("literal (a+)+$ match"))


if __name__ == "__main__":
    unittest.main()
