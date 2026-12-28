"""Engine Self-Healing Memory berbasis verifikasi AST kode aktual saat Sleep Cycle.

Mencegah *Silent Memory Rot* secara deterministik (0 biaya LLM, 0 dependensi eksternal baru):
  1. Memanfaatkan indeks AST sidecar Context Shield (`.karjimut/workspace_index.db`) bila tersedia,
     atau fallback otomatis ke pemindai `ast` stdlib Python + regex ringan agar tetap berjalan
     mandiri pada instalasi `pip install karjimut`.
  2. Memvalidasi referensi file kode & simbol lokal pada `laci_arsip` dan `ktp_proyek` dengan
     aturan anti-false-positive ketat (mengabaikan placeholder, built-in, & panggilan library eksternal).
  3. Non-destruktif & idempoten: menandai `[AST_DRIFT]` pada `catatan_evaluasi` serta menurunkan
     confidence satu kali saja per tanda drift, dan melakukan *self-recovery* otomatis bila file/simbol
     muncul kembali (misalnya setelah berpindah branch Git).
"""

from __future__ import annotations

import ast
import os
import re
import sqlite3
import sys
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .archive_manager import ENTRY_TYPE_DECISION, _path_workspace_diizinkan, normalisasi_entry_type
from .config import setup_logging
from .db import laci_capabilities, normalisasi_kode_proyek, transaksi
from .ktp_hygiene import deteksi_konflik_polaritas, format_ringkas_konflik_polaritas
from .ktp_manager import urai_ktp

logger = setup_logging("sleep_mcp.self_healing")

CODE_EXTS: frozenset[str] = frozenset(
    {".py", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java"}
)
_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        "target",
        ".karjimut",
        ".sleep-mcp",
        "data",
        "output_benchmark",
        "docs-private",
        "private",
        "secrets",
    }
)
_MAX_SCAN_FILES = 600
_MAX_FILE_BYTES = 512 * 1024

# Nama file placeholder/contoh yang tidak boleh memicu false positive drift
_PLACEHOLDER_FILES: frozenset[str] = frozenset(
    {
        "foo.py",
        "bar.py",
        "baz.py",
        "example.py",
        "sample.py",
        "demo.py",
        "dummy.py",
        "temp.py",
        "tmp.py",
        "test_example.py",
        "script.py",
    }
)
# Nama file terlalu umum bila disebut TANPA direktori (tetap divalidasi jika disertai path seperti `src/legacy/main.py`)
_GENERIC_BARE_FILES: frozenset[str] = frozenset(
    {
        "main.py",
        "app.py",
        "utils.py",
        "config.py",
        "test.py",
        "__init__.py",
        "setup.py",
        "conftest.py",
        "index.js",
        "index.ts",
        "main.go",
        "main.rs",
        "lib.rs",
    }
)
# Nama runtime/framework/library populer berakhiran ekstensi kode (bukan file lokal) bila ditulis tanpa path folder
_TECH_NAMES_NOT_FILES: frozenset[str] = frozenset(
    {
        "node.js", "three.js", "next.js", "nuxt.js", "vue.js", "react.js", "express.js",
        "nest.js", "svelte.js", "astro.js", "angular.js", "alpine.js", "solid.js", "ember.js",
        "backbone.js", "chart.js", "d3.js", "p5.js", "pixi.js", "babylon.js", "leaflet.js",
        "moment.js", "day.js", "highlight.js", "prism.js", "pdf.js", "tone.js", "anime.js",
        "gsap.js", "echarts.js", "plotly.js", "matter.js", "cannon.js", "rapier.js", "ammo.js",
        "tween.js", "marked.js", "handlebars.js", "electron.js", "fastify.js", "koa.js",
        "hapi.js", "deno.js", "bun.js", "vite.js", "rollup.js", "esbuild.js", "popper.js",
        "tippy.js", "jquery.js", "tensorflow.js", "codemirror.js", "monaco.js", "discord.js",
        "discord.py", "webgl.js", "webgpu.js", "typescript.js", "javascript.js", "ejs.js",
        "pug.js", "lodash.js", "axios.js", "rxjs.js", "zustand.js", "redux.js", "tailwind.js",
        "remix.js", "gatsby.js", "strapi.js", "prisma.js", "drizzle.js", "sequelize.js",
        "mongoose.js", "typeorm.js", "cypress.js", "playwright.js", "jest.js", "vitest.js",
        "mocha.js", "storybook.js",
    }
)

