"""Aplikasi Desktop Native Karjimut berbasis CustomTkinter (TeamHub Mint-Teal SaaS Edition).

Arsitektur Modular GUI (`src/gui/`):
  - `app_gui.py`         : Controller utama jendela, navigasi halaman, i18n, auto-poll DB, & Sleep Cycle Worker.
  - `shell_layout.py`    : Pembangun Sidebar, Top Header, Baris 4 Kartu KPI, & Status Footer.
  - `theme.py`           : Palet warna TeamHub Soft Mint-Teal & Sage Green.
  - `project_dialogs.py` : Dialog tambah, ganti nama/gabung, & hapus proyek.
  - `tab_ktp.py`         : Halaman 1 — Editor KTP Proyek (Lapis 1), Live Token Counter, Snapshot, & 1-Click Rollback.
  - `tab_solusi.py`      : Halaman 2 — Laci Arsip Solusi (Lapis 2), Pencarian BM25/RRF, CRUD, & Feedback Loop.
  - `tab_antrean.py`     : Halaman 3 — Dual/Tri Sustainability Card (Metrik A/B/C), Antrean Log, & Audit Token.
  - `tab_settings.py`    : Halaman 4 — Auto-Detect API Key 1 Kolom, Custom Endpoint, & Generator Config MCP IDE.
"""

from __future__ import annotations

import threading
import webbrowser
from pathlib import Path
from typing import Any

import customtkinter as ctk

from ..config import atur_app_user_model_id_windows, get_settings, setup_logging
from ..consolidator import jalankan_sleep_cycle_tuntas
from ..db import daftar_proyek, koneksi, pastikan_db
from ..fts_search import cari_solusi_fts_conn
from ..idle_watcher import IdleWatcherDaemon, hitung_status_siklus_proyek
from ..ktp_hygiene import deteksi_konflik_polaritas
from ..ktp_manager import urai_ktp
from ..memory_map import ekspor_peta_memori
from ..services import hitung_metrik_proyek, hitung_self_assessment_proyek

atur_app_user_model_id_windows()
from .cleanup_dialog import CleanupDialog  # noqa: E402
from .i18n import (  # noqa: E402
    LANG_EN,
    LANG_ID,
    muat_preferensi_bahasa_tersimpan,
    set_current_language,
    t,
)
from .key_detector import perlu_onboarding  # noqa: E402
from .onboarding_dialog import OnboardingDialog  # noqa: E402
from .project_dialogs import ProjectDialogsMixin  # noqa: E402
from .shell_layout import ShellLayoutMixin  # noqa: E402
from .tab_antrean import AntreanTabMixin  # noqa: E402
from .tab_ktp import KtpTabMixin  # noqa: E402
from .tab_settings import SettingsTabMixin  # noqa: E402
from .tab_solusi import SolusiTabMixin  # noqa: E402
from .theme import (  # noqa: E402
    BG_CANVAS,
    BG_MINT_SOFT,
    BRAND_TEAL,
    BRAND_TEAL_HOVER,
    PILL_DANGER_FG,
    PILL_INFO_FG,
    PILL_PURPLE_FG,
    PILL_SUCCESS_FG,
    TEXT_SECONDARY,
)

logger = setup_logging("sleep_mcp.gui")


class _SidebarNavController:
    """Adapter kompatibilitas untuk navigasi halaman berbasis Sidebar (kompatibel dengan API Tabview)."""

    def __init__(self, app: SleepMCPDesktopApp) -> None:
        self._app = app
        self._pages: dict[str, ctk.CTkFrame] = {}
        self._current: str = ""

    def add(self, name: str) -> ctk.CTkFrame:
        frame = ctk.CTkFrame(self._app.page_container, fg_color="transparent")
        self._pages[name] = frame
        if not self._current:
            self._current = name
        return frame

    def set(self, name: str) -> None:
        self._app.pilih_halaman(name)

    def get(self) -> str:
        return self._current


