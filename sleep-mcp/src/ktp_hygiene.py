"""Modul higienitas KTP Proyek murni (I/O-free) untuk Elastic Core Karjimut.

Menyatukan logika pembersihan & normalisasi KTP agar distiller lokal,
output LLM, dan perintah `karjimut cleanup` selalu memakai aturan yang sama:
  1. Polarity-safe bidirectional rule subsumption & self-deduplication
     (aturan berlawanan polaritas TIDAK pernah saling menimpa).
  2. Deteksi konflik polaritas non-destruktif (disajikan out-of-band,
     tidak pernah ditulis inline ke dalam `ringkasan_inti`).
  3. Sanitasi `Struktur:` (buang git ref, commit SHA, tag versi, URL/org).
  4. Proteksi `Identitas:` dari timpaan catatan rilis kosong.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable, Literal

from .tokenizer_utils import normalisasi_spasi

PolaritasAturan = Literal["MANDATORY", "PROHIBITIVE", "MIXED", "NEUTRAL"]

_RE_POLARITAS_LARANG = re.compile(
    r"\b(?:dilarang(?:\s+keras)?|jangan(?:\s+pernah)?|tidak\s+boleh|tak\s+boleh|"
    r"tanpa\s+(?:force-?push|cdn|innerhtml|perubahan|url)|"
    r"hindari|never|forbid(?:den)?|prohibit(?:ed)?|do\s+not|don't|must\s+not|mustn't)\b",
    re.I,
)
_RE_POLARITAS_WAJIB = re.compile(
    r"\b(?:wajib|harus|selalu|pastikan|must|always|require[ds]?|mandatory)\b",
    re.I,
)

# Stopword untuk menghitung kesamaan subjek aturan (tetap memisahkan polaritas lebih dulu).
_STOPWORDS_SUBJEK: frozenset[str] = frozenset(
    {
        "yang", "dan", "di", "ke", "dari", "untuk", "pada", "dengan", "ini", "itu",
        "setiap", "semua", "seluruh", "agar", "supaya", "karena", "sehingga", "bila",
        "jika", "saat", "ketika", "atau", "serta", "tanpa", "oleh", "tetap", "sudah",
        "belum", "akan", "bisa", "dapat", "jadi", "hanya", "juga", "lebih", "baru",
        "lama", "pakai", "gunakan", "menggunakan", "memakai", "menjaga", "jaga",
        "wajib", "harus", "selalu", "pastikan", "dilarang", "keras", "jangan", "pernah",
        "tidak", "boleh", "tak", "hindari",
        "the", "a", "an", "of", "to", "in", "on", "for", "with", "and", "or", "all",
        "must", "always", "never", "forbid", "forbidden", "prohibit", "prohibited",
        "not", "do", "dont", "use", "using", "keep", "ensure",
    }
)

_RE_NARASI_CHANGELOG_HYGIENE = re.compile(
    r"\b(?:commit\s+[0-9a-f]{6,}|log\s*#\d+|\d+\s+unit\s+test|lulus\s+100%|passed\s+100%|"
    r"berhasil\s+di-?(?:push|commit|rilis|deploy|hapus|bersihkan|sinkronkan)|"
    r"rilis\s+v\d+\.\d+|versi\s+saat\s+ini\s+v?\d+\.\d+|bump\s+version|"
    r"audit\s+menyeluruh|workspace\s+dibersihkan|file\s+sampah)\b",
    re.I,
)

_RE_RELEASE_IDENTITAS = re.compile(
    r"^(?:(?:proyek|project)\s+)?[\w.-]+\s+v?\d+\.\d+(?:\.\d+)?(?:\s*(?:release|rilis|hotfix|patch|update|build))?$|"
    r"^v?\d+\.\d+(?:\.\d+)?\s*(?:release|rilis|hotfix|patch|update)?$",
    re.I,
)

# Pola noise non-direktori yang sering bocor ke `Struktur:`
_RE_STRUKTUR_GIT_REF = re.compile(
    r"^(?:origin|upstream|remotes?|refs|heads|tags|karjimut)/(?:main|master|dev|develop|release|head|[\w.-]+)?(?:\s*\([0-9a-f]{6,40}\))?/?$|"
    r"^tag\s+v?\d+\.\d+[\w.-]*$|"
    r"\([0-9a-f]{6,40}\)\s*$|"
    r"^(?:https?://|git@|github\.com/)",
    re.I,
)
_STRUKTUR_DIABAIKAN_EXACT: frozenset[str] = frozenset(
    {
        "origin", "origin/", "upstream", "upstream/", "refs", "refs/",
        "head", "main", "master", "http", "http/", "https", "https/",
        "localhost", "localhost/", "node_modules", "node_modules/",
        ".venv", ".venv/", "venv", "venv/", "__pycache__", "__pycache__/",
        ".git", ".git/", "site-packages", "site-packages/", "dist-packages", "dist-packages/",
    }
)


def deteksi_polaritas_aturan(aturan: str) -> PolaritasAturan:
    """Mengklasifikasikan polaritas aturan sebelum normalisasi stopword."""
    teks = normalisasi_spasi(str(aturan or ""))
    if not teks:
        return "NEUTRAL"
    ada_larang = bool(_RE_POLARITAS_LARANG.search(teks))
    ada_wajib = bool(_RE_POLARITAS_WAJIB.search(teks))
    if ada_larang and ada_wajib:
        # Jika salah satunya di awal kalimat, hormati polaritas klausa utama; jika tidak, tandai MIXED
        if re.match(r"^\s*(?:dilarang|jangan|tidak\s+boleh|never|do\s+not|don't)\b", teks, re.I):
            return "PROHIBITIVE"
        if re.match(r"^\s*(?:wajib|harus|selalu|must|always)\b", teks, re.I):
            return "MIXED"
        return "MIXED"
    if ada_larang:
        return "PROHIBITIVE"
    if ada_wajib:
        return "MANDATORY"
    return "NEUTRAL"


def kata_subjek_aturan(aturan: str) -> set[str]:
    """Mengekstrak himpunan token subjek domain (memecah path/slash agar varian singkat cocok)."""
    kata = re.findall(r"[a-z0-9_./=+-]+", str(aturan or "").lower())
    hasil: set[str] = set()
    for k in kata:
        k_clean = k.strip(".,;:()[]{}\"'`")
        if not k_clean:
            continue
        kandidat = [k_clean]
        if "/" in k_clean:
            kandidat.extend(p.strip(".,;:()[]{}\"'`") for p in k_clean.split("/") if p)
        for seg in kandidat:
            if seg == "zero":
                seg = "0"
            if len(seg) > 2 and seg not in _STOPWORDS_SUBJEK:
                hasil.add(seg)
    return hasil


def _jaccard(a: set[str], b: set[str]) -> float:
    gab = a | b
    if not gab:
        return 0.0
    return len(a & b) / len(gab)


def _norm_banding(teks: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w./=+-]+", " ", str(teks or "").lower())).strip()


def _polaritas_berlawanan(pol_a: PolaritasAturan, pol_b: PolaritasAturan) -> bool:
    return {pol_a, pol_b} == {"MANDATORY", "PROHIBITIVE"}


def deteksi_konflik_polaritas(aturan_list: list[str]) -> list[dict[str, Any]]:
    """Mendeteksi pasangan aturan berlawanan polaritas pada subjek domain yang bertumpuk (non-destruktif)."""
    konflik: list[dict[str, Any]] = []
    meta = [
        (idx + 1, a, deteksi_polaritas_aturan(a), kata_subjek_aturan(a))
        for idx, a in enumerate(aturan_list)
        if str(a or "").strip()
    ]
    for i in range(len(meta)):
        idx_a, text_a, pol_a, subj_a = meta[i]
        if pol_a not in ("MANDATORY", "PROHIBITIVE") or len(subj_a) < 2:
            continue
        for j in range(i + 1, len(meta)):
            idx_b, text_b, pol_b, subj_b = meta[j]
            if not _polaritas_berlawanan(pol_a, pol_b) or len(subj_b) < 2:
                continue
            irisan = subj_a & subj_b
            sim = _jaccard(subj_a, subj_b)
            # Wajib minimal 2 token subjek domain yang sama DAN overlap bermakna (tekan false positive)
            if len(irisan) >= 2 and (sim >= 0.35 or len(irisan) >= min(len(subj_a), len(subj_b))):
                konflik.append(
                    {
                        "index_a": idx_a,
                        "index_b": idx_b,
                        "polarity_a": pol_a,
                        "polarity_b": pol_b,
                        "rule_a": text_a,
                        "rule_b": text_b,
                        "shared_tokens": sorted(irisan)[:6],
                        "similarity": round(sim, 3),
                    }
                )
    return konflik


def _sisip_atau_lebur_aturan(
    hasil: list[str],
    kandidat: str,
    *,
    prefer_newer_on_tie: bool = True,
) -> tuple[bool, str]:
    """Menambahkan `kandidat` ke `hasil` atau meleburnya bila duplikat/subsumed dengan polaritas kompatibel.

    Returns:
        `(merged, action_reason)` di mana `merged=True` berarti tidak menambah jumlah aturan.
    """
    norm_baru = _norm_banding(kandidat)
    pol_baru = deteksi_polaritas_aturan(kandidat)
    subj_baru = kata_subjek_aturan(kandidat)

    for i, lama in enumerate(hasil):
        norm_lama = _norm_banding(lama)
        if norm_baru == norm_lama:
            if prefer_newer_on_tie and len(kandidat) >= len(lama):
                hasil[i] = kandidat
            return True, "exact_duplicate"

        pol_lama = deteksi_polaritas_aturan(lama)
        if _polaritas_berlawanan(pol_baru, pol_lama):
            # Jangan pernah menimpa aturan berlawanan polaritas!
            continue

        subj_lama = kata_subjek_aturan(lama)
        if not subj_baru or not subj_lama:
            continue

        sim = _jaccard(subj_baru, subj_lama)
        irisan_len = len(subj_baru & subj_lama)
        min_len = min(len(subj_baru), len(subj_lama))
        overlap_coeff = irisan_len / min_len if min_len > 0 else 0.0

        # 1. Bidirectional strict subset subsumption (pertahankan aturan yang lebih rinci/superset)
        if min_len >= 2:
            if subj_baru < subj_lama:
                # Aturan baru lebih pendek & sudah tercakup penuh pada aturan lama -> pertahankan lama
                return True, "subsumed_by_existing"
            if subj_lama < subj_baru:
                # Aturan baru memperluas/merinci aturan lama -> ganti ke versi lebih spesifik
                hasil[i] = kandidat
                return True, "expanded_existing"

        # 2. Near-subsumption (aturan ringkas mengulang >=72% kata inti aturan rinci, minimal 4 token sama)
        if irisan_len >= 4 and overlap_coeff >= 0.72:
            if len(subj_baru) > len(subj_lama):
                hasil[i] = kandidat
                return True, "near_expanded_existing"
            if len(subj_baru) < len(subj_lama):
                return True, "near_subsumed_by_existing"
            if prefer_newer_on_tie:
                hasil[i] = kandidat
            return True, "near_duplicate_merge"

        # 3. High Jaccard overlap dengan polaritas kompatibel
        if sim >= 0.55:
            if len(subj_baru) < len(subj_lama) and (subj_baru <= subj_lama):
                return True, "subsumed_by_existing"
            if prefer_newer_on_tie:
                hasil[i] = kandidat
            elif len(kandidat) > len(lama):
                hasil[i] = kandidat
            return True, "high_jaccard_merge"

    hasil.append(kandidat)
    return False, "added"


def gabung_aturan_higienis(
    aturan_lama: list[str],
    aturan_baru: list[str],
    max_aturan: int | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Penggabungan aturan higienis untuk Elastic Core maupun Bounded Mode.

    - Self-deduplikasi `aturan_lama` agar duplikat warisan ikut mengecil secara deterministik.
    - Menjaga aturan berlawanan polaritas tetap utuh (tidak saling menimpa) dan melaporkannya
      di `stats["polarity_conflicts"]`.
    - Bidirectional subsumption: aturan singkat tidak pernah menimpa aturan yang lebih rinci.
    - Jika `max_aturan == 0`, tidak ada pemotongan paksa (Elastic Core).
    """
    rules_merged = 0
    changelog_dropped = 0
    hasil: list[str] = []

    # 1. Self-dedup aturan_lama
    for lama in aturan_lama:
        bersih = normalisasi_spasi(str(lama or "")).rstrip(" .;")
        if not bersih:
            continue
        if _RE_NARASI_CHANGELOG_HYGIENE.search(bersih):
            changelog_dropped += 1
            continue
        merged, _ = _sisip_atau_lebur_aturan(hasil, bersih, prefer_newer_on_tie=False)
        if merged:
            rules_merged += 1

    # 2. Merge aturan_baru
    for baru in aturan_baru:
        bersih = normalisasi_spasi(str(baru or "")).rstrip(" .;")
        if not bersih:
            continue
        if _RE_NARASI_CHANGELOG_HYGIENE.search(bersih):
            changelog_dropped += 1
            continue
        merged, _ = _sisip_atau_lebur_aturan(hasil, bersih, prefer_newer_on_tie=True)
        if merged:
            rules_merged += 1

    if max_aturan is not None and int(max_aturan) > 0 and len(hasil) > int(max_aturan):
        hasil = hasil[-int(max_aturan) :]

    konflik = deteksi_konflik_polaritas(hasil)
    return hasil, {
        "rules_merged": rules_merged,
        "changelog_dropped": changelog_dropped,
        "polarity_conflicts": konflik,
        "polarity_conflicts_count": len(konflik),
    }