_BUILTIN_OR_EXTERNAL_SYMBOLS: frozenset[str] = frozenset(
    {
        "print", "len", "str", "int", "float", "bool", "dict", "list", "set", "tuple",
        "open", "close", "read", "write", "connect", "execute", "executemany", "executescript",
        "commit", "rollback", "fetchone", "fetchall", "loads", "dumps", "load", "dump",
        "run", "main", "setup", "init", "get", "post", "put", "delete", "patch", "fetch",
        "parse", "format", "join", "split", "strip", "replace", "match", "search", "compile",
        "sub", "sleep", "resolve", "exists", "is_file", "is_dir", "mkdir", "unlink",
        "read_text", "write_text", "read_bytes", "write_bytes", "compare_digest", "get_encoding",
        "encode", "decode", "hexdigest", "append", "extend", "update", "items", "keys", "values",
        "pop", "copy", "clear", "sort", "sorted", "enumerate", "range", "isinstance", "getattr",
        "setattr", "hasattr", "super", "type", "repr", "hash", "abs", "min", "max", "sum",
        "round", "all", "any", "zip", "map", "filter", "next", "iter", "staticmethod",
        "classmethod", "property", "dataclass", "contextmanager", "lru_cache", "wraps", "partial",
        "approx", "setenv", "delenv", "raises", "fixture", "parametrize",
        "Path", "Thread", "Lock", "Event", "Queue", "Logger", "FastMCP", "CORSMiddleware",
        "HTTPException", "BaseModel", "Field", "Depends", "Session", "Engine", "AsyncClient",
        "Client", "TestClient", "Request", "Response", "JSONResponse",
        "OperationalError", "ValueError", "TypeError", "KeyError", "RuntimeError",
        "FileNotFoundError", "OSError", "ImportError", "ModuleNotFoundError",
        "AttributeError", "AssertionError", "SyntaxError", "TimeoutError", "Exception",
    }
)

_RE_FILE_REF = re.compile(
    r"(?<![A-Za-z0-9_.\-/:\\])([A-Za-z0-9_.\-/\\]+?\.(?:py|js|mjs|cjs|jsx|ts|tsx|go|rs|java))(?![A-Za-z0-9_\-])"
)
_RE_BACKTICK_CALL = re.compile(r"`([A-Za-z_][A-Za-z0-9_]{2,})\(\)`")
_RE_QUALIFIED_CALL = re.compile(r"`([A-Z][A-Za-z0-9_]+)\.([a-z_][A-Za-z0-9_]{2,})\(\)`")
# Hanya tangkap simbol kode yang tidak ambigu (hindari kata prosa seperti "fungsi tersebut" / "function must")
_RE_EXPLICIT_DEF = re.compile(r"\bdef\s+`?([a-z_][a-z0-9_]{2,})(?:\(\))?`?")
_RE_EXPLICIT_FUNC = re.compile(
    r"\b(?:fungsi|function|method)\s+"
    r"(?:`([a-z_][a-z0-9_]{2,})(?:\(\))?`|([a-z_][a-z0-9_]{2,})\(\)|([a-z_][a-z0-9]*_[a-z0-9_]{2,})\b)"
)
_RE_EXPLICIT_CLASS = re.compile(
    r"\b(?:kelas|class)\s+(?:`([A-Z][A-Za-z0-9_]{2,})`|([A-Z][a-z0-9]+[A-Z][A-Za-z0-9_]*)\b)"
)
_RE_BARE_SNAKE_CALL = re.compile(r"(?<![.\w])([a-z_][a-z0-9]*_[a-z0-9_]{2,})\(\)")

_RE_NON_PY_SYMBOLS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?(?:class|interface|type)\s+([A-Za-z_$][\w$]*)"),
    re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)"),
    re.compile(r"^\s*(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?="),
    re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)"),
    re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|struct|enum|trait)\s+([A-Za-z_]\w*)"),
)

