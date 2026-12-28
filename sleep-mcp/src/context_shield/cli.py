"""CLI terpadu Karjimut Context Shield (`index`, `preflight`, `exec`, `get`, `dead-end`, `stats`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .indexer import build_index
from .observer import DEFAULT_AUTO_RAW_TOKENS, retrieve_observation, run_and_observe
from .preflight import compute_env_fingerprint, generate_preflight, get_git_context, resolve_target_rel_path
from .store import (
    add_dead_end,
    get_sidecar_db_path,
    get_stats,
    list_dead_ends,
    resolve_dead_end,
    sidecar_conn,
)


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _parse_line_range(spec: str | None) -> tuple[int | None, int | None]:
    if not spec:
        return None, None
    raw = spec.strip()
    if raw.startswith("-"):
        raise ValueError("Nomor baris harus >= 1.")
    if ":" in raw or "-" in raw:
        sep = ":" if ":" in raw else "-"
        parts = raw.split(sep)
        if len(parts) != 2:
            raise ValueError(f"Format rentang baris tidak valid: '{spec}' (gunakan start:end atau start-end).")
        start = int(parts[0].strip()) if parts[0].strip() else None
        end = int(parts[1].strip()) if parts[1].strip() else None
        if start is None and end is None:
            raise ValueError(f"Rentang baris kosong: '{spec}'.")
        if start is not None and start < 1:
            raise ValueError("Baris awal harus >= 1.")
        if end is not None and end < 1:
            raise ValueError("Baris akhir harus >= 1.")
        if start is not None and end is not None and end < start:
            raise ValueError(f"Rentang baris tidak valid: {start}:{end} (akhir < awal).")
        return start, end
    val = int(raw)
    if val < 1:
        raise ValueError("Nomor baris harus >= 1.")
    return val, val


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="karjimut shield",
        description="Karjimut Context Shield — Pre-Flight Context, Transitive Blast Radius, Branch-Aware Dead-End Guard, & Lossless Observation Offload.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    # 1. index
    p_idx = sub.add_parser("index", help="Bangun/perbarui indeks simbol AST, re-exports, PageRank, & git co-change.")
    p_idx.add_argument("--workspace", default=".", help="Direktori workspace target (default: .)")
    p_idx.add_argument("--db", default=None, help="Path eksplisit DB sidecar")
    p_idx.add_argument("--force", action="store_true", help="Paksa re-index semua file dan git log")
    p_idx.add_argument("--no-git", action="store_true", help="Lewati penambangan git co-change")
    p_idx.add_argument("--json", action="store_true", help="Keluarkan ringkasan dalam format JSON")

    # 2. preflight
    p_pre = sub.add_parser("preflight", help="Tampilkan Pre-Flight Context Card (cache-friendly + grounding) sebelum mengedit file.")
    p_pre.add_argument("target", help="Path file target (relatif, absolut, atau nama file unik)")
    p_pre.add_argument("--workspace", default=".", help="Direktori workspace target (default: .)")
    p_pre.add_argument("--db", default=None, help="Path eksplisit DB sidecar")
    p_pre.add_argument("--karjimut-db", default=None, help="Path eksplisit DB Karjimut (read-only)")
    p_pre.add_argument("--project", default=None, help="Kode proyek Karjimut (default: nama folder workspace)")
    p_pre.add_argument("--include-ktp", action="store_true", help="Sertakan KTP Core statis & meta volatil terpisah")
    p_pre.add_argument("--verbose", action="store_true", help="Tampilkan docstring & seluruh simbol privat secara penuh")
    p_pre.add_argument("--json", action="store_true", help="Keluarkan hasil dalam format JSON")

    # 3. exec
    p_ex = sub.add_parser("exec", help="Jalankan command, simpan log penuh (`tee`+DB), dan tampilkan AUTO_RAW atau stub hemat token.")
    p_ex.add_argument("--workspace", default=".", help="Direktori kerja command (default: .)")
    p_ex.add_argument("--db", default=None, help="Path eksplisit DB sidecar")
    p_ex.add_argument("--karjimut-db", default=None, help="Path eksplisit DB Karjimut (read-only)")
    p_ex.add_argument("--project", default=None, help="Kode proyek Karjimut")
    p_ex.add_argument("--file", default="", help="File terkait untuk pencocokan Dead-End Guard")
    p_ex.add_argument("--timeout", type=float, default=120.0, help="Batas waktu command dalam detik (default: 120)")
    p_ex.add_argument(
        "--auto-raw-tokens",
        type=int,
        default=DEFAULT_AUTO_RAW_TOKENS,
        help=f"Ambang AUTO_RAW tanpa kompresi (default: {DEFAULT_AUTO_RAW_TOKENS}; 0 = selalu kompres)",
    )
    p_ex.add_argument("--raw", action="store_true", help="Tetap cetak output mentah penuh setelah menyimpan observasi")
    p_ex.add_argument("--json", action="store_true", help="Keluarkan ringkasan JSON")
    p_ex.add_argument("command", nargs=argparse.REMAINDER, help="Command yang dijalankan (gunakan `-- <cmd>`)")

    # 4. get
    p_get = sub.add_parser("get", help="Tarik baris spesifik secara lossless dari observation handle.")
    p_get.add_argument("obs_id", help="ID observasi (contoh: obs_1a2b3c4d)")
    p_get.add_argument("--workspace", default=".", help="Direktori workspace (default: .)")
    p_get.add_argument("--db", default=None, help="Path eksplisit DB sidecar")
    p_get.add_argument("--lines", default=None, help="Rentang baris 1-indexed, mis. 1:80 atau 40-120")
    p_get.add_argument("--grep", default=None, help="Filter regex/substring (case-insensitive)")
    p_get.add_argument("--max-lines", type=int, default=80, help="Batas baris keluaran per tarikan (default: 80)")

    # 5. dead-end
    p_de = sub.add_parser("dead-end", help="Kelola Dead-End Graveyard (memori negatif branch-aware).")
    de_sub = p_de.add_subparsers(dest="de_cmd", required=True)

    p_de_add = de_sub.add_parser("add", help="Catat pendekatan gagal baru beserta provenance branch/commit.")
    p_de_add.add_argument("--error", required=True, help="Signature/nama error singkat")
    p_de_add.add_argument("--approach", required=True, help="Pendekatan yang sudah dicoba & gagal")
    p_de_add.add_argument("--reason", required=True, help="Alasan singkat kegagalan")
    p_de_add.add_argument("--file", default="", help="Path file terkait (opsional)")
    p_de_add.add_argument("--ttl-days", type=int, default=7, help="Masa berlaku hari (default: 7)")
    p_de_add.add_argument("--workspace", default=".", help="Direktori workspace (default: .)")
    p_de_add.add_argument("--db", default=None, help="Path eksplisit DB sidecar")

    p_de_list = de_sub.add_parser("list", help="Tampilkan daftar dead-end.")
    p_de_list.add_argument("--file", default=None, help="Filter berdasarkan path file")
    p_de_list.add_argument("--branch", default=None, help="Filter berdasarkan branch git")
    p_de_list.add_argument("--all", action="store_true", help="Sertakan status RESOLVED & STALE")
    p_de_list.add_argument("--workspace", default=".", help="Direktori workspace (default: .)")
    p_de_list.add_argument("--db", default=None, help="Path eksplisit DB sidecar")

    p_de_res = de_sub.add_parser("resolve", help="Tandai dead-end sudah terpecahkan (RESOLVED).")
    p_de_res.add_argument("id", type=int, help="ID dead-end")
    p_de_res.add_argument("--workspace", default=".", help="Direktori workspace (default: .)")
    p_de_res.add_argument("--db", default=None, help="Path eksplisit DB sidecar")

    # 6. stats
    p_st = sub.add_parser("stats", help="Tampilkan metrik ROI penghematan token & status indeks sidecar.")
    p_st.add_argument("--workspace", default=".", help="Direktori workspace (default: .)")
    p_st.add_argument("--db", default=None, help="Path eksplisit DB sidecar")
    p_st.add_argument("--json", action="store_true", help="Keluarkan hasil dalam format JSON")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cmd == "index":
        res = build_index(args.workspace, db_path=args.db, force=args.force, mine_git=not args.no_git)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            git_p = res["git_cochanges"].get("pairs", 0)
            print(
                f"[Context Shield Index] {res['files_total']} files "
                f"(updated={res['files_updated']}, skipped={res['files_skipped']}, removed={res['files_removed']}) | "
                f"symbols={res['symbols_total']} | edges={res['edges_total']} | "
                f"reexports={res.get('reexports_total', 0)} | co-change={git_p} | {res['elapsed_ms']} ms"
            )
        return 0

    if args.cmd == "preflight":
        try:
            res = generate_preflight(
                args.workspace,
                args.target,
                db_path=args.db,
                karjimut_db_path=args.karjimut_db,
                kode_proyek=args.project,
                include_ktp=args.include_ktp,
                verbose=args.verbose,
            )
        except (FileNotFoundError, ValueError) as exc:
            print(f"[Context Shield Error] {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(res["card_text"])
            print(
                f"\n[Meta: {res['card_tokens']} tok "
                f"(static={res['static_tokens']}, volatile={res['volatile_tokens']}) | {res['elapsed_ms']} ms]",
                file=sys.stderr,
            )
        return 0

    if args.cmd == "exec":
        cmd_parts = list(args.command)
        if cmd_parts and cmd_parts[0] == "--":
            cmd_parts = cmd_parts[1:]
        if not cmd_parts:
            print("[Context Shield Error] Command kosong. Contoh: exec -- python -m unittest", file=sys.stderr)
            return 2
        res = run_and_observe(
            cmd_parts,
            args.workspace,
            db_path=args.db,
            karjimut_db_path=args.karjimut_db,
            kode_proyek=args.project,
            target_path=args.file,
            timeout=args.timeout,
            auto_raw_threshold=args.auto_raw_tokens,
        )
        if args.json:
            slim = {k: v for k, v in res.items() if k != "raw_output"}
            print(json.dumps(slim, ensure_ascii=False, indent=2))
        elif args.raw:
            print(res["raw_output"])
            print(f"\n[Stored lossless as {res['obs_id']} | {res['raw_tokens']} tok]", file=sys.stderr)
        else:
            print(res["stub_output"])
        return int(res["exit_code"])

    if args.cmd == "get":
        try:
            s_ln, e_ln = _parse_line_range(args.lines)
            res = retrieve_observation(
                args.obs_id,
                args.workspace,
                db_path=args.db,
                start_line=s_ln,
                end_line=e_ln,
                grep=args.grep,
                max_lines=args.max_lines,
            )
        except (LookupError, ValueError) as exc:
            print(f"[Context Shield Error] {exc}", file=sys.stderr)
            return 1
        print(res["content"])
        return 0

    if args.cmd == "dead-end":
        ws = Path(args.workspace).resolve()
        sidecar_db = get_sidecar_db_path(ws, args.db)

        def _resolve_cli_rel(raw_f: str) -> str:
            try:
                return resolve_target_rel_path(ws, raw_f, sidecar_db)
            except FileNotFoundError:
                p = Path(raw_f)
                if p.is_absolute():
                    try:
                        return p.resolve().relative_to(ws).as_posix()
                    except ValueError as exc:
                        raise ValueError(f"File '{raw_f}' berada di luar workspace.") from exc
                norm = raw_f.replace("\\", "/")
                while norm.startswith("./"):
                    norm = norm[2:]
                if norm.startswith("/") or ".." in norm.split("/"):
                    raise ValueError(f"Path '{raw_f}' tidak diizinkan keluar dari workspace.")
                return norm

        if args.de_cmd == "add":
            rel = ""
            if args.file:
                try:
                    rel = _resolve_cli_rel(args.file)
                except ValueError as exc:
                    print(f"[Context Shield Error] {exc}", file=sys.stderr)
                    return 1
            git_ctx = get_git_context(ws)
            deps: list[str] = []
            if rel and sidecar_db.is_file():
                with sidecar_conn(sidecar_db) as conn:
                    deps = [
                        str(r["target_path"])
                        for r in conn.execute(
                            "SELECT DISTINCT target_path FROM edges WHERE source_path = ? AND edge_type = 'IMPORT' LIMIT 8",
                            (rel,),
                        ).fetchall()
                    ]
            fp = compute_env_fingerprint(ws, rel, imported_files=deps, git_ctx=git_ctx)
            ttl_val = max(0, min(365, int(args.ttl_days)))
            with sidecar_conn(sidecar_db) as conn:
                de_id = add_dead_end(
                    conn,
                    error_sig=args.error,
                    approach=args.approach,
                    reason=args.reason,
                    target_path=rel,
                    env_fingerprint=fp,
                    git_branch=git_ctx["branch"],
                    commit_sha=git_ctx["head"],
                    ttl_days=ttl_val,
                )
            print(
                f"[Dead-End #{de_id}] Tersimpan (file={rel or '*'}, branch={git_ctx['branch']}@{git_ctx['head']}, "
                f"fp={fp}, ttl={ttl_val}d)."
            )
            return 0

        if args.de_cmd == "list":
            if not sidecar_db.is_file():
                print("[Dead-End] Kosong.")
                return 0
            rel_filter = args.file
            if rel_filter:
                try:
                    rel_filter = _resolve_cli_rel(rel_filter)
                except ValueError as exc:
                    print(f"[Context Shield Error] {exc}", file=sys.stderr)
                    return 1
            with sidecar_conn(sidecar_db, read_only=True) as conn:
                items = list_dead_ends(conn, target_path=rel_filter, git_branch=args.branch, include_all=args.all)
            if not items:
                print("[Dead-End] Kosong.")
                return 0
            for it in items:
                prov = f"{it['git_branch']}@{it['commit_sha']}" if it.get("git_branch") else "-"
                print(
                    f"#{it['id']} [{it['status']} | {prov}] file={it['target_path'] or '*'} | "
                    f"err={it['error_sig']} | coba={it['approach']} | alasan={it['reason']}"
                )
            return 0

        if args.de_cmd == "resolve":
            with sidecar_conn(sidecar_db) as conn:
                ok = resolve_dead_end(conn, args.id)
            if ok:
                print(f"[Dead-End #{args.id}] Ditandai RESOLVED.")
                return 0
            print(f"[Dead-End #{args.id}] Tidak ditemukan.", file=sys.stderr)
            return 1

    if args.cmd == "stats":
        ws = Path(args.workspace).resolve()
        sidecar_db = get_sidecar_db_path(ws, args.db)
        if not sidecar_db.is_file():
            st = {
                "files_indexed": 0,
                "symbols_indexed": 0,
                "edges_indexed": 0,
                "reexports_indexed": 0,
                "co_change_pairs": 0,
                "observations_count": 0,
                "obs_auto_raw_count": 0,
                "obs_raw_tokens": 0,
                "obs_stub_tokens": 0,
                "obs_tokens_saved": 0,
                "obs_savings_pct": 0.0,
                "dead_ends_active": 0,
                "dead_ends_resolved": 0,
            }
        else:
            with sidecar_conn(sidecar_db, read_only=True) as conn:
                st = get_stats(conn)
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
        else:
            print(
                f"[Context Shield Stats]\n"
                f"  Indexed      : {st['files_indexed']} files, {st['symbols_indexed']} symbols, "
                f"{st['edges_indexed']} edges, {st['reexports_indexed']} reexports, "
                f"{st['co_change_pairs']} git co-change pairs\n"
                f"  Observations : {st['observations_count']} runs (auto_raw={st['obs_auto_raw_count']}) | "
                f"raw={st['obs_raw_tokens']:,} tok -> stub={st['obs_stub_tokens']:,} tok "
                f"(saved {st['obs_tokens_saved']:,} tok / {st['obs_savings_pct']}%)\n"
                f"  Dead-Ends    : {st['dead_ends_active']} active, {st['dead_ends_resolved']} resolved"
            )
        return 0

    return 0
