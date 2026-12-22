# Karjimut Context Shield (v0.2.0 — Anti-Token-Reduction-Trap Edition)

Add-on **Sleep-Time Pre-Flight & Lossless Observation Engine** yang berjalan 100% terisolasi di luar core Karjimut (`0` baris perubahan di `sleep-mcp/src/`, `0` dependency eksternal baru, `0` biaya token LLM).

## 5 Sabuk Pengaman Kualitas (Anti-Penurunan Kinerja AI)

1. **Transitive Blast Radius & PageRank (`indexer.py`, `preflight.py`)**:
   - Melacak pemanggil langsung **dan** pemanggil tidak langsung melalui *re-export hub* (`__all__` / `__init__.py` seperti `consolidator.py`), diurutkan berdasarkan sentralitas *PageRank* (gaya Aider).
   - Menampilkan konstanta publik modul, dekorator kritis (`@mcp.tool`, `@dataclass(frozen=True)`), signature penuh, serta docstring yang berisi constraint keamanan/transaksi.
2. **Grounding & Completeness Badge Jujur (`preflight.py`)**:
   - Memisahkan `[STATIC_PREFIX]` (cacheable) dan `[VOLATILE_TAIL]` (branch, head, landmines, dead-end).
   - Menyertakan label `[CODE > MEMORY]`, `[NAVIGATE_ONLY — verify via LSP/grep before rename]`, mode parser (`EXACT_AST` vs `PARTIAL_REGEX`), dan status `truncated`.
3. **Pola `tee` + Blok Error Utuh `±3` Baris + `AUTO_RAW` (`observer.py`)**:
   - Output `<= 400` token **tidak dikompres** (`AUTO_RAW`) agar bebas friksi.
   - Output gagal mempertahankan seluruh blok `AssertionError` / diff *Expected vs Actual* + `±3` baris konteks (~650 token budget), sambil menyimpan log penuh di DB dan `.karjimut/logs/<obs_id>.log`.
   - Command sukses (`exit == 0`) tetap menyorot baris `Warning` / `skipped` / `0 tests`.
4. **Branch-Aware Dead-End Guard (`store.py`, `preflight.py`)**:
   - Merekam provenance `(git_branch, commit_sha, env_fingerprint)` termasuk hash file impor langsung & manifest dependensi (tanpa membaca `.env`).
   - Otomatis melunakkan peringatan saat pindah branch atau dependensi berubah (tanpa *hard-delete*).
5. **Bridge Read-Only Selaras Core (`bridge.py`)**:
   - Koneksi strict `?mode=ro` + `PRAGMA query_only=ON`, mengikuti rantai `SUPERSEDED` pada `relasi_solusi`, dan memakai `KAMUS_SINONIM_ID_EN` untuk pencarian dwibahasa.

## Pemakaian Cepat (dari root repo)

```bash
python -m addons.context_shield index
python -m addons.context_shield preflight sleep-mcp/src/archive_manager.py --include-ktp
python -m addons.context_shield exec -- python -m unittest discover -s addons/context_shield/tests -v
python -m addons.context_shield get obs_xxxxxxxx --lines 1:80 --grep Error
python -m addons.context_shield dead-end add --file sleep-mcp/src/config.py --error "KeyError" --approach "Hardcode default" --reason "Merusak override test"
python -m addons.context_shield stats
```

## Pengujian & Benchmark Success-Adjusted

```bash
python -m unittest discover -s addons/context_shield/tests -v
python addons/context_shield/benchmark/benchmark_shield.py
```
