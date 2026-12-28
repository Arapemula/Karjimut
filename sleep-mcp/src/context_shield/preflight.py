"""Generator Pre-Flight Context Card (Cache-Friendly: Static Prefix + Volatile Tail).

v0.2.0 ("Anti-Token-Reduction-Trap Edition"):
  1. Pelestarian kontrak penuh: signature tidak dipotong dini, tampilkan konstanta publik,
     dekorator kritis, dan ekstraksi docstring yang berisi constraint keamanan/transaksi.
  2. Transitive Blast Radius: menggabungkan direct callers + indirect callers via `reexports`
     (menutup blind spot re-export hub seperti `consolidator.py`), diurutkan berdasarkan PageRank.
  3. Grounding & Completeness Badge jujur: `[CODE > MEMORY]`, `[NAVIGATE_ONLY]`, status parser
     (`EXACT_AST` vs `PARTIAL_REGEX`), dan status `truncated`.
  4. Dead-End Guard sadar-branch (`git_branch`) & `env_fingerprint` yang mencakup file impor
     langsung serta manifest dependensi (tanpa membaca `.env`).
"""

from __future__ import annotations

import ast
import hashlib
import re
import subprocess
import time
import warnings
from pathlib import Path
from typing import Any, Sequence

from .bridge import (
    baca_ktp_terpisah_ro,
    cari_db_karjimut,
    cari_solusi_ro,
    hitung_token,
    normalisasi_kode_proyek,
)
from .indexer import build_index
from .store import find_matching_dead_ends, get_sidecar_db_path, sidecar_conn

_RE_CRITICAL_DOC = re.compile(
    r"\b(wajib|dilarang|must|never|read-only|begin\s+immediate|atomik|atomic|"
    r"lock|deadlock|di\s+luar\s+transaksi|rollback|race|hmac|signature|injeksi|injection|strict)\b",
    re.I,
)

_MANIFEST_REL_CANDIDATES: tuple[str, ...] = (
    "pyproject.toml",
    "requirements.txt",
    "package.json",
    "package-lock.json",
    "Cargo.lock",
    "go.sum",
    "sleep-mcp/pyproject.toml",
    "sleep-mcp/requirements.txt",
)


def get_git_context(workspace: Path) -> dict[str, str]:
    """Membaca `(branch, head)` secepat mungkin (<1 ms via `.git/HEAD`, fallback `git`)."""
    root = workspace.resolve()
    git_dir = root / ".git"
    branch = ""
    head = ""

    if git_dir.is_dir():
        head_file = git_dir / "HEAD"
        if head_file.is_file():
            try:
                raw_head = head_file.read_text(encoding="utf-8", errors="replace").strip()
                if raw_head.startswith("ref:"):
                    ref_name = raw_head[4:].strip()
                    if ref_name.startswith("refs/heads/"):
                        branch = ref_name[len("refs/heads/") :]
                    else:
                        branch = ref_name
                    ref_file = git_dir / ref_name
                    if ref_file.is_file():
                        head = ref_file.read_text(encoding="utf-8", errors="replace").strip()[:12]
                    else:
                        packed = git_dir / "packed-refs"
                        if packed.is_file():
                            for ln in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                                if ln.startswith("#") or " " not in ln:
                                    continue
                                sha_part, r_part = ln.split(" ", 1)
                                if r_part.strip() == ref_name:
                                    head = sha_part.strip()[:12]
                                    break
                elif len(raw_head) >= 12:
                    head = raw_head[:12]
                    branch = "DETACHED"
            except OSError:
                pass

    if not head:
        try:
            proc = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "--short=12", "HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
            )
            if proc.returncode == 0:
                head = proc.stdout.strip()[:12]
        except (OSError, subprocess.SubprocessError):
            pass

    if not branch and head:
        try:
            proc_b = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
            )
            if proc_b.returncode == 0:
                branch = proc_b.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass

    return {"branch": branch or "no-git", "head": head or "none"}


