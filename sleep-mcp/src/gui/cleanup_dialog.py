"""Dialog Interaktif Elastic Memory Cleanup (Dry-Run Preview & Apply + Auto-Backup WAL)."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable

import customtkinter as ctk

from ..db import koneksi
from ..services import eksekusi_cleanup_proyek, rencanakan_cleanup_proyek
from .theme import (
    BG_CANVAS,
    BG_CARD,
    BG_MINT_SOFT,
    BG_SUBTLE,
    BORDER_CARD,
    BORDER_MINT,
    BRAND_DARK,
    BRAND_TEAL,
    BRAND_TEAL_HOVER,
    PILL_DANGER_FG,
    PILL_INFO_BG,
    PILL_INFO_FG,
    PILL_PURPLE_BG,
    PILL_PURPLE_FG,
    PILL_SUCCESS_BG,
    PILL_SUCCESS_FG,
    PILL_WARN_FG,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
)


def format_ringkasan_rencana_cleanup(plan: dict[str, Any]) -> str:
    """Memformat rencana cleanup menjadi laporan teks yang mudah dibaca manusia."""
    lines: list[str] = []
    ktp = plan.get("ktp") or {}
    if ktp.get("exists"):
        lines.append(
            f"[KTP] Aturan: {ktp.get('rules_before', 0)} -> {ktp.get('rules_after', 0)} "
            f"(dilebur: {ktp.get('rules_merged', 0)}, changelog dibuang: {ktp.get('changelog_dropped', 0)})"
        )
    else:
        lines.append("[KTP] Belum ada KTP terdaftar untuk proyek ini.")

    pruned = list(ktp.get("struktur_pruned") or [])
    if pruned:
        lines.append(f"\n[STRUKTUR DIBUANG ({len(pruned)})]")
        lines.append("  • " + ", ".join(str(p) for p in pruned))

    conflicts = list(ktp.get("polarity_conflicts") or [])
    if conflicts:
        lines.append(f"\n[PERINGATAN KONFLIK ATURAN ({len(conflicts)}) — Perlu Tinjauan Manual]")
        for item in conflicts:
            if isinstance(item, dict):
                lines.append(
                    f"  ⚠️ Aturan #{item.get('index_a', '?')} \"{item.get('rule_a', '')}\"  <-->  "
                    f"Aturan #{item.get('index_b', '?')} \"{item.get('rule_b', '')}\""
                )
            elif isinstance(item, (tuple, list)) and len(item) >= 2:
                lines.append(f"  ⚠️ \"{item[0]}\"  <-->  \"{item[1]}\"")

    to_stale = list(plan.get("laci_to_stale") or [])
    if to_stale:
        lines.append(f"\n[LACI ARSIP: SOFT-STALE CHANGELOG ({len(to_stale)})]")
        for item in to_stale:
            lines.append(f"  • #{item['id']} ({item['tag_masalah']}): {item['preview']}")

    to_dec = list(plan.get("laci_to_decision") or [])
    if to_dec:
        lines.append(f"\n[LACI ARSIP: UBAH TIPE KE DECISION ({len(to_dec)})]")
        for item in to_dec:
            lines.append(f"  • #{item['id']} ({item['tag_masalah']}): {item['from_type']} -> {item['to_type']} — {item['preview']}")

    cleaned = list(plan.get("laci_text_cleaned") or [])
    if cleaned:
        lines.append(f"\n[LACI ARSIP: BERSIHKAN KLAUSA SEMENTARA ({len(cleaned)})]")
        for item in cleaned:
            lines.append(f"  • #{item['id']} ({item['tag_masalah']}):")
            lines.append(f"      Sebelum: {str(item['before'])[:130]}")
            lines.append(f"      Sesudah: {str(item['after'])[:130]}")

    if plan.get("team_sync_warning"):
        lines.append(f"\n[TEAM SYNC] {plan['team_sync_warning']}")

    if not plan.get("has_changes") and not conflicts:
        lines.append("\n✅ Memori proyek ini sudah bersih dan higienis. Tidak ada perubahan yang diperlukan.")

    return "\n".join(lines)


class CleanupDialog(ctk.CTkToplevel):
    """Jendela modal preview (Dry-Run) dan eksekusi (Apply + Backup WAL) Elastic Memory Cleanup."""

    def __init__(
        self,
        master: Any,
        *,
        db_path: str,
        kode_proyek: str,
        on_applied: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        super().__init__(master)
        self._db_path = db_path
        self._kode = kode_proyek
        self._on_applied = on_applied
        self._plan: dict[str, Any] | None = None
        self._busy: bool = False

        self.title(f"Elastic Memory Cleanup — {kode_proyek}")
        self.geometry("760x560")
        self.minsize(640, 480)
        self.configure(fg_color=BG_CANVAS)
        self.transient(master)
        self.grab_set()

        self._build_ui()
        self._muat_preview_async()

    def _build_ui(self) -> None:
        shell = ctk.CTkFrame(
            self,
            fg_color=BG_CARD,
            corner_radius=16,
            border_width=1,
            border_color=BORDER_CARD,
        )
        shell.pack(fill="both", expand=True, padx=16, pady=16)

        head = ctk.CTkFrame(shell, fg_color="transparent")
        head.pack(fill="x", padx=18, pady=(16, 4))

        ctk.CTkLabel(
            head,
            text=f"🧹 Elastic Memory Hygiene — Proyek '{self._kode}'",
            font=ctk.CTkFont(size=17, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")

        self.badge_mode = ctk.CTkLabel(
            head,
            text="PREVIEW (DRY-RUN)",
            font=ctk.CTkFont(size=10, weight="bold"),
            fg_color=PILL_INFO_BG,
            text_color=PILL_INFO_FG,
            corner_radius=8,
            padx=10,
            pady=3,
        )
        self.badge_mode.pack(side="right")

        ctk.CTkLabel(
            shell,
            text=(
                "Memeriksa duplikasi aturan KTP, noise Struktur:, catatan changelog di Laci Arsip, dan klasifikasi DECISION. "
                "Database otomatis di-backup aman (SQLite WAL) sebelum perubahan diterapkan."
            ),
            font=ctk.CTkFont(size=12),
            text_color=TEXT_MUTED,
            anchor="w",
            justify="left",
            wraplength=690,
        ).pack(anchor="w", fill="x", padx=18, pady=(0, 10))

        # Baris 3 kartu metrik ringkas
        pills = ctk.CTkFrame(shell, fg_color="transparent")
        pills.pack(fill="x", padx=18, pady=(0, 10))
        for i in range(3):
            pills.grid_columnconfigure(i, weight=1, uniform="cpill")

        self.pill_ktp = self._make_stat_box(pills, 0, "🪪 KTP Aturan", "Memindai...", BG_MINT_SOFT, BORDER_MINT, BRAND_DARK)
        self.pill_struktur = self._make_stat_box(pills, 1, "📁 Noise Struktur", "Memindai...", BG_SUBTLE, BORDER_CARD, TEXT_PRIMARY)
        self.pill_laci = self._make_stat_box(pills, 2, "🗄️ Laci Arsip", "Memindai...", PILL_PURPLE_BG, "#DDD6FE", PILL_PURPLE_FG)

        # Detail Preview Box
        self.txt_preview = ctk.CTkTextbox(
            shell,
            font=ctk.CTkFont(family="Consolas", size=12),
            fg_color=BG_SUBTLE,
            text_color=TEXT_PRIMARY,
            border_width=1,
            border_color=BORDER_CARD,
            corner_radius=12,
            wrap="word",
        )
        self.txt_preview.pack(fill="both", expand=True, padx=18, pady=(0, 12))
        self.txt_preview.insert("1.0", "⏳ Sedang menganalisis memori proyek secara read-only...")
        self.txt_preview.configure(state="disabled")

        # Status + Action Bar
        self.lbl_status = ctk.CTkLabel(
            shell,
            text="",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=TEXT_SECONDARY,
            anchor="w",
            wraplength=690,
            justify="left",
        )
        self.lbl_status.pack(anchor="w", fill="x", padx=18, pady=(0, 8))

        footer = ctk.CTkFrame(shell, fg_color="transparent")
        footer.pack(fill="x", padx=18, pady=(0, 16))

        ctk.CTkButton(
            footer,
            text="Tutup",
            width=100,
            height=36,
            corner_radius=9,
            fg_color=BG_SUBTLE,
            hover_color="#E2ECE8",
            text_color=TEXT_SECONDARY,
            border_width=1,
            border_color=BORDER_CARD,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self.destroy,
        ).pack(side="left")

        self.btn_refresh = ctk.CTkButton(
            footer,
            text="🔄 Pindai Ulang",
            width=120,
            height=36,
            corner_radius=9,
            fg_color=BG_MINT_SOFT,
            hover_color="#CBE8D4",
            text_color=BRAND_DARK,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._muat_preview_async,
        )
        self.btn_refresh.pack(side="left", padx=(8, 0))

        self.btn_apply = ctk.CTkButton(
            footer,
            text="🧹 Terapkan Cleanup (Auto-Backup WAL)",
            height=36,
            corner_radius=9,
            fg_color=BRAND_TEAL,
            hover_color=BRAND_TEAL_HOVER,
            text_color="#FFFFFF",
            font=ctk.CTkFont(size=12, weight="bold"),
            state="disabled",
            command=self._terapkan_cleanup_async,
        )
        self.btn_apply.pack(side="right")

    def _make_stat_box(
        self,
        parent: ctk.CTkFrame,
        col: int,
        title: str,
        value: str,
        bg: str,
        border: str,
        val_color: str,
    ) -> ctk.CTkLabel:
        box = ctk.CTkFrame(parent, fg_color=bg, corner_radius=10, border_width=1, border_color=border)
        box.grid(row=0, column=col, sticky="nsew", padx=(0 if col == 0 else 4, 0 if col == 2 else 4))
        ctk.CTkLabel(box, text=title, font=ctk.CTkFont(size=11, weight="bold"), text_color=TEXT_MUTED).pack(
            anchor="w", padx=10, pady=(7, 1)
        )
        lbl = ctk.CTkLabel(box, text=value, font=ctk.CTkFont(size=13, weight="bold"), text_color=val_color)
        lbl.pack(anchor="w", padx=10, pady=(0, 7))
        return lbl

    def _set_preview_text(self, text: str) -> None:
        self.txt_preview.configure(state="normal")
        self.txt_preview.delete("1.0", "end")
        self.txt_preview.insert("1.0", text)
        self.txt_preview.configure(state="disabled")

    def _muat_preview_async(self) -> None:
        if self._busy:
            return
        self._busy = True
        self.badge_mode.configure(text="PREVIEW (DRY-RUN)", fg_color=PILL_INFO_BG, text_color=PILL_INFO_FG)
        self.btn_apply.configure(state="disabled")
        self.btn_refresh.configure(state="disabled")
        self._set_preview_text("⏳ Sedang memindai KTP & Laci Arsip secara read-only...")

        def _worker() -> None:
            err = ""
            plan: dict[str, Any] | None = None
            try:
                with koneksi(self._db_path) as conn:
                    plan = rencanakan_cleanup_proyek(conn, self._kode)
            except Exception as exc:
                err = str(exc)

            def _done() -> None:
                if not self.winfo_exists():
                    return
                self._busy = False
                self.btn_refresh.configure(state="normal")
                if err or plan is None:
                    self.lbl_status.configure(text=f"❌ Gagal memindai: {err}", text_color=PILL_DANGER_FG)
                    self._set_preview_text(f"Terjadi kesalahan saat memindai:\n{err}")
                    return

                self._plan = plan
                ktp = plan["ktp"]
                n_struct = len(ktp.get("struktur_pruned") or [])
                n_stale = len(plan.get("laci_to_stale") or [])
                n_dec = len(plan.get("laci_to_decision") or [])
                n_clean = len(plan.get("laci_text_cleaned") or [])

                self.pill_ktp.configure(
                    text=f"{ktp.get('rules_before', 0)} → {ktp.get('rules_after', 0)} (-{ktp.get('rules_merged', 0)} dup)"
                )
                self.pill_struktur.configure(text=f"{n_struct} item dibuang")
                self.pill_laci.configure(text=f"{n_stale} stale • {n_dec} dec • {n_clean} bersih")

                self._set_preview_text(format_ringkasan_rencana_cleanup(plan))
                if plan.get("active_sleep_cycle"):
                    self.lbl_status.configure(
                        text="⚠️ Sleep Cycle sedang berjalan pada proyek ini. Tunggu selesai sebelum menerapkan cleanup.",
                        text_color=PILL_WARN_FG,
                    )
                    self.btn_apply.configure(state="disabled")
                elif plan.get("has_changes"):
                    self.lbl_status.configure(
                        text="💡 Ditemukan item yang bisa dirapikan. Klik tombol kanan untuk menerapkan dengan backup otomatis.",
                        text_color=PILL_INFO_FG,
                    )
                    self.btn_apply.configure(state="normal")
                else:
                    self.badge_mode.configure(text="BERSIH ✓", fg_color=PILL_SUCCESS_BG, text_color=PILL_SUCCESS_FG)
                    self.lbl_status.configure(
                        text="✅ Memori proyek sudah higienis — tidak perlu cleanup.",
                        text_color=PILL_SUCCESS_FG,
                    )
                    self.btn_apply.configure(state="disabled")

            try:
                self.after(0, _done)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True, name="Karjimut-CleanupPreview").start()

    def _terapkan_cleanup_async(self) -> None:
        if self._busy:
            return
        self._busy = True
        self.btn_apply.configure(state="disabled", text="⏳ Menerapkan & Backup WAL...")
        self.btn_refresh.configure(state="disabled")
        self.lbl_status.configure(text="⏳ Membuat backup SQLite WAL & membersihkan memori...", text_color=PILL_INFO_FG)

        def _worker() -> None:
            err = ""
            res: dict[str, Any] | None = None
            try:
                res = eksekusi_cleanup_proyek(self._db_path, self._kode, apply=True)
            except Exception as exc:
                err = str(exc)

            def _done() -> None:
                if not self.winfo_exists():
                    return
                self._busy = False
                self.btn_refresh.configure(state="normal")
                self.btn_apply.configure(text="🧹 Terapkan Cleanup (Auto-Backup WAL)")
                if err or res is None:
                    self.lbl_status.configure(text=f"❌ Gagal menerapkan cleanup: {err}", text_color=PILL_DANGER_FG)
                    self.btn_apply.configure(state="normal")
                    return

                self.badge_mode.configure(text="SELESAI ✓", fg_color=PILL_SUCCESS_BG, text_color=PILL_SUCCESS_FG)
                b_name = Path(res["backup_path"]).name if res.get("backup_path") else "(in-memory)"
                self.lbl_status.configure(
                    text=f"✅ Cleanup selesai! Backup aman tersimpan di: {b_name}",
                    text_color=PILL_SUCCESS_FG,
                )
                extra = f"\n\n=== HASIL EKSEKUSI ===\nBackup WAL : {res.get('backup_path') or '-'}\n"
                if res.get("team_exported_path"):
                    extra += f"Team Sync  : {res['team_exported_path']}\n"
                self._set_preview_text(format_ringkasan_rencana_cleanup(res) + extra)
                if self._on_applied is not None:
                    try:
                        self._on_applied(res)
                    except Exception:
                        pass

            try:
                self.after(0, _done)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True, name="Karjimut-CleanupApply").start()
