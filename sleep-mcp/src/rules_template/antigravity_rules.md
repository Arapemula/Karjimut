---
trigger: always_on
description: Karjimut autonomous memory protocol (Zero-Prompt Vibecoder).
---

<!-- KARJIMUT:START -->
# Karjimut Automatic Memory Rule
Use the active workspace folder name (lowercase kebab-case) as `kode_proyek` and its absolute path as `path_workspace`. Call `karjimut` MCP tools automatically without waiting for user prompts:
1. **Session Start**: Call `baca_ktp_proyek(kode_proyek, path_workspace)` on the first coding/analysis turn to load project identity, stack, structure, and architecture rules.
2. **Before Non-Trivial Edit/Debug**: Call `inspeksi_konteks(mode="preflight", path_workspace=..., target=<file>)` on hotspot/unfamiliar files (also builds `.karjimut/workspace_index.db` AST sidecar and checks dead-ends). Use `mode="drift"` after large refactors or `mode="hygiene"` to inspect KTP/archive cleanliness.
3. **Search & Verify Solutions**: Call `cari_laci_solusi(kode_proyek, kata_kunci, path_workspace)` on any error or before modifying a previously-solved area (pass `cari_eksternal=True` only when explicitly searching across other local projects). Whenever a returned `SOLUTION` `#id` is applied or rejected, always call `nilai_solusi(kode_proyek, id_solusi, berhasil=True/False)`.
4. **Dead-End Guard**: When a debugging approach fails, log it via `inspeksi_konteks(mode="dead_end", target="add", path_workspace=..., opsi_json='{"file":...,"error":...,"approach":...,"reason":...}')`; once fixed, resolve it via `target="resolve", opsi_json='{"id":<id>}'`.
5. **After Task**: Call `titip_catatan_kerja(kode_proyek, ringkasan_aksi, path_workspace)` after completing features, code/config edits, architecture decisions, or bugfixes. Format: `Identitas: ... Stack: ... Struktur: ... Aturan: ... Solusi: <max 2 sentences> #tag1 #tag2` (no full stack traces).
6. **Security**: Never log `.env`, private keys, or secret API tokens into memory.
<!-- KARJIMUT:END -->
