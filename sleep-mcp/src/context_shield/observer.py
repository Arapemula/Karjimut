"""Lossless Observation Offload (`exec` + `get`) + Auto-Lookup Vault & Dead-End Guard.

v0.2.0 ("Cut Around Failures, Never Through Them"):
  - Pola `tee`: seluruh output mentah (tersanitasi secret) disimpan ke DB sidecar DAN file
    `.karjimut/logs/<obs_id>.log` agar dapat dibaca langsung via `read_file` atau `get`.
  - Mode `AUTO_RAW`: output pendek (`<= 400` token default) tidak dikompres sama sekali
    supaya bebas friksi dan 0 kehilangan konteks.
  - Blok error utuh `±3` baris (`grep -C 3` + budget dinamis ~650 token): mempertahankan
    seluruh `AssertionError`, diff *Expected vs Actual*, dan lokasi `file:line` pada Turn 1.
  - Deteksi warning / `skipped` / `0 tests` walau `exit_code == 0` agar regresi diam-diam tidak tersembunyi.
"""

from __future__ import annotations

import re
import secrets
import subprocess
import time
from pathlib import Path
from typing import Any, Sequence

from .bridge import (
    cari_db_karjimut,
    cari_solusi_ro,
    hitung_token,
    normalisasi_kode_proyek,
    pisahkan_noise,
    sanitasi_teks,
)
from .preflight import compute_env_fingerprint, get_git_context
from .store import (
    find_matching_dead_ends,
    get_obs_log_dir,
    get_observation,
    get_sidecar_db_path,
    save_observation,
    sidecar_conn,
)

DEFAULT_AUTO_RAW_TOKENS = 400
DEFAULT_ERROR_BUDGET_TOKENS = 650

_RE_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

_RE_FAIL_ANCHOR = re.compile(
    r"(?:^\s*(?:FAILED|ERROR|FAIL:|E\s{1,}|>+\s|Traceback \(most recent call last\)|"
    r"_{3,}\s*\S+\s*_{3,}|={3,}\s*FAILURES\s*={3,}|npm ERR!|error\[E\d+\]|FAIL\s+)|"
    r"\b[A-Z]\w*(?:Error|Exception|Warning)\s*:|\bAssertionError\b|\bExpected\b.*\bActual\b|"
    r"assert\s+.+\s*(?:==|!=|in|is)\s*)",
    re.I,
)
_RE_SUMMARY_LINE = re.compile(
    r"(?:^Ran \d+ tests?|^OK(?:\s*\(|$)|^FAILED\s*\(|={3,}.*(?:passed|failed|error|skipped).*={3,}|"
    r"(?<![A-Za-z0-9_])\d+\s+(?:passed|failed)\b|Build succeeded|Build FAILED|collected \d+ items?)",
    re.I,
)
_RE_PASSING_NOISE = re.compile(
    r"(?:^\s*\S+::\S+\s+PASSED\b|\.{3}\s+ok\s*$|^\s*INFO:\s+processing\b)",
    re.I,
)
_RE_WARNING_SIGNAL = re.compile(
    r"(?:\b(?:SyntaxWarning|DeprecationWarning|UserWarning|RuntimeWarning|FutureWarning|ResourceWarning)\b|"
    r"^\s*WARNING:|(?:\b\d+\s+skipped\b|\bxfailed\b|\b0\s+tests\b|NO TESTS RAN|collected 0 items))",
    re.I,
)


def _strip_ansi(teks: str) -> str:
    return _RE_ANSI_ESCAPE.sub("", teks) if "\x1b" in teks else teks


def _make_obs_id(command_str: str, raw_output: str) -> str:
    # Pakai entropy acak kriptografis agar 100% bebas tabrakan meski 24 thread paralel dalam 1 tick Windows
    return "obs_" + secrets.token_hex(4)


def _merge_windows(anchors: list[int], total_lines: int, pad: int = 3) -> list[tuple[int, int]]:
    """Menggabungkan rentang `anchor ± pad` (1-indexed inklusif) yang tumpang tindih."""
    if not anchors:
        return []
    intervals = [(max(1, a - pad), min(total_lines, a + pad)) for a in sorted(set(anchors))]
    merged: list[tuple[int, int]] = [intervals[0]]
    for start, end in intervals[1:]:
        p_start, p_end = merged[-1]
        if start <= p_end + 1:
            merged[-1] = (p_start, max(p_end, end))
        else:
            merged.append((start, end))
    return merged


