# Benchmark Empiris Success-Adjusted: Karjimut Context Shield v0.2.0

- **Waktu:** `2026-12-22 10:34:20`
- **Tokenizer:** `tiktoken/cl100k_base` (via `bridge.hitung_token`)
- **Cold Index:** `43` file, `538` simbol+konstanta, `1017` edges, `54` re-exports, `97` pasangan git co-change dalam **`2604.2 ms`**
- **Warm Incremental Index:** **`160.11 ms`** (`updated=0`, `skipped=43`)

## Ringkasan Kualitas (Anti-Token-Reduction-Trap)

- **Blast-Radius Recall (Direct + Re-Export Hub, strictly printed in `card_text`):** **`100.0%`** (`38/38` pemanggil nyata di `sleep-mcp/src/`)
- **Root-Cause Retention pada Turn 1 (tanpa perlu `get`):** **`100.0%`** (`4/4` kasus lulus)
- **Stabilitas `[STATIC_PREFIX]` Prompt Cache:** **`True`** (`84.2%` cacheable) | **Isolasi Cross-Branch Dead-End:** **`True`**
- **Efisiensi Multi-Turn (5 Turn + Diskon Cache 85% + 2× Zoom 55L):** Hemat **`76.01%`** *(rumus: `static×1.6 + volatile×5 + zoom×2` vs `baseline×1.6`)*

## Skenario A: Navigasi Kode & Blast-Radius Recall

| File Target | Baseline Read+Grep | Pre-Flight | +Zoom 55L | Hemat (+Zoom) | Direct / Re-Export | Recall | Konstanta | Latensi |
| :--- | ---: | ---: | ---: | ---: | :---: | ---: | ---: | ---: |
| `sleep-mcp/src/archive_manager.py` | 12,410 | 1,361 | 1,954 | **84.25%** | 4 / 5 | **100.0%** (6/6) | 0 | 64.7 ms |
| `sleep-mcp/src/run.py` | 10,948 | 1,154 | 1,749 | **84.02%** | 3 / 0 | **100.0%** (2/2) | 8 | 42.79 ms |
| `sleep-mcp/src/fts_search.py` | 9,206 | 1,460 | 2,104 | **77.15%** | 10 / 0 | **100.0%** (7/7) | 6 | 43.11 ms |
| `sleep-mcp/src/mcp_server.py` | 5,680 | 1,067 | 1,630 | **71.3%** | 6 / 0 | **100.0%** (3/3) | 3 | 148.97 ms |
| `sleep-mcp/src/config.py` | 8,875 | 1,499 | 2,038 | **77.04%** | 22 / 0 | **100.0%** (20/20) | 16 | 49.07 ms |
| **TOTAL (5 File Core)** | **47,119** | **6,541** | **9,475** | **79.89%** | — | **100.0%** | — | — |

## Skenario B: Lossless Observation Offload (`tee` + `±3` + `AUTO_RAW`) & Root-Cause Retention

| Kasus Uji | Mode | Raw Tok | Turn-1 Tok | +Get Tok | Hemat Turn-1 | Root-Cause Turn 1 |
| :--- | :---: | ---: | ---: | ---: | ---: | :--- |
| Real `git log --stat -n 30` | `STUB+TEE` | 6,091 | 154 | 240 | **97.47%** | N/A (info) |
| Real `unittest -v` pendek (AUTO_RAW guard) | `AUTO_RAW` | 399 | 411 | 411 | **-3.01%** | PASS (100% utuh) |
| Exit=0 verbose dgn SyntaxWarning & 2 skipped | `STUB+WARN` | 1,844 | 137 | 137 | **92.57%** | PASS (warn+skip utuh) |
| Failing 165-test pytest (SQLITE_BUSY + Dead-End) | `STUB+TEE` | 3,110 | 312 | 312 | **89.97%** | PASS (trace+line+DE) |
| Failing 140-test pytest (AssertionError diff ±3) | `STUB+TEE` | 1,957 | 270 | 270 | **86.2%** | PASS (diff+ctx utuh) |
| **TOTAL** | — | **13,401** | **1,284** | **1,370** | **90.42%** | **100.0%** |