_DRIFT_PREFIX = "[AST_DRIFT]"
_MOVED_PREFIX = "[AST_MOVED]"
_RE_OLD_AST_NOTE = re.compile(r"(?:\s*\|\s*)?\[AST_(?:DRIFT|MOVED)\][^\n]*")


@dataclass
class CodeSnapshot:
    """Peta ringkas file & simbol aktual pada workspace."""

    source: str
    files: set[str] = field(default_factory=set)
    files_lower: dict[str, str] = field(default_factory=dict)
    by_basename: dict[str, list[str]] = field(default_factory=dict)
    symbols_global: set[str] = field(default_factory=set)
    symbols_by_file: dict[str, set[str]] = field(default_factory=dict)
    partial_scan: bool = False


def _strip_dot_slash(path_str: str) -> str:
    norm = str(path_str or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _tambah_file_ke_snapshot(snap: CodeSnapshot, rel_path: str) -> None:
    norm = _strip_dot_slash(rel_path)
    if not norm:
        return
    snap.files.add(norm)
    low = norm.lower()
    snap.files_lower[low] = norm
    base = Path(norm).name.lower()
    bucket = snap.by_basename.setdefault(base, [])
    if norm not in bucket:
        bucket.append(norm)
    snap.symbols_by_file.setdefault(norm, set())


def _tambah_simbol_ke_snapshot(snap: CodeSnapshot, rel_path: str, name: str) -> None:
    clean = str(name or "").strip()
    if not clean:
        return
    norm = _strip_dot_slash(rel_path)
    snap.symbols_global.add(clean)
    fset = snap.symbols_by_file.setdefault(norm, set())
    fset.add(clean)
    if "." in clean:
        short = clean.split(".")[-1]
        snap.symbols_global.add(short)
        fset.add(short)


def _coba_baca_sidecar_ast(workspace: Path, refresh: bool = True) -> CodeSnapshot | None:
    """Membaca indeks AST dari `.karjimut/workspace_index.db` (strict read-only) bila tersedia."""
    sidecar_dir = workspace / ".karjimut"
    sidecar_db = sidecar_dir / "workspace_index.db"
    if sidecar_dir.is_symlink() or sidecar_db.is_symlink() or not sidecar_db.is_file():
        return None
    try:
        if not sidecar_db.resolve().is_relative_to(workspace.resolve()):
            return None
    except OSError:
        return None

    # Refresh inkremental cepat (~30-140ms) bila Context Shield tersedia (prioritas bundled `.context_shield`).
    # Bila refresh=True namun gagal/tidak tersedia, kembalikan None agar jatuh aman ke STDLIB_AST terbaru (tidak baca cache basi).
    if refresh:
        refreshed = False
        try:
            from .context_shield.indexer import build_index

            build_index(workspace, db_path=str(sidecar_db), mine_git=False)
            refreshed = True
        except Exception as exc_local:
            logger.debug("Refresh bundled context_shield dilewati: %s", exc_local)
        if not refreshed:
            try:
                _parents = Path(__file__).resolve().parents
                repo_root = _parents[2] if len(_parents) > 2 else _parents[-1]
                if (repo_root / "addons" / "context_shield").is_dir():
                    root_str = str(repo_root)
                    if root_str not in sys.path:
                        sys.path.insert(0, root_str)
                    from addons.context_shield.indexer import build_index as addon_build_index

                    addon_build_index(workspace, db_path=str(sidecar_db), mine_git=False)
                    refreshed = True
            except Exception as exc:
                logger.debug("Refresh inkremental Context Shield dilewati: %s", exc)
        if not refreshed:
            return None

    try:
        uri = f"{sidecar_db.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON;")
            file_rows = conn.execute("SELECT rel_path FROM files").fetchall()
            if not file_rows:
                return None
            snap = CodeSnapshot(source="SIDECAR_AST")
            for r in file_rows:
                _tambah_file_ke_snapshot(snap, str(r["rel_path"]))
            sym_rows = conn.execute("SELECT rel_path, name FROM symbols").fetchall()
            for r in sym_rows:
                _tambah_simbol_ke_snapshot(snap, str(r["rel_path"]), str(r["name"]))
            return snap
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.debug("Gagal membaca sidecar AST (%s), fallback ke stdlib AST: %s", sidecar_db, exc)
        return None


