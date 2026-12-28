"""Launcher & Auto-Setup Terpadu Karjimut (One-Step Runner).

Memungkinkan pengguna menjalankan seluruh komponen Karjimut tanpa setup manual:
  karjimut / python run.py            -> Langsung meluncurkan Aplikasi Desktop Native (CustomTkinter)
  karjimut gui                        -> Langsung meluncurkan Aplikasi Desktop Native (CustomTkinter)
  karjimut menu                       -> Menu interaktif terminal (pilih 1-5)
  karjimut test                       -> Jalankan seluruh Unit & Integration Test (pytest)
  karjimut benchmark                  -> Jalankan Simulasi Benchmark Efisiensi & Retensi Token
  karjimut mcp                        -> Jalankan FastMCP Server (stdio) + Embedded Idle Watcher
  karjimut shield <subcmd>            -> Jalankan Context Shield CLI (index, preflight, exec, get, dead-end, stats)
  karjimut map                        -> Ekspor peta memori interaktif read-only (memory_map.html)
  karjimut setup-ide                  -> Tampilkan / pasang otomatis konfigurasi MCP & Bootstrap Rules
  karjimut build-exe                  -> Kemas Karjimut menjadi aplikasi mandiri Karjimut.exe (PyInstaller)
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

# Amankan stdout/stderr jika diluncurkan melalui pythonw.exe atau .exe windowed (tanpa console)
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
elif hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
elif hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

IS_FROZEN = bool(getattr(sys, "frozen", False))
_HERE = Path(__file__).resolve().parent
PACKAGE_DIR = _HERE if (_HERE / "config.py").exists() else (_HERE / "src")
IS_INSTALLED_PACKAGE = any(
    p.lower() in ("site-packages", "dist-packages") for p in PACKAGE_DIR.parts
)
if not IS_FROZEN:
    parent_pkg = str(PACKAGE_DIR.parent)
    if parent_pkg not in sys.path:
        sys.path.insert(0, parent_pkg)

try:
    from .config import ENV_FILE, PROJECT_ROOT, atur_app_user_model_id_windows
except ImportError:
    from src.config import ENV_FILE, PROJECT_ROOT, atur_app_user_model_id_windows

atur_app_user_model_id_windows()

ROOT_DIR = PROJECT_ROOT
ENV_EXAMPLE = (
    ROOT_DIR / ".env.example"
    if (ROOT_DIR / ".env.example").exists()
    else PACKAGE_DIR / ".env.example"
)
RULES_TEMPLATE_DIR = PACKAGE_DIR / "rules_template"
DB_FILE = ROOT_DIR / "data" / "sleep_mcp.db"

REQUIRED_MODULES = ("mcp", "tiktoken", "dotenv", "httpx", "customtkinter", "sqlite_vec", "fastembed")


def _get_console_python() -> str:
    """Mengembalikan path python.exe (bukan pythonw.exe) untuk subprocess CLI/MCP stdio."""
    exe = Path(sys.executable).resolve()
    if exe.name.lower() == "pythonw.exe":
        kandidat = exe.with_name("python.exe")
        if kandidat.exists():
            return str(kandidat)
    return str(exe)


def _tulis_jika_berubah(target: Path, konten: str) -> bool:
    """Menulis file hanya jika belum ada atau isinya berubah (mencegah disk I/O berulang)."""
    try:
        if target.exists() and target.read_text(encoding="utf-8", errors="ignore") == konten:
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(konten, encoding="utf-8")
        return True
    except Exception:
        return False


def _bersihkan_blok_karjimut_dari_teks(teks: str) -> str:
    """Menghapus blok aturan Karjimut dari teks markdown sambil mempertahankan isi milik pengguna."""
    import re

    hasil = re.sub(
        r"<!--\s*KARJIMUT:START\s*-->.*?<!--\s*KARJIMUT:END\s*-->\s*",
        "",
        teks,
        flags=re.S,
    )
    hasil = re.sub(
        r"#\s*Karjimut Automatic Memory Rule.*?(?=\n#\s+(?!Karjimut\b)|\Z)",
        "",
        hasil,
        flags=re.S,
    )
    return hasil.strip()


def _gabung_blok_terkelola(target: Path, blok_karjimut: str) -> bool:
    """Menyisipkan/memperbarui blok `<!-- KARJIMUT:START -->...<!-- KARJIMUT:END -->` tanpa menimpa teks milik pengguna."""
    isi_lama = target.read_text(encoding="utf-8", errors="ignore") if target.is_file() else ""
    sisa_user = _bersihkan_blok_karjimut_dari_teks(isi_lama)
    blok_bersih = blok_karjimut.strip()
    if "<!-- KARJIMUT:START -->" not in blok_bersih:
        blok_bersih = f"<!-- KARJIMUT:START -->\n{blok_bersih}\n<!-- KARJIMUT:END -->"
    konten_baru = f"{sisa_user}\n\n{blok_bersih}\n" if sisa_user else f"{blok_bersih}\n"
    return _tulis_jika_berubah(target, konten_baru)


def _format_cursor_mdc(antigravity_md: str) -> str:
    """Mengonversi frontmatter Antigravity (`trigger: always_on`) menjadi frontmatter Cursor `.mdc` (`alwaysApply: true`)."""
    body = antigravity_md.split("---", 2)[-1].strip() if antigravity_md.startswith("---") else antigravity_md.strip()
    return (
        "---\n"
        "description: Karjimut autonomous memory protocol (Zero-Prompt Vibecoder).\n"
        "alwaysApply: true\n"
        "---\n\n"
        f"{body}\n"
    )


def pasang_aturan_otomatis_global(verbose: bool = False, pasang_global: bool = False) -> None:
    """Memasang aturan Tiga Mandat Otomatis (Zero-Prompt Vibecoder) tanpa duplikasi lintas file."""
    rule_md_src = RULES_TEMPLATE_DIR / "antigravity_rules.md"
    cursor_src = RULES_TEMPLATE_DIR / ".cursorrules"
    if not rule_md_src.exists():
        return

    isi_rule = rule_md_src.read_text(encoding="utf-8")

    # 1. Pasang Global Rule di ~/.gemini/config/rules/sleep-mcp-auto.md saat setup-ide
    #    (dan bersihkan duplikat di ~/.gemini/GEMINI.md tanpa menghapus instruksi custom milik user)
    if pasang_global:
        try:
            gemini_home = Path.home() / ".gemini"
            if gemini_home.exists():
                global_rule_file = gemini_home / "config" / "rules" / "sleep-mcp-auto.md"
                _tulis_jika_berubah(global_rule_file, isi_rule)

                global_gemini_md = gemini_home / "GEMINI.md"
                if global_gemini_md.exists():
                    existing_raw = global_gemini_md.read_text(encoding="utf-8", errors="ignore")
                    if "karjimut" in existing_raw.lower():
                        shutil.copyfile(global_gemini_md, global_gemini_md.with_suffix(".md.bak"))
                        sisa_user = _bersihkan_blok_karjimut_dari_teks(existing_raw)
                        _tulis_jika_berubah(global_gemini_md, (sisa_user + "\n") if sisa_user else "")

                if verbose:
                    print(f"[Auto-Rule] Global Rule Antigravity terpasang di: {global_rule_file}")
        except Exception as exc:
            if verbose:
                print(f"[Auto-Rule] Peringatan saat memasang global rule: {exc}")

    # 2. Pasang di root workspace proyek saat ini jika berjalan dari local checkout (bukan ~/.karjimut)
    if not IS_INSTALLED_PACKAGE:
        try:
            workspace_root = ROOT_DIR.parent
            if cursor_src.exists():
                isi_cursor = cursor_src.read_text(encoding="utf-8")
                _tulis_jika_berubah(workspace_root / ".cursorrules", isi_cursor)
            _tulis_jika_berubah(workspace_root / ".agents" / "rules" / "sleep-mcp-auto.md", isi_rule)
            ws_gemini_md = workspace_root / "GEMINI.md"
            if ws_gemini_md.exists():
                raw_ws_gemini = ws_gemini_md.read_text(encoding="utf-8", errors="ignore")
                if "karjimut" in raw_ws_gemini.lower():
                    sisa_ws = _bersihkan_blok_karjimut_dari_teks(raw_ws_gemini)
                    if sisa_ws:
                        _tulis_jika_berubah(ws_gemini_md, sisa_ws + "\n")
                    else:
                        ws_gemini_md.unlink(missing_ok=True)
        except Exception:
            pass


def pastikan_lingkungan_siap(auto_install: bool = True, fast_boot: bool = False) -> None:
    """Memastikan file .env, dependensi Python, database SQLite, dan aturan otomatis siap."""
    # 1. Buat .env otomatis dari .env.example jika belum ada
    if not ENV_FILE.exists() and ENV_EXAMPLE.exists():
        ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ENV_EXAMPLE, ENV_FILE)
        if not fast_boot:
            print("[Auto-Setup] File konfigurasi '.env' otomatis dibuat dari '.env.example'.")

    # 2. Periksa paket Python wajib (dilewati saat fast_boot MCP stdio, mode installed package, atau .exe frozen)
    if not fast_boot and not IS_FROZEN and not IS_INSTALLED_PACKAGE:
        paket_kurang = [m for m in REQUIRED_MODULES if importlib.util.find_spec(m) is None]
        req_file = ROOT_DIR / "requirements.txt"
        if paket_kurang and auto_install and req_file.exists():
            print(f"[Auto-Setup] Menginstal dependensi yang belum ada ({', '.join(paket_kurang)})...")
            py_cmd = _get_console_python()
            in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix) or bool(os.environ.get("VIRTUAL_ENV"))
            pip_args = [py_cmd, "-m", "pip", "install"]
            if not in_venv:
                pip_args.append("--user")
            pip_args.extend(["-r", str(req_file)])
            subprocess.check_call(pip_args)

    # 3. Pastikan database terinisialisasi bersih (tanpa mencemari DB produksi dengan data dummy benchmark)
    if not DB_FILE.exists():
        DB_FILE.parent.mkdir(parents=True, exist_ok=True)
        try:
            from .db import init_db
        except ImportError:
            from src.db import init_db

        init_db(str(DB_FILE))
        if not fast_boot:
            print(f"[Auto-Setup] Database bersih '{DB_FILE.relative_to(ROOT_DIR)}' berhasil diinisialisasi.")

    # 4. Pasang aturan otomatis workspace (dilewati saat fast_boot MCP stdio)
    if not fast_boot:
        pasang_aturan_otomatis_global(verbose=False, pasang_global=False)


def hentikan_proses_wrapper_terkunci(verbose: bool = False) -> int:
    """Menghentikan proses ``Scripts/karjimut.exe`` atau ``sleep-mcp.exe`` lama di Windows.

    Mencegah ``PermissionError: [WinError 32]`` ketika pengguna menjalankan
    ``pip uninstall karjimut`` atau ``pip install -U karjimut``.
    """
    if sys.platform != "win32":
        return 0
    my_pid = os.getpid()
    parent_pid = os.getppid()
    dihentikan = 0
    for exe_name in ("karjimut.exe", "sleep-mcp.exe"):
        try:
            proc = subprocess.run(
                [
                    "taskkill",
                    "/F",
                    "/IM",
                    exe_name,
                    "/FI",
                    f"PID ne {my_pid}",
                    "/FI",
                    f"PID ne {parent_pid}",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if "SUCCESS" in (proc.stdout or "").upper():
                dihentikan += 1
                if verbose:
                    print(f"[Info] Proses terkunci '{exe_name}' di latar belakang berhasil dibebaskan.")
        except Exception:
            pass
    # Bersihkan folder residu '~arjimut*' akibat pip uninstall yang sempat gagal sebelumnya
    try:
        import site

        for sp in site.getsitepackages() + [site.getusersitepackages()]:
            sp_path = Path(sp)
            if sp_path.is_dir():
                for sisa in sp_path.glob("~arjimut*"):
                    shutil.rmtree(sisa, ignore_errors=True)
    except Exception:
        pass
    return dihentikan


def jalankan_desktop_gui() -> None:
    """Meluncurkan Aplikasi Desktop Native Karjimut berbasis CustomTkinter.

    Pada Windows, bila dipanggil dari wrapper ``Scripts/karjimut.exe``, fungsi ini
    meluncurkan proses ``pythonw.exe -m karjimut gui`` secara terpisah (*detached*)
    lalu langsung keluar dari ``karjimut.exe`` dalam <0.1 detik agar file
    ``Scripts/karjimut.exe`` tidak terkunci oleh OS (mencegah ``WinError 32`` saat
    ``pip install -U karjimut`` atau ``pip uninstall karjimut``).
    """
    if (
        sys.platform == "win32"
        and not IS_FROZEN
        and os.environ.get("KARJIMUT_GUI_WORKER") != "1"
        and os.environ.get("KARJIMUT_FOREGROUND") != "1"
        and (IS_INSTALLED_PACKAGE or Path(sys.argv[0]).stem.lower() in ("karjimut", "sleep-mcp"))
    ):
        try:
            py_console = Path(_get_console_python())
            pyw_kandidat = py_console.with_name("pythonw.exe")
            runner_exe = str(pyw_kandidat) if pyw_kandidat.exists() else str(py_console)
            env_child = os.environ.copy()
            env_child["KARJIMUT_GUI_WORKER"] = "1"
            flags = (
                getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            )
            subprocess.Popen(
                [runner_exe, "-m", "karjimut", "gui"],
                env=env_child,
                creationflags=flags,
                close_fds=True,
            )
            return
        except Exception:
            pass

    atur_app_user_model_id_windows()

    pastikan_lingkungan_siap()
    try:
        from .gui.app_gui import start_desktop_app
    except ImportError:
        from src.gui.app_gui import start_desktop_app

    start_desktop_app()


def jalankan_unit_test() -> int:
    """Menjalankan seluruh suite pengujian pytest."""
    if not (ROOT_DIR / "tests").is_dir():
        print(
            f"[Info] Direktori 'tests/' tidak tersedia di {ROOT_DIR} (mode paket pip terpasang). "
            "Jalankan pytest dari repositori sumber Karjimut."
        )
        return 1
    pastikan_lingkungan_siap()
    print("\n[Karjimut] Menjalankan Unit & Integration Test...\n")
    return subprocess.call(
        [_get_console_python(), "-m", "pytest", "tests", "-v"],
        cwd=str(ROOT_DIR),
    )


def jalankan_simulasi_skenario() -> int:
    """Menjalankan simulasi benchmark efisiensi token & retensi aturan di database terisolasi."""
    if not (ROOT_DIR / "tests" / "benchmark.py").is_file():
        print(
            f"[Info] Skrip 'tests/benchmark.py' tidak tersedia di {ROOT_DIR} (mode paket pip terpasang). "
            "Jalankan benchmark dari repositori sumber Karjimut."
        )
        return 1
    pastikan_lingkungan_siap()
    print("\n[Karjimut] Menjalankan Simulasi Benchmark Efisiensi & Retensi Token...\n")
    return subprocess.call([_get_console_python(), "tests/benchmark.py"], cwd=str(ROOT_DIR))


def jalankan_mcp_server() -> None:
    """Menjalankan FastMCP server (stdio) beserta Embedded Idle Watcher."""
    pastikan_lingkungan_siap(auto_install=False, fast_boot=True)
    os.environ.setdefault("SLEEP_MCP_EMBEDDED_WATCHER", "true")
    try:
        from .mcp_server import start_server
    except ImportError:
        from src.mcp_server import start_server

    start_server(transport="stdio")


def build_standalone_exe() -> int:
    """Mengemas Karjimut menjadi file mandiri Karjimut.exe menggunakan PyInstaller."""
    if IS_FROZEN:
        print("[Build-EXE] Aplikasi sudah berjalan dalam mode .exe mandiri.")
        return 0

    py = _get_console_python()
    if importlib.util.find_spec("PyInstaller") is None:
        print("[Build-EXE] Menginstal PyInstaller...")
        subprocess.check_call([py, "-m", "pip", "install", "pyinstaller>=6.0.0"])

    print("\n" + "=" * 72)
    print("  MEMBANGUN APLIKASI DESKTOP MANDIRI: Karjimut.exe (PyInstaller)")
    print("=" * 72)
    sep = ";" if os.name == "nt" else ":"
    cmd = [
        py,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--name",
        "Karjimut",
        "--collect-all",
        "customtkinter",
        "--collect-all",
        "tiktoken",
        "--collect-all",
        "sqlite_vec",
        "--collect-all",
        "fastembed",
        "--collect-submodules",
        "mcp",
    ]
    for src_d, dst_d in (
        (PACKAGE_DIR / "assets", "assets"),
        (PACKAGE_DIR / "rules_template", "rules_template"),
        (PACKAGE_DIR / "data", "data"),
    ):
        if src_d.exists():
            cmd.extend(["--add-data", f"{src_d.resolve()}{sep}{dst_d}"])
    if ENV_EXAMPLE.is_file():
        cmd.extend(["--add-data", f"{ENV_EXAMPLE.resolve()}{sep}."])
    cmd.append(str((PACKAGE_DIR / "run.py").resolve()))
    rc = subprocess.call(cmd, cwd=str(ROOT_DIR))
    dist_exe = ROOT_DIR / "dist" / "Karjimut.exe"
    root_exe = ROOT_DIR / "Karjimut.exe"
    if rc == 0 and dist_exe.exists():
        try:
            shutil.copyfile(dist_exe, root_exe)
            print(f"\n[Berhasil] Aplikasi mandiri siap digunakan di:\n  1. {root_exe}\n  2. {dist_exe}")
        except Exception:
            print(f"\n[Berhasil] Aplikasi mandiri siap digunakan di: {dist_exe}")
    return rc


def _get_mcp_server_config() -> dict[str, object]:
    """Mengembalikan konfigurasi JSON server Karjimut yang paling andal untuk platform saat ini.

    Penting (Windows): Menggunakan ``python.exe -m karjimut mcp`` alih-alih ``karjimut.exe``
    agar proses MCP server di IDE tidak mengunci ``Scripts/karjimut.exe`` (mencegah
    ``PermissionError: [WinError 32]`` saat ``pip uninstall karjimut`` atau ``pip install -U karjimut``).
    """
    if IS_FROZEN:
        return {
            "command": Path(sys.executable).resolve().as_posix(),
            "args": ["mcp"],
        }
    py_exe = _get_console_python()
    if IS_INSTALLED_PACKAGE or importlib.util.find_spec("karjimut") is not None:
        return {
            "command": py_exe,
            "args": ["-m", "karjimut", "mcp"],
        }
    kandidat_run = ROOT_DIR / "run.py"
    if not kandidat_run.exists():
        kandidat_run = PACKAGE_DIR / "run.py"
    run_script = kandidat_run.resolve().as_posix()
    return {
        "command": py_exe,
        "args": [run_script, "mcp"],
    }


def _parse_json_toleran(raw: str) -> dict[str, object] | None:
    """Mem-parsing JSON konfigurasi IDE secara aman (mendukung trailing comma sederhana).

    Mengembalikan ``None`` bila JSON rusak agar file pengguna TIDAK PERNAH ditimpa dengan ``{}``.
    """
    import re

    bersih = (raw or "").strip()
    if not bersih:
        return {}
    try:
        parsed = json.loads(bersih)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        pass
    try:
        tanpa_komentar = re.sub(r"^\s*//.*$", "", bersih, flags=re.M)
        tanpa_koma_akhir = re.sub(r",\s*([}\]])", r"\1", tanpa_komentar)
        parsed = json.loads(tanpa_koma_akhir)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _inject_mcp_into_json(
    config_path: Path,
    server_config: dict[str, object],
    server_name: str = "karjimut",
    dry_run: bool = False,
) -> bool:
    """Menyuntikkan konfigurasi server MCP ke file JSON target tanpa merusak konfigurasi lain.

    Jika file target sudah ada tetapi tidak dapat di-parse sebagai JSON objek yang sah,
    fungsi ini membatalkan penulisan (return False) agar tidak menghapus konfigurasi pengguna,
    serta membuat salinan cadangan ``.bak`` sebelum memodifikasi file yang ada.
    """
    try:
        if config_path.is_symlink() or config_path.parent.is_symlink():
            return False
        data: dict[str, object] = {}
        file_lama_ada = config_path.exists()
        if file_lama_ada:
            raw_existing = config_path.read_text(encoding="utf-8", errors="replace")
            parsed = _parse_json_toleran(raw_existing)
            if parsed is None:
                return False
            data = parsed

        mcp_servers = data.get("mcpServers")
        if mcp_servers is not None and not isinstance(mcp_servers, dict):
            return False
        if dry_run:
            return True
        config_path.parent.mkdir(parents=True, exist_ok=True)
        if mcp_servers is None:
            mcp_servers = {}
            data["mcpServers"] = mcp_servers

        mcp_servers[server_name] = server_config
        konten_baru = json.dumps(data, indent=2) + "\n"
        if file_lama_ada:
            bak_path = config_path.with_suffix(config_path.suffix + ".bak")
            if not bak_path.exists():
                try:
                    shutil.copyfile(config_path, bak_path)
                except Exception:
                    pass
        tmp_cfg = config_path.with_suffix(config_path.suffix + f".{os.getpid()}.tmp")
        tmp_cfg.write_text(konten_baru, encoding="utf-8")
        os.replace(tmp_cfg, config_path)
        return True
    except Exception:
        return False


def auto_inject_mcp_ke_semua_ide(verbose: bool = True, dry_run: bool = False) -> list[str]:
    """Mendeteksi otomatis seluruh IDE yang terpasang dan menyuntikkan konfigurasi MCP + Global Rules.
    
    Target yang didukung:
      1. Claude Desktop (Windows, macOS, Linux)
      2. Cursor (Global MCP ~/.cursor/mcp.json & Global Rules ~/.cursor/rules/karjimut.mdc)
      3. Windsurf (~/.codeium/windsurf/mcp_config.json)
      4. Antigravity / Gemini CLI (~/.gemini/config/rules/ & ~/.gemini/GEMINI.md)
      5. VS Code Cline & Roo Code (globalStorage mcp settings)
    """
    server_cfg = _get_mcp_server_config()
    terinjeksi: list[str] = []
    home = Path.home()
    appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
    prefix_log = "[Dry-Run]" if dry_run else "[Auto-Inject]"

    # 1. Claude Desktop
    claude_candidates = [
        appdata / "Claude" / "claude_desktop_config.json",  # Windows
        home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",  # macOS
        home / ".config" / "Claude" / "claude_desktop_config.json",  # Linux
    ]
    for cp in claude_candidates:
        if cp.parent.exists() or cp.exists():
            if _inject_mcp_into_json(cp, server_cfg, dry_run=dry_run):
                terinjeksi.append(f"Claude Desktop ({cp})")
                if verbose:
                    print(f"  {prefix_log} [OK] Claude Desktop: {cp}")
            break

    # 2. Cursor (Global MCP & Global Rules — hanya bila Cursor terpasang/pernah dipakai)
    cursor_mcp = home / ".cursor" / "mcp.json"
    if cursor_mcp.parent.exists() or cursor_mcp.exists():
        if _inject_mcp_into_json(cursor_mcp, server_cfg, dry_run=dry_run):
            if not dry_run:
                rule_md_src = RULES_TEMPLATE_DIR / "antigravity_rules.md"
                if rule_md_src.exists():
                    isi_rule = _format_cursor_mdc(rule_md_src.read_text(encoding="utf-8"))
                    cursor_rule_dir = home / ".cursor" / "rules"
                    _tulis_jika_berubah(cursor_rule_dir / "karjimut.mdc", isi_rule)
            terinjeksi.append(f"Cursor ({cursor_mcp})")
            if verbose:
                print(f"  {prefix_log} [OK] Cursor (Global MCP & Rules): {cursor_mcp}")

    # 3. Windsurf
    windsurf_cfg = home / ".codeium" / "windsurf" / "mcp_config.json"
    if windsurf_cfg.parent.exists() or windsurf_cfg.exists():
        if _inject_mcp_into_json(windsurf_cfg, server_cfg, dry_run=dry_run):
            terinjeksi.append(f"Windsurf ({windsurf_cfg})")
            if verbose:
                print(f"  {prefix_log} [OK] Windsurf: {windsurf_cfg}")

    # 4. Antigravity / Gemini CLI
    gemini_home = home / ".gemini"
    rule_md_src = RULES_TEMPLATE_DIR / "antigravity_rules.md"
    if gemini_home.exists():
        try:
            agy_mcp_cfg = gemini_home / "config" / "mcp_config.json"
            agy_ok = _inject_mcp_into_json(agy_mcp_cfg, server_cfg, dry_run=dry_run)

            if not dry_run:
                legacy_agy_mcp = gemini_home / "antigravity" / "mcp_config.json"
                if legacy_agy_mcp.parent.exists() and not legacy_agy_mcp.is_symlink():
                    try:
                        if not legacy_agy_mcp.exists() or legacy_agy_mcp.resolve() != agy_mcp_cfg.resolve():
                            _inject_mcp_into_json(legacy_agy_mcp, server_cfg, dry_run=dry_run)
                    except Exception:
                        pass

                gemini_cli_settings = gemini_home / "settings.json"
                if gemini_cli_settings.exists():
                    _inject_mcp_into_json(gemini_cli_settings, server_cfg, dry_run=dry_run)

                if rule_md_src.exists():
                    isi_rule = rule_md_src.read_text(encoding="utf-8")
                    _tulis_jika_berubah(gemini_home / "config" / "rules" / "sleep-mcp-auto.md", isi_rule)
                    global_gemini_md = gemini_home / "GEMINI.md"
                    if global_gemini_md.exists():
                        existing_raw = global_gemini_md.read_text(encoding="utf-8", errors="ignore")
                        if "karjimut" in existing_raw.lower():
                            shutil.copyfile(global_gemini_md, global_gemini_md.with_suffix(".md.bak"))
                            sisa_user = _bersihkan_blok_karjimut_dari_teks(existing_raw)
                            _tulis_jika_berubah(global_gemini_md, (sisa_user + "\n") if sisa_user else "")
            if agy_ok:
                terinjeksi.append(f"Antigravity/Gemini ({agy_mcp_cfg})")
                if verbose:
                    print(f"  {prefix_log} [OK] Antigravity / Gemini CLI: {agy_mcp_cfg}")
            elif verbose:
                print(f"  {prefix_log} [SKIP] Antigravity / Gemini CLI gagal menulis: {agy_mcp_cfg}")
        except Exception as exc:
            if verbose:
                print(f"  {prefix_log} [SKIP] Antigravity / Gemini CLI error: {exc}")

    # 5. VS Code Extensions (Cline & Roo Code)
    vscode_exts = [
        ("VS Code Cline", appdata / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev" / "settings" / "cline_mcp_settings.json"),
        ("VS Code Cline (macOS)", home / "Library" / "Application Support" / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev" / "settings" / "cline_mcp_settings.json"),
        ("VS Code Roo Code", appdata / "Code" / "User" / "globalStorage" / "rooveterinaryinc.roo-cline" / "settings" / "cline_mcp_settings.json"),
        ("VS Code Roo Code (macOS)", home / "Library" / "Application Support" / "Code" / "User" / "globalStorage" / "rooveterinaryinc.roo-cline" / "settings" / "cline_mcp_settings.json"),
    ]
    for label, vpath in vscode_exts:
        if vpath.parent.exists() or vpath.exists():
            if _inject_mcp_into_json(vpath, server_cfg, dry_run=dry_run):
                terinjeksi.append(f"{label} ({vpath})")
                if verbose:
                    print(f"  {prefix_log} [OK] {label}: {vpath}")

    return terinjeksi


def tampilkan_setup_ide(target_dir: str | None = None, dry_run: bool = False) -> None:
    """Menyiapkan konfigurasi JSON MCP siap tempel, auto-inject ke seluruh IDE, & menyalin Rules."""
    pastikan_lingkungan_siap(auto_install=False)
    if not dry_run:
        pasang_aturan_otomatis_global(verbose=False, pasang_global=True)
    mcp_json = {"mcpServers": {"karjimut": _get_mcp_server_config()}}

    config_out = ROOT_DIR / "mcp_config_siap_pakai.json"
    if not dry_run:
        config_out.write_text(json.dumps(mcp_json, indent=2), encoding="utf-8")

    print("\n" + "=" * 72)
    print("  KARJIMUT ZERO-SETUP AUTO-INJECTOR (IDE & AGENTS)")
    print("=" * 72)
    if dry_run:
        print("[Mode Dry-Run] Memindai lingkungan IDE yang terdeteksi tanpa mengubah file...\n")
    else:
        print("Mendeteksi lingkungan IDE dan menyuntikkan MCP & Aturan Otomatis...\n")
    terinjeksi = auto_inject_mcp_ke_semua_ide(verbose=True, dry_run=dry_run)
    print("-" * 72)
    if terinjeksi:
        label_status = "[Dry-Run] Target yang akan dikonfigurasi" if dry_run else "[Sukses] Karjimut otomatis terkonfigurasi di"
        print(f"{label_status} ({len(terinjeksi)} lingkungan):")
        for nama in terinjeksi:
            print(f"   * {nama}")
    else:
        print("[Info] Tidak ada IDE desktop yang terdeteksi otomatis.")
    if not dry_run:
        print(f"\nSalinan mcp_config_siap_pakai.json tersimpan di:\n  {config_out}")
    print("=" * 72)

    if target_dir and not dry_run:
        tujuan = Path(target_dir).resolve()
        tujuan.mkdir(parents=True, exist_ok=True)
        src_cursor = RULES_TEMPLATE_DIR / ".cursorrules"
        src_antigravity = RULES_TEMPLATE_DIR / "antigravity_rules.md"
        if src_cursor.exists():
            _gabung_blok_terkelola(tujuan / ".cursorrules", src_cursor.read_text(encoding="utf-8"))
        if src_antigravity.exists():
            isi_raw = src_antigravity.read_text(encoding="utf-8")
            agents_dir = tujuan / ".agents" / "rules"
            agents_dir.mkdir(parents=True, exist_ok=True)
            _tulis_jika_berubah(agents_dir / "sleep-mcp-auto.md", isi_raw)
            # Jangan menimpa GEMINI.md milik pengguna; bersihkan blok Karjimut lama jika ada duplikasi
            gemini_fp = tujuan / "GEMINI.md"
            if gemini_fp.is_file():
                raw_gem = gemini_fp.read_text(encoding="utf-8", errors="ignore")
                if "karjimut" in raw_gem.lower():
                    sisa_gem = _bersihkan_blok_karjimut_dari_teks(raw_gem)
                    _tulis_jika_berubah(gemini_fp, (sisa_gem + "\n") if sisa_gem else "")
        print(f"\n[Berhasil] Aturan Otomatis Karjimut (.cursorrules [merged], .agents/rules/sleep-mcp-auto.md) terpasang di: {tujuan}")


def _import_archive_manager():
    try:
        from . import archive_manager

        return archive_manager
    except ImportError:
        from src import archive_manager

        return archive_manager


def _pastikan_tercantum_di_gitignore(ws: Path, entries: tuple[str, ...]) -> list[str]:
    """Memastikan berkas sensitif tim tercatat di ``.gitignore`` workspace agar tidak ter-commit."""
    gitignore_fp = ws / ".gitignore"
    baris_lama = gitignore_fp.read_text(encoding="utf-8", errors="ignore").splitlines() if gitignore_fp.is_file() else []
    terdaftar = {b.strip() for b in baris_lama if b.strip() and not b.strip().startswith("#")}
    tambahan = [e for e in entries if e not in terdaftar]
    if tambahan:
        baris_baru = list(baris_lama)
        if baris_baru and baris_baru[-1].strip():
            baris_baru.append("")
        baris_baru.append("# Karjimut Team Secret (Jangan Commit)")
        baris_baru.extend(tambahan)
        gitignore_fp.write_text("\n".join(baris_baru) + "\n", encoding="utf-8")
    return tambahan


def _simpan_secret_ke_env_workspace(env_fp: Path, kunci: str, nilai: str) -> None:
    """Menyimpan atau memperbarui satu variabel rahasia ke file ``.env`` workspace (menolak symlink)."""
    if env_fp.is_symlink():
        raise PermissionError(f"Menolak menulis ke file .env berupa symlink: {env_fp}")
    baris_lama = env_fp.read_text(encoding="utf-8", errors="ignore").splitlines() if env_fp.is_file() else []
    baris_baru: list[str] = []
    terupdate = False
    for b in baris_lama:
        m = re.match(rf"^\s*(?:export\s+)?{re.escape(kunci)}\s*=", b)
        if m:
            baris_baru.append(f"{kunci}={nilai}")
            terupdate = True
        else:
            baris_baru.append(b)
    if not terupdate:
        if baris_baru and baris_baru[-1].strip():
            baris_baru.append("")
        baris_baru.append(f"{kunci}={nilai}")
    env_fp.write_text("\n".join(baris_baru) + "\n", encoding="utf-8")


def jalankan_team_key(
    target_dir: str | None = None,
    mode: str = "env",
    force: bool = False,
) -> int:
    """Membuat kunci HMAC tim dan menandatangani ulang ``team_memory.json`` jika tersedia."""
    ws = Path(target_dir).resolve() if target_dir else Path.cwd().resolve()
    if not ws.is_dir():
        print(f"[Error] Direktori workspace tidak ditemukan: {ws}")
        return 1

    am = _import_archive_manager()
    env_fp = ws / ".env"
    secret_files = (ws / ".karjimut" / ".team_secret", ws / ".sleep-mcp" / ".team_secret")
    secret_env = am._baca_var_env_workspace(env_fp, "KARJIMUT_TEAM_SECRET")
    secret_file_val = ""
    for kf in secret_files:
        if kf.is_file() and not kf.is_symlink():
            secret_file_val = kf.read_text(encoding="utf-8", errors="ignore").strip()
            if secret_file_val:
                break

    secret = ""
    baru_dibuat = False
    if not force:
        secret = secret_file_val if mode == "file" else secret_env
        if not secret:
            kunci_lain = secret_env if mode == "file" else secret_file_val
            if kunci_lain:
                secret = kunci_lain
                baru_dibuat = True  # salin ke target yang diminta agar konsisten tanpa split-brain

    if secret and not baru_dibuat:
        if mode == "env" and secret_file_val and secret_file_val != secret:
            print(
                "[Peringatan] .team_secret memiliki prioritas lebih tinggi daripada .env; "
                "memakai kunci aktif dari .team_secret untuk penandatanganan (gunakan --force untuk menyatukan)."
            )
            secret = secret_file_val
        print("[Info] KARJIMUT_TEAM_SECRET sudah ada di workspace (gunakan --force untuk rotasi kunci).")
    else:
        if not secret:
            secret = secrets.token_urlsafe(32)
            baru_dibuat = True
        if mode == "file":
            target_file = ws / ".karjimut" / ".team_secret"
            if target_file.parent.is_symlink() or target_file.is_symlink():
                print(f"[Ditolak] Path target secret tidak boleh symlink: {target_file}")
                return 1
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_text(secret + "\n", encoding="utf-8")
            try:
                os.chmod(target_file, 0o600)
            except OSError:
                pass
            if force:
                for kf in secret_files:
                    if kf != target_file and kf.is_file() and not kf.is_symlink():
                        kf.write_text(secret + "\n", encoding="utf-8")
                if secret_env:
                    _simpan_secret_ke_env_workspace(env_fp, "KARJIMUT_TEAM_SECRET", secret)
            print(f"[Sukses] Kunci tim tersimpan di: {target_file}")
        else:
            _simpan_secret_ke_env_workspace(env_fp, "KARJIMUT_TEAM_SECRET", secret)
            if force:
                for kf in secret_files:
                    if kf.is_file() and not kf.is_symlink():
                        kf.write_text(secret + "\n", encoding="utf-8")
            elif secret_file_val and secret_file_val != secret:
                print(
                    "[Peringatan] File .team_secret eksisting didahulukan saat resolusi kunci; "
                    "penandatanganan memakai kunci .team_secret (jalankan --force untuk rotasi penuh)."
                )
                secret = secret_file_val
            print(f"[Sukses] KARJIMUT_TEAM_SECRET tersimpan di: {env_fp}")

    ditambahkan_gi = _pastikan_tercantum_di_gitignore(
        ws, (".env", ".karjimut/.team_secret", ".sleep-mcp/.team_secret")
    )
    if ditambahkan_gi:
        print(f"[Aman] Ditambahkan ke {ws / '.gitignore'}: {', '.join(ditambahkan_gi)}")

    # Tandatangani team_memory.json eksisting setelah lolos validasi skema & konten
    for fp in (ws / ".karjimut" / "team_memory.json", ws / ".sleep-mcp" / "team_memory.json"):
        if fp.parent.is_symlink() or fp.is_symlink() or not fp.is_file():
            continue
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[Gagal] Tidak dapat membaca {fp}: {exc}")
            return 1
        errs = am.validasi_skema_team_memory(data, periksa_konten=True)
        if errs:
            print(f"[Ditolak] {fp} gagal validasi sebelum ditandatangani:")
            for e in errs:
                print(f"  - {e}")
            return 1
        data["signature"] = am.hitung_signature_tim(data, secret)
        fp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"[Signed] Tanda tangan HMAC-SHA256 disematkan pada: {fp}")

    if baru_dibuat:
        print("\nBagikan baris berikut ke rekan tim tepercaya (via password manager / saluran privat):")
        print(f"  KARJIMUT_TEAM_SECRET={secret}")
    return 0


def jalankan_verify_team(target_dir: str | None = None, strict: bool = False) -> int:
    """Memvalidasi skema, kebersihan injeksi, dan tanda tangan HMAC berkas ``team_memory.json``."""
    ws = Path(target_dir).resolve() if target_dir else Path.cwd().resolve()
    if not ws.is_dir():
        print(f"[Error] Direktori workspace tidak ditemukan: {ws}")
        return 1

    am = _import_archive_manager()
    kandidat = [
        fp
        for fp in (ws / ".karjimut" / "team_memory.json", ws / ".sleep-mcp" / "team_memory.json")
        if fp.is_file()
    ]
    if not kandidat:
        print(f"[OK] Tidak ditemukan berkas team_memory.json pada: {ws}")
        return 0

    semua_valid = True
    for fp in kandidat:
        hasil = am.audit_berkas_team_memory(fp, path_workspace=str(ws), strict_signature=strict)
        for w in hasil["warnings"]:
            print(f"[Peringatan] {fp.name}: {w}")
        if hasil["valid"]:
            status_sig = "HMAC TERVERIFIKASI" if hasil["signature_valid"] else "SKEMA & KONTEN AMAN"
            print(f"[OK] {fp} -> {status_sig}")
        else:
            semua_valid = False
            print(f"[GAGAL] {fp}:")
            for err in hasil["errors"]:
                print(f"  - {err}")

    return 0 if semua_valid else 1


def menu_interaktif() -> None:
    """Menu interaktif terminal untuk pengguna."""
    pastikan_lingkungan_siap()
    while True:
        print("\n" + "=" * 68)
        print("   KARJIMUT: ARSITEKTUR MEMORI DUA LAPIS (PANEL KENDALI CEPAT)")
        print("=" * 68)
        print("  [1] Jalankan Aplikasi Desktop Native (CustomTkinter + Idle Watcher)")
        print("  [2] Jalankan Unit & Integration Test (Pytest)")
        print("  [3] Jalankan Simulasi Benchmark Efisiensi & Retensi Token")
        print("  [4] Auto-Setup Semua IDE & Generator Config MCP (Cursor, Claude, dll)")
        print("  [5] Build Aplikasi Mandiri Karjimut.exe (PyInstaller)")
        print("  [0] Keluar")
        print("=" * 68)
        try:
            pilihan = input("Pilih menu [default=1, tekan Enter]: ").strip() or "1"
        except (EOFError, KeyboardInterrupt):
            print("\nKeluar.")
            break

        if pilihan == "1":
            jalankan_desktop_gui()
            break
        elif pilihan == "2":
            jalankan_unit_test()
        elif pilihan == "3":
            jalankan_simulasi_skenario()
        elif pilihan == "4":
            tampilkan_setup_ide()
        elif pilihan == "5":
            build_standalone_exe()
        elif pilihan == "0":
            print("Terima kasih!")
            break
        else:
            print("Pilihan tidak dikenal, silakan ketik angka 1, 2, 3, 4, 5, atau 0.")
        time.sleep(0.5)


def jalankan_cleanup_cli(argv: list[str]) -> int:
    """Subparser terisolasi `karjimut cleanup` (default --dry-run, --apply + backup WAL)."""
    parser = argparse.ArgumentParser(
        prog="karjimut cleanup",
        description="Elastic Memory Hygiene: bersihkan duplikat KTP, noise Struktur:, & klasifikasi Laci Arsip secara aman.",
    )
    parser.add_argument("--project", type=str, default=None, help="Kode proyek target (default: nama folder workspace)")
    parser.add_argument("--all", action="store_true", help="Jalankan pada seluruh proyek di database")
    parser.add_argument("--workspace", type=str, default=None, help="Path workspace proyek (default: direktori saat ini)")
    parser.add_argument("--db-path", type=str, default=None, help="Path database SQLite opsional")
    parser.add_argument("--backup-dir", type=str, default=None, help="Direktori penyimpanan backup WAL sebelum --apply")
    parser.add_argument("--apply", action="store_true", help="Terapkan perubahan (tanpa flag ini berjalan dalam mode --dry-run)")
    parser.add_argument("--json", action="store_true", help="Keluarkan ringkasan dalam format JSON")
    args = parser.parse_args(argv)

    try:
        from .config import get_settings
        from .db import _ikuti_alias, daftar_proyek, hash_path_workspace, koneksi, normalisasi_kode_proyek
        from .services import eksekusi_cleanup_proyek
    except ImportError:
        from src.config import get_settings
        from src.db import _ikuti_alias, daftar_proyek, hash_path_workspace, koneksi, normalisasi_kode_proyek
        from src.services import eksekusi_cleanup_proyek

    db_target = args.db_path or get_settings().db_path
    ws_path = str(Path(args.workspace).resolve()) if args.workspace else str(Path.cwd().resolve())

    if args.all:
        with koneksi(db_target) as conn:
            proyek_list = daftar_proyek(conn)
    elif args.project:
        with koneksi(db_target) as conn:
            proyek_list = [_ikuti_alias(conn, normalisasi_kode_proyek(args.project))]
    else:
        # Resolusi melalui peta_workspace & alias_proyek terlebih dahulu agar proyek ter-disambiguasi/rename ditemukan
        with koneksi(db_target) as conn:
            ws_hash = hash_path_workspace(ws_path)
            row_ws = conn.execute(
                "SELECT kode_proyek FROM peta_workspace WHERE path_hash = ?", (ws_hash,)
            ).fetchone()
            if row_ws is not None:
                kode_target = _ikuti_alias(conn, str(row_ws["kode_proyek"]))
            else:
                kode_target = _ikuti_alias(conn, normalisasi_kode_proyek(Path(ws_path).name))
        proyek_list = [kode_target]

    if not proyek_list:
        print("[Karjimut Cleanup] Tidak ada proyek yang ditemukan pada database.")
        return 0

    hasil_semua: list[dict[str, object]] = []
    exit_code = 0
    for kode in proyek_list:
        try:
            res = eksekusi_cleanup_proyek(
                db_target,
                kode,
                path_workspace=ws_path if not args.all else None,
                backup_dir=args.backup_dir,
                apply=bool(args.apply),
            )
            hasil_semua.append(res)
        except RuntimeError as exc:
            exit_code = 1
            if args.json:
                hasil_semua.append({"kode_proyek": kode, "error": str(exc)})
            else:
                print(f"[DIBATALKAN] {exc}")

    if args.json:
        print(json.dumps(hasil_semua if len(hasil_semua) != 1 else hasil_semua[0], ensure_ascii=False, indent=2))
        return exit_code

    mode_lbl = "APPLY" if args.apply else "DRY-RUN (tidak ada perubahan ditulis)"
    for res in hasil_semua:
        ktp = res["ktp"]
        print(f"\n=== Karjimut Cleanup [{mode_lbl}] — Proyek: {res['kode_proyek']} ===")
        print(
            f"  KTP Aturan : {ktp['rules_before']} -> {ktp['rules_after']} "
            f"(dilebur: {ktp['rules_merged']}, changelog dibuang: {ktp['changelog_dropped']})"
        )
        if ktp["struktur_pruned"]:
            print(f"  Struktur dibuang ({len(ktp['struktur_pruned'])}): {', '.join(ktp['struktur_pruned'][:8])}")
        if ktp["polarity_conflicts"]:
            print(f"  Konflik polaritas terdeteksi ({len(ktp['polarity_conflicts'])} — tidak dihapus otomatis):")
            for c in ktp["polarity_conflicts"][:5]:
                print(f"    - Aturan #{c['index_a']} ({c['polarity_a']}) vs #{c['index_b']} ({c['polarity_b']}): {', '.join(c['shared_tokens'])}")
        print(
            f"  Laci Arsip : dipindai={res['laci_scanned']} | soft-stale={len(res['laci_to_stale'])} | "
            f"retype DECISION={len(res['laci_to_decision'])} | klausa efemeral dibersihkan={len(res['laci_text_cleaned'])}"
        )
        for item in res["laci_to_stale"][:5]:
            print(f"    [SOFT-STALE] #{item['id']} ({item['tag_masalah']}): {item['preview']}")
        for item in res["laci_to_decision"][:5]:
            print(f"    [RETYPE -> {item['to_type']}] #{item['id']} ({item['tag_masalah']}): {item['preview']}")
        if res.get("backup_path"):
            print(f"  Backup WAL : {res['backup_path']}")
            print(f"  Restore    : copy \"{res['backup_path']}\" \"{db_target}\"")
        if res.get("team_exported_path"):
            print(f"  Team Sync  : {res['team_exported_path']}")
        if res.get("team_sync_warning"):
            print(f"  {res['team_sync_warning']}")
        if not args.apply and res["has_changes"]:
            print(f"  -> Jalankan `karjimut cleanup --project {res['kode_proyek']} --apply` untuk menerapkan.")
    return exit_code


def main() -> None:
    if len(sys.argv) >= 2 and sys.argv[1] == "cleanup":
        sys.exit(jalankan_cleanup_cli(sys.argv[2:]))

    if len(sys.argv) >= 2 and sys.argv[1] == "shield":
        try:
            from .context_shield.cli import main as shield_main
        except ImportError:
            from src.context_shield.cli import main as shield_main
        sys.exit(shield_main(sys.argv[2:]))

    if len(sys.argv) >= 2 and sys.argv[1] == "map":
        try:
            from .memory_map import main as map_main
        except ImportError:
            from src.memory_map import main as map_main
        sys.exit(map_main(sys.argv[2:]))

    try:
        from . import __app_name__, __version__
    except Exception:
        try:
            from src import __app_name__, __version__
        except Exception:
            try:
                from karjimut import __app_name__, __version__
            except Exception:
                __app_name__ = "Karjimut"
                __version__ = "2.3.1"

    parser = argparse.ArgumentParser(description="Karjimut One-Step Runner")
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"{__app_name__} v{__version__}",
        help="Tampilkan versi Karjimut saat ini",
    )
    parser.add_argument(
        "aksi",
        nargs="?",
        choices=[
            "gui",
            "menu",
            "test",
            "benchmark",
            "mcp",
            "shield",
            "map",
            "cleanup",
            "setup",
            "setup-ide",
            "team-key",
            "verify-team",
            "stop",
            "build-exe",
            "version",
        ],
        default="gui",
        help="Aksi yang ingin dijalankan (default: gui / Aplikasi Desktop CustomTkinter)",
    )
    parser.add_argument("--target-dir", type=str, default=None, help="Folder proyek tujuan untuk Bootstrap Rules / Team Memory")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulasikan deteksi dan injeksi konfigurasi IDE tanpa menulis file ke disk",
    )
    parser.add_argument(
        "--mode",
        choices=["env", "file"],
        default="env",
        help="Lokasi penyimpanan kunci tim untuk aksi team-key (env=.env, file=.karjimut/.team_secret)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Rotasi/timpa kunci tim yang sudah ada pada aksi team-key",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Wajibkan tanda tangan HMAC-SHA256 valid pada aksi verify-team",
    )
    args = parser.parse_args()

    if args.aksi == "version":
        print(f"{__app_name__} v{__version__}")
        sys.exit(0)
    elif args.aksi == "stop":
        jml = hentikan_proses_wrapper_terkunci(verbose=True)
        if jml == 0:
            print("[Info] Tidak ada proses wrapper karjimut.exe / sleep-mcp.exe yang sedang terkunci.")
        sys.exit(0)
    elif args.aksi == "gui":
        jalankan_desktop_gui()
    elif args.aksi == "test":
        sys.exit(jalankan_unit_test())
    elif args.aksi == "benchmark":
        sys.exit(jalankan_simulasi_skenario())
    elif args.aksi == "mcp":
        jalankan_mcp_server()
    elif args.aksi in ("setup", "setup-ide"):
        tampilkan_setup_ide(target_dir=args.target_dir, dry_run=args.dry_run)
    elif args.aksi == "team-key":
        sys.exit(jalankan_team_key(target_dir=args.target_dir, mode=args.mode, force=args.force))
    elif args.aksi == "verify-team":
        sys.exit(jalankan_verify_team(target_dir=args.target_dir, strict=args.strict))
    elif args.aksi == "build-exe":
        sys.exit(build_standalone_exe())
    else:
        menu_interaktif()


if __name__ == "__main__":
    main()
