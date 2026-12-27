# Karjimut Stage 1 + 1b: Elastic Memory Hygiene & Cross-Project Isolation

* **Author:** Naufal Arhab
* **Status:** Implemented
* **Date:** 2026-12-28

--------------------------------------------------------------------------------

## Overview

Karjimut is a local Model Context Protocol (MCP) memory engine that gives AI coding agents persistent project memory across chat sessions. It stores memory in two layers inside a local SQLite database (`sleep_mcp.db`):

1. **Layer 1 — Project Identity Card (`KTP Proyek`):** A single structured summary containing project identity (`Identitas`), tech stack (`Stack`), core directories (`Struktur`), and mandatory architecture rules (`Aturan`). By default, Karjimut runs in **Elastic Core mode (`KTP_MAX_TOKENS=0`)**, where `0` is a sentinel meaning "unbounded / no forced truncation" (not "disabled" or "zero tokens allowed").
2. **Layer 2 — Solution Vault (`Laci Arsip` / `laci_arsip`):** An on-demand searchable archive (FTS5 BM25 + `sqlite-vec` vector search) queried when agents hit errors or inspect files before editing.

This design introduces **Elastic Memory Hygiene**, **Typed Layer 2 (`SOLUTION` vs `DECISION`)**, **Cross-Project Search Opt-In**, and **Elastic-Safe LLM Output Budgets**. Its objective is to keep unbounded Elastic Core KTPs clean and contradiction-free over long project lifetimes, preserve searchable technical task decisions without corrupting bug-fix verification metrics, and prevent accidental cross-project context leakage into LLM prompts.

### Plain-English Glossary

* **KTP Proyek (`ktp_proyek`):** Layer 1 summary loaded at session start via `baca_ktp_proyek`.
* **Elastic Core (`KTP_MAX_TOKENS=0`):** Default mode where KTP grows to hold all active rules without forced truncation.
* **Laci Arsip (`laci_arsip`):** Layer 2 searchable SQLite table storing durable technical entries.
* **Sleep Cycle (`consolidator.py`):** Background idle consolidation that distills queued raw logs (`antrean_mentah`) into KTP updates and Layer 2 entries.
* **LANDMINES:** Read-only warnings shown in Context Shield pre-edit cards (`preflight.py`) pulled from Layer 2 bug fixes.
* **Ebbinghaus Decay:** Time-based confidence reduction applied to unused bug-fix solutions (`SOLUTION`) so stale fixes fade while verified fixes (`hit_count >= 1`) stay sharp.
* **Team Memory (`team_memory.json`):** Git-tracked JSON file signed with HMAC-SHA256 (`schema_version: 1`) used to share KTP and high-confidence `SOLUTION` entries across teammates.

## The Problem

Empirical inspection of Karjimut's own live memory (`.karjimut/team_memory.json`, KTP v28, 13 archive entries) revealed four compounding defects:

1. **Unchecked KTP Bloat and Polarity Blindness:** Elastic Core (`KTP_MAX_TOKENS=0`) disables hard rule limits, so every duplicate or redundant phrasing stays forever (29 rules, ~1,508 tokens, including four repetitions of `KTP_MAX_TOKENS=0`). In `log_parser.py`, `STOPWORDS_ATURAN` strips `"wajib"`, `"harus"`, and `"selalu"`, causing contradictory rules (`"Wajib pakai X"` vs `"Dilarang pakai X"`) to look identical under Jaccard overlap and silently overwrite each other. Meanwhile, `kunci_baru <= kunci_lama` replaces detailed rules with shorter fragments, git refs/tags (`origin/main (316e3cb)`, `tag v2.2.2`, `Arapemula/`) leak into `Struktur:`, and bare release strings overwrite `Identitas:`.
2. **Layer 2 Pollution vs. Task Recall:** `layak_masuk_laci_arsip()` does not filter changelog/release chatter and matches common Indonesian prepositions (`dengan`, `pada`, `ke`, `agar`) as "technical mechanisms." As a result, ~90% of current Layer 2 entries are ephemeral git/release logs (commit hashes, push status, test counts) or feature-redesign summaries. These entries pollute `LANDMINES` during pre-edit inspection, never receive `nilai_solusi()` feedback (leaving all 13 entries stuck at `INFERRED` / `0.7`), depress Self-Assessment Dashboard metrics, and eventually get decayed into `is_stale=1`. At the same time, simply deleting all non-bug task context breaks a core user expectation: AI agents must still recall prior architectural/module decisions without re-asking.
3. **Silent Cross-Project Leakage:** `cari_solusi_fts_conn()` defaults to `cari_eksternal=True` and `cari_lintas_proyek()` assigns a `0.1` fallback similarity even when projects share zero tech stack. A local miss on Project B can silently inject solutions (and file/architecture names) from an unrelated NDA/client Project A into Project B's LLM prompt.
4. **Elastic Core Downstream Ceilings:** `llm_distiller.py` hardcodes Anthropic `"max_tokens": 1024`, which truncates Elastic Core JSON outputs (>1,000 tokens) into opaque `JSONDecodeError` retry loops. Similarly, `archive_manager.py` enforces `_MAX_TEAM_KTP_CHARS = 8000`, which rejects valid Elastic Core KTPs on team import once they cross 8,000 characters.

### Knowledge Routing Boundaries (Mutually Exclusive)

| Destination | What Belongs Here | What Does NOT Belong Here | Example |
| :--- | :--- | :--- | :--- |
| **KTP `Aturan:`** (Layer 1) | Standing project invariants, constraints, and mandatory conventions every session must obey. | Ephemeral release status, one-off bug stack traces, commit hashes. | `"Strict ?mode=ro via Path.as_uri() for Context Shield DB reads."` |
| **`laci_arsip` (`SOLUTION`)** (Layer 2) | Reusable error/bug fixes and technical workarounds with concrete symptoms and mechanisms. Participates in `nilai_solusi()`, Ebbinghaus decay, `LANDMINES`, and `team_memory.json` v1 export. | Feature changelogs, release announcements, UI redesign summaries, git push logs. | `"Fix SQLITE_BUSY by moving ONNX embedding outside BEGIN IMMEDIATE."` |
| **`laci_arsip` (`DECISION`)** (Layer 2) | Durable technical/architectural task context explaining *why* or *how* a module was shaped, so agents do not re-ask. Searchable via `cari_laci_solusi`, excluded from `LANDMINES`, `nilai_solusi()` mutations, Ebbinghaus decay, and v1 `team_memory.json` export. | Pure git/CI/release status (`pushed commit abc`, `72/72 tests passed`, `git clone`). | `"Moved context_shield source into sleep-mcp/src/context_shield/ with thin shims in addons/ so PyPI wheels work standalone."` |
| **Rejected (stays in `git log`)** | Ephemeral execution status: commit SHAs, branch pushes, tag bumps, test pass counts, temp-file cleanup. | Any durable technical fix or design rationale. | `"Workspace kosong, pakai git clone ke root (HEAD ef91e37)."` |

