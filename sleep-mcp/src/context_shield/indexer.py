"""Indexer inkremental 0-LLM: AST Python + Regex Multi-Bahasa + Re-Export Hub + PageRank + Git Co-Change.

v0.2.0:
  - Ekstraksi konstanta publik tingkat modul (`kind='const'`) & dekorator kritis (`@mcp.tool`, `@dataclass`, dll.).
  - Pelestarian signature penuh (hingga 220 char) agar default parameter & return type tidak terpotong.
  - Deteksi `reexports` (via `__all__`, `__init__.py`, & pemanggil hilir) untuk *Transitive Blast Radius*.
  - Perhitungan sentralitas graf modul berbasis *PageRank* (gaya Aider) dalam stdlib Python murni (<2 ms).
"""

from __future__ import annotations

import ast
import hashlib
import math
import os
import re
import sqlite3
import subprocess
import time
import warnings
from collections import defaultdict
from pathlib import Path
from typing import Any

from .store import get_sidecar_db_path, sidecar_conn, transaksi

SKIP_DIRS: frozenset[str] = frozenset(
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

LANG_BY_EXT: dict[str, str] = {
    ".py": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
}

MAX_FILE_BYTES = 512 * 1024  # Lewati bundle / file biner / generated besar
MAX_FILES_PER_COMMIT = 25    # Lewati bulk commit (inisialisasi/reformat massal)
INDEX_SCHEMA_VERSION = "2"   # Auto-refresh simbol saat skema indeks naik versi

_REGEX_SYMBOL_PATTERNS: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    "javascript": (
        ("class", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?class\s+([A-Za-z_$][\w$]*)")),
        ("function", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*(\([^)]*\))?")),
        ("function", re.compile(r"^\s*(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?(\([^)]*\))\s*=>")),
        ("const", re.compile(r"^\s*export\s+const\s+([A-Z][A-Z0-9_]{1,})\s*=")),
    ),
    "typescript": (
        ("class", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)")),
        ("interface", re.compile(r"^\s*(?:export\s+)?(?:interface|type)\s+([A-Za-z_$][\w$]*)")),
        ("function", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*(\([^)]*\))?")),
        ("function", re.compile(r"^\s*(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?(\([^)]*\))\s*=>")),
        ("const", re.compile(r"^\s*export\s+const\s+([A-Z][A-Z0-9_]{1,})\b")),
    ),
    "go": (
        ("struct", re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b")),
        ("function", re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*(\([^)]*\))?")),
    ),
    "rust": (
        ("struct", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)")),
        ("function", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)\s*(\([^)]*\))?")),
    ),
    "java": (
        ("class", re.compile(r"^\s*(?:public|private|protected)?\s*(?:abstract\s+|final\s+)?(?:class|interface|enum)\s+([A-Za-z_]\w*)")),
        ("method", re.compile(r"^\s*(?:public|private|protected)\s+(?:static\s+)?[\w<>\[\]]+\s+([A-Za-z_]\w*)\s*(\([^)]*\))")),
    ),
}

_RE_JS_IMPORT = re.compile(r"""^\s*(?:import|export)\s+.*?\s+from\s+['"]([^'"]+)['"]""")


def _sha1_text(teks: str) -> str:
    return hashlib.sha1(teks.encode("utf-8", errors="replace")).hexdigest()


def _should_skip_dir(name: str) -> bool:
    low = name.lower()
    if low in SKIP_DIRS or low.startswith(("doc-", "docs-")):
        return True
    if name.startswith(".") and name not in (".", ".."):
        return True
    return False


def iter_workspace_files(workspace: Path) -> list[tuple[str, Path, str]]:
    """Memindai file kode yang didukung di workspace tanpa menyentuh folder yang diabaikan."""
    root = workspace.resolve()
    hasil: list[tuple[str, Path, str]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not _should_skip_dir(d))
        base = Path(dirpath)
        for fname in sorted(filenames):
            ext = Path(fname).suffix.lower()
            lang = LANG_BY_EXT.get(ext)
            if not lang:
                continue
            full = base / fname
            try:
                if full.is_symlink() or full.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            rel = full.relative_to(root).as_posix()
            hasil.append((rel, full, lang))
    return hasil


def _format_decorators(dec_list: list[ast.expr]) -> str:
    """Merangkum dekorator Python kritis (`@mcp.tool`, `@dataclass(frozen=True)`, `@contextmanager`, dll.)."""
    if not dec_list:
        return ""
    hasil: list[str] = []
    for d in dec_list[:4]:
        try:
            raw = ast.unparse(d).strip()
        except Exception:
            continue
        # Ringkas argumen dekorator yang terlalu panjang (mis. description panjang di @mcp.tool)
        if "(" in raw and len(raw) > 36:
            head = raw.split("(", 1)[0]
            if "frozen=True" in raw:
                raw = f"{head}(frozen=True)"
            else:
                raw = f"{head}(...)"
        hasil.append(f"@{raw}")
    return ", ".join(hasil)[:120]


def _format_py_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Menyusun signature Python utuh (hingga 220 char agar default & return type tidak terpotong)."""
    prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
    try:
        args_str = ast.unparse(node.args)
    except Exception:
        args_str = ", ".join(a.arg for a in node.args.args)
    ret = ""
    if node.returns is not None:
        try:
            ret = f" -> {ast.unparse(node.returns)}"
        except Exception:
            ret = ""
    sig = f"{prefix}{node.name}({args_str}){ret}"
    return sig if len(sig) <= 220 else (sig[:217] + "...")


def _first_doc_line(node: ast.AST) -> str:
    doc = ast.get_docstring(node, clean=True) or ""
    if not doc:
        return ""
    first = next((ln.strip() for ln in doc.splitlines() if ln.strip()), "")
    return first[:110]


def _format_const_preview(name: str, ann: ast.expr | None, val: ast.expr | None) -> str:
    """Menyusun ringkasan padat konstanta publik tingkat modul."""
    ann_part = ""
    if ann is not None:
        try:
            ann_str = ast.unparse(ann).strip()
            if len(ann_str) <= 32:
                ann_part = f": {ann_str}"
        except Exception:
            pass
    val_part = ""
    if val is not None:
        if isinstance(val, ast.Constant):
            rep = repr(val.value)
            val_part = f" = {rep[:40]}{'...' if len(rep) > 40 else ''}"
        elif isinstance(val, (ast.Tuple, ast.List, ast.Set)):
            val_part = f" = ({len(val.elts)} items)"
        elif isinstance(val, ast.Dict):
            val_part = f" = {{{len(val.keys)} keys}}"
    return f"{name}{ann_part}{val_part}"[:100]


def _extract_dunder_all(node: ast.AST) -> list[str]:
    """Mengekstrak daftar nama simbol eksplisit dari `__all__ = [...]` / `(...)`."""
    if isinstance(node, ast.Assign):
        if any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
            if isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
                return [
                    str(el.value)
                    for el in node.value.elts
                    if isinstance(el, ast.Constant) and isinstance(el.value, str)
                ]
    elif isinstance(node, ast.AnnAssign):
        if isinstance(node.target, ast.Name) and node.target.id == "__all__":
            if isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
                return [
                    str(el.value)
                    for el in node.value.elts
                    if isinstance(el, ast.Constant) and isinstance(el.value, str)
                ]
    return []


def parse_python_file(rel_path: str, source: str) -> dict[str, Any]:
    """Ekstraksi simbol, konstanta publik, dekorator, `__all__`, impor, dan call sites via `ast`."""
    lines = source.splitlines()
    symbols: list[dict[str, Any]] = []
    raw_imports: list[tuple[str, int, str, int]] = []  # (module, level, imported_name, line_no)
    call_sites: list[tuple[str, int]] = []             # (called_name, line_no)
    dunder_all: list[str] = []

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source, filename=rel_path)
    except SyntaxError:
        return {
            "symbols": [],
            "raw_imports": [],
            "call_sites": [],
            "dunder_all": [],
            "line_count": len(lines),
        }

    def _slice_hash(start: int, end: int) -> str:
        chunk = "\n".join(lines[max(0, start - 1) : max(start, end)])
        return _sha1_text(chunk)[:16]

    seen_consts: set[str] = set()
    for node in tree.body:
        all_items = _extract_dunder_all(node)
        if all_items:
            dunder_all.extend(x for x in all_items if x not in dunder_all)
            continue

        if isinstance(node, ast.ClassDef):
            end = int(getattr(node, "end_lineno", node.lineno) or node.lineno)
            bases = []
            for b in node.bases[:4]:
                try:
                    bases.append(ast.unparse(b))
                except Exception:
                    pass
            sig = f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}"
            symbols.append(
                {
                    "name": node.name,
                    "kind": "class",
                    "parent": "",
                    "start_line": int(node.lineno),
                    "end_line": end,
                    "signature": sig[:160],
                    "doc_summary": _first_doc_line(node),
                    "body_hash": _slice_hash(int(node.lineno), end),
                    "decorators": _format_decorators(node.decorator_list),
                }
            )
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    cend = int(getattr(child, "end_lineno", child.lineno) or child.lineno)
                    symbols.append(
                        {
                            "name": f"{node.name}.{child.name}",
                            "kind": "method",
                            "parent": node.name,
                            "start_line": int(child.lineno),
                            "end_line": cend,
                            "signature": _format_py_signature(child),
                            "doc_summary": _first_doc_line(child),
                            "body_hash": _slice_hash(int(child.lineno), cend),
                            "decorators": _format_decorators(child.decorator_list),
                        }
                    )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end = int(getattr(node, "end_lineno", node.lineno) or node.lineno)
            symbols.append(
                {
                    "name": node.name,
                    "kind": "function",
                    "parent": "",
                    "start_line": int(node.lineno),
                    "end_line": end,
                    "signature": _format_py_signature(node),
                    "doc_summary": _first_doc_line(node),
                    "body_hash": _slice_hash(int(node.lineno), end),
                    "decorators": _format_decorators(node.decorator_list),
                }
            )
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if (
                    isinstance(t, ast.Name)
                    and not t.id.startswith("_")
                    and t.id.isupper()
                    and len(t.id) >= 2
                    and t.id not in seen_consts
                ):
                    seen_consts.add(t.id)
                    end = int(getattr(node, "end_lineno", node.lineno) or node.lineno)
                    symbols.append(
                        {
                            "name": t.id,
                            "kind": "const",
                            "parent": "",
                            "start_line": int(node.lineno),
                            "end_line": end,
                            "signature": _format_const_preview(t.id, None, node.value),
                            "doc_summary": "",
                            "body_hash": _slice_hash(int(node.lineno), end),
                            "decorators": "",
                        }
                    )
        elif isinstance(node, ast.AnnAssign):
            if (
                isinstance(node.target, ast.Name)
                and not node.target.id.startswith("_")
                and node.target.id.isupper()
                and len(node.target.id) >= 2
                and node.target.id not in seen_consts
            ):
                cname = node.target.id
                seen_consts.add(cname)
                end = int(getattr(node, "end_lineno", node.lineno) or node.lineno)
                symbols.append(
                    {
                        "name": cname,
                        "kind": "const",
                        "parent": "",
                        "start_line": int(node.lineno),
                        "end_line": end,
                        "signature": _format_const_preview(cname, node.annotation, node.value),
                        "doc_summary": "",
                        "body_hash": _slice_hash(int(node.lineno), end),
                        "decorators": "",
                    }
                )

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                raw_imports.append((alias.name, 0, "", int(node.lineno)))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            lvl = int(node.level or 0)
            for alias in node.names:
                raw_imports.append((mod, lvl, alias.name, int(node.lineno)))
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name):
                call_sites.append((fn.id, int(node.lineno)))
            elif isinstance(fn, ast.Attribute):
                call_sites.append((fn.attr, int(node.lineno)))

    return {
        "symbols": symbols,
        "raw_imports": raw_imports,
        "call_sites": call_sites,
        "dunder_all": dunder_all,
        "line_count": len(lines),
    }


def parse_regex_file(rel_path: str, source: str, lang: str) -> dict[str, Any]:
    """Ekstraksi simbol ringan berbasis regex untuk JS/TS/Go/Rust/Java."""
    lines = source.splitlines()
    symbols: list[dict[str, Any]] = []
    raw_imports: list[tuple[str, int, str, int]] = []
    patterns = _REGEX_SYMBOL_PATTERNS.get(lang, ())

    for idx, line in enumerate(lines, 1):
        if lang in ("javascript", "typescript"):
            m_imp = _RE_JS_IMPORT.match(line)
            if m_imp:
                raw_imports.append((m_imp.group(1), 0, "", idx))
        for kind, pat in patterns:
            m = pat.match(line)
            if m:
                name = m.group(1)
                args = m.group(2) if m.lastindex and m.lastindex >= 2 and m.group(2) else ""
                sig = f"{kind} {name}{args}".strip()[:160]
                symbols.append(
                    {
                        "name": name,
                        "kind": kind,
                        "parent": "",
                        "start_line": idx,
                        "end_line": idx,
                        "signature": sig,
                        "doc_summary": "",
                        "body_hash": _sha1_text(line)[:16],
                        "decorators": "",
                    }
                )
                break

    return {
        "symbols": symbols,
        "raw_imports": raw_imports,
        "call_sites": [],
        "dunder_all": [],
        "line_count": len(lines),
    }


def _resolve_python_import(
    source_rel: str,
    module: str,
    level: int,
    all_files: set[str],
    stem_index: dict[str, list[str]],
) -> str | None:
    """Meresolusi impor Python ke `rel_path` di dalam workspace bila ada."""
    src_parts = Path(source_rel).parts[:-1]
    candidates: list[str] = []

    if level > 0:
        up = level - 1
        if up > len(src_parts):
            return None
        base_parts = src_parts[:-up] if up > 0 else src_parts
        mod_parts = tuple(p for p in module.split(".") if p)
        joined = "/".join(base_parts + mod_parts)
        if joined:
            candidates.extend([f"{joined}.py", f"{joined}/__init__.py"])
    elif module:
        mod_path = module.replace(".", "/")
        candidates.extend([f"{mod_path}.py", f"{mod_path}/__init__.py"])
        parts = module.split(".")
        tail = parts[-1]
        src_top = src_parts[0] if src_parts else ""
        matched_paths: list[str] = []
        for path in stem_index.get(tail, ()):
            if path == source_rel:
                continue
            if len(parts) >= 2 and f"/{parts[-2]}/{tail}.py" in f"/{path}":
                matched_paths.append(path)
            elif len(parts) == 1 or parts[0] in ("src", "karjimut"):
                matched_paths.append(path)
        # Prioritaskan file pada folder/paket teratas yang sama dengan source_rel
        matched_paths.sort(
            key=lambda p: (
                0 if (src_top and p.startswith(f"{src_top}/")) else 1,
                len(p),
                p,
            )
        )
        candidates.extend(matched_paths)

    for cand in candidates:
        if cand in all_files and cand != source_rel:
            return cand
    return None


def _compute_file_pagerank(
    all_files: set[str],
    edges_to_insert: dict[tuple[str, str, str, str], int],
    damping: float = 0.85,
    iterations: int = 20,
) -> dict[str, tuple[float, int, int]]:
    """Menghitung PageRank sentralitas modul (`rel_path -> (pagerank, in_deg, out_deg)`)."""
    nodes = sorted(all_files)
    n = len(nodes)
    if n == 0:
        return {}

    out_weights: dict[str, dict[str, float]] = {f: defaultdict(float) for f in nodes}
    in_neighbors: dict[str, set[str]] = {f: set() for f in nodes}
    out_neighbors: dict[str, set[str]] = {f: set() for f in nodes}

    for src, dst, etype, _ in edges_to_insert.keys():
        if src in out_weights and dst in out_weights and src != dst:
            w = 2.0 if etype == "CALL" else 1.0
            out_weights[src][dst] += w
            in_neighbors[dst].add(src)
            out_neighbors[src].add(dst)

    rank: dict[str, float] = {f: 1.0 / n for f in nodes}
    out_total: dict[str, float] = {f: sum(out_weights[f].values()) for f in nodes}

    for _ in range(iterations):
        dangling_sum = sum(rank[f] for f in nodes if out_total[f] <= 0.0)
        base = (1.0 - damping) / n + damping * (dangling_sum / n)
        new_rank = {f: base for f in nodes}
        for src in nodes:
            tot = out_total[src]
            if tot <= 0.0:
                continue
            share = damping * rank[src] / tot
            for dst, w in out_weights[src].items():
                new_rank[dst] += share * w
        rank = new_rank

    return {
        f: (round(rank[f], 6), len(in_neighbors[f]), len(out_neighbors[f]))
        for f in nodes
    }


def _rebuild_edges_reexports_and_ranks(
    conn: sqlite3.Connection,
    all_files: set[str],
    parsed_imports: dict[str, list[tuple[str, int, str, int]]],
    parsed_calls: dict[str, list[tuple[str, int]]],
    parsed_dunder_all: dict[str, set[str]],
) -> tuple[int, int]:
    """Membangun ulang tabel `edges`, `reexports`, dan `file_ranks` (PageRank)."""
    stem_index: dict[str, list[str]] = defaultdict(list)
    for rel in sorted(all_files):
        p = Path(rel)
        stem = p.parent.name if p.name == "__init__.py" and p.parent.name else p.stem
        stem_index[stem].append(rel)

    sym_owners: dict[str, list[str]] = defaultdict(list)
    for row in conn.execute("SELECT rel_path, name, kind FROM symbols WHERE kind IN ('function', 'class', 'const')"):
        sym_owners[str(row["name"])].append(str(row["rel_path"]))

    edges_to_insert: dict[tuple[str, str, str, str], int] = {}
    imported_targets_by_src: dict[str, set[str]] = defaultdict(set)
    imported_symbol_map: dict[str, dict[str, str]] = defaultdict(dict)
    # Peta impor balik: target -> {symbol_name: set(importers)} untuk mendeteksi re-export implisit
    importers_of_symbol: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))

    for src, imports in parsed_imports.items():
        src_lang = LANG_BY_EXT.get(Path(src).suffix.lower(), "")
        for mod, lvl, name, lineno in imports:
            target: str | None = None
            if src_lang == "python":
                # Coba resolusi submodule lebih dulu (mis. `from . import archive_manager` atau `from src import db`)
                if name and name != "*":
                    sub_mod = f"{mod}.{name}" if mod else name
                    target = _resolve_python_import(src, sub_mod, lvl, all_files, stem_index)
                if target is None:
                    target = _resolve_python_import(src, mod, lvl, all_files, stem_index)
            elif mod.startswith("."):
                base_dir = Path(src).parent
                rel_mod = (base_dir / mod).as_posix()
                norm_mod = os.path.normpath(rel_mod).replace("\\", "/")
                if norm_mod in all_files:
                    target = norm_mod
                else:
                    for ext in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", "/index.ts", "/index.tsx", "/index.js", "/index.jsx"):
                        cand = norm_mod + ext
                        if cand in all_files:
                            target = cand
                            break

            if target and target != src:
                sym = name if name else Path(target).stem
                key = (src, target, "IMPORT", sym)
                if key not in edges_to_insert:
                    edges_to_insert[key] = lineno
                imported_targets_by_src[src].add(target)
                if name and name != "*":
                    imported_symbol_map[src][name] = target
                    importers_of_symbol[target][name].add(src)

    # Resolusi CALL edges untuk simbol yang diimpor dari target
    for src, calls in parsed_calls.items():
        sym_map = imported_symbol_map.get(src, {})
        imp_targets = imported_targets_by_src.get(src, set())
        for cname, lineno in calls:
            target = sym_map.get(cname)
            if target is None and cname in sym_owners:
                candidates = [t for t in sym_owners[cname] if t in imp_targets]
                if len(candidates) == 1:
                    target = candidates[0]
            if target and target != src:
                key = (src, target, "CALL", cname)
                if key not in edges_to_insert:
                    edges_to_insert[key] = lineno

    # Deteksi Re-Export Hub: (hub_path, origin_path, symbol_name)
    reexports_set: set[tuple[str, str, str]] = set()
    for hub, sym_map in imported_symbol_map.items():
        hub_all = parsed_dunder_all.get(hub, set())
        is_init = Path(hub).name == "__init__.py"
        downstream_by_sym = importers_of_symbol.get(hub, {})
        for sym_name, origin in sym_map.items():
            if origin == hub:
                continue
            has_downstream = any(c != origin and c != hub for c in downstream_by_sym.get(sym_name, set()))
            if sym_name in hub_all or is_init or has_downstream:
                reexports_set.add((hub, origin, sym_name))

    # Perluas rantai re-export hingga 2 lompatan (mis. origin -> hub1 -> hub2)
    origin_lookup: dict[tuple[str, str], str] = {
        (hub, sym): origin for hub, origin, sym in reexports_set
    }
    extra_reexports: set[tuple[str, str, str]] = set()
    for hub2, origin_mid, sym in reexports_set:
        true_origin = origin_lookup.get((origin_mid, sym))
        if true_origin and true_origin != hub2:
            extra_reexports.add((hub2, true_origin, sym))
    reexports_set.update(extra_reexports)

    ranks = _compute_file_pagerank(all_files, edges_to_insert)

    with transaksi(conn):
        conn.execute("DELETE FROM edges;")
        conn.executemany(
            """
            INSERT OR IGNORE INTO edges (source_path, target_path, edge_type, symbol_name, line_no)
            VALUES (?, ?, ?, ?, ?)
            """,
            [(s, t, et, sym, ln) for (s, t, et, sym), ln in edges_to_insert.items()],
        )
        conn.execute("DELETE FROM reexports;")
        conn.executemany(
            """
            INSERT OR IGNORE INTO reexports (hub_path, origin_path, symbol_name)
            VALUES (?, ?, ?)
            """,
            sorted(reexports_set),
        )
        conn.execute("DELETE FROM file_ranks;")
        conn.executemany(
            """
            INSERT OR REPLACE INTO file_ranks (rel_path, pagerank, in_degree, out_degree)
            VALUES (?, ?, ?, ?)
            """,
            [(f, pr, ind, outd) for f, (pr, ind, outd) in ranks.items()],
        )
    return len(edges_to_insert), len(reexports_set)


def mine_git_cochanges(
    conn: sqlite3.Connection,
    workspace: Path,
    *,
    max_commits: int = 250,
    force: bool = False,
) -> dict[str, Any]:
    """Menambang `git log --name-only` (0 LLM) menjadi graf coupling antar file."""
    root = workspace.resolve()
    try:
        head_proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if head_proc.returncode != 0:
            return {"skipped": True, "reason": "bukan repo git / belum ada commit", "pairs": 0}
        head_sha = head_proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return {"skipped": True, "reason": "git tidak tersedia", "pairs": 0}

    if not force:
        row = conn.execute("SELECT value FROM git_meta WHERE key = 'last_commit_sha'").fetchone()
        if row is not None and str(row["value"]) == head_sha:
            cnt = int(conn.execute("SELECT COUNT(*) FROM co_changes").fetchone()[0])
            return {"skipped": True, "reason": "HEAD tidak berubah", "pairs": cnt, "head": head_sha}

    try:
        log_proc = subprocess.run(
            [
                "git",
                "-c",
                "core.quotepath=false",
                "-C",
                str(root),
                "log",
                "--name-only",
                "--pretty=format:COMMIT:%H:%ct",
                f"-n{int(max_commits)}",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if log_proc.returncode != 0:
            return {"skipped": True, "reason": "git log gagal", "pairs": 0}
    except (OSError, subprocess.SubprocessError):
        return {"skipped": True, "reason": "git log timeout/error", "pairs": 0}

    # Dukung workspace yang merupakan subdirektori di dalam repo Git (monorepo)
    git_prefix = ""
    try:
        pref_proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-prefix"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if pref_proc.returncode == 0:
            git_prefix = pref_proc.stdout.strip().replace("\\", "/")
            if git_prefix and not git_prefix.endswith("/"):
                git_prefix += "/"
    except (OSError, subprocess.SubprocessError):
        git_prefix = ""

    now_ts = int(time.time())
    commits: list[tuple[int, list[str]]] = []
    cur_ts = now_ts
    cur_files: list[str] = []

    for raw_line in log_proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("COMMIT:"):
            if cur_files:
                commits.append((cur_ts, cur_files))
            parts = line.split(":")
            try:
                cur_ts = int(parts[2])
            except (IndexError, ValueError):
                cur_ts = now_ts
            cur_files = []
        else:
            norm = line.replace("\\", "/")
            if git_prefix:
                if not norm.startswith(git_prefix):
                    continue
                norm = norm[len(git_prefix):]
            if norm and (root / norm).is_file():
                if norm not in cur_files:
                    cur_files.append(norm)
    if cur_files:
        commits.append((cur_ts, cur_files))

    eligible = [(ts, fs) for ts, fs in commits if 2 <= len(fs) <= MAX_FILES_PER_COMMIT]
    file_totals: dict[str, int] = defaultdict(int)
    pair_counts: dict[tuple[str, str], int] = defaultdict(int)
    pair_weights: dict[tuple[str, str], float] = defaultdict(float)
    pair_last_ts: dict[tuple[str, str], int] = defaultdict(int)

    for ts, fs in eligible:
        age_days = max(0.0, (now_ts - ts) / 86400.0)
        decay = math.exp(-age_days / 180.0)
        size_factor = 1.0 / math.sqrt(max(1, len(fs) - 1))
        for f in fs:
            file_totals[f] += 1
        for a in fs:
            for b in fs:
                if a == b:
                    continue
                key = (a, b)
                pair_counts[key] += 1
                pair_weights[key] += decay * size_factor
                if ts > pair_last_ts[key]:
                    pair_last_ts[key] = ts

    min_co = 1 if len(eligible) < 6 else 2
    rows_insert: list[tuple[str, str, int, int, float, float, int]] = []
    for (a, b), cnt in pair_counts.items():
        tot_a = file_totals[a]
        ratio = cnt / max(1, tot_a)
        if cnt < min_co or ratio < 0.25:
            continue
        rows_insert.append((a, b, cnt, tot_a, round(ratio, 4), round(pair_weights[(a, b)], 4), pair_last_ts[(a, b)]))

    with transaksi(conn):
        conn.execute("DELETE FROM co_changes;")
        conn.executemany(
            """
            INSERT INTO co_changes (file_a, file_b, co_count, total_a, ratio, weight, last_commit_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            rows_insert,
        )
        conn.execute(
            "INSERT OR REPLACE INTO git_meta (key, value) VALUES ('last_commit_sha', ?)",
            (head_sha,),
        )
        conn.execute(
            "INSERT OR REPLACE INTO git_meta (key, value) VALUES ('commits_scanned', ?)",
            (str(len(eligible)),),
        )

    return {
        "skipped": False,
        "head": head_sha,
        "commits_eligible": len(eligible),
        "pairs": len(rows_insert),
    }


def build_index(
    workspace: str | Path,
    *,
    db_path: str | None = None,
    force: bool = False,
    mine_git: bool = True,
) -> dict[str, Any]:
    """Menjalankan indexing inkremental simbol AST/regex, konstanta, re-exports, PageRank, & git co-change."""
    t0 = time.perf_counter()
    ws = Path(workspace).resolve()
    sidecar_db = get_sidecar_db_path(ws, db_path)

    scanned = iter_workspace_files(ws)
    all_files = {rel for rel, _, _ in scanned}

    with sidecar_conn(sidecar_db) as conn:
        existing_rows = conn.execute("SELECT rel_path, content_hash, mtime FROM files").fetchall()
        existing = {str(r["rel_path"]): (str(r["content_hash"]), float(r["mtime"])) for r in existing_rows}

        removed = sorted(set(existing.keys()) - all_files)
        files_updated = 0
        files_skipped = 0

        sv_row = conn.execute("SELECT value FROM git_meta WHERE key = 'index_schema_version'").fetchone()
        schema_outdated = (sv_row is None) or (str(sv_row["value"]) != INDEX_SCHEMA_VERSION)
        effective_force = bool(force or schema_outdated)

        ranks_empty = int(conn.execute("SELECT COUNT(*) FROM file_ranks").fetchone()[0]) == 0 and bool(all_files)
        need_edge_rebuild = effective_force or bool(removed) or ranks_empty

        file_sources: dict[str, tuple[str, str, float, str]] = {}
        for rel, full, lang in scanned:
            try:
                st = full.stat()
                mtime = float(st.st_mtime)
            except OSError:
                continue
            prev = existing.get(rel)
            if not effective_force and prev is not None and abs(prev[1] - mtime) < 1e-6:
                files_skipped += 1
                continue
            try:
                src_text = full.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            chash = _sha1_text(src_text)
            if not effective_force and prev is not None and prev[0] == chash:
                with transaksi(conn):
                    conn.execute("UPDATE files SET mtime = ? WHERE rel_path = ?", (mtime, rel))
                files_skipped += 1
                continue
            file_sources[rel] = (lang, src_text, mtime, chash)
            need_edge_rebuild = True

        if removed or file_sources:
            with transaksi(conn):
                for rem in removed:
                    conn.execute("DELETE FROM files WHERE rel_path = ?", (rem,))
                for rel, (lang, src_text, mtime, chash) in file_sources.items():
                    parsed = (
                        parse_python_file(rel, src_text)
                        if lang == "python"
                        else parse_regex_file(rel, src_text, lang)
                    )
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO files (rel_path, content_hash, mtime, line_count, lang, indexed_at)
                        VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                        """,
                        (rel, chash, mtime, int(parsed["line_count"]), lang),
                    )
                    conn.execute("DELETE FROM symbols WHERE rel_path = ?", (rel,))
                    conn.executemany(
                        """
                        INSERT INTO symbols
                            (rel_path, name, kind, parent, start_line, end_line, signature, doc_summary, body_hash, decorators)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                rel,
                                s["name"],
                                s["kind"],
                                s["parent"],
                                s["start_line"],
                                s["end_line"],
                                s["signature"],
                                s["doc_summary"],
                                s["body_hash"],
                                s.get("decorators", ""),
                            )
                            for s in parsed["symbols"]
                        ],
                    )
                    files_updated += 1

        edge_count = int(conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0])
        reexport_count = int(conn.execute("SELECT COUNT(*) FROM reexports").fetchone()[0])
        if need_edge_rebuild:
            parsed_imports: dict[str, list[tuple[str, int, str, int]]] = {}
            parsed_calls: dict[str, list[tuple[str, int]]] = {}
            parsed_dunder_all: dict[str, set[str]] = {}
            for rel, full, lang in scanned:
                if rel in file_sources:
                    src_text = file_sources[rel][1]
                else:
                    try:
                        src_text = full.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                parsed = (
                    parse_python_file(rel, src_text)
                    if lang == "python"
                    else parse_regex_file(rel, src_text, lang)
                )
                if parsed["raw_imports"]:
                    parsed_imports[rel] = parsed["raw_imports"]
                if parsed["call_sites"]:
                    parsed_calls[rel] = parsed["call_sites"]
                if parsed.get("dunder_all"):
                    parsed_dunder_all[rel] = set(parsed["dunder_all"])
            edge_count, reexport_count = _rebuild_edges_reexports_and_ranks(
                conn, all_files, parsed_imports, parsed_calls, parsed_dunder_all
            )

        if schema_outdated:
            with transaksi(conn):
                conn.execute(
                    "INSERT OR REPLACE INTO git_meta (key, value) VALUES ('index_schema_version', ?)",
                    (INDEX_SCHEMA_VERSION,),
                )

        git_info = mine_git_cochanges(conn, ws, force=force) if mine_git else {"skipped": True, "pairs": 0}
        sym_count = int(conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0])

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "db_path": str(sidecar_db),
        "files_total": len(all_files),
        "files_updated": files_updated,
        "files_skipped": files_skipped,
        "files_removed": len(removed),
        "symbols_total": sym_count,
        "edges_total": edge_count,
        "reexports_total": reexport_count,
        "git_cochanges": git_info,
        "elapsed_ms": elapsed_ms,
    }
