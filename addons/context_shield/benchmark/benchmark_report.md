# Benchmark Empiris Success-Adjusted: Karjimut Context Shield v0.2.0

- **Waktu:** `2026-12-22 14:04:38`
- **Tokenizer:** `tiktoken/cl100k_base` (via `bridge.hitung_token`)
- **Cold Index:** `45` file, `571` simbol+konstanta, `1094` edges, `55` re-exports, `133` pasangan git co-change dalam **`1830.85 ms`**
- **Warm Incremental Index:** **`115.35 ms`** (`updated=0`, `skipped=45`)

## Ringkasan Kualitas (Anti-Token-Reduction-Trap)

- **Blast-Radius Recall (Direct + Re-Export Hub, strictly printed in `card_text`):** **`100.0%`** (`40/40` pemanggil nyata di `sleep-mcp/src/`)
- **Root-Cause Retention pada Turn 1 (tanpa perlu `get`):** **`100.0%`** (`4/4` kasus lulus)
- **Stabilitas `[STATIC_PREFIX]` Prompt Cache:** **`True`** (`83.9%` cacheable) | **Isolasi Cross-Branch Dead-End:** **`True`**
- **Efisiensi Multi-Turn (5 Turn + Diskon Cache 85% + 2× Zoom 55L):** Hemat **`74.14%`** *(rumus: `static×1.6 + volatile×5 + zoom×2` vs `baseline×1.6`)*

## Skenario A: Navigasi Kode & Blast-Radius Recall

| File Target | Baseline Read+Grep | Pre-Flight | +Zoom 55L | Hemat (+Zoom) | Direct / Re-Export | Recall | Konstanta | Latensi |
| :--- | ---: | ---: | ---: | ---: | :---: | ---: | ---: | ---: |
| `sleep-mcp/src/archive_manager.py` | 12,457 | 1,545 | 2,138 | **82.84%** | 6 / 4 | **100.0%** (7/7) | 0 | 55.58 ms |
| `sleep-mcp/src/run.py` | 11,112 | 1,342 | 1,937 | **82.57%** | 3 / 0 | **100.0%** (2/2) | 8 | 40.04 ms |
| `sleep-mcp/src/fts_search.py` | 9,206 | 1,648 | 2,292 | **75.1%** | 10 / 0 | **100.0%** (7/7) | 6 | 41.96 ms |
| `sleep-mcp/src/mcp_server.py` | 9,806 | 1,747 | 2,342 | **76.12%** | 7 / 0 | **100.0%** (3/3) | 3 | 37.34 ms |
| `sleep-mcp/src/config.py` | 8,939 | 1,740 | 2,281 | **74.48%** | 23 / 0 | **100.0%** (21/21) | 16 | 33.75 ms |
| **TOTAL (5 File Core)** | **51,520** | **8,022** | **10,990** | **78.67%** | — | **100.0%** | — | — |

## Skenario B: Lossless Observation Offload (`tee` + `±3` + `AUTO_RAW`) & Root-Cause Retention

| Kasus Uji | Mode | Raw Tok | Turn-1 Tok | +Get Tok | Hemat Turn-1 | Root-Cause Turn 1 |
| :--- | :---: | ---: | ---: | ---: | ---: | :--- |
| Real `git log --stat -n 30` | `STUB+TEE` | 6,597 | 153 | 241 | **97.68%** | N/A (info) |
| Real `unittest` pendek (AUTO_RAW guard) | `AUTO_RAW` | 18 | 32 | 32 | **-77.78%** | PASS (100% utuh) |
| Exit=0 verbose dgn SyntaxWarning & 2 skipped | `STUB+WARN` | 1,844 | 137 | 137 | **92.57%** | PASS (warn+skip utuh) |
| Failing 165-test pytest (SQLITE_BUSY + Dead-End) | `STUB+TEE` | 3,110 | 318 | 318 | **89.77%** | PASS (trace+line+DE) |
| Failing 140-test pytest (AssertionError diff ±3) | `STUB+TEE` | 1,957 | 267 | 267 | **86.36%** | PASS (diff+ctx utuh) |
| **TOTAL** | — | **13,526** | **907** | **995** | **93.29%** | **100.0%** |