def kumpulkan_snapshot_gui(
    db_path: str,
    kode_proyek: str,
    search_query: str = "",
    solusi_sort_mode: str = "id_desc",
    *,
    cari_eksternal: bool = False,
) -> dict[str, Any]:
    """Mengumpulkan seluruh state proyek GUI dalam 1 koneksi SQLite (aman dipanggil dari thread pekerja)."""
    with koneksi(db_path) as conn:
        proyek_db = daftar_proyek(conn)
        status_siklus = hitung_status_siklus_proyek(kode_proyek, db_path, conn=conn)
        metrik = hitung_metrik_proyek(conn, kode_proyek)
        self_assessment = hitung_self_assessment_proyek(conn, kode_proyek)

        ktp_raw = conn.execute(
            """
            SELECT ringkasan_inti, ringkasan_sebelumnya, jumlah_token, versi_ktp, waktu_update
            FROM ktp_proyek WHERE kode_proyek = ?
            """,
            (kode_proyek,),
        ).fetchone()
        ktp_row = dict(ktp_raw) if ktp_raw is not None else None

        ktp_conflicts: list[dict[str, Any]] = []
        if ktp_row and str(ktp_row.get("ringkasan_inti") or "").strip():
            try:
                parsed_ktp = urai_ktp(str(ktp_row["ringkasan_inti"]), kode_proyek)
                ktp_conflicts = deteksi_konflik_polaritas(parsed_ktp.get("aturan") or [])
            except Exception:
                ktp_conflicts = []

        cols_laci = {str(c["name"]) for c in conn.execute("PRAGMA table_info(laci_arsip)").fetchall()}
        has_entry_type = "entry_type" in cols_laci
        if has_entry_type:
            cnt_row = conn.execute(
                """
                SELECT COUNT(*) AS total_all,
                       SUM(CASE WHEN COALESCE(entry_type, 'SOLUTION') = 'DECISION' THEN 1 ELSE 0 END) AS total_dec
                FROM laci_arsip WHERE kode_proyek = ?
                """,
                (kode_proyek,),
            ).fetchone()
            total_solusi = int(cnt_row["total_all"] or 0)
            total_decisions = int(cnt_row["total_dec"] or 0)
            total_solutions = max(0, total_solusi - total_decisions)
        else:
            total_solusi = int(
                conn.execute(
                    "SELECT COUNT(*) FROM laci_arsip WHERE kode_proyek = ?",
                    (kode_proyek,),
                ).fetchone()[0]
            )
            total_decisions = 0
            total_solutions = total_solusi

        if search_query:
            solusi_rows = cari_solusi_fts_conn(
                conn, kode_proyek, search_query, limit=10, cari_eksternal=bool(cari_eksternal)
            )
            for s in solusi_rows:
                if s.get("superseded_by") and not s.get("superseded_by_id"):
                    s["superseded_by_id"] = str(s["superseded_by"])
        else:
            prov_sel = "COALESCE(provenance, 'INFERRED') AS provenance" if "provenance" in cols_laci else "'INFERRED' AS provenance"
            sal_sel = "COALESCE(salience, 1.0) AS salience" if "salience" in cols_laci else "1.0 AS salience"
            et_sel = "COALESCE(entry_type, 'SOLUTION') AS entry_type" if has_entry_type else "'SOLUTION' AS entry_type"
            raw_solusi = conn.execute(
                f"""
                SELECT id, kode_proyek, tag_masalah, solusi_paten,
                       COALESCE(confidence, 0.7) AS confidence,
                       COALESCE(hit_count, 0) AS hit_count,
                       COALESCE(miss_count, 0) AS miss_count,
                       COALESCE(is_stale, 0) AS is_stale,
                       {prov_sel}, {sal_sel}, {et_sel},
                       COALESCE(catatan_evaluasi, '') AS catatan_evaluasi,
                       waktu_dibuat,
                       (SELECT GROUP_CONCAT(target_id, ', ') FROM relasi_solusi WHERE source_id = laci_arsip.id AND relasi = 'SUPERSEDED') AS supersedes_id,
                       (SELECT GROUP_CONCAT(source_id, ', ') FROM relasi_solusi WHERE target_id = laci_arsip.id AND relasi = 'SUPERSEDED') AS superseded_by_id
                FROM laci_arsip WHERE kode_proyek = ? ORDER BY id DESC
                """,
                (kode_proyek,),
            ).fetchall()
            solusi_rows = [dict(r) for r in raw_solusi]
            if solusi_sort_mode == "id_asc":
                solusi_rows.sort(key=lambda s: int(s.get("id", 0)))
            elif solusi_sort_mode == "conf_desc":
                solusi_rows.sort(key=lambda s: (float(s.get("confidence", 0.7)), int(s.get("id", 0))), reverse=True)
            else:
                solusi_rows.sort(key=lambda s: int(s.get("id", 0)), reverse=True)

        antrean_raw = conn.execute(
            """
            SELECT id, kode_proyek, isi_log, estimasi_token_mentah,
                   waktu_masuk, waktu_kunci, status_rangkum
            FROM antrean_mentah
            WHERE kode_proyek = ?
            ORDER BY id DESC
            LIMIT 25
            """,
            (kode_proyek,),
        ).fetchall()

        # Baca peringatan Self-Healing AST Drift & workspace aktif dalam koneksi yang sama
        audit_drift: dict[str, Any] = {}
        try:
            ada_audit = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_drift_memori'"
            ).fetchone()
            if ada_audit:
                arow = conn.execute(
                    """
                    SELECT ktp_drift_ringkas, jumlah_solusi_drift, jumlah_ktp_drift, sumber_indeks, waktu_audit
                    FROM audit_drift_memori WHERE kode_proyek = ?
                    """,
                    (kode_proyek,),
                ).fetchone()
                if arow is not None:
                    audit_drift = dict(arow)
        except Exception:
            audit_drift = {}

        workspace_path = ""
        try:
            wrow = conn.execute(
                "SELECT path_workspace FROM peta_workspace WHERE kode_proyek = ? ORDER BY waktu_dibuat DESC LIMIT 1",
                (kode_proyek,),
            ).fetchone()
            if wrow and wrow["path_workspace"]:
                workspace_path = str(wrow["path_workspace"])
        except Exception:
            workspace_path = ""

    # Baca Context Shield stats read-only (hanya bila sidecar .karjimut/workspace_index.db sudah ada)
    shield_stats: dict[str, Any] = {}
    if workspace_path:
        try:
            ws_p = Path(workspace_path)
            sidecar_db = ws_p / ".karjimut" / "workspace_index.db"
            if sidecar_db.is_file() and not sidecar_db.is_symlink():
                from ..context_shield.store import get_stats, sidecar_conn

                with sidecar_conn(sidecar_db, read_only=True) as sconn:
                    shield_stats = get_stats(sconn)
        except Exception:
            shield_stats = {}

    return {
        "kode": kode_proyek,
        "proyek_db": proyek_db,
        "status_siklus": status_siklus,
        "metrik": metrik,
        "self_assessment": self_assessment,
        "ktp_row": ktp_row,
        "ktp_conflicts": ktp_conflicts,
        "audit_drift": audit_drift,
        "workspace_path": workspace_path,
        "shield_stats": shield_stats,
        "total_solusi": total_solusi,
        "total_solutions": total_solutions,
        "total_decisions": total_decisions,
        "solusi_rows": solusi_rows,
        "antrean_rows": [dict(r) for r in antrean_raw],
        "search_query": search_query,
        "sort_mode": solusi_sort_mode,
        "cari_eksternal": bool(cari_eksternal),
    }


