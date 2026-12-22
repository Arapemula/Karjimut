"""Benchmark Empiris Success-Adjusted Karjimut Context Shield v0.2.0 pada repositori Karjimut.

Tidak hanya mengukur % penghematan token, tetapi juga mengukur **kualitas sinyal** agar bebas
dari *Token Reduction Trap*:
  - Blast-Radius Recall (%) terhadap ground-truth pemanggil langsung + re-export hub.
  - Root-Cause Retention (%) pada Turn 1 (tanpa perlu panggilan `get` tambahan).
  - Penghematan Multi-Turn (5 turn) dengan diskon Prompt Caching 85% pada `[STATIC_PREFIX]`.
  - Ketahanan Dead-End Guard terhadap perubahan branch & file impor (0% false hard-block).
"""

from __future__ import annotations

import ast
import json
import sys
import tempfile
import time
import warnings
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from addons.context_shield.bridge import hitung_token  # noqa: E402
from addons.context_shield.indexer import build_index  # noqa: E402
from addons.context_shield.observer import retrieve_observation, run_and_observe, store_raw_observation  # noqa: E402
from addons.context_shield.preflight import compute_env_fingerprint, generate_preflight, get_git_context  # noqa: E402
from addons.context_shield.store import add_dead_end, sidecar_conn  # noqa: E402

TARGET_FILES: tuple[str, ...] = (
    "sleep-mcp/src/archive_manager.py",
    "sleep-mcp/src/run.py",
    "sleep-mcp/src/fts_search.py",
    "sleep-mcp/src/mcp_server.py",
    "sleep-mcp/src/config.py",
)