def _pindai_workspace_stdlib_ast(workspace: Path) -> CodeSnapshot:
    """Pemindai AST stdlib mandiri (tanpa dependensi eksternal) untuk workspace lokal."""
    snap = CodeSnapshot(source="STDLIB_AST")
    root = workspace.resolve()
    scanned = 0

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d.lower() not in _SKIP_DIRS
            and not d.lower().startswith(("doc-", "docs-"))
            and not (d.startswith(".") and d not in (".", ".."))
        )
        base = Path(dirpath)
        for fname in sorted(filenames):
            ext = Path(fname).suffix.lower()
            if ext not in CODE_EXTS:
                continue
            full = base / fname
            try:
                if full.is_symlink() or full.stat().st_size > _MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            rel = full.relative_to(root).as_posix()
            _tambah_file_ke_snapshot(snap, rel)
            scanned += 1

            try:
                src = full.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue

            if ext == ".py":
                try:
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", SyntaxWarning)
                        tree = ast.parse(src, filename=rel)
                except SyntaxError:
                    continue
                for node in tree.body:
                    if isinstance(node, ast.ClassDef):
                        _tambah_simbol_ke_snapshot(snap, rel, node.name)
                        for child in node.body:
                            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                                _tambah_simbol_ke_snapshot(snap, rel, f"{node.name}.{child.name}")
                    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        _tambah_simbol_ke_snapshot(snap, rel, node.name)
                    elif isinstance(node, ast.Assign):
                        for t in node.targets:
                            if isinstance(t, ast.Name) and len(t.id) >= 2:
                                _tambah_simbol_ke_snapshot(snap, rel, t.id)
                    elif isinstance(node, ast.AnnAssign):
                        if isinstance(node.target, ast.Name) and len(node.target.id) >= 2:
                            _tambah_simbol_ke_snapshot(snap, rel, node.target.id)
            else:
                for line in src.splitlines():
                    for pat in _RE_NON_PY_SYMBOLS:
                        m = pat.match(line)
                        if m:
                            _tambah_simbol_ke_snapshot(snap, rel, m.group(1))
                            break

            if scanned >= _MAX_SCAN_FILES:
                snap.partial_scan = True
                return snap

    return snap


def kumpulkan_peta_kode_workspace(workspace: Path, *, refresh_sidecar: bool = True) -> CodeSnapshot | None:
    """Mengumpulkan peta file & simbol kode aktual (prioritas sidecar AST -> fallback stdlib AST)."""
    if not _path_workspace_diizinkan(workspace):
        return None
    snap = _coba_baca_sidecar_ast(workspace, refresh=refresh_sidecar)
    if snap is not None and len(snap.files) >= 2:
        return snap
    snap_std = _pindai_workspace_stdlib_ast(workspace)
    if len(snap_std.files) < 2:
        return None
    return snap_std