## Goals

* Preserve `KTP_MAX_TOKENS=0` Elastic Core behavior (zero forced truncation of unique active rules).
* Eliminate duplicate/subsumed rule accumulation and polarity-overwrite bugs in `gabung_aturan()` across both local and LLM consolidation paths.
* Prevent git refs, commit hashes, tags, and non-directory tokens from entering KTP `Struktur:`, and prevent bare release strings from overwriting KTP `Identitas:`.
* Surface suspected opposite-polarity rule conflicts and AST stale-path drift non-destructively (out-of-band in volatile tail / cleanup preview, never inside `ktp_proyek.ringkasan_inti`).
* Reject ephemeral git/release/CI status noise from `laci_arsip` while separating durable bug fixes (`SOLUTION`) from technical task context (`DECISION`) with zero backward-compatibility breakage for read-only SQLite readers or `team_memory.json` `schema_version: 1` HMAC verification.
* Provide a safe `karjimut cleanup` CLI command (`--dry-run` default, `--apply` explicit) using WAL-safe `sqlite3.Connection.backup()`, active-batch lock checks, KTP snapshots, soft-quarantine (`is_stale = 1`), and `team_memory.json` re-export to prevent zombie re-imports.
* Change cross-project search (`cari_eksternal`) default to `False` (opt-in via parameter and env), remove the `0.1` zero-stack-overlap fallback, and provide a privacy-safe miss hint.
* Eliminate Anthropic `max_tokens: 1024` truncation via configurable `LLM_MAX_OUTPUT_TOKENS` with provider truncation detection, and raise `_MAX_TEAM_KTP_CHARS` from `8000` to `32000`.

## Non-Goals

* Introducing bounded token or rule count caps on default Elastic Core mode.
* Implementing LLM-powered semantic contradiction detection during Sleep Cycle (deferred; offline-first deterministic scope only).
* Bumping `team_memory.json` to `schema_version: 2` or syncing `DECISION` entries across Git in Stage 1.
* Multi-language `tree-sitter` indexing in Context Shield or daemon/RAM consolidation across multiple IDEs.
* Automatic closed-loop `nilai_solusi()` triggering from test/observer outcomes (Stage 2).

## Open Questions

None. All architectural decisions (D1–D5) from `concepts_brief.md` are settled for Stage 1 + 1b.

## Critical User Journeys (CUJs)

### CUJ 1: Elastic KTP Consolidation Without Bloat or Rule Loss

* **Given**: A project running in default Elastic Core mode (`KTP_MAX_TOKENS=0`) with existing KTP rules, where new logs contain a duplicate phrasing of an existing rule, a shorter reminder of a detailed rule, a git push line (`origin/main (bd4c027), tag v2.2.2`), and a rule with opposite polarity (`"Dilarang..."` vs existing `"Wajib..."`).
* **When**: A Sleep Cycle runs (either via `local_rule_based_distiller` or an external LLM consolidator).
* **Then**: Exact/subsumed duplicates collapse while keeping the more specific formulation, `Struktur:` excludes git refs/hashes/tags, `Identitas:` is not overwritten by bare release text, the opposite-polarity pair is **not** merged or deleted (both stay intact and are flagged out-of-band in volatile notices), and `ktp_proyek.ringkasan_inti` remains free of inline warning markers.

### CUJ 2: Storing and Recalling `SOLUTION` vs `DECISION` Without Polluting Metrics

* **Given**: A workspace where an agent logs (a) a bug fix, (b) an architectural module change, and (c) a release/push status (`"pushed commit 82a9f51, 72/72 tests passed"`).
* **When**: Sleep Cycle consolidates the queue, then a later session calls `inspeksi_konteks(mode="preflight")`, `cari_laci_solusi()`, `nilai_solusi()`, and `terapkan_memory_decay()`.
* **Then**: (c) is rejected as ephemeral noise (or its ephemeral tail is stripped if paired with technical content); (a) is stored as `SOLUTION` and appears in `LANDMINES`, `cari_laci_solusi` (with `nilai_solusi` ID footer), Ebbinghaus decay, Self-Assessment KPIs, and `team_memory.json` v1 export; (b) is stored as `DECISION`, is searchable via `cari_laci_solusi` (labeled `[DECISION]`, omitted from `nilai_solusi` footer), never appears in `LANDMINES`, never decays, returns a non-mutating diagnostic if passed to `nilai_solusi()`, and is omitted from `team_memory.json` v1 export.

### CUJ 3: Safe One-Off Cleanup of Existing Polluted Memory

* **Given**: An existing database and `.karjimut/team_memory.json` containing duplicate KTP rules, git-ref strings in `Struktur:`, and legacy changelog rows in `laci_arsip`.
* **When**: The user runs `karjimut cleanup --project <name>` (dry-run), inspects the diff preview, and then runs `karjimut cleanup --project <name> --apply`.
* **Then**: Dry-run mutates nothing and prints exact proposed rule merges, polarity/stale flags, `Struktur:` removals, and `laci_arsip` reclassifications/soft-quarantines (`is_stale = 1`). `--apply` aborts if a Sleep Cycle lock (`status_rangkum = 1`) is active, creates a WAL-safe `sqlite3.Connection.backup()` file (printing the exact restore command), snapshots `ringkasan_sebelumnya`, applies changes atomically, re-syncs vectors, and re-exports `team_memory.json` (or warns if HMAC-signed without `KARJIMUT_TEAM_SECRET`) so the next `baca_ktp_proyek()` does not re-import old noise.

### CUJ 4: Cross-Project Privacy Isolation with Explicit Opt-In

* **Given**: Two local projects (`client-nda-api` and `public-oss-api`) sharing the same SQLite database and Python/FastAPI stack, where `client-nda-api` has a stored `#jwt` fix and `public-oss-api` does not.
* **When**: An agent working in `public-oss-api` calls `cari_laci_solusi("public-oss-api", "#jwt")` with default settings.
* **Then**: Zero solutions from `client-nda-api` are returned, no external project names or snippets are leaked, and the response includes an actionable hint explaining how to explicitly opt in with `cari_eksternal=True` (or `KARJIMUT_CROSS_PROJECT_SEARCH=true`). When explicitly opted in, only projects meeting the stack-similarity floor are searched.

--------------------------------------------------------------------------------

## Technical Plan (Architecture)

### System Data Flow