def _baseline_grep_callers(ws: Path, rel_path: str) -> str:
    stem = Path(rel_path).stem
    src_root = ws / "sleep-mcp" / "src"
    hits: list[str] = []
    if not src_root.is_dir():
        return ""
    for pyf in sorted(src_root.rglob("*.py")):
        rel = pyf.relative_to(ws).as_posix()
        if rel == rel_path:
            continue
        try:
            for idx, ln in enumerate(pyf.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if stem in ln:
                    hits.append(f"{rel}:{idx}: {ln.strip()}")
        except OSError:
            continue
    return "\n".join(hits)


def _ground_truth_src_callers(ws: Path, target_rel: str) -> set[str]:
    """Ground-truth AST independen untuk seluruh file di `sleep-mcp/src/` yang mengimpor `target_rel`
    baik secara langsung maupun lewat simbol yang di-re-export `consolidator.py`."""
    src_root = ws / "sleep-mcp" / "src"
    target_stem = Path(target_rel).stem
    target_tree = ast.parse((ws / target_rel).read_text(encoding="utf-8", errors="replace"))
    target_defs: set[str] = set()
    for n in target_tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            target_defs.add(n.name)
        elif isinstance(n, ast.Assign):
            for t in n.targets:
                if isinstance(t, ast.Name):
                    target_defs.add(t.id)
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
            target_defs.add(n.target.id)

    # Cek simbol target yang diimpor & diekspos oleh consolidator.py
    reexported_by_consolidator: set[str] = set()
    cons_path = src_root / "consolidator.py"
    if target_stem != "consolidator" and cons_path.is_file():
        c_tree = ast.parse(cons_path.read_text(encoding="utf-8", errors="replace"))
        for n in ast.walk(c_tree):
            if isinstance(n, ast.ImportFrom) and (n.module or "").endswith(target_stem):
                for a in n.names:
                    if a.name in target_defs:
                        reexported_by_consolidator.add(a.name)

    callers: set[str] = set()
    for pyf in sorted(src_root.rglob("*.py")):
        rel = pyf.relative_to(ws).as_posix()
        if rel == target_rel:
            continue
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                tree = ast.parse(pyf.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom):
                mod = n.module or ""
                if mod == target_stem or mod.endswith(f".{target_stem}"):
                    callers.add(rel)
                elif any(a.name == target_stem for a in n.names) and (
                    not mod or mod in ("src", "karjimut") or mod.endswith(".src")
                ):
                    callers.add(rel)
                elif (mod == "consolidator" or mod.endswith(".consolidator")) and reexported_by_consolidator:
                    if any(a.name in reexported_by_consolidator for a in n.names):
                        callers.add(rel)
            elif isinstance(n, ast.Import):
                for a in n.names:
                    if a.name == target_stem or a.name.endswith(f".{target_stem}"):
                        callers.add(rel)
    return callers


def _targeted_slice_tokens(ws: Path, rel_path: str, max_lines: int = 55) -> int:
    """Estimasi tak-bias token 55 baris berbasis kepadatan rata-rata seluruh file (bukan hanya import atas)."""
    text = (ws / rel_path).read_text(encoding="utf-8", errors="replace")
    total_lines = max(1, len(text.splitlines()))
    return round(hitung_token(text) * min(1.0, max_lines / total_lines))


def run_benchmark() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_db = Path(tmp) / "bench_workspace_index.db"

        idx_cold = build_index(REPO_ROOT, db_path=str(tmp_db), force=True, mine_git=True)
        idx_warm = build_index(REPO_ROOT, db_path=str(tmp_db), force=False, mine_git=True)
        # Sensor path temp absolut agar benchmark_report.json tidak memuat username/path lokal OS
        idx_cold = {**idx_cold, "db_path": "<temp>/bench_workspace_index.db"}
        idx_warm = {**idx_warm, "db_path": "<temp>/bench_workspace_index.db"}

        # -------------------------------------------------------------------
        # Skenario A: Navigasi Kode + Blast-Radius Recall + Multi-Turn Cache Cost
        # -------------------------------------------------------------------
        scen_a_rows: list[dict[str, Any]] = []
        gt_total = 0
        gt_matched = 0

        for rel in TARGET_FILES:
            full_text = (REPO_ROOT / rel).read_text(encoding="utf-8", errors="replace")
            grep_text = _baseline_grep_callers(REPO_ROOT, rel)
            baseline_tok = hitung_token(full_text) + hitung_token(grep_text)

            card = generate_preflight(
                REPO_ROOT,
                rel,
                db_path=str(tmp_db),
                include_ktp=True,
                auto_index=False,
            )
            gt_set = _ground_truth_src_callers(REPO_ROOT, rel)
            # Audit ketat: ukur Recall HANYA terhadap caller yang BENAR-BENAR TERCETAK di card_text!
            printed_src = {
                c["source_path"]
                for c in card["callers"]
                if c["source_path"].startswith("sleep-mcp/src/")
            }
            matched = gt_set & printed_src
            recall_pct = round((len(matched) / len(gt_set)) * 100.0, 1) if gt_set else 100.0
            gt_total += len(gt_set)
            gt_matched += len(matched)

            zoom_tok = card["card_tokens"] + _targeted_slice_tokens(REPO_ROOT, rel, max_lines=55)
            save_card_pct = round(((baseline_tok - card["card_tokens"]) / max(1, baseline_tok)) * 100.0, 2)
            save_zoom_pct = round(((baseline_tok - zoom_tok) / max(1, baseline_tok)) * 100.0, 2)

            # Simulasi efektif 5 turn (Turn 1 full + 4 turn cache read diskon 85% utk STATIC_PREFIX)
            eff_5turn_shield = round(
                card["static_tokens"] * (1 + 4 * 0.15) + card["volatile_tokens"] * 5 + _targeted_slice_tokens(REPO_ROOT, rel, 55) * 2
            )
            eff_5turn_base = round(baseline_tok * (1 + 4 * 0.15))

            scen_a_rows.append(
                {
                    "file": rel,
                    "lines": len(full_text.splitlines()),
                    "baseline_tokens": baseline_tok,
                    "preflight_tokens": card["card_tokens"],
                    "preflight_plus_zoom_tokens": zoom_tok,
                    "reduction_card_pct": save_card_pct,
                    "reduction_zoom_pct": save_zoom_pct,
                    "gt_callers": len(gt_set),
                    "matched_callers": len(matched),
                    "blast_radius_recall_pct": recall_pct,
                    "direct_callers": card["direct_callers_count"],
                    "transitive_callers": card["transitive_callers_count"],
                    "constants_exposed": card["constants_count"],
                    "git_couplings": card["couplings_count"],
                    "eff_5turn_base": eff_5turn_base,
                    "eff_5turn_shield": eff_5turn_shield,
                    "latency_ms": card["elapsed_ms"],
                }
            )

        overall_recall = round((gt_matched / max(1, gt_total)) * 100.0, 2)

        # -------------------------------------------------------------------
        # Skenario B: Observation Offload + Root-Cause Retention (%) pada Turn 1
        # -------------------------------------------------------------------
        scen_b_rows: list[dict[str, Any]] = []
        rc_total = 0
        rc_passed = 0

        # B1: Real `git log --stat -n 30`
        git_obs = run_and_observe(["git", "log", "--stat", "-n", "30"], REPO_ROOT, db_path=str(tmp_db))
        git_got = retrieve_observation(git_obs["obs_id"], REPO_ROOT, db_path=str(tmp_db), grep="archive_manager", max_lines=25)
        scen_b_rows.append(
            {
                "case": "Real `git log --stat -n 30`",
                "mode": "AUTO_RAW" if git_obs["was_auto_raw"] else "STUB+TEE",
                "raw_tokens": git_obs["raw_tokens"],
                "turn1_tokens": git_obs["stub_tokens"],
                "with_get_tokens": git_obs["stub_tokens"] + git_got["tokens"],
                "savings_turn1_pct": git_obs["savings_pct"],
                "root_cause_turn1": "N/A (info)",
            }
        )

        # B2: Real short `unittest` pass (ringkas) -> AUTO_RAW (0% pemotongan!)
        test_obs = run_and_observe(
            [sys.executable, "-m", "unittest", "discover", "-s", "addons/context_shield/tests"],
            REPO_ROOT,
            db_path=str(tmp_db),
        )
        rc_total += 1
        b2_ok = bool(test_obs["was_auto_raw"] and "OK" in test_obs["stub_output"])
        if b2_ok:
            rc_passed += 1
        scen_b_rows.append(
            {
                "case": "Real `unittest` pendek (AUTO_RAW guard)",
                "mode": "AUTO_RAW" if test_obs["was_auto_raw"] else "STUB+TEE",
                "raw_tokens": test_obs["raw_tokens"],
                "turn1_tokens": test_obs["stub_tokens"],
                "with_get_tokens": test_obs["stub_tokens"],
                "savings_turn1_pct": test_obs["savings_pct"],
                "root_cause_turn1": "PASS (100% utuh)" if b2_ok else "FAIL",
            }
        )

        # B3: Verbose exit=0 dengan SyntaxWarning & 2 skipped -> warning WAJIB muncul!
        warn_lines = [f"tests/test_unit_core.py::test_case_{i:03d} PASSED" for i in range(1, 140)]
        warn_lines.insert(30, "sleep-mcp/tests/benchmark.py:1104: SyntaxWarning: invalid escape sequence '\\l'")
        warn_lines.append("========================= 137 passed, 2 skipped in 4.10s =========================")
        warn_obs = store_raw_observation(REPO_ROOT, "pytest -v", exit_code=0, raw_output="\n".join(warn_lines), db_path=str(tmp_db))
        rc_total += 1
        b3_ok = ("SyntaxWarning" in warn_obs["stub_output"]) and ("2 skipped" in warn_obs["stub_output"])
        if b3_ok:
            rc_passed += 1
        scen_b_rows.append(
            {
                "case": "Exit=0 verbose dgn SyntaxWarning & 2 skipped",
                "mode": "STUB+WARN",
                "raw_tokens": warn_obs["raw_tokens"],
                "turn1_tokens": warn_obs["stub_tokens"],
                "with_get_tokens": warn_obs["stub_tokens"],
                "savings_turn1_pct": warn_obs["savings_pct"],
                "root_cause_turn1": "PASS (warn+skip utuh)" if b3_ok else "FAIL",
            }
        )

        # B4: Failing 165-test pytest dengan OperationalError + Dead-End Guard
        git_ctx = get_git_context(REPO_ROOT)
        fp_am = compute_env_fingerprint(REPO_ROOT, "sleep-mcp/src/archive_manager.py", git_ctx=git_ctx)
        with sidecar_conn(tmp_db) as conn:
            add_dead_end(
                conn,
                error_sig="OperationalError: database is locked",
                approach="Naikkan busy_timeout jadi 30s tanpa pindahkan file I/O",
                reason="Write-lock tetap memblokir reader paralel",
                target_path="sleep-mcp/src/archive_manager.py",
                env_fingerprint=fp_am,
                git_branch=git_ctx["branch"],
                commit_sha=git_ctx["head"],
            )
        fail1_lines = [f"tests/test_v2_features.py::test_case_{i:03d} PASSED [{int((i / 165) * 100):3d}%]" for i in range(1, 165)]
        fail1_lines.extend(
            [
                "=================================== FAILURES ===================================",
                "_________________________ test_concurrent_team_export __________________________",
                "Traceback (most recent call last):",
                '  File "sleep-mcp/src/consolidator.py", line 298, in jalankan_sleep_cycle',
                "    ekspor_memori_tim(conn, kode)",
                '  File "sleep-mcp/src/archive_manager.py", line 934, in ekspor_memori_tim',
                "    tf.write_text(konten_json, encoding='utf-8')",
                "sqlite3.OperationalError: database is locked",
                "FAILED sleep-mcp/tests/test_v2_features.py::test_concurrent_team_export",
                "========================= 1 failed, 164 passed in 4.82s ========================",
            ]
        )
        fail1_obs = store_raw_observation(
            REPO_ROOT,
            "pytest sleep-mcp/tests/test_v2_features.py -v",
            exit_code=1,
            raw_output="\n".join(fail1_lines),
            db_path=str(tmp_db),
            target_path="sleep-mcp/src/archive_manager.py",
        )
        rc_total += 1
        b4_ok = all(
            needle in fail1_obs["stub_output"]
            for needle in ("OperationalError: database is locked", "archive_manager.py", "line 934", "[DEAD_END #")
        )
        if b4_ok:
            rc_passed += 1
        scen_b_rows.append(
            {
                "case": "Failing 165-test pytest (SQLITE_BUSY + Dead-End)",
                "mode": "STUB+TEE",
                "raw_tokens": fail1_obs["raw_tokens"],
                "turn1_tokens": fail1_obs["stub_tokens"],
                "with_get_tokens": fail1_obs["stub_tokens"],
                "savings_turn1_pct": fail1_obs["savings_pct"],
                "root_cause_turn1": "PASS (trace+line+DE)" if b4_ok else "FAIL",
            }
        )

        # B5: Failing 140-test pytest dengan multi-line AssertionError (Expected vs Actual + local setup)
        fail2_lines = [f"tests/test_unit_core.py::test_ok_{i:03d} PASSED" for i in range(1, 140)]
        fail2_lines.extend(
            [
                "=================================== FAILURES ===================================",
                "_____________________________ test_hmac_canonical ______________________________",
                "    def test_hmac_canonical():",
                "        payload = {'kode_proyek': 'karjimut', 'versi_ktp': 2, 'arsip_solusi': []}",
                "        sig = hitung_signature_tim(payload, 'secret-team-key')",
                ">       assert sig.startswith('hmac-sha256:99ab')",
                "E       AssertionError: Expected prefix 'hmac-sha256:99ab' != Actual 'hmac-sha256:41cd'",
                "E       assert False",
                "sleep-mcp/tests/test_v2_features.py:742: AssertionError",
                "========================= 1 failed, 139 passed in 3.11s ========================",
            ]
        )
        fail2_obs = store_raw_observation(
            REPO_ROOT,
            "pytest sleep-mcp/tests/test_v2_features.py -k hmac -v",
            exit_code=1,
            raw_output="\n".join(fail2_lines),
            db_path=str(tmp_db),
        )
        rc_total += 1
        b5_ok = all(
            needle in fail2_obs["stub_output"]
            for needle in (
                "hitung_signature_tim",
                "Expected prefix 'hmac-sha256:99ab' != Actual 'hmac-sha256:41cd'",
                "test_v2_features.py:742",
            )
        )
        if b5_ok:
            rc_passed += 1
        scen_b_rows.append(
            {
                "case": "Failing 140-test pytest (AssertionError diff ±3)",
                "mode": "STUB+TEE",
                "raw_tokens": fail2_obs["raw_tokens"],
                "turn1_tokens": fail2_obs["stub_tokens"],
                "with_get_tokens": fail2_obs["stub_tokens"],
                "savings_turn1_pct": fail2_obs["savings_pct"],
                "root_cause_turn1": "PASS (diff+ctx utuh)" if b5_ok else "FAIL",
            }
        )

        root_cause_retention_pct = round((rc_passed / max(1, rc_total)) * 100.0, 1)

        # -------------------------------------------------------------------
        # Skenario C: Prompt Cache Prefix Stability & Branch Isolation
        # -------------------------------------------------------------------
        t_c0 = time.perf_counter()
        c1 = generate_preflight(REPO_ROOT, "sleep-mcp/src/archive_manager.py", db_path=str(tmp_db), auto_index=False)
        with sidecar_conn(tmp_db) as conn:
            add_dead_end(
                conn,
                error_sig="BranchExperimentError",
                approach="Ubah format JSON tim v2",
                reason="Hanya berlaku di branch eksperimen",
                target_path="sleep-mcp/src/archive_manager.py",
                env_fingerprint=fp_am,
                git_branch="experiment/v2-schema",
                commit_sha="cafebabe0001",
            )
        c2 = generate_preflight(REPO_ROOT, "sleep-mcp/src/archive_manager.py", db_path=str(tmp_db), auto_index=False)
        branch_de = [d for d in c2["dead_ends"] if d["error_sig"] == "BranchExperimentError"]
        branch_isolated = bool(branch_de and branch_de[0]["severity"] == "BRANCH_DIFF")
        scen_c = {
            "static_prefix_identical": c1["static_prefix"] == c2["static_prefix"],
            "volatile_tail_updated": c1["volatile_tail"] != c2["volatile_tail"],
            "branch_false_block_prevented": branch_isolated,
            "static_tokens": c2["static_tokens"],
            "volatile_tokens": c2["volatile_tokens"],
            "cacheable_prefix_ratio_pct": round((c2["static_tokens"] / max(1, c2["card_tokens"])) * 100.0, 1),
            "elapsed_ms": round((time.perf_counter() - t_c0) * 1000.0, 2),
        }

    tot_base_a = sum(r["baseline_tokens"] for r in scen_a_rows)
    tot_pre_a = sum(r["preflight_tokens"] for r in scen_a_rows)
    tot_zoom_a = sum(r["preflight_plus_zoom_tokens"] for r in scen_a_rows)
    tot_5t_base = sum(r["eff_5turn_base"] for r in scen_a_rows)
    tot_5t_shield = sum(r["eff_5turn_shield"] for r in scen_a_rows)

    tot_raw_b = sum(r["raw_tokens"] for r in scen_b_rows)
    tot_t1_b = sum(r["turn1_tokens"] for r in scen_b_rows)
    tot_get_b = sum(r["with_get_tokens"] for r in scen_b_rows)

    return {
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "version": "0.2.0",
        "indexing": {"cold": idx_cold, "warm_incremental": idx_warm},
        "scenario_a_navigation": {
            "rows": scen_a_rows,
            "total_baseline_tokens": tot_base_a,
            "total_preflight_tokens": tot_pre_a,
            "total_preflight_plus_zoom_tokens": tot_zoom_a,
            "overall_card_reduction_pct": round(((tot_base_a - tot_pre_a) / max(1, tot_base_a)) * 100.0, 2),
            "overall_zoom_reduction_pct": round(((tot_base_a - tot_zoom_a) / max(1, tot_base_a)) * 100.0, 2),
            "eff_5turn_savings_pct": round(((tot_5t_base - tot_5t_shield) / max(1, tot_5t_base)) * 100.0, 2),
            "blast_radius_recall_pct": overall_recall,
            "gt_callers_matched": gt_matched,
            "gt_callers_total": gt_total,
        },
        "scenario_b_observations": {
            "rows": scen_b_rows,
            "total_raw_tokens": tot_raw_b,
            "total_turn1_tokens": tot_t1_b,
            "total_with_get_tokens": tot_get_b,
            "overall_turn1_savings_pct": round(((tot_raw_b - tot_t1_b) / max(1, tot_raw_b)) * 100.0, 2),
            "overall_with_get_savings_pct": round(((tot_raw_b - tot_get_b) / max(1, tot_raw_b)) * 100.0, 2),
            "root_cause_retention_pct": root_cause_retention_pct,
            "root_cause_passed": rc_passed,
            "root_cause_total": rc_total,
        },
        "scenario_c_guardrails": scen_c,
    }


def render_markdown(data: dict[str, Any]) -> str:
    idx_c = data["indexing"]["cold"]
    idx_w = data["indexing"]["warm_incremental"]
    sa = data["scenario_a_navigation"]
    sb = data["scenario_b_observations"]
    sc = data["scenario_c_guardrails"]

    lines: list[str] = [
        f"# Benchmark Empiris Success-Adjusted: Karjimut Context Shield v{data['version']}",
        "",
        f"- **Waktu:** `{data['timestamp']}`",
        "- **Tokenizer:** `tiktoken/cl100k_base` (via `bridge.hitung_token`)",
        f"- **Cold Index:** `{idx_c['files_total']}` file, `{idx_c['symbols_total']}` simbol+konstanta, "
        f"`{idx_c['edges_total']}` edges, `{idx_c.get('reexports_total', 0)}` re-exports, "
        f"`{idx_c['git_cochanges'].get('pairs', 0)}` pasangan git co-change dalam **`{idx_c['elapsed_ms']} ms`**",
        f"- **Warm Incremental Index:** **`{idx_w['elapsed_ms']} ms`** (`updated={idx_w['files_updated']}`, `skipped={idx_w['files_skipped']}`)",
        "",
        "## Ringkasan Kualitas (Anti-Token-Reduction-Trap)",
        "",
        f"- **Blast-Radius Recall (Direct + Re-Export Hub, strictly printed in `card_text`):** **`{sa['blast_radius_recall_pct']}%`** (`{sa['gt_callers_matched']}/{sa['gt_callers_total']}` pemanggil nyata di `sleep-mcp/src/`)",
        f"- **Root-Cause Retention pada Turn 1 (tanpa perlu `get`):** **`{sb['root_cause_retention_pct']}%`** (`{sb['root_cause_passed']}/{sb['root_cause_total']}` kasus lulus)",
        f"- **Stabilitas `[STATIC_PREFIX]` Prompt Cache:** **`{sc['static_prefix_identical']}`** (`{sc['cacheable_prefix_ratio_pct']}%` cacheable) | **Isolasi Cross-Branch Dead-End:** **`{sc['branch_false_block_prevented']}`**",
        f"- **Efisiensi Multi-Turn (5 Turn + Diskon Cache 85% + 2× Zoom 55L):** Hemat **`{sa['eff_5turn_savings_pct']}%`** *(rumus: `static×1.6 + volatile×5 + zoom×2` vs `baseline×1.6`)*",
        "",
        "## Skenario A: Navigasi Kode & Blast-Radius Recall",
        "",
        "| File Target | Baseline Read+Grep | Pre-Flight | +Zoom 55L | Hemat (+Zoom) | Direct / Re-Export | Recall | Konstanta | Latensi |",
        "| :--- | ---: | ---: | ---: | ---: | :---: | ---: | ---: | ---: |",
    ]
    for r in sa["rows"]:
        lines.append(
            f"| `{r['file']}` | {r['baseline_tokens']:,} | {r['preflight_tokens']:,} | "
            f"{r['preflight_plus_zoom_tokens']:,} | **{r['reduction_zoom_pct']}%** | "
            f"{r['direct_callers']} / {r['transitive_callers']} | **{r['blast_radius_recall_pct']}%** ({r['matched_callers']}/{r['gt_callers']}) | "
            f"{r['constants_exposed']} | {r['latency_ms']} ms |"
        )
    lines.extend(
        [
            f"| **TOTAL (5 File Core)** | **{sa['total_baseline_tokens']:,}** | **{sa['total_preflight_tokens']:,}** | "
            f"**{sa['total_preflight_plus_zoom_tokens']:,}** | **{sa['overall_zoom_reduction_pct']}%** | — | **{sa['blast_radius_recall_pct']}%** | — | — |",
            "",
            "## Skenario B: Lossless Observation Offload (`tee` + `±3` + `AUTO_RAW`) & Root-Cause Retention",
            "",
            "| Kasus Uji | Mode | Raw Tok | Turn-1 Tok | +Get Tok | Hemat Turn-1 | Root-Cause Turn 1 |",
            "| :--- | :---: | ---: | ---: | ---: | ---: | :--- |",
        ]
    )
    for r in sb["rows"]:
        lines.append(
            f"| {r['case']} | `{r['mode']}` | {r['raw_tokens']:,} | {r['turn1_tokens']:,} | "
            f"{r['with_get_tokens']:,} | **{r['savings_turn1_pct']}%** | {r['root_cause_turn1']} |"
        )
    lines.extend(
        [
            f"| **TOTAL** | — | **{sb['total_raw_tokens']:,}** | **{sb['total_turn1_tokens']:,}** | "
            f"**{sb['total_with_get_tokens']:,}** | **{sb['overall_turn1_savings_pct']}%** | **{sb['root_cause_retention_pct']}%** |",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    data = run_benchmark()
    md = render_markdown(data)
    out_dir = Path(__file__).resolve().parent
    (out_dir / "benchmark_report.md").write_text(md, encoding="utf-8", newline="\n")
    (out_dir / "benchmark_report.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n"
    )
    print(md)


if __name__ == "__main__":
    main()