class SleepMCPDesktopApp(
    ShellLayoutMixin,
    KtpTabMixin,
    SolusiTabMixin,
    AntreanTabMixin,
    SettingsTabMixin,
    ProjectDialogsMixin,
    ctk.CTk,
):
    """Jendela Utama Aplikasi Desktop Native Karjimut (TeamHub Mint-Teal Edition)."""

    PAGE_CORE = "🪪 1. Core Proyek (Lapis 1)"
    PAGE_SOLUSI = "🗄 2. Bank Solusi (Lapis 2)"
    PAGE_CATATAN = "📊 3. Catatan & Laporan"
    PAGE_SETTINGS = "🔑 4. Pengaturan & Koneksi"

    # Backward compatibility aliases
    PAGE_KTP = PAGE_CORE
    PAGE_ANTREAN = PAGE_CATATAN

    def __init__(self, skip_onboarding: bool = False) -> None:
        atur_app_user_model_id_windows()

        super().__init__()

        muat_preferensi_bahasa_tersimpan()

        ctk.set_appearance_mode("light")
        ctk.set_default_color_theme("green")

        self.title("Karjimut — Two-Tier Memory Hub")
        self.geometry("1300x850")
        self.minsize(1080, 720)
        self.configure(fg_color=BG_CANVAS)
        self._pasang_ikon_aplikasi()

        self.settings = get_settings()
        pastikan_db(self.settings.db_path)

        # State aplikasi
        self.kode_proyek_aktif: str = "default"
        self.daftar_proyek_tersedia: list[str] = []
        self._sedang_sleep: bool = False
        self._solusi_edit_id: int | None = None
        self._solusi_sort_mode: str = "id_desc"
        self._solusi_type_filter: str = "ALL"
        self._cari_eksternal_aktif: bool = bool(self.settings.cross_project_search)
        self._workspace_aktif: str = ""
        self._search_query_aktif: str = ""
        self._last_data_signature: tuple[Any, ...] | None = None
        self._ktp_dirty: bool = False
        self._custom_endpoint_open: bool = False
        self._show_settings_key: bool = False
        self._closing: bool = False
        self._poll_job: str | None = None
        self._search_debounce_job: str | None = None
        self._refresh_req_id: int = 0
        self._refresh_in_flight: bool = False
        self._nav_buttons: dict[str, ctk.CTkButton] = {}
        self._halaman_aktif: str = self.PAGE_CORE

        # Background Idle Watcher Daemon
        self.watcher = IdleWatcherDaemon(db_path=self.settings.db_path)
        self.watcher.start(daemon=True)

        self._muat_daftar_proyek_awal()
        self._build_shell_layout()
        self._build_sidebar()
        self._build_header()
        self._build_kpi_summary_row()
        self._build_tabs()
        self._build_status_footer()

        self.pilih_halaman(self.PAGE_CORE)
        self.refresh_semua_data(force_editor=True)

        self._poll_job = self.after(2000, self._auto_poll_loop)

        if not skip_onboarding and perlu_onboarding():
            self.after(250, self.buka_onboarding_wizard)

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        try:
            self.update()
        except Exception:
            pass

    def _muat_daftar_proyek_awal(self) -> None:
        with koneksi(self.settings.db_path) as conn:
            proyek = daftar_proyek(conn)
        if not proyek:
            proyek = ["default"]
        self.daftar_proyek_tersedia = proyek
        self.kode_proyek_aktif = proyek[0]

    # =========================================================================
    # KONTROLER 4 HALAMAN UTAMA
    # =========================================================================
    def _build_tabs(self) -> None:
        self.page_container = ctk.CTkFrame(self.main_area, fg_color="transparent")
        self.page_container.pack(fill="both", expand=True)

        self.tabview = _SidebarNavController(self)

        self.tab_ktp = self.tabview.add(self.PAGE_CORE)
        self.tab_solusi = self.tabview.add(self.PAGE_SOLUSI)
        self.tab_antrean = self.tabview.add(self.PAGE_CATATAN)
        self.tab_settings = self.tabview.add(self.PAGE_SETTINGS)

        self._build_tab_ktp()
        self._build_tab_solusi()
        self._build_tab_antrean()
        self._build_tab_settings()

    def pilih_halaman(self, nama_halaman: str) -> None:
        """Mengganti tampilan halaman aktif dan memperbarui tombol aktif di Sidebar & Breadcrumb."""
        if nama_halaman in (self.PAGE_CORE, "PAGE_CORE", "🪪 1. KTP Proyek (Lapis 1)", "🪪 1. Core Proyek (Lapis 1)"):
            nama_halaman = self.PAGE_CORE
        elif nama_halaman in (
            self.PAGE_SOLUSI,
            "PAGE_SOLUSI",
            "🗄️ 2. Laci Arsip Solusi (Lapis 2)",
            "🗄️ 2. Bank Solusi (Lapis 2)",
            "🗄 2. Bank Solusi (Lapis 2)",
        ):
            nama_halaman = self.PAGE_SOLUSI
        elif nama_halaman in (self.PAGE_CATATAN, "PAGE_CATATAN", "📊 3. Antrean Log & Audit Metrik", "📊 3. Catatan & Laporan"):
            nama_halaman = self.PAGE_CATATAN
        elif nama_halaman in (self.PAGE_SETTINGS, "PAGE_SETTINGS", "🔑 4. Pengaturan API Key", "🔑 4. Pengaturan & Koneksi"):
            nama_halaman = self.PAGE_SETTINGS

        if nama_halaman not in self.tabview._pages:
            return
        self._halaman_aktif = nama_halaman
        self.tabview._current = nama_halaman

        for key, frame in self.tabview._pages.items():
            if key == nama_halaman:
                frame.pack(fill="both", expand=True)
            else:
                frame.pack_forget()

        for key, btn in self._nav_buttons.items():
            if key == nama_halaman:
                btn.configure(
                    fg_color=BRAND_TEAL,
                    text_color="#FFFFFF",
                    hover_color=BRAND_TEAL_HOVER,
                )
            else:
                btn.configure(
                    fg_color="transparent",
                    text_color=TEXT_SECONDARY,
                    hover_color=BG_MINT_SOFT,
                )

        judul_map = {
            self.PAGE_CORE: (t("nav_core"), t("nav_core")),
            self.PAGE_SOLUSI: (t("nav_solusi"), "Hybrid (BM25 + Vector)"),
            self.PAGE_CATATAN: (t("tab3_page_title"), t("tab3_breadcrumb")),
            self.PAGE_SETTINGS: (t("tab4_page_title"), t("tab4_breadcrumb")),
        }
        judul, pendek = judul_map.get(nama_halaman, (t("breadcrumb_dashboard"), "Overview"))
        self.lbl_page_title.configure(text=judul)
        self.lbl_breadcrumb.configure(
            text=f"{t('breadcrumb_dashboard')}  /  {self.kode_proyek_aktif}  /  {pendek}"
        )

    # =========================================================================
    # LOGIKA SINKRONISASI DATA, I18N, & EVENT HANDLER
    # =========================================================================
    def _on_ganti_bahasa(self, pilihan: str) -> None:
        """Mengubah bahasa antarmuka (ID / EN) dan memperbarui teks secara dinamis."""
        lang_code = LANG_EN if "English" in pilihan else LANG_ID
        set_current_language(lang_code)
        self._terapkan_terjemahan_ui()

    def _terapkan_terjemahan_ui(self) -> None:
        """Menerapkan terjemahan bahasa aktif ke seluruh elemen antarmuka."""
        if hasattr(self, "lbl_nav_group"):
            self.lbl_nav_group.configure(text=t("nav_menu_title"))
        if self.PAGE_CORE in self._nav_buttons:
            self._nav_buttons[self.PAGE_CORE].configure(text="🪪   " + t("nav_core"))
        if self.PAGE_SOLUSI in self._nav_buttons:
            self._nav_buttons[self.PAGE_SOLUSI].configure(text="🗄   " + t("nav_solusi"))
        if self.PAGE_CATATAN in self._nav_buttons:
            self._nav_buttons[self.PAGE_CATATAN].configure(text="📊   " + t("nav_catatan"))
        if self.PAGE_SETTINGS in self._nav_buttons:
            self._nav_buttons[self.PAGE_SETTINGS].configure(text="🔑   " + t("nav_pengaturan"))

        if hasattr(self, "lbl_arch_title"):
            self.lbl_arch_title.configure(text="📌 " + t("status_arsitektur_title"))
        if hasattr(self, "lbl_sidebar_info"):
            self.lbl_sidebar_info.configure(text=t("status_arsitektur_body"))
        if hasattr(self, "lbl_sidebar_promo_title"):
            self.lbl_sidebar_promo_title.configure(text=t("quick_action_title"))
        if hasattr(self, "lbl_sidebar_promo_desc"):
            self.lbl_sidebar_promo_desc.configure(text=t("quick_action_desc"))
        if hasattr(self, "btn_trigger_sleep") and not self._sedang_sleep:
            self.btn_trigger_sleep.configure(text=t("btn_trigger_sleep"))
        if hasattr(self, "btn_open_map"):
            self.btn_open_map.configure(text=t("btn_open_map"))
        if hasattr(self, "btn_open_cleanup"):
            self.btn_open_cleanup.configure(text=t("btn_open_cleanup"))
        if hasattr(self, "btn_cek_hygiene"):
            self.btn_cek_hygiene.configure(text=t("btn_cek_hygiene"))
        if hasattr(self, "btn_audit_drift"):
            self.btn_audit_drift.configure(text=t("btn_audit_drift"))

        if hasattr(self, "lbl_proyek_prefix"):
            self.lbl_proyek_prefix.configure(text="📁 " + t("proyek_label"))
        if hasattr(self, "btn_tambah_proyek"):
            self.btn_tambah_proyek.configure(text=t("btn_tambah_proyek"))
        if hasattr(self, "btn_gabung_proyek"):
            self.btn_gabung_proyek.configure(text="✏️ " + t("btn_gabung_proyek"))

        if hasattr(self, "lbl_kpi_1_title"):
            self.lbl_kpi_1_title.configure(text="🪪 " + t("kpi_core_title"))
        if hasattr(self, "lbl_kpi_2_title"):
            self.lbl_kpi_2_title.configure(text="🗄️ " + t("kpi_solusi_title"))
        if hasattr(self, "lbl_kpi_3_title"):
            self.lbl_kpi_3_title.configure(text="📉 " + t("kpi_metrik_a_title"))
        if hasattr(self, "lbl_kpi_4_title"):
            self.lbl_kpi_4_title.configure(text="📥 " + t("kpi_catatan_title"))

        if hasattr(self, "lbl_ktp_desc"):
            self.lbl_ktp_desc.configure(text=t("tab1_desc"))
        if hasattr(self, "btn_simpan_ktp"):
            self.btn_simpan_ktp.configure(text=t("btn_simpan_core"))
        if hasattr(self, "btn_rollback_ktp"):
            self.btn_rollback_ktp.configure(text=t("btn_rollback"))
        if hasattr(self, "lbl_snap_title"):
            self.lbl_snap_title.configure(text="🕒 " + t("snapshot_title"))
        if hasattr(self, "lbl_snap_desc"):
            self.lbl_snap_desc.configure(text=t("snapshot_desc"))
        if hasattr(self, "lbl_guide_title"):
            self.lbl_guide_title.configure(text="📋 " + t("mandat_title"))
        for idx_m, pair_lbl in enumerate(getattr(self, "_mandat_labels", ()), 1):
            pair_lbl[0].configure(text=t(f"mandat_{idx_m}_name"))
            pair_lbl[1].configure(text=t(f"mandat_{idx_m}_desc"))

        if hasattr(self, "lbl_search_title"):
            self.lbl_search_title.configure(text="🔍 " + t("tab2_search_title"))
        if hasattr(self, "entry_search_solusi"):
            self.entry_search_solusi.configure(placeholder_text=t("tab2_search_placeholder"))
        if hasattr(self, "btn_cari_bm25"):
            self.btn_cari_bm25.configure(text=t("btn_cari_bm25"))
        if hasattr(self, "btn_semua_solusi"):
            self.btn_semua_solusi.configure(text=t("btn_semua_solusi"))
        if hasattr(self, "seg_filter_tipe"):
            vals = [t("tab2_filter_all"), t("tab2_filter_sol"), t("tab2_filter_dec")]
            self.seg_filter_tipe.configure(values=vals)
            idx_map = {"ALL": 0, "SOLUTION": 1, "DECISION": 2}
            self.seg_filter_tipe.set(vals[idx_map.get(self._solusi_type_filter, 0)])
        if hasattr(self, "chk_cari_eksternal"):
            self.chk_cari_eksternal.configure(text=t("tab2_cross_toggle"))
        if hasattr(self, "lbl_solusi_type_label"):
            self.lbl_solusi_type_label.configure(text=t("tab2_type_label"))
        if hasattr(self, "seg_solusi_type"):
            was_dec = self._ambil_entry_type_form() == "DECISION"
            tvals = [t("tab2_type_solution"), t("tab2_type_decision")]
            self.seg_solusi_type.configure(values=tvals)
            self.seg_solusi_type.set(tvals[1] if was_dec else tvals[0])
        if hasattr(self, "lbl_form_solusi_title"):
            self.lbl_form_solusi_title.configure(
                text=t("tab2_form_add_title")
                if self._solusi_edit_id is None
                else t("tab2_form_edit_title", id=self._solusi_edit_id)
            )
        if hasattr(self, "lbl_solusi_tags_label"):
            self.lbl_solusi_tags_label.configure(text=t("tab2_tag_label"))
        if hasattr(self, "entry_solusi_tags"):
            self.entry_solusi_tags.configure(placeholder_text=t("tab2_tag_placeholder"))
        if hasattr(self, "lbl_solusi_isi_label"):
            self.lbl_solusi_isi_label.configure(text=t("tab2_solusi_label"))
        if hasattr(self, "btn_simpan_solusi"):
            self.btn_simpan_solusi.configure(
                text=t("btn_simpan_ke_bank")
                if self._solusi_edit_id is None
                else t("btn_update_ke_bank")
            )
        if hasattr(self, "btn_batal_edit_solusi"):
            self.btn_batal_edit_solusi.configure(text=t("btn_batal_edit"))

        if hasattr(self, "lbl_quick_log_title"):
            self.lbl_quick_log_title.configure(text="📝 " + t("tab3_quick_note_title"))
        if hasattr(self, "entry_quick_log"):
            self.entry_quick_log.configure(placeholder_text=t("tab3_quick_note_placeholder"))
        if hasattr(self, "btn_masuk_antrean"):
            self.btn_masuk_antrean.configure(text=t("btn_masuk_antrean"))
        if hasattr(self, "lbl_audit_header"):
            self.lbl_audit_header.configure(text="📊 " + t("tab3_audit_title"))

        if hasattr(self, "lbl_settings_lang_title"):
            self.lbl_settings_lang_title.configure(text=t("tab4_lang_title"))
        if hasattr(self, "lbl_mem_settings_title"):
            self.lbl_mem_settings_title.configure(text=t("tab4_mem_title"))
        if hasattr(self, "lbl_mem_settings_desc"):
            self.lbl_mem_settings_desc.configure(text=t("tab4_mem_desc"))
        if hasattr(self, "sw_cross_project"):
            self.sw_cross_project.configure(text=t("tab4_cross_label"))
        if hasattr(self, "sw_self_healing"):
            self.sw_self_healing.configure(text=t("tab4_self_heal_label"))
        if hasattr(self, "btn_save_mem_settings"):
            self.btn_save_mem_settings.configure(text=t("btn_save_mem_settings"))
        if hasattr(self, "lbl_team_settings_title"):
            self.lbl_team_settings_title.configure(text=t("tab4_team_title"))
        if hasattr(self, "btn_gen_team_key"):
            self.btn_gen_team_key.configure(text=t("btn_gen_team_key"))
        if hasattr(self, "btn_verify_team"):
            self.btn_verify_team.configure(text=t("btn_verify_team"))
        if hasattr(self, "lbl_settings_provider_title"):
            self.lbl_settings_provider_title.configure(text="🤖 " + t("tab4_provider_title"))
        if hasattr(self, "lbl_settings_mcp_title"):
            self.lbl_settings_mcp_title.configure(
                text="🔌 " + t("tab4_mcp_config_title") + " (Antigravity / Cursor / Claude Desktop / Windsurf)"
            )

        self.pilih_halaman(self._halaman_aktif)
        self.refresh_semua_data(force_editor=True)

    def buka_onboarding_wizard(self) -> None:
        OnboardingDialog(self, on_complete=lambda: self.refresh_semua_data(force_editor=False))

    def buka_dialog_cleanup(self) -> None:
        """Membuka jendela modal Elastic Memory Cleanup (Dry-Run Preview & Apply)."""
        CleanupDialog(
            self,
            db_path=self.settings.db_path,
            kode_proyek=self.kode_proyek_aktif,
            on_applied=lambda _res: self.refresh_semua_data(force_editor=True),
        )

    def buka_peta_memori_browser(self) -> None:
        """Mengekspor peta memori offline HTML proyek aktif dan membukanya di browser."""
        kode = self.kode_proyek_aktif
        db_path = self.settings.db_path
        base_maps = Path(db_path).resolve().parent / "maps" if db_path and db_path != ":memory:" else Path.home() / ".karjimut" / "maps"
        out_file = base_maps / f"{kode}_memory_map.html"
        self.lbl_footer.configure(
            text=f"🗺️ Menyusun peta memori offline untuk '{kode}'...",
            text_color=PILL_INFO_FG,
        )

        def _worker() -> None:
            err = ""
            res_path = ""
            try:
                res = ekspor_peta_memori(db_path=db_path, kode_proyek=kode, out_path=out_file)
                res_path = str(res["output_path"])
                webbrowser.open(Path(res_path).resolve().as_uri())
            except Exception as exc:
                err = str(exc)

            def _done() -> None:
                if self._closing:
                    return
                if err:
                    self.lbl_footer.configure(
                        text=f"❌ Gagal membuka peta memori: {err}",
                        text_color=PILL_DANGER_FG,
                    )
                else:
                    self.lbl_footer.configure(
                        text=f"🗺️ Peta memori dibuka di browser: {Path(res_path).name}",
                        text_color=PILL_SUCCESS_FG,
                    )

            if not self._closing:
                try:
                    self.after(0, _done)
                except Exception:
                    pass

        threading.Thread(target=_worker, daemon=True, name="Karjimut-MemoryMap").start()

    def _auto_poll_loop(self) -> None:
        """Polling non-blocking setiap 2 detik untuk memperbarui status siklus & mendeteksi perubahan DB."""
        if self._closing:
            return
        try:
            if not self._refresh_in_flight:
                self.refresh_semua_data_async(force_editor=False)
        except Exception as exc:
            logger.debug("Auto-poll warning: %s", exc)
        finally:
            if not self._closing:
                self._poll_job = self.after(2000, self._auto_poll_loop)

    def _terapkan_snapshot_ui(self, snap: dict[str, Any], force_editor: bool = False) -> None:
        """Memperbarui seluruh widget GUI di main Tk thread dari snapshot hasil query."""
        if self._closing:
            return
        kode = snap["kode"]
        for p in snap["proyek_db"]:
            if p not in self.daftar_proyek_tersedia:
                self.daftar_proyek_tersedia.append(p)
        if kode not in self.daftar_proyek_tersedia:
            self.daftar_proyek_tersedia.insert(0, kode)
        self.opt_proyek.configure(values=self.daftar_proyek_tersedia)

        status_siklus = snap["status_siklus"]
        metrik = snap["metrik"]
        self_assessment = snap["self_assessment"]
        ktp_row = snap["ktp_row"]
        solusi_rows = snap["solusi_rows"]
        antrean_rows = snap["antrean_rows"]

        self._workspace_aktif = str(snap.get("workspace_path") or "")
        audit_drift = snap.get("audit_drift") or {}
        shield_stats = snap.get("shield_stats") or {}

        self._render_header_badges(status_siklus)
        self._render_tab_settings_status()
        self._render_kpi_summary_row(
            ktp_row,
            int(snap["total_solusi"]),
            metrik,
            status_siklus,
            total_solutions=int(snap.get("total_solutions", snap["total_solusi"])),
            total_decisions=int(snap.get("total_decisions", 0)),
        )

        ktp_conflicts = list(snap.get("ktp_conflicts") or [])
        sig = (
            kode,
            self.settings.ktp_max_tokens,
            ktp_row,
            tuple(
                (c.get("index_a"), c.get("index_b"), c.get("rule_a"), c.get("rule_b"))
                if isinstance(c, dict)
                else c
                for c in ktp_conflicts
            ),
            str(audit_drift.get("ktp_drift_ringkas") or ""),
            int(audit_drift.get("jumlah_solusi_drift") or 0),
            tuple(sorted(shield_stats.items())) if shield_stats else (),
            tuple(
                (
                    s.get("id"),
                    s.get("kode_proyek"),
                    s.get("entry_type", "SOLUTION"),
                    s.get("tag_masalah"),
                    s.get("solusi_paten"),
                    s.get("catatan_evaluasi", ""),
                    s.get("confidence"),
                    s.get("hit_count"),
                    s.get("miss_count"),
                    s.get("is_stale"),
                    s.get("skor_bm25"),
                    s.get("skor_rrf"),
                )
                for s in solusi_rows
            ),
            snap["sort_mode"],
            snap["search_query"],
            bool(snap.get("cari_eksternal", False)),
            self._solusi_type_filter,
            tuple((r["id"], r["status_rangkum"]) for r in antrean_rows),
            metrik["t_baseline"],
            metrik["t_total_mcp"],
            len(metrik["history"]),
            self_assessment.get("total_hit", 0),
            self_assessment.get("total_miss", 0),
        )
        if not force_editor and sig == self._last_data_signature:
            return
        self._last_data_signature = sig

        self._render_tab_ktp(
            ktp_row,
            force_editor=force_editor,
            ktp_conflicts=ktp_conflicts,
            audit_drift=audit_drift,
        )
        self._render_tab_solusi(solusi_rows)
        self._render_tab_antrean(
            antrean_rows,
            metrik,
            status_siklus,
            self_assessment=self_assessment,
            shield_stats=shield_stats,
        )

    def refresh_semua_data_async(self, force_editor: bool = False) -> None:
        """Membaca state SQLite di thread pekerja agar UI Tkinter tidak freeze saat polling/pencarian."""
        if self._closing:
            return
        self.settings = get_settings()
        self._refresh_req_id += 1
        req_id = self._refresh_req_id
        self._refresh_in_flight = True

        db_path = self.settings.db_path
        kode = self.kode_proyek_aktif
        search_q = self._search_query_aktif
        sort_mode = self._solusi_sort_mode
        cari_eks = self._cari_eksternal_aktif

        def _worker() -> None:
            snap: dict[str, Any] | None = None
            try:
                snap = kumpulkan_snapshot_gui(
                    db_path, kode, search_q, sort_mode, cari_eksternal=cari_eks
                )
            except Exception as exc:
                logger.debug("Snapshot background GUI gagal: %s", exc)

            def _apply() -> None:
                if req_id == self._refresh_req_id:
                    self._refresh_in_flight = False
                if (
                    snap is None
                    or self._closing
                    or req_id != self._refresh_req_id
                    or kode != self.kode_proyek_aktif
                ):
                    return
                self._terapkan_snapshot_ui(snap, force_editor=force_editor)

            if not self._closing:
                try:
                    self.after(0, _apply)
                except Exception:
                    if req_id == self._refresh_req_id:
                        self._refresh_in_flight = False

        threading.Thread(target=_worker, daemon=True, name="SleepMCP-GUI-Snapshot").start()

    def refresh_semua_data(self, force_editor: bool = False) -> None:
        """Membaca state terkini dari SQLite dalam 1 koneksi dan memperbarui komponen UI."""
        self.settings = get_settings()
        self._refresh_req_id += 1
        snap = kumpulkan_snapshot_gui(
            self.settings.db_path,
            self.kode_proyek_aktif,
            self._search_query_aktif,
            self._solusi_sort_mode,
            cari_eksternal=self._cari_eksternal_aktif,
        )
        self._terapkan_snapshot_ui(snap, force_editor=force_editor)

    # =========================================================================
    # LOGIKA TRIGGER SLEEP CYCLE (BACKGROUND THREAD) & PENUTUPAN JENDELA
    # =========================================================================
    def _trigger_sleep_sekarang(self) -> None:
        if self._sedang_sleep:
            return
        self._sedang_sleep = True
        self.btn_trigger_sleep.configure(state="disabled", text=t("btn_sleeping"))
        self.lbl_footer.configure(
            text=f"Menjalankan Sleep Cycle untuk proyek '{self.kode_proyek_aktif}'...",
            text_color=PILL_PURPLE_FG,
        )
        self._render_header_badges(hitung_status_siklus_proyek(self.kode_proyek_aktif, self.settings.db_path))

        kode = self.kode_proyek_aktif

        def _worker() -> None:
            pesan_akhir = ""
            warna_akhir = PILL_SUCCESS_FG
            try:
                hasil_list = jalankan_sleep_cycle_tuntas(kode, db_path=self.settings.db_path)
                if not hasil_list:
                    pesan_akhir = "Tidak ada log pending."
                else:
                    last = hasil_list[-1]
                    pesan_akhir = f"[{last.mode_distiller}] {last.pesan}"
                    if last.status == "ERROR":
                        warna_akhir = PILL_DANGER_FG
                    elif last.status == "NO_PENDING":
                        warna_akhir = PILL_INFO_FG
            except Exception as exc:
                pesan_akhir = f"Sleep Cycle gagal: {exc}"
                warna_akhir = PILL_DANGER_FG

            def _selesai_ui() -> None:
                if self._closing:
                    return
                self._sedang_sleep = False
                self.btn_trigger_sleep.configure(state="normal", text=t("btn_trigger_sleep"))
                self.lbl_footer.configure(text=pesan_akhir, text_color=warna_akhir)
                self._ktp_dirty = False
                self.refresh_semua_data(force_editor=True)

            if not self._closing:
                try:
                    self.after(0, _selesai_ui)
                except Exception:
                    pass

        threading.Thread(target=_worker, daemon=True, name="SleepMCP-GUI-ManualSleep").start()

    def _on_close(self) -> None:
        self._closing = True
        for job_attr in ("_poll_job", "_search_debounce_job"):
            job_id = getattr(self, job_attr, None)
            if job_id is not None:
                try:
                    self.after_cancel(job_id)
                except Exception:
                    pass
                setattr(self, job_attr, None)
        try:
            self.watcher.stop(timeout=1.5)
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass


KarjimutDesktopApp = SleepMCPDesktopApp


def start_desktop_app(skip_onboarding: bool = False) -> None:
    """Meluncurkan jendela utama Karjimut Desktop Native App."""
    atur_app_user_model_id_windows()

    app = KarjimutDesktopApp(skip_onboarding=skip_onboarding)
    app.mainloop()


if __name__ == "__main__":
    start_desktop_app()