def _adalah_noise_struktur(item: str, workspace: Path | None = None) -> bool:
    """True bila item `Struktur:` adalah git ref, commit SHA, tag versi, atau path tak valid."""
    raw = normalisasi_spasi(str(item or "")).strip(" ,;.")
    if not raw:
        return True
    low = raw.lower()
    if low in _STRUKTUR_DIABAIKAN_EXACT:
        return True
    if _RE_STRUKTUR_GIT_REF.search(raw):
        return True
    if "://" in raw or raw.startswith(("http:", "https:")):
        return True
    # Segmen dengan spasi di tengah (mis. 'origin/main (316e3cb)' atau 'tag v2.2.1') bukan nama folder kode
    if " " in raw:
        return True
    # Validasi ringan jika workspace nyata tersedia di disk:
    # Tolak nama tunggal berkedalaman 1 berakhiran '/' berawalan huruf kapital tunggal (mis. 'Arapemula/')
    # bila tidak ada di disk dan tidak lazim sebagai folder proyek standar.
    if workspace is not None and workspace.is_dir():
        rel_clean = raw.rstrip("/").lstrip("./")
        if rel_clean and not (workspace / rel_clean).exists():
            # Jangan membuang folder sub-paket dalam repo kalau mungkin berada di subfolder (mis. 'src/', 'tests/')
            if "/" not in rel_clean and rel_clean[:1].isupper() and not any(
                (sub / rel_clean).exists()
                for sub in workspace.iterdir()
                if sub.is_dir() and not sub.name.startswith(".")
            ):
                return True
    return False