```text
  [Raw Logs / LLM Output / Legacy DB]
                  │
                  ▼
  ┌───────────────────────────────────────────────────────────┐
  │  Pure KTP Hygiene Pipeline (sleep-mcp/src/ktp_hygiene.py) │
  │  • Polarity-aware bidirectional rule subsumption & dedup  │
  │  • Struktur: git-ref/SHA/tag filter + slash normalization │
  │  • Identitas: bare release-string overwrite guard         │
  │  • Out-of-band polarity conflict detector (non-mutating)  │
  └──────────────────────────┬────────────────────────────────┘
                             │ (clean ringkasan_inti, zero inline flags)
                             ▼
  ┌───────────────────────────────────────────────────────────┐
  │  Two-Stage Layer 2 Gate (sleep-mcp/src/log_parser.py)     │
  │  Stage 1: Strip ephemeral git/CI/release clauses          │
  │  Stage 2: Classify -> SOLUTION | DECISION | REJECT_NOISE  │
  └──────────────────────────┬────────────────────────────────┘
                             │
                             ▼
  ┌───────────────────────────────────────────────────────────┐
  │  SQLite WAL Core (laci_arsip.entry_type + ENTRY_TYPE_POLICY)
  │  • SOLUTION -> decay, salience, LANDMINES, nilai_solusi,  │
  │                Self-Assessment KPIs, team_memory.json v1  │
  │  • DECISION -> searchable via FTS5+vec, neutral RRF,      │
  │                no decay/LANDMINES/v1 team export          │
  └──────────────────────────┬────────────────────────────────┘
                             │
       ┌─────────────────────┴──────────────────────┐
       ▼                                            ▼
  [Read-Only Readers (?mode=ro)]             [karjimut cleanup CLI]
  • Shared laci_capabilities(conn)           • --dry-run default
  • fts_search / bridge / memory_map / GUI   • BEGIN IMMEDIATE lock check
  • Defaults missing entry_type -> SOLUTION  • sqlite3.Connection.backup()
                                             • soft-stale + team re-export
```

### 1. Pure KTP Hygiene Module (`sleep-mcp/src/ktp_hygiene.py`)

To avoid further bloating `archive_manager.py` (1,485 lines) or duplicating logic across local distillation, LLM distillation, and cleanup, all KTP hygiene rules live in one pure, I/O-free module:

* **Polarity-Safe Bidirectional Rule Merge (`gabung_aturan_higienis`):**
  * Extract rule polarity **before** stopword removal: `MANDATORY` (`wajib`, `harus`, `selalu`, `must`, `always`) vs `PROHIBITIVE` (`dilarang`, `jangan`, `tidak boleh`, `never`, `forbid`, `do not`) vs `NEUTRAL`.
  * Remove `"wajib"`, `"harus"`, `"selalu"` from `STOPWORDS_ATURAN` (or exclude them only after polarity extraction) so opposing rules never look identical.
  * When comparing two rules with **opposite polarity** on overlapping subject tokens (`Jaccard >= 0.40` or `>= 2` shared domain tokens): **never auto-merge**. Preserve both rules and record a structured conflict entry.
  * When polarity matches (or one is `NEUTRAL`):
    * Exact normalized text match -> collapse.
    * Strict keyword subset (`kunci_a < kunci_b` or `kunci_b < kunci_a`) -> preserve the **more specific (superset)** rule so shorter reminders never overwrite detailed constraints.
    * High overlap (`Jaccard >= 0.55`) with comparable specificity -> replace with the newer formulation.
  * Run a self-deduplication pass across `aturan_lama` before merging `aturan_baru` so pre-existing duplicates collapse deterministically on every Sleep Cycle.
  * Preserve Elastic Core (`KTP_MAX_TOKENS=0` -> `max_aturan=0`, zero forced truncation).
* **`Struktur:` Sanitization (`bersihkan_struktur`):**
  * Reject git remote/branch refs (`origin/*`, `upstream/*`, `karjimut/main`, `refs/*`), commit-SHA annotations (`(316e3cb)`), version tags (`tag v2.2.2`), GitHub `owner/repo` strings, and bare non-directory root files (`LICENSE`, `README.md`) when captured as folders.
  * Normalize canonical trailing slashes (`sleep-mcp` -> `sleep-mcp/`) and deduplicate case-insensitively.
* **`Identitas:` Overwrite Guard (`pilih_identitas_aman`):**
  * Keep existing meaningful `identitas` when an incoming log provides only a bare release string (e.g., `"Karjimut v2.2.2 release"` or `_RE_NARASI_CHANGELOG`).
* **Shared Write Path & Out-of-Band Flags:**
  * Run KTP hygiene on **both** `local_rule_based_distiller` and `llm_distiller` outputs before `terapkan_ktp_baru()`.
  * Keep `ktp_proyek.ringkasan_inti` completely free of warning markers (preserving `urai_ktp()` round-trips, prompt-cache prefix stability, and clean `team_memory.json` HMAC digests).
  * Surface opposite-polarity conflict notices alongside existing `[AST Drift Notice: ...]` from `self_healing.py` in `audit_drift_memori` (rendered in the volatile tail of `baca_ktp_proyek()`) and in `karjimut cleanup --dry-run`.

### 2. Typed Layer 2 (`laci_arsip.entry_type`) & Declarative Policy Registry

* **Idempotent Schema Migration (`db.py:_migrasi_skema_v2`):**
  * Add `entry_type TEXT NOT NULL DEFAULT 'SOLUTION'` to `laci_arsip` and index `idx_laci_proyek_type ON laci_arsip(kode_proyek, entry_type)`.
  * Do **not** alter `laci_arsip_fts` or its triggers (zero FTS rebuild required).
  * Existing rows default to `'SOLUTION'` on automatic migration; retroactive reclassification happens only through `karjimut cleanup --apply`.
* **Centralized RO-Safe Column Probing (`db.py:laci_capabilities`):**
  * Single helper inspecting `PRAGMA table_info(laci_arsip)` returning `{"has_cognitive": bool, "has_entry_type": bool}`.
  * Shared across `fts_search.py`, `context_shield/bridge.py`, `memory_map.py`, and `gui/app_gui.py` so strict `?mode=ro` readers never raise `OperationalError` on unmigrated v2.2.x databases.
* **Declarative `ENTRY_TYPE_POLICY` Registry (`archive_manager.py`):**

| Capability | `SOLUTION` | `DECISION` |
| :--- | :---: | :---: |
| Searchable via `cari_laci_solusi` (FTS5 + `sqlite-vec`) | Yes (`[SOLUTION \| VERIFIED/INFERRED]`) | Yes (`[DECISION]`) |
| Included in `nilai_solusi` ID footer & mutable via `nilai_solusi()` | Yes | No (returns actionable non-mutating diagnostic) |
| Ebbinghaus Decay (`terapkan_memory_decay`) | Yes | No (exempt from time decay & auto-stale) |
| PageRank/Pain Salience (`sinkron_salience_pagerank`) | Yes | No |
| Context Shield `LANDMINES` (`bridge.py:cari_solusi_ro`) | Yes | No |
| Self-Assessment KPIs (`perbarui_log_pembelajaran`, `services.py`) | Yes | No |
| `team_memory.json` `schema_version: 1` Export | Yes | No (local-only in Stage 1; preserves v1 HMAC) |
| Deduplication & Auto-Supersede Partition | Partitioned by `entry_type='SOLUTION'` | Partitioned by `entry_type='DECISION'` |
| RRF Ranking Multiplier (`fts_search.py`) | Confidence + Bayesian hit-ratio + Provenance + Salience | Neutral (`1.0`, no penalty for `hit_count=0`) |
| Self-Healing AST Drift (`self_healing.py`) | `[AST_DRIFT]` note + confidence penalty | `[AST_DRIFT]` note only (no confidence/stale penalty) |