def _extract_failure_blocks(
    raw_output: str,
    *,
    pad: int = 3,
    budget_tokens: int = DEFAULT_ERROR_BUDGET_TOKENS,
) -> tuple[list[str], str, int, int, bool]:
    """Mengekstrak blok error utuh dengan padding `±pad` baris tanpa memotong di tengah assertion.

    Returns:
        `(rendered_lines, query_seed, shown_blocks, total_blocks, was_clipped)`
    """
    lines = raw_output.splitlines()
    total = len(lines)
    if total == 0:
        return ["(no output)"], "", 0, 0, False

    _, err_lines, _ = pisahkan_noise(raw_output)

    anchors: list[int] = []
    summary_indices: list[int] = []
    for idx, ln in enumerate(lines, 1):
        if _RE_PASSING_NOISE.search(ln):
            continue
        if _RE_SUMMARY_LINE.search(ln):
            summary_indices.append(idx)
            anchors.append(idx)
        elif _RE_FAIL_ANCHOR.search(ln):
            anchors.append(idx)

    # Fallback: jika gagal tapi tidak ada pola baku, ambil 15 baris terakhir
    if not anchors:
        start_tail = max(1, total - 14)
        tail_lines = [f"L{i:04d}: {lines[i - 1][:240]}" for i in range(start_tail, total + 1) if lines[i - 1].strip()]
        seed = " ".join(ln.strip() for ln in lines[start_tail - 1 :] if ln.strip())[:300]
        return tail_lines or ["(no output)"], seed, 1, 1, False

    windows = _merge_windows(anchors, total, pad=pad)
    blocks: list[list[str]] = []
    for s_idx, e_idx in windows:
        blk: list[str] = []
        for ln_no in range(s_idx, e_idx + 1):
            raw_ln = lines[ln_no - 1]
            # Buang noise baris lulus hanya bila berada di tepi padding (bukan anchor utama)
            if _RE_PASSING_NOISE.search(raw_ln) and ln_no not in anchors:
                continue
            clipped = raw_ln[:240] + ("..." if len(raw_ln) > 240 else "")
            blk.append(f"L{ln_no:04d}: {clipped}")
        if blk:
            blocks.append(blk)

    # Prioritaskan blok terakhir (traceback akar & ringkasan gagal) hingga budget tercapai
    chosen_rev: list[list[str]] = []
    used_tokens = 0
    block_clipped = False
    for blk in reversed(blocks):
        blk_text = "\n".join(blk)
        blk_tok = hitung_token(blk_text)
        rem_budget = budget_tokens - used_tokens
        if blk_tok <= rem_budget:
            chosen_rev.append(blk)
            used_tokens += blk_tok
            continue
        # Jika blok melebihi sisa budget, pangkas head+tail selama sisa budget masih memadai (atau blok pertama)
        if not chosen_rev or rem_budget >= 160:
            block_clipped = True
            eff_budget = max(160, rem_budget)
            head_cap = max(40, eff_budget // 3)
            head_part: list[str] = []
            h_used = 0
            for ln in blk[:6]:
                lt = hitung_token(ln)
                if len(head_part) >= 2 and h_used + lt > head_cap:
                    break
                head_part.append(ln)
                h_used += lt
            tail_budget = max(80, eff_budget - h_used - 25)
            tail_rev: list[str] = []
            t_used = 0
            for ln in reversed(blk[len(head_part) :]):
                lt = hitung_token(ln)
                if tail_rev and t_used + lt > tail_budget:
                    break
                tail_rev.append(ln)
                t_used += lt
            tail_part = list(reversed(tail_rev))
            omitted = max(0, len(blk) - len(head_part) - len(tail_part))
            clipped_blk = (
                head_part
                + ([f"  ... ({omitted} error lines omitted within budget) ..."] if omitted else [])
                + tail_part
            )
            chosen_rev.append(clipped_blk)
            used_tokens += hitung_token("\n".join(clipped_blk))
        break
    chosen = list(reversed(chosen_rev))

    rendered: list[str] = []
    for b_i, blk in enumerate(chosen):
        if b_i > 0:
            rendered.append("  --")
        for ln in blk:
            rendered.append(f"  {ln}")

    # Susun query seed untuk auto-lookup `laci_arsip`
    seed_parts: list[str] = list(err_lines[:4])
    if not seed_parts:
        for idx in anchors[-6:]:
            seed_parts.append(lines[idx - 1].strip())
    query_seed = " ".join(seed_parts)[:400]

    return rendered, query_seed, len(chosen), len(blocks), block_clipped


def _extract_success_highlights(raw_output: str, max_lines: int = 6) -> tuple[list[str], list[str]]:
    """Mengekstrak ringkasan command sukses PLUS baris warning/skipped agar tidak tersembunyi."""
    lines = [ln.rstrip() for ln in raw_output.splitlines() if ln.strip()]
    if not lines:
        return ["(no output)"], []

    warnings_found: list[str] = []
    for ln in lines:
        if _RE_WARNING_SIGNAL.search(ln):
            clean = ln.strip()[:220]
            if clean not in warnings_found:
                warnings_found.append(clean)

    summary = [
        ln.strip()
        for ln in lines
        if _RE_SUMMARY_LINE.search(ln) and not _RE_PASSING_NOISE.search(ln)
    ]
    chosen = summary[-max_lines:] if summary else [ln.strip() for ln in lines[-max_lines:]]
    summary_out = [ln[:220] + ("..." if len(ln) > 220 else "") for ln in chosen]
    return summary_out, warnings_found[:6]


def build_observation_stub(
    *,
    obs_id: str,
    command_str: str,
    exit_code: int,
    raw_output: str,
    raw_log_path: str = "",
    vault_hits: list[dict[str, Any]] | None = None,
    dead_ends: list[dict[str, Any]] | None = None,
    current_fp: str = "",
    current_branch: str = "",
    auto_raw_threshold: int = DEFAULT_AUTO_RAW_TOKENS,
    error_budget_tokens: int = DEFAULT_ERROR_BUDGET_TOKENS,
) -> dict[str, Any]:
    """Menyusun keluaran observasi (`AUTO_RAW` bila pendek, atau stub lossless `±3` baris)."""
    raw_clean = _strip_ansi(sanitasi_teks(raw_output))
    raw_lines = len(raw_clean.splitlines())
    raw_tokens = hitung_token(raw_clean)

    # Susun anotasi Karjimut Vault & Dead-End (dipakai di AUTO_RAW maupun stub terkompresi)
    advisory_lines: list[str] = []
    if exit_code != 0 and vault_hits:
        top = vault_hits[0]
        rep = f" [replaced #{top['supersedes_id']}]" if top.get("supersedes_id") else ""
        advisory_lines.append(
            f"[KARJIMUT_VAULT #{top['id']} | conf={top['confidence']} | {top['tag_masalah']}]{rep} "
            f"{top['solusi_paten']}"
        )
    if exit_code != 0 and dead_ends:
        for de in dead_ends[:2]:
            de_br = str(de.get("git_branch") or "").strip()
            same_br = (not de_br) or (de_br == current_branch)
            same_env = bool(de.get("env_fingerprint")) and (str(de["env_fingerprint"]) == current_fp)
            if not same_br:
                tag = f"⚠️ PERNAH GAGAL di branch '{de_br}'"
            elif same_env:
                tag = "⛔ JANGAN ULANGI"
            else:
                tag = "⚠️ PERNAH GAGAL (env berubah)"
            advisory_lines.append(
                f"[DEAD_END #{de['id']}] {tag}: {de['approach']} ({de['reason']})"
            )

    # Mode AUTO_RAW: output pendek (<= threshold) TIDAK dikompres sama sekali!
    if auto_raw_threshold > 0 and raw_tokens <= auto_raw_threshold:
        parts: list[str] = [raw_clean] if raw_clean else ["(no output)"]
        if advisory_lines:
            parts.extend(advisory_lines)
        parts.append(f"[{obs_id} AUTO_RAW exit={exit_code}]")
        stub_output = "\n".join(parts)
        stub_tokens = hitung_token(stub_output)
        honest_pct = round(((raw_tokens - stub_tokens) / raw_tokens) * 100.0, 2) if raw_tokens > 0 else 0.0
        auto_warn_cnt = len(_extract_success_highlights(raw_clean)[1]) if exit_code == 0 else 0
        return {
            "obs_id": obs_id,
            "command": sanitasi_teks(command_str),
            "exit_code": int(exit_code),
            "raw_output": raw_clean,
            "stub_output": stub_output,
            "raw_lines": raw_lines,
            "raw_tokens": raw_tokens,
            "stub_tokens": stub_tokens,
            "tokens_saved": raw_tokens - stub_tokens,
            "savings_pct": honest_pct,
            "was_auto_raw": True,
            "truncated_failures": False,
            "warnings_count": auto_warn_cnt,
        }

    body_block: list[str] = []
    truncated_failures = False
    warnings_count = 0

    if exit_code == 0:
        summary_lines, warn_lines = _extract_success_highlights(raw_clean)
        warnings_count = len(warn_lines)
        if warn_lines:
            body_block.append(f"  [WARNINGS/SKIPS ({len(warn_lines)})]:")
            for wl in warn_lines:
                body_block.append(f"    ! {wl}")
        for ln in summary_lines:
            body_block.append(f"  {ln}")
    else:
        fail_lines, _, shown_blk, total_blk, was_clipped = _extract_failure_blocks(
            raw_clean, pad=3, budget_tokens=error_budget_tokens
        )
        body_block.extend(fail_lines)
        if total_blk > shown_blk or was_clipped:
            truncated_failures = True
            if total_blk > shown_blk:
                body_block.append(
                    f"  [TRUNCATED_FAILURES: showing {shown_blk}/{total_blk} failure blocks — inspect full log before guessing]"
                )
            else:
                body_block.append(
                    "  [TRUNCATED_FAILURES: oversized error block clipped to token budget — inspect full log before guessing]"
                )

    body_block.extend(advisory_lines)

    log_note = f" | Full log: {raw_log_path}" if raw_log_path else ""
    body_block.append(
        f"Retrieve raw: karjimut shield get {obs_id} --lines 1:80{log_note}"
    )

    body_text = "\n".join(body_block)
    # Konvergensi 2-pass agar angka token & persentase di header identik persis dengan `stub_tokens`
    est_stub_tokens = hitung_token(body_text) + 28
    stub_output = ""
    stub_tokens = est_stub_tokens
    for _ in range(3):
        saved_pct = round(((raw_tokens - est_stub_tokens) / raw_tokens) * 100.0, 1) if raw_tokens > 0 else 0.0
        sign = "-" if saved_pct >= 0 else "+"
        header = (
            f"[OBS {obs_id} | exit={exit_code} | {raw_lines} lines | "
            f"{raw_tokens} -> {est_stub_tokens} tok ({sign}{abs(saved_pct)}%)]"
        )
        stub_output = f"{header}\n{body_text}"
        stub_tokens = hitung_token(stub_output)
        if stub_tokens == est_stub_tokens:
            break
        est_stub_tokens = stub_tokens

    return {
        "obs_id": obs_id,
        "command": sanitasi_teks(command_str),
        "exit_code": int(exit_code),
        "raw_output": raw_clean,
        "stub_output": stub_output,
        "raw_lines": raw_lines,
        "raw_tokens": raw_tokens,
        "stub_tokens": stub_tokens,
        "tokens_saved": raw_tokens - stub_tokens,
        "savings_pct": round(((raw_tokens - stub_tokens) / raw_tokens) * 100.0, 2) if raw_tokens > 0 else 0.0,
        "was_auto_raw": False,
        "truncated_failures": truncated_failures,
        "warnings_count": warnings_count,
    }


def store_raw_observation(
    workspace: str | Path,
    command_str: str,
    exit_code: int,
    raw_output: str,
    *,
    db_path: str | None = None,
    karjimut_db_path: str | None = None,
    kode_proyek: str | None = None,
    target_path: str = "",
    auto_raw_threshold: int = DEFAULT_AUTO_RAW_TOKENS,
    error_budget_tokens: int = DEFAULT_ERROR_BUDGET_TOKENS,
) -> dict[str, Any]:
    """Menyimpan output command ke DB + disk (`tee`) + auto-lookup Karjimut Vault & Dead-End."""
    ws = Path(workspace).resolve()
    sidecar_db = get_sidecar_db_path(ws, db_path)
    obs_id = _make_obs_id(command_str, raw_output)
    kode = normalisasi_kode_proyek(kode_proyek or ws.name)
    git_ctx = get_git_context(ws)

    # Ambil daftar file impor langsung dari indeks bila tersedia agar env_fingerprint selaras
    resolved_target = ""
    deps: list[str] = []
    if target_path:
        try:
            from .preflight import resolve_target_rel_path

            resolved_target = resolve_target_rel_path(ws, target_path, sidecar_db)
        except Exception:
            norm_t = str(target_path).replace("\\", "/").strip()
            while norm_t.startswith("./"):
                norm_t = norm_t[2:]
            resolved_target = norm_t.lstrip("/")
        if resolved_target and sidecar_db.is_file():
            with sidecar_conn(sidecar_db, read_only=True) as conn:
                deps = [
                    str(r["target_path"])
                    for r in conn.execute(
                        "SELECT DISTINCT target_path FROM edges WHERE source_path = ? AND edge_type = 'IMPORT' LIMIT 8",
                        (resolved_target,),
                    ).fetchall()
                ]
    current_fp = compute_env_fingerprint(ws, resolved_target or target_path, imported_files=deps, git_ctx=git_ctx)

    # Persist log mentah ke disk (pola `tee`) setelah sanitasi secret & strip ANSI escape codes
    raw_clean = _strip_ansi(sanitasi_teks(raw_output))
    log_dir = get_obs_log_dir(sidecar_db)
    raw_log_path = ""
    try:
        if not sidecar_db.parent.is_symlink() and not log_dir.is_symlink():
            log_dir.mkdir(parents=True, exist_ok=True)
            log_file = log_dir / f"{obs_id}.log"
            if not log_file.is_symlink() and log_file.resolve().is_relative_to(log_dir.resolve()):
                log_file.write_text(raw_clean, encoding="utf-8")
                try:
                    raw_log_path = log_file.relative_to(ws).as_posix()
                except ValueError:
                    # Jangan pernah membocorkan path absolut/username OS saat DB sidecar berada di folder temp
                    raw_log_path = f"logs/{log_file.name}"
    except OSError:
        raw_log_path = ""

    vault_hits: list[dict[str, Any]] = []
    dead_ends: list[dict[str, Any]] = []
    if exit_code != 0:
        _, query_seed, _, _, _ = _extract_failure_blocks(raw_clean, pad=1, budget_tokens=300)
        core_db = cari_db_karjimut(ws, explicit_path=karjimut_db_path)
        vault_hits = cari_solusi_ro(core_db, kode, query_seed, limit=2, path_workspace=ws)
        with sidecar_conn(sidecar_db) as conn:
            dead_ends = find_matching_dead_ends(
                conn,
                error_text=f"{query_seed}\n{raw_clean[-1500:]}",
                target_path=target_path,
                current_branch=git_ctx["branch"],
                limit=3,
            )

    bundle = build_observation_stub(
        obs_id=obs_id,
        command_str=command_str,
        exit_code=exit_code,
        raw_output=raw_clean,
        raw_log_path=raw_log_path,
        vault_hits=vault_hits,
        dead_ends=dead_ends,
        current_fp=current_fp,
        current_branch=git_ctx["branch"],
        auto_raw_threshold=auto_raw_threshold,
        error_budget_tokens=error_budget_tokens,
    )

    with sidecar_conn(sidecar_db) as conn:
        save_observation(
            conn,
            obs_id=bundle["obs_id"],
            command=bundle["command"],
            exit_code=bundle["exit_code"],
            raw_output=bundle["raw_output"],
            stub_output=bundle["stub_output"],
            raw_tokens=bundle["raw_tokens"],
            stub_tokens=bundle["stub_tokens"],
            raw_lines=bundle["raw_lines"],
            raw_log_path=str((log_dir / f"{obs_id}.log").resolve()) if raw_log_path else "",
            was_auto_raw=bool(bundle["was_auto_raw"]),
        )

    return {
        **bundle,
        "raw_log_path": raw_log_path,
        "vault_hits": vault_hits,
        "dead_ends": dead_ends,
        "db_path": str(sidecar_db),
    }


def run_and_observe(
    command: Sequence[str] | str,
    workspace: str | Path,
    *,
    db_path: str | None = None,
    karjimut_db_path: str | None = None,
    kode_proyek: str | None = None,
    target_path: str = "",
    timeout: float = 120.0,
    auto_raw_threshold: int = DEFAULT_AUTO_RAW_TOKENS,
    error_budget_tokens: int = DEFAULT_ERROR_BUDGET_TOKENS,
) -> dict[str, Any]:
    """Menjalankan command terminal, menyimpan output mentah via `tee`+SQLite, & menyusun stub."""
    ws = Path(workspace).resolve()
    t0 = time.perf_counter()
    use_shell = isinstance(command, str)
    cmd_str = command if isinstance(command, str) else " ".join(command)

    try:
        proc = subprocess.run(
            command,
            cwd=str(ws),
            shell=use_shell,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        exit_code = int(proc.returncode)
        combined = proc.stdout or ""
        if proc.stderr:
            combined = f"{combined}\n{proc.stderr}" if combined else proc.stderr
    except subprocess.TimeoutExpired as exc:
        exit_code = 124
        out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        combined = f"{out}\n{err}\nTimeoutError: Command exceeded {timeout}s timeout.".strip()
    except OSError as exc:
        exit_code = 127
        combined = f"OSError: {exc}"

    result = store_raw_observation(
        ws,
        cmd_str,
        exit_code,
        combined,
        db_path=db_path,
        karjimut_db_path=karjimut_db_path,
        kode_proyek=kode_proyek,
        target_path=target_path,
        auto_raw_threshold=auto_raw_threshold,
        error_budget_tokens=error_budget_tokens,
    )
    result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    return result


_RE_UNSAFE_QUANTIFIER = re.compile(r"\([^)]*[+*][^)]*\)[+*]|\{[0-9]+,[0-9]*\}\s*[+*]")


def _compile_safe_grep(grep: str) -> re.Pattern[str]:
    """Kompilasi pola grep tahan ReDoS; fallback ke literal bila terlalu panjang atau berisiko backtracking."""
    raw = str(grep or "")
    if len(raw) > 200 or _RE_UNSAFE_QUANTIFIER.search(raw):
        return re.compile(re.escape(raw), re.I)
    try:
        return re.compile(raw, re.I)
    except re.error:
        return re.compile(re.escape(raw), re.I)


def retrieve_observation(
    obs_id: str,
    workspace: str | Path,
    *,
    db_path: str | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    grep: str | None = None,
    max_lines: int = 80,
) -> dict[str, Any]:
    """Menarik potongan baris mentah secara lossless dari `observations` via handle ID."""
    ws = Path(workspace).resolve()
    sidecar_db = get_sidecar_db_path(ws, db_path)
    with sidecar_conn(sidecar_db) as conn:
        row = get_observation(conn, obs_id)
    if row is None:
        raise LookupError(f"Observation '{obs_id}' tidak ditemukan di {sidecar_db}.")

    all_lines = str(row["raw_output"] or "").splitlines()
    total_lines = len(all_lines)
    s_idx = max(1, int(start_line)) if start_line is not None else 1
    e_idx = min(total_lines, int(end_line)) if end_line is not None else total_lines

    selected: list[tuple[int, str]] = []
    if s_idx <= e_idx:
        pattern: re.Pattern[str] | None = None
        if grep:
            pattern = _compile_safe_grep(grep)
        for lineno in range(s_idx, e_idx + 1):
            text = all_lines[lineno - 1]
            if pattern is None or pattern.search(text):
                selected.append((lineno, text))

    truncated = len(selected) > max_lines
    shown = selected[:max_lines]
    rendered_lines = [
        f"[OBS {row['obs_id']} | exit={row['exit_code']} | showing {len(shown)}/{len(selected)} matched lines (total={total_lines})]"
    ]
    for lineno, text in shown:
        rendered_lines.append(f"L{lineno:04d}: {text}")
    if truncated:
        next_start = shown[-1][0] + 1
        rendered_lines.append(
            f"... ({len(selected) - len(shown)} more lines; continue with --lines {next_start}:{e_idx})"
        )

    content = "\n".join(rendered_lines)
    return {
        "obs_id": row["obs_id"],
        "exit_code": int(row["exit_code"]),
        "total_lines": total_lines,
        "matched_lines": len(selected),
        "shown_lines": len(shown),
        "truncated": truncated,
        "raw_log_path": str(row.get("raw_log_path") or ""),
        "content": content,
        "tokens": hitung_token(content),
    }