def compute_env_fingerprint(
    workspace: Path,
    rel_path: str = "",
    *,
    imported_files: Sequence[str] | None = None,
    git_ctx: dict[str, str] | None = None,
) -> str:
    """Hash 16-hex dari `(branch + HEAD + file target + file impor langsung + metadata manifest)`.

    Sengaja TIDAK pernah membaca isi `.env` atau berkas rahasia lainnya.
    """
    root = workspace.resolve()
    ctx = git_ctx or get_git_context(root)
    parts: list[str] = [f"br:{ctx['branch']}", f"head:{ctx['head']}"]

    if rel_path:
        norm = rel_path.replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        if norm and not norm.startswith("/") and ".." not in norm.split("/"):
            fp = root / norm
            try:
                if fp.resolve().is_relative_to(root) and fp.is_file():
                    parts.append(f"file:{hashlib.sha1(fp.read_bytes()).hexdigest()[:12]}")
            except OSError:
                pass

    if imported_files:
        for dep in sorted(set(imported_files))[:8]:
            dep_norm = dep.replace("\\", "/")
            while dep_norm.startswith("./"):
                dep_norm = dep_norm[2:]
            if not dep_norm or dep_norm.startswith("/") or ".." in dep_norm.split("/"):
                continue
            dfp = root / dep_norm
            try:
                if dfp.resolve().is_relative_to(root) and dfp.is_file():
                    parts.append(f"dep:{dep_norm}:{hashlib.sha1(dfp.read_bytes()).hexdigest()[:8]}")
            except OSError:
                pass

    for mrel in _MANIFEST_REL_CANDIDATES:
        mfp = root / mrel
        if mfp.is_file():
            try:
                st = mfp.stat()
                parts.append(f"man:{mrel}:{int(st.st_mtime)}:{st.st_size}")
            except OSError:
                pass

    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:16]


def resolve_target_rel_path(workspace: Path, target: str, sidecar_db: Path) -> str:
    """Meresolusi argumen file (path relatif, absolut, atau basename unik) ke `rel_path`."""
    root = workspace.resolve()
    raw = str(target or "").strip()
    if not raw:
        raise ValueError("Path file target wajib diisi.")

    cand_path = Path(raw)
    if cand_path.is_absolute():
        try:
            return cand_path.resolve().relative_to(root).as_posix()
        except ValueError as exc:
            raise ValueError(f"File '{raw}' berada di luar workspace '{root}'.") from exc

    norm = raw.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if (root / norm).is_file():
        return (root / norm).resolve().relative_to(root).as_posix()

    if sidecar_db.is_file():
        norm_low = norm.lower()
        with sidecar_conn(sidecar_db) as conn:
            rows = conn.execute("SELECT rel_path FROM files").fetchall()
            matches = [
                str(r["rel_path"])
                for r in rows
                if str(r["rel_path"]).lower() == norm_low
                or str(r["rel_path"]).lower().endswith(f"/{norm_low}")
                or Path(str(r["rel_path"])).name.lower() == norm_low
            ]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                pilihan = ", ".join(matches[:5])
                raise ValueError(f"Target '{raw}' ambigu ({len(matches)} file cocok): {pilihan}")

    raise FileNotFoundError(f"File target tidak ditemukan di workspace: {raw}")


def format_cache_friendly_ktp(ktp_info: dict[str, Any] | None) -> tuple[str, str]:
    """Memisahkan KTP Karjimut menjadi `(static_block, volatile_block)` untuk Prompt Caching."""
    if not ktp_info or not ktp_info.get("static_core"):
        return "", ""
    static_block = f"KTP_CORE ({ktp_info['kode_proyek']}): {ktp_info['static_core']}"
    volatile_parts = [f"v{ktp_info['versi_ktp']}"]
    if ktp_info.get("waktu_update"):
        volatile_parts.append(f"updated={ktp_info['waktu_update']}")
    if ktp_info.get("pending_count", 0) > 0:
        volatile_parts.append(f"pending_queue={ktp_info['pending_count']}")
    volatile_block = f"KTP_META: {' | '.join(volatile_parts)}"
    return static_block, volatile_block