* **Two-Stage Ephemeral Noise Gate (`log_parser.py`):**
  * Stage 1 (`bersihkan_klausa_efemeral`): Strip trailing/standalone ephemeral git/CI/release clauses (commit hashes, `push ke origin/karjimut`, `tag v*`, `lulus N/N test`, `dirilis ke PyPI`, `pembersihan temp file`).
  * Stage 2 (`klasifikasi_entri_laci`): Tighten `_RE_INDIKATOR_MEKANISME` by removing generic Indonesian prepositions (`dengan`, `pada`, `ke`, `agar`) and bare punctuation; apply `_RE_NARASI_CHANGELOG`. Classify durable entries into `'SOLUTION'` (error/bug/fix symptom + technical mechanism), `'DECISION'` (architectural/module choice or behavior change without bug-fix symptom), or `None` (reject). Keep `layak_masuk_laci_arsip()` as a backward-compatible boolean wrapper.
  * Update `llm_distiller.py` (`SYSTEM_PROMPT_CONSOLIDATOR` and `validasi_output_distiller`) to emit/validate optional `entry_type` (`SOLUTION` | `DECISION`, defaulting to `SOLUTION` if omitted).
  * Update `consolidator.py:ambil_konteks()` and `llm_distiller.py:susun_user_prompt()` to label existing archive entries with `[SOLUTION]` or `[DECISION]` so the LLM never cross-targets `id_arsip_target` or `supersedes_id`.

### 3. Safe Cleanup Service & CLI (`karjimut cleanup`)

* **CLI Routing (`run.py`):** Dispatch `karjimut cleanup` via early `sys.argv[1] == "cleanup"` subparser (matching `shield` and `map`) to avoid flag collisions with `setup-ide` and `team-key`.
  * Flags: `--project <kode>` (optional; defaults to workspace project or `--all`), `--workspace <path>`, `--apply` (dry-run by default when omitted), `--backup-dir <path>`, `--json`.
* **Service Orchestration (`services.py`):**
  * `rencanakan_cleanup_proyek(conn, kode, workspace)` runs read-only analysis using `ktp_hygiene.py` and `log_parser.py`, returning a structured diff: rules merged, polarity conflicts flagged, `Struktur:` items removed, `laci_arsip` rows to reclassify (`SOLUTION` -> `DECISION`) or soft-quarantine (`is_stale = 1`).
  * `eksekusi_cleanup_proyek(db_path, kode, workspace, backup_dir)`:
    1. Opens connection and acquires `BEGIN IMMEDIATE`; aborts with non-zero exit if `_ada_batch_aktif(conn, kode)` is True.
    2. Releases lock and performs a WAL-safe online backup via `sqlite3.Connection.backup()` to `<backup_dir>/sleep_mcp.<YYYYMMDD-HHMMSS>.bak.db`, printing the exact restore command.
    3. Re-acquires `BEGIN IMMEDIATE`, re-verifies `_ada_batch_aktif()`, applies KTP update via `terapkan_ktp_baru(..., simpan_snapshot=True)`, updates `laci_arsip` (`entry_type` / `is_stale = 1`, setting `embedding_backend = NULL` on modified rows), and updates `audit_drift_memori`.
    4. Outside transaction: runs `sinkron_vektor_laci_arsip()` and `ekspor_memori_tim()`. If `team_memory.json` exists with an HMAC signature and `KARJIMUT_TEAM_SECRET` is unavailable, emits an explicit warning that `baca_ktp_proyek()` could re-import older rules/solutions until re-signed via `karjimut team-key`.

### 4. Cross-Project Search Opt-In (Stage 1b)

* **Configuration (`config.py` + both `.env.example` files):** Add `cross_project_search: bool = False` backed by `KARJIMUT_CROSS_PROJECT_SEARCH=false`.
* **Symmetric Call Chain:**
  * `fts_search.cari_solusi_fts_conn(..., cari_eksternal: bool | None = None)` -> resolves `None` to `get_settings().cross_project_search` (`False` by default).
  * `fts_search.cari_solusi_fts(..., cari_eksternal: bool | None = None)` -> forwards `cari_eksternal`.
  * `mcp_server.cari_laci_solusi(..., cari_eksternal: bool | None = None)` (and alias `cari_solusi`) -> forwards `cari_eksternal`.
* **Strict Stack Similarity & Privacy-Safe Miss Hint:**
  * In `cari_lintas_proyek()`, remove the `else 0.1` fallback when stacks are disjoint; require Jaccard stack similarity `>= 0.25` (only allow fallback when one project has no recorded stack yet).
  * In `mcp_server.cari_laci_solusi()`, when 0 local hits are returned and `cari_eksternal` resolved to `False`, append a static hint: `"(Pencarian lintas proyek nonaktif secara default; gunakan cari_eksternal=True atau KARJIMUT_CROSS_PROJECT_SEARCH=true untuk mencari di proyek lokal lain.)"` — zero external project names or data leaked.

### 5. Elastic Core Downstream Ceilings & Consolidation Telemetry