def _kanonisasi_item_struktur(item: str) -> str:
    """Menyeragamkan path direktori (slash POSIX & trailing `/` untuk folder tanpa ekstensi file)."""
    norm = normalisasi_spasi(str(item or "")).replace("\\", "/").strip(" ,;.")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return ""
    # Jika punya trailing slash, rapikan slash ganda
    if norm.endswith("/"):
        return re.sub(r"/{2,}", "/", norm)
    # Jangan tambahkan '/' pada file ber-ekstensi eksplisit (mis. README.md, .gitignore, app.py)
    last_seg = norm.rsplit("/", 1)[-1]
    if "." in last_seg and not last_seg.startswith("."):
        return re.sub(r"/{2,}", "/", norm)
    # Dotfiles (mis. .cursorrules, .gitignore) biarkan tanpa '/', sedangkan folder umum seperti .agents/.github/sleep-mcp
    # hanya diberi '/' bila bukan file konfigurasi standar.
    if last_seg in {".gitignore", ".cursorignore", ".geminiignore", ".cursorrules", ".env", "LICENSE", "Makefile", "Dockerfile"}:
        return norm
    return re.sub(r"/{2,}", "/", norm) + "/"


def bersihkan_struktur(
    items: Iterable[str],
    *,
    workspace: Path | None = None,
) -> tuple[list[str], list[str]]:
    """Membersihkan dan menormalisasi daftar `Struktur:`, mengembalikan `(kept, pruned)`."""
    kept: list[str] = []
    pruned: list[str] = []
    seen_lower: set[str] = set()

    for raw in items:
        teks = normalisasi_spasi(str(raw or "")).strip(" ,;.")
        if not teks:
            continue
        if _adalah_noise_struktur(teks, workspace=workspace):
            pruned.append(teks)
            continue
        canon = _kanonisasi_item_struktur(teks)
        if not canon:
            pruned.append(teks)
            continue
        key = canon.lower()
        # Dedup varian tanpa/dengan trailing slash (mis. 'sleep-mcp' vs 'sleep-mcp/')
        if key in seen_lower:
            pruned.append(teks)
            continue
        seen_lower.add(key)
        kept.append(canon)
    return kept, pruned