def ekstrak_referensi_kode(teks: str) -> tuple[list[str], list[str]]:
    """Mengekstrak `(file_refs, symbol_refs)` yang eksplisit & bebas false-positive dari teks memori."""
    raw = str(teks or "")
    if not raw.strip():
        return [], []

    file_refs: list[str] = []
    for m in _RE_FILE_REF.finditer(raw):
        cand_raw = m.group(1).replace("\\", "/").strip()
        if not cand_raw or "://" in cand_raw or cand_raw.startswith("/") or ".." in cand_raw.split("/"):
            continue
        cand = cand_raw
        while cand.startswith("./"):
            cand = cand[2:]
        if not cand or cand.startswith(".") or ".." in cand:
            continue
        p_cand = Path(cand)
        if p_cand.suffix.lower() not in CODE_EXTS or not re.search(r"[A-Za-z0-9]", p_cand.stem):
            continue
        base_low = p_cand.name.lower()
        if base_low in _PLACEHOLDER_FILES:
            continue
        if "/" not in cand and (base_low in _GENERIC_BARE_FILES or base_low in _TECH_NAMES_NOT_FILES):
            continue
        if cand not in file_refs:
            file_refs.append(cand)

    sym_refs: list[str] = []

    def _add_sym(name: str) -> None:
        s = name.strip()
        if not s or len(s) < 3:
            return
        short = s.split(".")[-1]
        if s in _BUILTIN_OR_EXTERNAL_SYMBOLS or short in _BUILTIN_OR_EXTERNAL_SYMBOLS:
            return
        if short.lower() in _BUILTIN_OR_EXTERNAL_SYMBOLS:
            return
        if s not in sym_refs:
            sym_refs.append(s)

    for m in _RE_QUALIFIED_CALL.finditer(raw):
        _add_sym(f"{m.group(1)}.{m.group(2)}")
    for m in _RE_BACKTICK_CALL.finditer(raw):
        _add_sym(m.group(1))
    for m in _RE_EXPLICIT_DEF.finditer(raw):
        _add_sym(m.group(1))
    for m in _RE_EXPLICIT_FUNC.finditer(raw):
        _add_sym(m.group(1) or m.group(2) or m.group(3) or "")
    for m in _RE_EXPLICIT_CLASS.finditer(raw):
        _add_sym(m.group(1) or m.group(2) or "")
    for m in _RE_BARE_SNAKE_CALL.finditer(raw):
        _add_sym(m.group(1))

    return file_refs, sym_refs