* **Dynamic LLM Output Budget (`config.py`, `llm_distiller.py`):**
  * Add `llm_max_output_tokens: int = 4096` (`LLM_MAX_OUTPUT_TOKENS`, minimum `512`) to `Settings`.
  * For Anthropic, set `max_tokens = min(8192, max(s.llm_max_output_tokens, hitung_token(ktp_lama) * 2 + 1024))` with a single 400 retry-down to `4096` if the endpoint rejects higher values (mirroring `_post_json`'s `temperature` retry).
  * Inspect truncation stop signals across providers (`stop_reason == "max_tokens"` on Anthropic, `finish_reason == "length"` on OpenAI-compatible, `finishReason == "MAX_TOKENS"` on Gemini) and log a warning + raise an explicit truncation error rather than failing silently inside `ekstrak_json()`.
* **Team KTP Ceiling (`archive_manager.py`):** Raise `_MAX_TEAM_KTP_CHARS` from `8000` to `32000`.
* **Consolidation Observability (`consolidator.py`):** Add `arsip_skipped: int`, `rules_merged: int`, `struktur_pruned: int`, and `polarity_conflicts: int` fields to `HasilKonsolidasi`.

--------------------------------------------------------------------------------

## Alternatives Considered

### Alternative A: Separate `laci_keputusan` Table for Technical Decisions

* **Pros**: Complete physical isolation between bug-fix solutions and architectural decisions; zero risk of existing `laci_arsip` queries accidentally reading decisions.
* **Cons**: Duplicates FTS5 virtual tables and triggers, duplicates `sqlite-vec` vector storage (`vec0`), requires dual-table hybrid RRF search, doubles GUI CRUD paths, and adds new tables to `services.py` project rename/merge/delete registries (~5x maintenance surface).
* **Reason for Rejection**: Rejected during brainstorm synthesis: a single `entry_type` discriminator column on `laci_arsip` governed by `ENTRY_TYPE_POLICY` reuses the existing FTS5 + `sqlite-vec` search infrastructure with significantly smaller code and maintenance footprint.

### Alternative B: Tighten `layak_masuk_laci_arsip()` Only (No `DECISION` Type)

* **Pros**: Zero SQLite schema migration, zero read-only legacy branching, and zero changes to `LANDMINES`, `nilai_solusi()`, Ebbinghaus decay, or Self-Assessment queries.
* **Cons**: Drops searchable non-rule technical task context that is too detailed for KTP `Aturan:`, forcing AI agents to re-ask why or how a module was changed in prior sessions.
* **Reason for Rejection**: Rejected by author intent: Karjimut must retain searchable prior technical task context so AI agents do not re-ask questions about previous work, while still rejecting ephemeral git/release status noise.

### Alternative C: Inline Warning Markers Inside `ktp_proyek.ringkasan_inti`

* **Pros**: Warnings are visible immediately inside the KTP text without touching `audit_drift_memori` or volatile tail rendering.
* **Cons**: Breaks `urai_ktp()` round-trip parsing on subsequent Sleep Cycles (recursive self-pollution), invalidates LLM prompt-cache prefixes (`[STATIC_PREFIX]`), and leaks transient local diagnostics into `team_memory.json` (churning HMAC signatures).
* **Reason for Rejection**: Rejected during brainstorm synthesis: violates Karjimut's cache-friendly prefix ordering and corrupts KTP parsing and HMAC stability.

### Alternative D: Hard-Delete Polluted Legacy Rows & File-Copy Backup in `karjimut cleanup`

* **Pros**: Immediately shrinks database row count without leaving `is_stale = 1` rows; simple `shutil.copyfile()` implementation.
* **Cons**: Irreversible data loss if a heuristic misclassifies a borderline legacy row, and `shutil.copyfile()` on an active SQLite WAL database can produce a corrupt backup missing uncheckpointed `-wal` frames.
* **Reason for Rejection**: Rejected during brainstorm synthesis: `sqlite3.Connection.backup()` + soft-quarantine (`is_stale = 1`) preserves WAL consistency and reversibility.

### Alternative E: LLM-Powered Semantic Contradiction Audit During Sleep Cycle

* **Pros**: Can detect subtle semantic contradictions across free-form prose rules that deterministic polarity checks miss (e.g., an architectural migration rule contradicting an earlier isolation rule without opposite keywords).
* **Cons**: Adds extra LLM API calls, latency, and token cost per Sleep Cycle, and does not function in Karjimut's 100% offline mode.
* **Reason for Rejection**: Deferred for Stage 1: Karjimut must deliver deterministic offline hygiene first; LLM-assisted semantic contradiction review can be evaluated later as an optional online pass.

### Alternative F: Static Anthropic `max_tokens: 4096` Without Truncation Detection

* **Pros**: Single-line change in `llm_distiller.py` with zero new configuration keys.
* **Cons**: Still truncates silently if an Elastic Core KTP plus batch solutions exceeds ~4,096 output tokens, surfacing as an opaque `JSONDecodeError` that triggers repeated Sleep Cycle retries.
* **Reason for Rejection**: Rejected during brainstorm synthesis: dynamic sizing backed by `LLM_MAX_OUTPUT_TOKENS` plus explicit stop-reason truncation checks prevents silent JSON truncation across providers.

--------------------------------------------------------------------------------

## Non-Functional Requirements

* **Security & Privacy:**
  * Cross-project search defaults to `False` (`KARJIMUT_CROSS_PROJECT_SEARCH=false`), preventing cross-workspace leakage of NDA/client project solutions into external LLM prompts.
  * Miss hints on 0 local results must never expose external project names, counts from private projects, or solution snippets.
  * `team_memory.json` retains strict `schema_version: 1` allowlist (`_TEAM_SOLUTION_ALLOWED_KEYS`) and HMAC-SHA256 verification; `DECISION` rows are never exported into v1 payloads.
  * All new config keys (`KARJIMUT_CROSS_PROJECT_SEARCH`, `LLM_MAX_OUTPUT_TOKENS`) must stay byte-identical between `sleep-mcp/.env.example` and `sleep-mcp/src/.env.example`.
* **Performance & Latency:**
  * `ktp_hygiene.py` operates purely in-memory on rule lists (typically <100 rules), adding <2 ms per Sleep Cycle.
  * `laci_capabilities(conn)` executes a single `PRAGMA table_info(laci_arsip)` lookup (<0.1 ms).
  * Defaulting `cari_eksternal=False` eliminates N+1 `ktp_proyek` scans across other projects on every local search miss.
* **Rollout & Rollback:**
  * Schema migration (`entry_type TEXT NOT NULL DEFAULT 'SOLUTION'`) is idempotent and backward-compatible with older read-only SQLite clients (`?mode=ro` readers probe column availability and default to `'SOLUTION'`).
  * `karjimut cleanup` defaults to `--dry-run`, blocks while any Sleep Cycle lock (`status_rangkum = 1`) is active, creates a WAL-safe `sqlite3.Connection.backup()` file before `--apply`, snapshots KTP into `ringkasan_sebelumnya`, and prints the exact restore command.

--------------------------------------------------------------------------------

### Future Improvements

* **Stage 2 — Closed-Loop Automatic Verification:** Connect observer/test outcomes to `nilai_solusi()` so `VERIFIED` provenance, Ebbinghaus stability, and salience activate automatically without relying solely on manual agent tool calls.
* **Stage 3 — Team Sync v2 & Git-Aware Project Identity:** Evaluate `team_memory.json` `schema_version: 2` (if teams need Git-synced `DECISION` entries), `git worktree`-safe project identity, and host RAM/latency measurements across multi-IDE MCP instances.
* **Delta-Based LLM Distillation:** Invert `SYSTEM_PROMPT_CONSOLIDATOR` from full-KTP rewrite (`O(KTP)` output tokens) to structured delta operations (`O(delta)` output tokens) for very large Elastic Core KTPs.

--------------------------------------------------------------------------------

## Detailed Implementation Plan

### Target Files to Create/Modify

#### 1. `sleep-mcp/src/ktp_hygiene.py` (Create)

* **Type / Scope**: Pure, I/O-free Python module (no SQLite or filesystem writes).
* **Proposed Changes**:
  * `deteksi_polaritas_aturan(aturan: str) -> Literal["MANDATORY", "PROHIBITIVE", "NEUTRAL"]`: classifies rule modality before stopword stripping (`wajib/harus/selalu/must/always` vs `dilarang/jangan/tidak boleh/never/forbid/do not`).
  * `gabung_aturan_higienis(aturan_lama: list[str], aturan_baru: list[str], max_aturan: int | None = None) -> tuple[list[str], dict[str, Any]]`: performs self-dedup on `aturan_lama`, prevents opposite-polarity overwrites, performs bidirectional subset subsumption keeping the more specific (superset) rule when polarity matches, collapses `Jaccard >= 0.55` duplicates, respects `max_aturan == 0` (Elastic Core), and returns `(aturan_bersih, stats_and_conflicts)`.
  * `deteksi_konflik_polaritas(aturan_list: list[str]) -> list[dict[str, Any]]`: returns non-destructive opposite-polarity conflict pairs (`rule_a`, `rule_b`, `shared_tokens`) when subject overlap meets `Jaccard >= 0.40` or `>= 2` shared domain tokens.
  * `bersihkan_struktur(items: Iterable[str]) -> tuple[list[str], list[str]]`: filters git remote/branch refs (`origin/*`, `upstream/*`, `karjimut/main`, `refs/*`), commit SHAs (`\([0-9a-f]{6,}\)`), version tags (`tag v*`), GitHub `owner/repo` strings, and bare non-dir root files (`LICENSE`, `README.md`); canonicalizes trailing slashes (`dir` -> `dir/`); deduplicates case-insensitively; returns `(kept, pruned)`.
  * `pilih_identitas_aman(identitas_lama: str, identitas_baru: str, kode_proyek: str) -> str`: rejects bare release-note strings (`v\d+\.\d+.*release`, `_RE_NARASI_CHANGELOG`) when a meaningful `identitas_lama` exists.
  * `rapikan_komponen_ktp(kode: str, identitas: str, stack: list[str], struktur: list[str], aturan: list[str], max_tokens: int | None = 0) -> dict[str, Any]`: single shared entry point invoked by local distiller, LLM post-validation, and cleanup.

#### 2. `sleep-mcp/src/config.py` (Modify)

* **Type / Scope**: Central configuration (`Settings` dataclass and `get_settings()`).
* **Proposed Changes**:
  * Add `cross_project_search: bool = False` read from `KARJIMUT_CROSS_PROJECT_SEARCH` (default `False`).
  * Add `llm_max_output_tokens: int = 4096` read from `LLM_MAX_OUTPUT_TOKENS` (default `4096`, `minimum=512`).

#### 3. `sleep-mcp/.env.example` and `sleep-mcp/src/.env.example` (Modify — Byte-Identical)

* **Type / Scope**: Environment configuration templates (must remain byte-identical for PyPI wheel packaging).
* **Proposed Changes**:
  * Add documented entries for `KARJIMUT_CROSS_PROJECT_SEARCH=false` and `LLM_MAX_OUTPUT_TOKENS=4096`.

#### 4. `sleep-mcp/requirements.txt` (Modify)

* **Type / Scope**: Dependency manifest synchronization.
* **Proposed Changes**:
  * Remove unused `numpy>=1.21.0` and dev-only `pytest>=8.0.0` so `requirements.txt` aligns with `sleep-mcp/pyproject.toml` runtime dependencies.

#### 5. `sleep-mcp/src/db.py` (Modify)

* **Type / Scope**: SQLite schema, idempotent migration, and shared capability probe.
* **Proposed Changes**:
  * Add `entry_type TEXT NOT NULL DEFAULT 'SOLUTION'` to `laci_arsip` in `DDL_TABEL` and `CREATE INDEX IF NOT EXISTS idx_laci_proyek_type ON laci_arsip(kode_proyek, entry_type);` in `DDL_INDEKS`. Leave `laci_arsip_fts` and triggers untouched.
  * Add idempotent `ALTER TABLE laci_arsip ADD COLUMN entry_type TEXT NOT NULL DEFAULT 'SOLUTION';` inside `_migrasi_skema_v2(conn)`.
  * Export `laci_capabilities(conn: sqlite3.Connection) -> dict[str, bool]` returning `{"has_cognitive": bool, "has_entry_type": bool}` via `PRAGMA table_info(laci_arsip)` for all RW and `?mode=ro` readers.

#### 6. `sleep-mcp/src/log_parser.py` (Modify)

* **Type / Scope**: Noise filtering, entity extraction, and Layer 2 classification.
* **Proposed Changes**:
  * Remove `"wajib"`, `"harus"`, `"selalu"` from `STOPWORDS_ATURAN` so polarity words are not erased before polarity checks.
  * Delegate `gabung_aturan()` to `ktp_hygiene.gabung_aturan_higienis()` (preserving existing return type `list[str]` and signature for callers/tests).
  * Route `deteksi_direktori()` output through `ktp_hygiene.bersihkan_struktur()`.
  * Tighten `_RE_INDIKATOR_MEKANISME` by removing generic Indonesian prepositions (`dengan`, `pada`, `ke`, `agar`) and bare punctuation-only matches (`_`, `/`, `(`), requiring concrete technical constructs or markers.
  * Add `bersihkan_klausa_efemeral(teks: str) -> str` to strip trailing/standalone git/CI/release status clauses (commit SHAs, push/cherry-pick notes, `tag v*`, `lulus N/N test`, PyPI release runs, temp-file cleanup).
  * Add `klasifikasi_entri_laci(solusi: str, tag_masalah: str | Iterable[str] = "") -> Literal["SOLUTION", "DECISION"] | None`: applies `bersihkan_klausa_efemeral()`, rejects pure `_RE_NARASI_CHANGELOG` / `_RE_STATUS_NON_SOLUSI` / `_TAG_NON_SOLUSI`, returns `"SOLUTION"` when bug/error/fix mechanism is present, `"DECISION"` when durable architectural/module choice is present without error-fix symptoms, or `None` to reject.
  * Keep `layak_masuk_laci_arsip(solusi, tag_masalah)` as a thin backward-compatible wrapper returning `klasifikasi_entri_laci(solusi, tag_masalah) is not None`.

#### 7. `sleep-mcp/src/ktp_manager.py` (Modify)

* **Type / Scope**: Layer 1 KTP parsing, rendering, local distiller, and persistence.
* **Proposed Changes**:
  * Guard `Identitas:` updates in `local_rule_based_distiller()` using `ktp_hygiene.pilih_identitas_aman()`.
  * Sanitize `_RE_STRUKTUR_MARKER` values via `ktp_hygiene.bersihkan_struktur()` instead of raw `_split_item()`.
  * Classify Layer 2 candidates in `local_rule_based_distiller()` using `bersihkan_klausa_efemeral()` + `klasifikasi_entri_laci()`, emitting `"entry_type"` (`"SOLUTION"` or `"DECISION"`) on each `arsip_solusi` dict.
  * Apply `ktp_hygiene.rapikan_komponen_ktp()` on parsed structured KTPs before persistence in `terapkan_ktp_baru()` so both local and LLM-generated KTPs receive identical hygiene while keeping `KTP_MAX_TOKENS=0` unbounded.

#### 8. `sleep-mcp/src/archive_manager.py` (Modify)

* **Type / Scope**: Layer 2 deduplication, Ebbinghaus decay, PageRank salience, learning logs, and Team Memory HMAC sync.
* **Proposed Changes**:
  * Define `ENTRY_TYPE_SOLUTION = "SOLUTION"`, `ENTRY_TYPE_DECISION = "DECISION"`, `normalisasi_entry_type(raw: Any) -> str`, and declarative `ENTRY_TYPE_POLICY` dict governing `decays`, `evaluable`, `landmine_eligible`, `team_export_v1`, `self_assessment_included`, `salience_eligible`, and `rrf_bayesian_boost`.
  * Raise `_MAX_TEAM_KTP_CHARS` from `8000` to `32000`.
  * Update `simpan_arsip_deduplikasi()` to persist `entry_type` (default `'SOLUTION'`), partition `id_arsip_target`, Jaccard dedup, auto-supersede, and `_catat_relasi_aman()` strictly by `(kode_proyek, entry_type)`.
  * Filter `terapkan_memory_decay()`, `sinkron_salience_pagerank()`, `perbarui_log_pembelajaran()`, and `ekspor_memori_tim()` to `COALESCE(entry_type, 'SOLUTION') = 'SOLUTION'` (using `laci_capabilities(conn)` for legacy-safe queries). Keep `_TEAM_SOLUTION_ALLOWED_KEYS` and `schema_version: 1` HMAC canonicalization unchanged.

#### 9. `sleep-mcp/src/llm_distiller.py` (Modify)

* **Type / Scope**: Multi-provider LLM consolidator prompt, output validation, and output token budgets.
* **Proposed Changes**:
  * Update `SYSTEM_PROMPT_CONSOLIDATOR` to instruct the LLM to: (a) strip/reject ephemeral git/commit/release/test-count noise, (b) label each `arsip_solusi` item with `"entry_type": "SOLUTION" | "DECISION"`, (c) keep `Struktur:` restricted to real workspace directories, and (d) preserve `Identitas:` across release logs.
  * Update `susun_user_prompt()` to prefix each existing archive item with `[SOLUTION]` or `[DECISION]`.
  * Update `validasi_output_distiller()` to run `bersihkan_klausa_efemeral()` + `klasifikasi_entri_laci()` and normalize `entry_type` (defaulting omitted LLM values to `"SOLUTION"`).
  * In `panggil_llm_json()`, replace hardcoded Anthropic `"max_tokens": 1024` with dynamic `min(8192, max(s.llm_max_output_tokens, ktp_est_tokens * 2 + 1024))` plus 400 retry-down to `4096` if rejected. Inspect truncation signals across providers (`stop_reason == "max_tokens"`, `finish_reason == "length"`, `finishReason == "MAX_TOKENS"`) and raise a clear `ValueError("Respons LLM terpotong batas max_tokens...")` with `logger.warning`.

#### 10. `sleep-mcp/src/consolidator.py` (Modify)

* **Type / Scope**: Sleep Cycle orchestration and telemetry dataclass.
* **Proposed Changes**:
  * Include `entry_type` (capability-checked) in `ambil_konteks()` archive query so `susun_user_prompt()` receives item types.
  * Add `arsip_skipped: int = 0`, `rules_merged: int = 0`, `struktur_pruned: int = 0`, and `polarity_conflicts: int = 0` to `HasilKonsolidasi`.
  * Re-export new public helpers in `__all__` as needed for backward compatibility.

#### 11. `sleep-mcp/src/fts_search.py` (Modify)

* **Type / Scope**: Hybrid FTS5 BM25 + `sqlite-vec` RRF search and cross-project fallback.
* **Proposed Changes**:
  * Replace ad-hoc `_laci_punya_kolom_kognitif()` with `db.laci_capabilities(conn)` across `QUERY_SQL_BM25`, `cari_fallback_like()`, `cari_vektor_solusi_conn()`, and `_cari_vektor_terfilter_proyek()`, projecting `COALESCE(entry_type, 'SOLUTION') AS entry_type` when present (else `'SOLUTION'`).
  * In `reciprocal_rank_fusion()`, consult `ENTRY_TYPE_POLICY`: apply neutral multiplier (`1.0`) for `DECISION` items (exempt from Bayesian hit-ratio, `VERIFIED`, and salience boosts/penalties).
  * Change `cari_solusi_fts_conn(..., cari_eksternal: bool | None = None)` and `cari_solusi_fts(..., cari_eksternal: bool | None = None)` so `None` resolves to `get_settings().cross_project_search` (`False` by default).
  * In `cari_lintas_proyek()`, remove the `else 0.1` zero-stack-overlap fallback; require Jaccard stack similarity `>= 0.25` whenever both projects have non-empty stacks.

#### 12. `sleep-mcp/src/mcp_server.py` (Modify)

* **Type / Scope**: FastMCP tool interfaces (`baca_ktp_proyek`, `cari_laci_solusi`, `nilai_solusi`).
* **Proposed Changes**:
  * Add optional `cari_eksternal: bool | None = None` to `cari_laci_solusi()` (and alias `cari_solusi()`).
  * Format `DECISION` hits as `[ID #<id> | DECISION | <tags>]` and omit `DECISION` IDs from the `-> Panggil nilai_solusi(...)` prompt footer.
  * On 0 local hits when effective `cari_eksternal` is `False`, append a privacy-safe static hint explaining how to opt in (`cari_eksternal=True` or `KARJIMUT_CROSS_PROJECT_SEARCH=true`) without leaking external project names.
  * In `nilai_solusi()`, inspect `entry_type` (via `laci_capabilities(conn)`); if `'DECISION'`, return a clear non-mutating diagnostic (`"Entri #<id> bertipe DECISION (konteks teknis), tidak dinilai dengan nilai_solusi."`) without modifying confidence/hits/provenance.
  * In `baca_ktp_proyek()`, render any out-of-band polarity conflict notice in the volatile tail alongside `[AST Drift Notice: ...]` (never inside `ringkasan_inti`).

#### 13. `sleep-mcp/src/self_healing.py` (Modify)

* **Type / Scope**: AST Drift verification and KTP conflict diagnostics.
* **Proposed Changes**:
  * Check `entry_type` (via `laci_capabilities(conn)`) in `audit_drift_memori()`: for `DECISION` rows, attach `[AST_DRIFT]` / `[AST_MOVED]` notes non-destructively without applying the `0.65` confidence penalty or setting `is_stale = 1`.
  * Invoke `ktp_hygiene.deteksi_konflik_polaritas()` on parsed KTP rules during `audit_drift_memori()` and include any conflict summary in `audit_drift_memori.ktp_drift_ringkas` (volatile tail only).

#### 14. `sleep-mcp/src/context_shield/bridge.py` (Modify)

* **Type / Scope**: Strict `?mode=ro` bridge powering Context Shield `LANDMINES`.
* **Proposed Changes**:
  * In `cari_solusi_ro()`, probe `PRAGMA table_info(laci_arsip)` for `entry_type` and add `AND COALESCE(a.entry_type, 'SOLUTION') = 'SOLUTION'` when present so `LANDMINES` never display `DECISION` entries while staying 100% compatible with unmigrated RO DBs.

#### 15. `sleep-mcp/src/memory_map.py` (Modify)

* **Type / Scope**: Read-only offline visual memory map exporter.
* **Proposed Changes**:
  * Probe `entry_type` via `_table_columns(conn, "laci_arsip")` (default `'SOLUTION'`). Expose `entry_type` on node metadata and exclude `DECISION` rows from `inferred` / `verified` bug-fix solution counts.

#### 16. `sleep-mcp/src/services.py` (Modify)

* **Type / Scope**: Shared data service layer (Self-Assessment + Cleanup orchestration).
* **Proposed Changes**:
  * Filter `hitung_self_assessment_proyek()` to `COALESCE(entry_type, 'SOLUTION') = 'SOLUTION'` (capability-checked).
  * Add `rencanakan_cleanup_proyek(conn, kode_proyek, path_workspace=None) -> dict[str, Any]` (read-only diff preview of KTP rule merges, polarity conflicts, `Struktur:` removals, and `laci_arsip` rows to reclassify to `DECISION` or soft-quarantine as `is_stale = 1`).
  * Add `eksekusi_cleanup_proyek(db_path, kode_proyek, path_workspace=None, backup_dir=None, apply=False) -> dict[str, Any]`:
    * If `apply=False`, returns dry-run plan with zero writes.
    * If `apply=True`: checks `_ada_batch_aktif(conn, kode)` inside `BEGIN IMMEDIATE` (raises `RuntimeError` if active); creates WAL-safe backup via `sqlite3.Connection.backup()` into `<backup_dir>/sleep_mcp.<timestamp>.bak.db`; inside `BEGIN IMMEDIATE`, re-checks lock, applies KTP update via `terapkan_ktp_baru(..., simpan_snapshot=True)`, applies `laci_arsip` `entry_type` / `is_stale = 1` updates (clearing `embedding_backend = NULL` on modified rows), and refreshes `audit_drift_memori`; outside transaction, runs `sinkron_vektor_laci_arsip()` and `ekspor_memori_tim()` (emitting an explicit HMAC warning if `team_memory.json` is signed and `KARJIMUT_TEAM_SECRET` is unavailable).

#### 17. `sleep-mcp/src/gui/app_gui.py` (Modify)

* **Type / Scope**: Desktop GUI snapshot loader.
* **Proposed Changes**:
  * Probe `entry_type` via `laci_capabilities(conn)` in `kumpulkan_snapshot_gui()` and pass `cari_eksternal=False` explicitly when querying `cari_solusi_fts_conn()`.

#### 18. `sleep-mcp/src/run.py` (Modify)

* **Type / Scope**: CLI entrypoint.
* **Proposed Changes**:
  * Add early `sys.argv[1] == "cleanup"` subparser dispatch (`--project`, `--all`, `--workspace`, `--apply`, `--backup-dir`, `--json`), defaulting to `--dry-run`. Print structured preview/diff, backup path, exact restore command, and any HMAC team-sync warning.

#### 19. Tests & Benchmarks (Create / Modify)

* **`sleep-mcp/tests/test_memory_hygiene_and_isolation.py` (Create)**:
  * Polarity-safe rule merging (`Wajib X` vs `Dilarang X` flagged, never merged), bidirectional subsumption (detailed rule preserved over shorter reminder), self-dedup of `aturan_lama`, `KTP_MAX_TOKENS=0` zero-truncation check.
  * `Struktur:` git-ref/SHA/tag/org filtering and trailing-slash normalization; `Identitas:` release-overwrite protection (both local and LLM paths).
  * Two-stage ephemeral noise stripping and `SOLUTION` vs `DECISION` classification; positive/negative regex matrix ensuring technical solutions mentioning `git worktree` or `Python 3.11` are NOT falsely rejected.
  * Typed Layer 2 lifecycle isolation: `DECISION` excluded from decay, salience, `LANDMINES`, `nilai_solusi()` mutation, Self-Assessment KPIs, and `team_memory.json` v1 export; dedup partitioned by `entry_type`; unmigrated `?mode=ro` DB compatibility test (`fts_search`, `bridge.cari_solusi_ro`, `memory_map`).
  * `karjimut cleanup` tests: `--dry-run` zero-mutation, active Sleep Cycle lock abort, WAL-safe `sqlite3.Connection.backup()` integrity, soft-quarantine + KTP snapshot rollback, and `team_memory.json` re-export / HMAC warning.
  * Cross-project isolation (`cari_eksternal=False` default, explicit `True` opt-in, disjoint-stack rejection, privacy-safe miss hint).
  * Anthropic dynamic `max_tokens` sizing + 400 retry-down + truncation stop-reason detection across providers; `_MAX_TEAM_KTP_CHARS = 32000` check; byte-identical `.env.example` assertion.
* **`sleep-mcp/tests/test_v2_features.py`, `sleep-mcp/tests/test_unit_core.py`, `sleep-mcp/tests/test_cognitive_memory_and_map.py` (Modify)**:
  * Update existing cross-project fallback assertions to pass explicit `cari_eksternal=True` while adding default-isolation checks.
* **`sleep-mcp/tests/benchmark.py` (Modify)**:
  * Extend Scenario 2 to measure rule duplication rate, opposite-polarity conflict preservation, and ephemeral git/release noise rejection rate.

### Verification Plan

* **Unit & Integration Tests**: `pytest sleep-mcp/tests addons/context_shield/tests -v` (100% pass, including all new Stage 1 + 1b regression tests).
* **Static Analysis & Linting**: `ruff check sleep-mcp/src sleep-mcp/tests` (0 errors).
* **Team Memory Security Audit**: `karjimut verify-team --target-dir .` (valid schema v1, zero injection/secret findings).
* **Empirical Benchmark Regression**: `python sleep-mcp/tests/benchmark.py` — verify Scenario 2 maintains 100% rule retention/unlearning with 0% rule duplication and 100% ephemeral noise rejection, and Scenario 3 maintains 100% Top-1 recall / 0% FPR.
* **Live Dry-Run Smoke Test**: `karjimut cleanup --project karjimut` (dry-run) against the real workspace DB to confirm duplicate KTP rules, `Struktur:` git refs, and legacy changelog rows are accurately detected before any `--apply`.

--------------------------------------------------------------------------------

<!-- Provenance: Indicates initial structural drafting via EGM. -->

*Drafted with EGM*