def pilih_identitas_aman(identitas_lama: str, identitas_baru: str, kode_proyek: str = "") -> str:
    """Mencegah `Identitas:` bermakna tertimpa oleh string rilis singkat (mis. 'Karjimut v2.2.2 release')."""
    lama = normalisasi_spasi(str(identitas_lama or "")).strip(" .;")
    baru = normalisasi_spasi(str(identitas_baru or "")).strip(" .;")
    if not baru:
        return lama
    if lama and (_RE_RELEASE_IDENTITAS.match(baru) or _RE_NARASI_CHANGELOG_HYGIENE.search(baru)):
        return lama
    if kode_proyek and baru.lower() in {kode_proyek.lower(), f"proyek {kode_proyek}".lower(), f"project {kode_proyek}".lower()}:
        return lama
    return baru


def rapikan_komponen_ktp(
    kode: str,
    identitas: str,
    stack: list[str],
    struktur: list[str],
    aturan: list[str],
    *,
    max_aturan: int | None = None,
    workspace: Path | None = None,
    identitas_lama: str = "",
) -> dict[str, Any]:
    """Pipa higienitas KTP terpadu untuk distiller lokal, output LLM, dan `karjimut cleanup`."""
    ident_final = pilih_identitas_aman(identitas_lama, identitas, kode)

    stack_bersih: list[str] = []
    seen_stack: set[str] = set()
    for st in stack:
        s_clean = normalisasi_spasi(str(st or "")).strip(" ,;.")
        if s_clean and s_clean.lower() not in seen_stack:
            seen_stack.add(s_clean.lower())
            stack_bersih.append(s_clean)

    struktur_bersih, struktur_pruned = bersihkan_struktur(struktur, workspace=workspace)
    aturan_bersih, stats_aturan = gabung_aturan_higienis(aturan, [], max_aturan=max_aturan)

    return {
        "identitas": ident_final,
        "stack": stack_bersih,
        "struktur": struktur_bersih,
        "aturan": aturan_bersih,
        "stats": {
            "rules_merged": int(stats_aturan["rules_merged"]),
            "changelog_dropped": int(stats_aturan["changelog_dropped"]),
            "struktur_pruned": len(struktur_pruned),
            "struktur_pruned_items": struktur_pruned,
            "polarity_conflicts": stats_aturan["polarity_conflicts"],
            "polarity_conflicts_count": int(stats_aturan["polarity_conflicts_count"]),
        },
    }


def format_ringkas_konflik_polaritas(konflik_list: list[dict[str, Any]]) -> str:
    """Memformat ringkasan konflik polaritas untuk ekor volatil `baca_ktp_proyek` (out-of-band)."""
    if not konflik_list:
        return ""
    potongan = [
        f"Aturan #{c['index_a']} vs #{c['index_b']} ({', '.join(c['shared_tokens'][:3])})"
        for c in konflik_list[:3]
    ]
    extra = f" +{len(konflik_list) - 3} lainnya" if len(konflik_list) > 3 else ""
    return (
        f"Indikasi konflik polaritas aturan KTP ({'; '.join(potongan)}{extra}); "
        f"tinjau via `karjimut cleanup` tanpa kehilangan aturan aktif."
    )