def generate_preflight(
    workspace: str | Path,
    target_file: str,
    *,
    db_path: str | None = None,
    karjimut_db_path: str | None = None,
    kode_proyek: str | None = None,
    include_ktp: bool = False,
    verbose: bool = False,
    auto_index: bool = True,
    max_symbols: int = 24,
    max_constants: int = 16,
    max_callers: int = 25,
    max_couplings: int = 6,
    max_landmines: int = 3,
) -> dict[str, Any]:
    """Menyusun Pre-Flight Context Card berstruktur `[STATIC_PREFIX]` + `[VOLATILE_TAIL]`."""
    t0 = time.perf_counter()
    ws = Path(workspace).resolve()
    sidecar_db = get_sidecar_db_path(ws, db_path)

    if auto_index and not sidecar_db.is_file():
        build_index(ws, db_path=str(sidecar_db))

    try:
        rel_path = resolve_target_rel_path(ws, target_file, sidecar_db)
    except FileNotFoundError:
        if not auto_index:
            raise
        build_index(ws, db_path=str(sidecar_db))
        rel_path = resolve_target_rel_path(ws, target_file, sidecar_db)
    full_file = ws / rel_path

    if auto_index:
        if not full_file.is_file():
            build_index(ws, db_path=str(sidecar_db))
            raise FileNotFoundError(f"File target sudah tidak ditemukan di disk: {rel_path}")
        needs_sync = not sidecar_db.is_file()
        if not needs_sync:
            with sidecar_conn(sidecar_db) as conn:
                frow = conn.execute(
                    "SELECT mtime FROM files WHERE rel_path = ?", (rel_path,)
                ).fetchone()
                rank_cnt = int(conn.execute("SELECT COUNT(*) FROM file_ranks").fetchone()[0])
                if frow is None or rank_cnt == 0:
                    needs_sync = True
                else:
                    try:
                        if abs(float(frow["mtime"]) - float(full_file.stat().st_mtime)) > 1e-5:
                            needs_sync = True
                    except OSError:
                        pass
                # Cek kesegaran lintas-workspace (HEAD git berubah atau file pemanggil lain berubah/ditambah)
                if not needs_sync:
                    try:
                        git_now = get_git_context(ws)
                        meta_row = conn.execute(
                            "SELECT value FROM git_meta WHERE key = 'last_commit_sha'"
                        ).fetchone()
                        if git_now.get("head") and meta_row is not None and str(meta_row["value"])[:12] != str(git_now["head"])[:12]:
                            needs_sync = True
                    except Exception:
                        pass
                if not needs_sync:
                    # Sampel cepat: periksa mtime pemanggil/dependen yang tercatat di graf + perubahan direktori target
                    try:
                        caller_rows = conn.execute(
                            """
                            SELECT DISTINCT f.rel_path, f.mtime
                            FROM edges e
                            JOIN files f ON f.rel_path = e.source_path
                            WHERE e.target_path = ?
                            LIMIT 25
                            """,
                            (rel_path,),
                        ).fetchall()
                        for cr in caller_rows:
                            cp = ws / str(cr["rel_path"])
                            if not cp.is_file() or abs(float(cr["mtime"]) - float(cp.stat().st_mtime)) > 1e-5:
                                needs_sync = True
                                break
                        if not needs_sync:
                            # Deteksi file baru di direktori yang sama atau di root workspace dibanding mtime indeks sidecar
                            idx_mtime = float(sidecar_db.stat().st_mtime)
                            for d_check in {full_file.parent, ws}:
                                if d_check.is_dir() and float(d_check.stat().st_mtime) > idx_mtime + 0.5:
                                    needs_sync = True
                                    break
                    except OSError:
                        pass
        if needs_sync:
            build_index(ws, db_path=str(sidecar_db))

    with sidecar_conn(sidecar_db) as conn:
        file_row = conn.execute(
            "SELECT rel_path, content_hash, line_count, lang FROM files WHERE rel_path = ?",
            (rel_path,),
        ).fetchone()
        rank_row = conn.execute(
            "SELECT pagerank, in_degree, out_degree FROM file_ranks WHERE rel_path = ?",
            (rel_path,),
        ).fetchone()
        sym_rows = conn.execute(
            """
            SELECT name, kind, parent, start_line, end_line, signature, doc_summary, body_hash,
                   COALESCE(decorators, '') AS decorators
            FROM symbols
            WHERE rel_path = ?
            ORDER BY start_line ASC
            """,
            (rel_path,),
        ).fetchall()
        caller_rows = conn.execute(
            """
            SELECT e.source_path, e.edge_type, e.symbol_name, e.line_no,
                   COALESCE(r.pagerank, 0.0) AS caller_pr
            FROM edges e
            LEFT JOIN file_ranks r ON r.rel_path = e.source_path
            WHERE e.target_path = ?
            ORDER BY caller_pr DESC, e.source_path ASC, e.edge_type ASC, e.line_no ASC
            """,
            (rel_path,),
        ).fetchall()
        # Transitive callers via re-export hubs (mis. consolidator.py -> archive_manager.py)
        transitive_rows = conn.execute(
            """
            SELECT e.source_path, rx.hub_path, rx.symbol_name, e.edge_type,
                   COALESCE(fr.pagerank, 0.0) AS caller_pr
            FROM reexports rx
            JOIN edges e ON e.target_path = rx.hub_path
                         AND (e.symbol_name = rx.symbol_name OR e.symbol_name = '*')
            LEFT JOIN file_ranks fr ON fr.rel_path = e.source_path
            WHERE rx.origin_path = ?
              AND e.source_path != ?
              AND e.source_path != rx.hub_path
            ORDER BY caller_pr DESC, e.source_path ASC
            """,
            (rel_path, rel_path),
        ).fetchall()
        is_reexport_hub = (
            conn.execute("SELECT 1 FROM reexports WHERE hub_path = ? LIMIT 1", (rel_path,)).fetchone()
            is not None
        )
        reexported_by_rows = conn.execute(
            "SELECT DISTINCT hub_path FROM reexports WHERE origin_path = ? ORDER BY hub_path",
            (rel_path,),
        ).fetchall()
        dep_rows = conn.execute(
            """
            SELECT DISTINCT target_path
            FROM edges
            WHERE source_path = ? AND edge_type = 'IMPORT'
            ORDER BY target_path ASC
            LIMIT 12
            """,
            (rel_path,),
        ).fetchall()
        coupling_rows = conn.execute(
            """
            SELECT file_b, co_count, total_a, ratio, weight
            FROM co_changes
            WHERE file_a = ?
            ORDER BY weight DESC, ratio DESC, co_count DESC
            LIMIT ?
            """,
            (rel_path, int(max_couplings)),
        ).fetchall()

        git_ctx = get_git_context(ws)
        dead_ends_raw = find_matching_dead_ends(
            conn, target_path=rel_path, current_branch=git_ctx["branch"], limit=5
        )

    all_symbols = [dict(r) for r in sym_rows]
    constants = [s for s in all_symbols if s["kind"] == "const"]
    code_symbols = [s for s in all_symbols if s["kind"] != "const"]
    deps = [str(r["target_path"]) for r in dep_rows]
    reexported_by = [str(r["hub_path"]) for r in reexported_by_rows]
    couplings = [dict(r) for r in coupling_rows]

    # Kelompokkan direct callers (diurutkan PageRank tertinggi dulu)
    direct_grouped: dict[str, dict[str, Any]] = {}
    for r in caller_rows:
        sp = str(r["source_path"])
        if sp not in direct_grouped:
            direct_grouped[sp] = {
                "source_path": sp,
                "calls": [],
                "imports": [],
                "via_hub": None,
                "pagerank": float(r["caller_pr"] or 0.0),
            }
        et = str(r["edge_type"])
        sn = str(r["symbol_name"])
        bucket = "calls" if et == "CALL" else "imports"
        if sn not in direct_grouped[sp][bucket]:
            direct_grouped[sp][bucket].append(sn)

    # Kelompokkan transitive callers via re-export hub (yang belum ada di direct_grouped)
    trans_grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for r in transitive_rows:
        sp = str(r["source_path"])
        hub = str(r["hub_path"])
        if sp in direct_grouped:
            continue
        key = (sp, hub)
        if key not in trans_grouped:
            trans_grouped[key] = {
                "source_path": sp,
                "calls": [],
                "imports": [],
                "via_hub": hub,
                "pagerank": float(r["caller_pr"] or 0.0),
            }
        sn = str(r["symbol_name"])
        bucket = "calls" if str(r["edge_type"]) == "CALL" else "imports"
        if sn not in trans_grouped[key][bucket]:
            trans_grouped[key][bucket].append(sn)

    direct_sorted = sorted(
        direct_grouped.values(),
        key=lambda c: (-c["pagerank"], -len(c["calls"]), c["source_path"]),
    )
    trans_sorted = sorted(
        trans_grouped.values(),
        key=lambda c: (-c["pagerank"], -len(c["calls"]), c["source_path"]),
    )
    all_callers_sorted = direct_sorted + trans_sorted
    callers_shown = all_callers_sorted if verbose else all_callers_sorted[:max_callers]
    callers_truncated = len(callers_shown) < len(all_callers_sorted)

    # Jembatan READ-ONLY ke Karjimut core DB (KTP + Landmine Radar)
    kode = normalisasi_kode_proyek(kode_proyek or ws.name)
    core_db = cari_db_karjimut(ws, explicit_path=karjimut_db_path)

    ktp_info = baca_ktp_terpisah_ro(core_db, kode, path_workspace=ws) if include_ktp else None
    ktp_static, ktp_volatile = format_cache_friendly_ktp(ktp_info)

    stem = Path(rel_path).stem
    top_pub_syms = [
        s["name"].split(".")[-1]
        for s in code_symbols
        if not s["name"].split(".")[-1].startswith("_")
    ][:6]
    landmine_query = " ".join([stem, stem.replace("_", "-"), *top_pub_syms])
    landmines = cari_solusi_ro(core_db, kode, landmine_query, limit=max_landmines, path_workspace=ws)

    # Evaluasi branch + env_fingerprint (diperluas ke impor langsung & manifest) untuk Dead-End Guard
    current_fp = compute_env_fingerprint(ws, rel_path, imported_files=deps, git_ctx=git_ctx)
    cur_branch = git_ctx["branch"]
    dead_ends_evaluated: list[dict[str, Any]] = []
    for de in dead_ends_raw:
        de_branch = str(de.get("git_branch") or "").strip()
        same_branch = (not de_branch) or (de_branch == cur_branch)
        same_env = bool(de.get("env_fingerprint")) and (str(de["env_fingerprint"]) == current_fp)
        if not same_branch:
            severity = "BRANCH_DIFF"
        elif same_env:
            severity = "BLOCK"
        else:
            severity = "ENV_CHANGED"
        dead_ends_evaluated.append(
            {
                **de,
                "same_branch": same_branch,
                "same_env": same_env,
                "severity": severity,
            }
        )

    # -----------------------------------------------------------------------
    # Render Blok 1: [STATIC_PREFIX] (Cache-Stable)
    # -----------------------------------------------------------------------
    lang = str(file_row["lang"]) if file_row is not None else "unknown"
    parser_mode = "EXACT_AST" if lang == "python" else "PARTIAL_REGEX"
    if lang == "python" and not all_symbols and full_file.is_file():
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                ast.parse(full_file.read_text(encoding="utf-8", errors="replace"), filename=rel_path)
        except SyntaxError:
            parser_mode = "SYNTAX_ERROR_AST"
        except OSError:
            pass
    pr_val = float(rank_row["pagerank"]) if rank_row is not None else 0.0
    in_deg = int(rank_row["in_degree"]) if rank_row is not None else 0
    out_deg = int(rank_row["out_degree"]) if rank_row is not None else 0

    static_lines: list[str] = ["[STATIC_PREFIX]"]
    if file_row is not None:
        static_lines.append(
            f"FILE: {rel_path} | lang={lang} | lines={file_row['line_count']} "
            f"| hash={str(file_row['content_hash'])[:8]} | pagerank={pr_val:.4f} (in={in_deg},out={out_deg})"
        )
    else:
        static_lines.append(f"FILE: {rel_path}")

    static_lines.append(
        "GROUNDING: [CODE > MEMORY] Active source files are ground truth; memory/landmines below are past claims."
    )

    if ktp_static:
        static_lines.append(ktp_static)

    # Konstanta publik tingkat modul (tidak lagi tersembunyi!)
    consts_truncated = False
    if constants:
        shown_c = constants if verbose else constants[:max_constants]
        consts_truncated = len(shown_c) < len(constants)
        c_header = (
            f"CONSTANTS ({len(shown_c)}/{len(constants)}):"
            if consts_truncated
            else f"CONSTANTS ({len(shown_c)}):"
        )
        c_items = [f"L{c['start_line']} {c['signature']}" for c in shown_c]
        static_lines.append(f"{c_header} " + "; ".join(c_items))

    # Simbol fungsi/kelas/metode dengan kontrak penuh & dekorator
    syms_truncated = False
    if code_symbols:
        if verbose:
            chosen = code_symbols
            priv_compact: list[dict[str, Any]] = []
            syms_truncated = False
        else:
            pub_syms = [
                s
                for s in code_symbols
                if not s["name"].split(".")[-1].startswith("_") and s["kind"] != "method"
            ]
            pub_methods = [
                s
                for s in code_symbols
                if not s["name"].split(".")[-1].startswith("_") and s["kind"] == "method"
            ]
            priv_compact = [s for s in code_symbols if s["name"].split(".")[-1].startswith("_")]
            chosen = pub_syms[:max_symbols]
            if len(chosen) < max_symbols and pub_methods:
                rem = max_symbols - len(chosen)
                chosen = sorted(chosen + pub_methods[:rem], key=lambda x: x["start_line"])
            if not chosen and priv_compact:
                chosen = priv_compact[:max_symbols]
                priv_compact = priv_compact[max_symbols:]
            syms_truncated = (len(chosen) < len(pub_syms) + len(pub_methods)) or (len(priv_compact) > 10)

        header_sym = (
            f"SYMBOLS ({len(chosen)}/{len(code_symbols)}):"
            if len(chosen) < len(code_symbols)
            else f"SYMBOLS ({len(chosen)}):"
        )
        static_lines.append(header_sym)
        for s in chosen:
            loc = f"L{s['start_line']}-{s['end_line']}" if s["end_line"] > s["start_line"] else f"L{s['start_line']}"
            dec = f"{s['decorators']} " if s.get("decorators") else ""
            # Pertahankan signature penuh hingga 180 char agar default & return type tidak hilang
            sig = s["signature"] if len(s["signature"]) <= 180 else (s["signature"][:177] + "...")
            doc_summary = str(s.get("doc_summary") or "")
            show_doc = bool(doc_summary) and (verbose or bool(_RE_CRITICAL_DOC.search(doc_summary)))
            doc_hint = f"  # {doc_summary}" if show_doc else ""
            static_lines.append(f"  {loc} {dec}{sig}{doc_hint}")
        if priv_compact and not verbose:
            ringkas_priv = ", ".join(
                f"{p['name'].split('.')[-1]}:L{p['start_line']}" for p in priv_compact[:10]
            )
            sisa = f" +{len(priv_compact) - 10} more" if len(priv_compact) > 10 else ""
            static_lines.append(f"  [+{len(priv_compact)} private: {ringkas_priv}{sisa}]")
    else:
        static_lines.append("SYMBOLS: (none)")

    if deps:
        static_lines.append(f"IMPORTS_LOCAL: {', '.join(deps)}")

    if reexported_by:
        static_lines.append(f"REEXPORTED_BY: {', '.join(reexported_by)}")

    if callers_shown:
        d_cnt = sum(1 for c in callers_shown if not c["via_hub"])
        t_cnt = sum(1 for c in callers_shown if c["via_hub"])
        total_callers = len(all_callers_sorted)
        br_header = f"BLAST_RADIUS ({len(callers_shown)}/{total_callers} callers: {d_cnt} direct, {t_cnt} via re-export):"
        static_lines.append(br_header)
        for c in callers_shown:
            seen_syms: list[str] = []
            for sym in c["calls"] + c["imports"]:
                if sym not in seen_syms:
                    seen_syms.append(sym)
            used = ", ".join(seen_syms[:6])
            extra = f" +{len(seen_syms) - 6}" if len(seen_syms) > 6 else ""
            if c["via_hub"]:
                static_lines.append(f"  <- {c['source_path']} [via {c['via_hub']}: {used}{extra}]")
            else:
                static_lines.append(f"  <- {c['source_path']} ({used}{extra})")

    if couplings:
        static_lines.append("GIT_COUPLING (co-changed files):")
        for co in couplings:
            pct = int(round(float(co["ratio"]) * 100))
            static_lines.append(
                f"  ~ {co['file_b']} ({pct}%, {co['co_count']}/{co['total_a']} commits)"
            )

    trunc_flags: list[str] = []
    if syms_truncated:
        trunc_flags.append("symbols")
    if consts_truncated:
        trunc_flags.append("constants")
    if callers_truncated:
        trunc_flags.append("callers")
    trunc_txt = f"yes({','.join(trunc_flags)}; use --verbose)" if trunc_flags else "no"
    reexp_txt = "yes" if (is_reexport_hub or reexported_by) else "no"
    if parser_mode == "EXACT_AST":
        rename_warn = "verify via LSP/grep before rename"
    elif parser_mode == "SYNTAX_ERROR_AST":
        rename_warn = "SYNTAX ERROR in source — inspect raw file and fix syntax first"
    else:
        rename_warn = "PARTIAL REGEX — verify callers manually before edit/rename"
    static_lines.append(
        f"ACCURACY: parser={parser_mode} | scope=NAVIGATE_ONLY ({rename_warn}) "
        f"| truncated={trunc_txt} | reexport_involved={reexp_txt}"
    )

    static_prefix = "\n".join(static_lines)

    # -----------------------------------------------------------------------
    # Render Blok 2: [VOLATILE_TAIL] (Selalu di ekor agar KV-cache prefix stabil)
    # -----------------------------------------------------------------------
    volatile_lines: list[str] = [
        "[VOLATILE_TAIL]",
        f"CONTEXT: branch={cur_branch} | head={git_ctx['head']}",
    ]
    if ktp_volatile:
        volatile_lines.append(ktp_volatile)

    if landmines:
        volatile_lines.append(f"LANDMINES ({len(landmines)} from Karjimut Vault RO):")
        for lm in landmines:
            rep = f" [replaced #{lm['supersedes_id']}]" if lm.get("supersedes_id") else ""
            prov_lbl = f" | {lm['provenance']}" if lm.get("provenance") else ""
            drift_lbl = " [AST_DRIFT]" if lm.get("has_drift") else ""
            volatile_lines.append(
                f"  ! [#{lm['id']}{prov_lbl} | conf={lm['confidence']} | {lm['tag_masalah']}]{rep}{drift_lbl} {lm['solusi_paten']}"
            )
    else:
        volatile_lines.append("LANDMINES: (none)")

    if dead_ends_evaluated:
        volatile_lines.append(f"DEAD_END_GUARD ({len(dead_ends_evaluated)} active):")
        for de in dead_ends_evaluated:
            sev = de["severity"]
            if sev == "BLOCK":
                label = "⛔ JANGAN ULANGI (branch & env sama)"
            elif sev == "BRANCH_DIFF":
                label = f"⚠️ PERNAH GAGAL di branch '{de['git_branch']}' (berbeda dari '{cur_branch}') — verifikasi ulang"
            else:
                label = "⚠️ PERNAH GAGAL (env/dependensi berubah — verifikasi ulang)"
            prov = f"@{de['commit_sha']}" if de.get("commit_sha") else ""
            volatile_lines.append(
                f"  - [DE#{de['id']}{prov}] {label} | err={de['error_sig']} | coba={de['approach']} | alasan={de['reason']}"
            )
    else:
        volatile_lines.append("DEAD_END_GUARD: (none)")

    volatile_tail = "\n".join(volatile_lines)
    card_text = f"{static_prefix}\n\n{volatile_tail}"

    static_tokens = hitung_token(static_prefix)
    volatile_tokens = hitung_token(volatile_tail)
    card_tokens = hitung_token(card_text)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    return {
        "rel_path": rel_path,
        "kode_proyek": kode,
        "git_branch": cur_branch,
        "git_head": git_ctx["head"],
        "env_fingerprint": current_fp,
        "parser_mode": parser_mode,
        "pagerank": pr_val,
        "is_reexport_hub": is_reexport_hub,
        "reexported_by": reexported_by,
        "static_prefix": static_prefix,
        "volatile_tail": volatile_tail,
        "card_text": card_text,
        "static_tokens": static_tokens,
        "volatile_tokens": volatile_tokens,
        "card_tokens": card_tokens,
        "constants_count": len(constants),
        "symbols_count": len(code_symbols),
        "direct_callers_count": len(direct_sorted),
        "transitive_callers_count": len(trans_sorted),
        "callers_count": len(all_callers_sorted),
        "couplings_count": len(couplings),
        "landmines_count": len(landmines),
        "dead_ends_count": len(dead_ends_evaluated),
        "symbols": all_symbols,
        "callers": callers_shown,
        "all_caller_paths": [c["source_path"] for c in all_callers_sorted],
        "couplings": couplings,
        "landmines": landmines,
        "dead_ends": dead_ends_evaluated,
        "elapsed_ms": elapsed_ms,
    }