def _ekstrak_semua_nama_python_file(full_path: Path) -> set[str]:
    """Verifikasi sekunder cepat (<0.5ms) untuk seluruh nama yang didefinisikan/diimpor pada file Python."""
    names: set[str] = set()
    try:
        src = full_path.read_text(encoding="utf-8", errors="replace")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(src, filename=str(full_path))
    except (OSError, SyntaxError):
        return names
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    names.add(t.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                names.add(a.asname or a.name)
        elif isinstance(node, ast.Import):
            for a in node.names:
                names.add(a.asname or a.name.split(".")[0])
    return names


def evaluasi_drift_teks(
    teks: str,
    snap: CodeSnapshot,
    *,
    workspace: Path | None = None,
) -> dict[str, list[str]]:
    """Memvalidasi referensi file & simbol dalam teks memori terhadap `CodeSnapshot` aktual.

    Aturan ketat anti-false-positive:
      - `missing_files`: file kode proyek yang disebut secara eksplisit namun tidak ada lagi di repo.
      - `moved_files`: file yang path direktori lamanya tidak ada, tetapi basename-nya ditemukan di folder lain.
      - `missing_symbols`: simbol yang disebut BERSAMA file kode lokal yang cocok (`matched_files`)
        namun simbol tersebut tidak lagi ditemukan di file maupun di seluruh indeks simbol repo.
    """
    file_refs, sym_refs = ekstrak_referensi_kode(teks)
    matched_files: set[str] = set()
    missing_files: list[str] = []
    moved_files: list[str] = []

    for fref in file_refs:
        low = fref.lower()
        if low in snap.files_lower:
            matched_files.add(snap.files_lower[low])
            continue

        suffix_matches = [
            rel for rel_low, rel in snap.files_lower.items() if f"/{rel_low}".endswith(f"/{low}")
        ]
        if suffix_matches:
            matched_files.update(suffix_matches)
            continue

        base_matches = snap.by_basename.get(Path(low).name, [])
        if base_matches:
            if "/" in fref:
                moved_files.append(f"{fref} -> {base_matches[0]}")
            matched_files.update(base_matches)
            continue

        missing_files.append(fref)

    missing_symbols: list[str] = []
    # Validasi simbol hanya bila memori menarget file kode nyata di workspace (mencegah false positive nama library)
    if matched_files and sym_refs:
        local_syms: set[str] = set()
        for mf in matched_files:
            local_syms.update(snap.symbols_by_file.get(mf, set()))
        unresolved: list[str] = []
        for sym in sym_refs:
            short = sym.split(".")[-1]
            if (
                sym in local_syms
                or short in local_syms
                or sym in snap.symbols_global
                or short in snap.symbols_global
            ):
                continue
            unresolved.append(sym)
        # Verifikasi sekunder langsung ke AST file cocok (menangkap alias modul/nested def/re-export saat pakai SIDECAR_AST)
        if unresolved and workspace is not None:
            ws_root = workspace.resolve()
            deep_syms: set[str] = set()
            for mf in matched_files:
                if mf.endswith(".py"):
                    fp = ws_root / mf
                    if fp.is_file():
                        deep_syms.update(_ekstrak_semua_nama_python_file(fp))
            for sym in unresolved:
                short = sym.split(".")[-1]
                if sym not in deep_syms and short not in deep_syms:
                    missing_symbols.append(sym)
        else:
            missing_symbols.extend(unresolved)

    return {
        "matched_files": sorted(matched_files),
        "missing_files": missing_files,
        "moved_files": moved_files,
        "missing_symbols": missing_symbols,
    }


def _resolusi_workspace_proyek(
    conn: sqlite3.Connection,
    kode: str,
    path_workspace: str | None = None,
) -> Path | None:
    ws_raw = path_workspace
    if not ws_raw:
        try:
            row = conn.execute(
                "SELECT path_workspace FROM peta_workspace WHERE kode_proyek = ? ORDER BY waktu_dibuat DESC LIMIT 1",
                (kode,),
            ).fetchone()
            if row:
                ws_raw = str(row["path_workspace"])
        except sqlite3.Error:
            ws_raw = None
    if not ws_raw or not str(ws_raw).strip():
        return None
    ws = Path(str(ws_raw).strip())
    return ws if _path_workspace_diizinkan(ws) else None


def _bersihkan_catatan_ast(catatan: str) -> str:
    return _RE_OLD_AST_NOTE.sub("", str(catatan or "")).strip(" |\t\r\n")


def _gabung_catatan_ast(catatan_lama: str, penanda_baru: str, max_len: int = 400) -> str:
    """Menggabungkan catatan manual dengan penanda AST sambil menjamin penanda tidak pernah terpotong."""
    dasar = _bersihkan_catatan_ast(catatan_lama)
    marker = str(penanda_baru or "").strip()[:max_len]
    if not marker:
        return dasar[:max_len]
    if not dasar:
        return marker
    sisa_dasar = max_len - len(marker) - 3  # 3 char untuk " | "
    if sisa_dasar <= 0:
        return marker
    if len(dasar) > sisa_dasar:
        dasar = dasar[: max(1, sisa_dasar - 1)].rstrip(" |") + "…"
    return f"{dasar} | {marker}"


def audit_drift_memori(
    conn: sqlite3.Connection,
    kode_proyek: str,
    path_workspace: str | None = None,
    *,
    refresh_sidecar: bool = True,
) -> dict[str, Any]:
    """Menjalankan audit Self-Healing Memory (memori vs AST kode nyata) secara non-destruktif.

    Dipanggil otomatis di luar transaksi `BEGIN IMMEDIATE` pada akhir Sleep Cycle, atau on-demand.
    """
    kode = normalisasi_kode_proyek(kode_proyek)
    ws = _resolusi_workspace_proyek(conn, kode, path_workspace)
    if ws is None:
        return {
            "status": "SKIPPED",
            "reason": "workspace lokal tidak terdaftar atau tidak tersedia di disk",
            "sumber_indeks": "",
            "files_scanned": 0,
            "solusi_diperiksa": 0,
            "solusi_drift": 0,
            "solusi_pulih": 0,
            "solusi_pindah": 0,
            "ktp_drift": 0,
            "detail_solusi": [],
            "detail_ktp": [],
        }

    # Pemindaian AST dilakukan SEPENUHNYA DI LUAR transaksi BEGIN IMMEDIATE
    snap = kumpulkan_peta_kode_workspace(ws, refresh_sidecar=refresh_sidecar)
    if snap is None:
        return {
            "status": "SKIPPED",
            "reason": "workspace memiliki < 2 file kode terindeks",
            "sumber_indeks": "",
            "files_scanned": 0,
            "solusi_diperiksa": 0,
            "solusi_drift": 0,
            "solusi_pulih": 0,
            "solusi_pindah": 0,
            "ktp_drift": 0,
            "detail_solusi": [],
            "detail_ktp": [],
        }

    caps_sh = laci_capabilities(conn)
    et_sel_sh = (
        "COALESCE(entry_type, 'SOLUTION') AS entry_type,"
        if caps_sh["has_entry_type"]
        else "'SOLUTION' AS entry_type,"
    )
    solusi_rows = conn.execute(
        f"""
        SELECT id, tag_masalah, solusi_paten,
               COALESCE(confidence, 0.7) AS confidence,
               COALESCE(miss_count, 0) AS miss_count,
               COALESCE(is_stale, 0) AS is_stale,
               {et_sel_sh}
               COALESCE(catatan_evaluasi, '') AS catatan_evaluasi
        FROM laci_arsip
        WHERE kode_proyek = ?
          AND (COALESCE(is_stale, 0) = 0 OR COALESCE(catatan_evaluasi, '') LIKE '%[AST_DRIFT]%')
        ORDER BY id ASC
        """,
        (kode,),
    ).fetchall()

    ktp_row = conn.execute(
        "SELECT ringkasan_inti FROM ktp_proyek WHERE kode_proyek = ?",
        (kode,),
    ).fetchone()

    updates_solusi: list[tuple[float, int, str, int]] = []
    detail_solusi: list[dict[str, Any]] = []
    solusi_drift = 0
    solusi_pulih = 0
    solusi_pindah = 0

    for row in solusi_rows:
        sid = int(row["id"])
        teks_gab = f"{row['tag_masalah']} {row['solusi_paten']}"
        ev = evaluasi_drift_teks(teks_gab, snap, workspace=ws)
        missing = ev["missing_files"] + [f"{s}()" for s in ev["missing_symbols"]]
        if snap.partial_scan and ev["missing_files"]:
            # Jangan menghukum solusi sebagai drift saat pemindaian berhenti di batas _MAX_SCAN_FILES
            missing = [f"{s}()" for s in ev["missing_symbols"]]
        moved = ev["moved_files"]

        conf_lama = float(row["confidence"])
        stale_lama = int(row["is_stale"])
        miss_lama = int(row["miss_count"])
        catatan_lama = str(row["catatan_evaluasi"] or "")
        sudah_drift = _DRIFT_PREFIX in catatan_lama

        if missing:
            solusi_drift += 1
            ringkas_missing = ", ".join(missing[:4])
            marker = f"{_DRIFT_PREFIX} Referensi tidak ditemukan di kode: {ringkas_missing}. Verifikasi ulang sebelum dipakai."
            catatan_baru = _gabung_catatan_ast(catatan_lama, marker, max_len=400)
            is_decision = normalisasi_entry_type(row["entry_type"]) == ENTRY_TYPE_DECISION
            # Idempoten: penalti confidence hanya untuk SOLUTION saat drift pertama; DECISION non-penalti
            if sudah_drift or is_decision:
                conf_baru = conf_lama
                stale_baru = stale_lama
            else:
                conf_baru = max(0.25, round(conf_lama * 0.65, 2))
                stale_baru = 1 if conf_baru < 0.35 else stale_lama

            if (conf_baru != conf_lama) or (stale_baru != stale_lama) or (catatan_baru != catatan_lama):
                updates_solusi.append((conf_baru, stale_baru, catatan_baru, sid))
            detail_solusi.append(
                {
                    "id": sid,
                    "status": "DRIFT",
                    "missing": missing[:6],
                    "confidence_before": conf_lama,
                    "confidence_after": conf_baru,
                    "is_stale": stale_baru,
                }
            )
        elif moved:
            solusi_pindah += 1
            marker = f"{_MOVED_PREFIX} Lokasi file berpindah: {', '.join(moved[:3])}."
            catatan_baru = _gabung_catatan_ast(catatan_lama, marker, max_len=400)
            if catatan_baru != catatan_lama:
                updates_solusi.append((conf_lama, stale_lama, catatan_baru, sid))
            detail_solusi.append({"id": sid, "status": "MOVED", "moved": moved[:3]})
        elif sudah_drift or (_MOVED_PREFIX in catatan_lama):
            # Self-recovery: file/simbol muncul kembali (mis. setelah pindah branch).
            # Jangan menghidupkan lagi solusi yang telah ditandai SUPERSEDED di relasi_solusi.
            solusi_pulih += 1
            catatan_baru = _bersihkan_catatan_ast(catatan_lama)[:400]
            pernah_superseded = False
            try:
                sup_row = conn.execute(
                    "SELECT 1 FROM relasi_solusi WHERE target_id = ? AND relasi = 'SUPERSEDED' LIMIT 1",
                    (sid,),
                ).fetchone()
                pernah_superseded = sup_row is not None
            except sqlite3.Error:
                pernah_superseded = False
            if sudah_drift and miss_lama == 0 and not pernah_superseded:
                conf_baru = max(conf_lama, 0.55)
                stale_baru = 0
            else:
                conf_baru = conf_lama
                stale_baru = stale_lama
            updates_solusi.append((conf_baru, stale_baru, catatan_baru, sid))
            detail_solusi.append(
                {
                    "id": sid,
                    "status": "RECOVERED",
                    "confidence_before": conf_lama,
                    "confidence_after": conf_baru,
                }
            )

    detail_ktp: list[str] = []
    ktp_drift_ringkas = ""
    if ktp_row is not None and str(ktp_row["ringkasan_inti"] or "").strip():
        ktp_str = str(ktp_row["ringkasan_inti"])
        ev_ktp = evaluasi_drift_teks(ktp_str, snap, workspace=ws)
        # Hormati snap.partial_scan (>600 file tanpa sidecar) agar tidak memicu false-positive missing file
        ktp_missing_files = [] if snap.partial_scan else ev_ktp["missing_files"]
        ktp_missing_syms = [] if snap.partial_scan else ev_ktp["missing_symbols"]
        ktp_missing = ktp_missing_files + [f"{s}()" for s in ktp_missing_syms]
        bagian_ringkas: list[str] = []
        if ktp_missing:
            detail_ktp = ktp_missing[:6]
            bagian_ringkas.append(
                f"KTP menyebut referensi tidak ditemukan di kode aktual ({', '.join(ktp_missing[:4])}); "
                f"verifikasi file aktif sebelum mengandalkan aturan terkait."
            )
        konflik_ktp = deteksi_konflik_polaritas(urai_ktp(ktp_str, kode)["aturan"])
        if konflik_ktp:
            bagian_ringkas.append(format_ringkas_konflik_polaritas(konflik_ktp))
        ktp_drift_ringkas = " ".join(bagian_ringkas)

    with transaksi(conn):
        for conf_baru, stale_baru, catatan_baru, sid in updates_solusi:
            conn.execute(
                """
                UPDATE laci_arsip
                SET confidence = ?, is_stale = ?, catatan_evaluasi = NULLIF(?, '')
                WHERE id = ?
                """,
                (conf_baru, stale_baru, catatan_baru, sid),
            )
        ada_tabel_audit = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_drift_memori'"
        ).fetchone()
        if ada_tabel_audit:
            conn.execute(
                """
                INSERT OR REPLACE INTO audit_drift_memori
                    (kode_proyek, ktp_drift_ringkas, jumlah_solusi_drift, jumlah_ktp_drift, sumber_indeks, waktu_audit)
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (kode, ktp_drift_ringkas, solusi_drift, len(detail_ktp), snap.source),
            )

    if solusi_drift > 0 or detail_ktp:
        logger.info(
            "[%s] Self-Healing AST (%s, %d file): %d solusi drift, %d KTP drift, %d pulih.",
            kode,
            snap.source,
            len(snap.files),
            solusi_drift,
            len(detail_ktp),
            solusi_pulih,
        )

    return {
        "status": "COMPLETED",
        "sumber_indeks": snap.source,
        "files_scanned": len(snap.files),
        "solusi_diperiksa": len(solusi_rows),
        "solusi_drift": solusi_drift,
        "solusi_pulih": solusi_pulih,
        "solusi_pindah": solusi_pindah,
        "ktp_drift": len(detail_ktp),
        "ktp_drift_ringkas": ktp_drift_ringkas,
        "detail_solusi": detail_solusi,
        "detail_ktp": detail_ktp,
    }
