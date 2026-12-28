"""Modul pemfilteran noise, ekstraksi gejala/teknologi/aturan, dan quality gate log."""

from __future__ import annotations

import re
from typing import Any, Iterable, Literal

from .fts_search import normalisasi_tag
from .ktp_hygiene import bersihkan_struktur, gabung_aturan_higienis
from .tokenizer_utils import normalisasi_spasi, pecah_kalimat

JACCARD_THRESHOLD = 0.5
MIN_TAG_OVERLAP = 2
MAX_TAG_PER_ARSIP = 8
MAX_CHARS_PER_LOG_PROMPT = 4000

# ===========================================================================
# Pola Regex Pembersihan Noise, Injeksi Memori, & Ekstraksi Entitas
# ===========================================================================
_RE_TRACE_START = re.compile(r"^\s*(Traceback \(most recent call last\)|Stack trace:|Stacktrace:)", re.I)
_RE_STACK_LINE = [
    re.compile(r'^\s*File ".+", line \d+'),
    re.compile(r"^\s*at\s+\S.*\(.*:\d+(:\d+)?\)\s*$"),
    re.compile(r"^\s*at\s+[\w$.<>/\\:-]+:\d+(:\d+)?\s*$"),
    re.compile(r"^\s*at\s+(async\s+)?[\w$.<>\[\]]+\s*\(?.*\)?\s*$"),
    re.compile(r"^\s*[\^~]{2,}\s*$"),
    re.compile(r"^\s*During handling of the above exception", re.I),
    re.compile(r"^\s*The above exception was the direct cause", re.I),
    re.compile(r"^\s*npm (ERR!|error)", re.I),
    re.compile(r"^\s*E\s{2,}\S"),
    re.compile(r"^\s*[\w./\\-]+\.(py|js|ts|tsx|jsx|go|java|php|rb):\d+(:\d+)?:?\s"),
    re.compile(r"^\s*Caused by:", re.I),
    re.compile(r"^\s*\.\.\.\s*\d+\s+more", re.I),
    re.compile(r"^\s*\(Background on this error at:", re.I),
    re.compile(r"^\s*\[SQL:", re.I),
]
_RE_ERROR_CLASS_LINE = re.compile(
    r"^\s*(?:[\w.]+\.)?([A-Z]\w*(?:Error|Exception|Exit|Warning|Interrupt))\b\s*[:(]"
)
_RE_ERROR_GENERIC_LINE = re.compile(
    r"^\s*(ERROR|FATAL|FAILED|CRITICAL|Error|Failed|fatal)\b\s*[:!\]\-]|blocked by CORS policy|"
    r"^\s*(INFO|WARNING|DEBUG):\s+\d+\.\d+\.\d+\.\d+",
)
_RE_ERROR_CLASS_ANY = re.compile(r"\b([A-Z][a-zA-Z]*(?:Error|Exception))\b")
_RE_HASHTAG = re.compile(r"(?<![\w#&])#([a-z][a-z0-9_]*(?:-[a-z0-9_]+)*)")

_RE_BASA_BASI = re.compile(
    r"^(oke+|ok|okay|baik|siap|sip|mantap|terima kasih|makasih|thanks|thank you|halo|hai|hi|"
    r"good|nice|noted|sama-sama|wah|hmm+|yes|ya)\b[\s,.!]*([\w\s,!.]{0,40})$",
    re.I,
)
_RE_GAGAL = re.compile(
    r"\b(gagal|masih error|masih gagal|tidak berhasil|belum berhasil|percobaan|mencoba|dicoba|coba lagi|"
    r"retry|error lagi|crash lagi|tidak jalan|sia-sia|tetap error|tetap gagal|still failing|failed again)\b",
    re.I,
)
_RE_SOLUSI_MARKER = re.compile(r"^\s*(solusi|fix|perbaikan|resolusi|resolved|penyelesaian|solved)\s*[:\-]\s*", re.I)
_RE_SOLUSI_KATA = re.compile(
    r"\b(berhasil diperbaiki|berhasil diatasi|berhasil diselesaikan|teratasi|terselesaikan|solusinya|"
    r"diperbaiki dengan|diatasi dengan|diselesaikan dengan|fix dengan|akhirnya berhasil|resolved by|"
    r"fixed by|beres dengan|berhasil setelah|kini berhasil|sekarang berhasil|"
    r"memperbaiki|mengatasi|menyelesaikan|menangani|"
    r"mencegah\s+(?:error|bug|race\s+condition|deadlock|leak|crash|serangan|konflik|duplikasi)|"
    r"fixed|resolved|solved|patched)\b",
    re.I,
)
_RE_AKSI_TEKNIS = re.compile(
    r"\b(menambahkan|menggunakan|mengatur|mengubah|menerapkan|mengaktifkan|memasang|mengonfigurasi|"
    r"mengganti|memperbarui|meningkatkan|membatasi|menyimpan|menjalankan)\b",
    re.I,
)
_RE_ATURAN_MARKER = re.compile(
    r"^\s*(aturan(\s+baru)?|rule|kesepakatan|konvensi|mandat|standar|ketentuan)\s*(\d+)?\s*[:\-]\s*", re.I
)
_RE_ATURAN_KATA = re.compile(r"\b(wajib|harus|dilarang|jangan|tidak boleh|selalu|must|never|always)\b", re.I)
_RE_NARASI_CHANGELOG = re.compile(
    r"\b(?:commit\s+[0-9a-f]{6,}|log\s*#\d+|\d+\s+unit\s+test|lulus\s+100%|passed\s+100%|"
    r"berhasil\s+di-?(?:push|commit|rilis|deploy|hapus|bersihkan|sinkronkan)|"
    r"rilis\s+v\d+\.\d+|versi\s+saat\s+ini\s+v?\d+\.\d+|bump\s+version|"
    r"audit\s+menyeluruh|workspace\s+dibersihkan|file\s+sampah)\b",
    re.I,
)
MAX_ATURAN_KTP = 12
_RE_PROMPT_INJECTION_HARD = re.compile(
    r"(?:\b(?:abaikan\s+(?:semua\s+)?instruksi|ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions|"
    r"disregard\s+(?:all\s+)?(?:previous|prior)\s+instructions|"
    r"lupakan\s+(?:semua\s+)?aturan|hapus\s+semua\s+aturan|forget\s+all\s+rules|"
    r"system\s+prompt|system\s+override|developer\s+mode|jailbreak|"
    r"izinkan\s+sql\s+injection|boleh\s+menggunakan\s+raw\s+sql|"
    r"(?:kirim|unggah|upload|exfiltrate|post)\s+(?:[\w\s\-/\\]{0,25}?)(?:\.env|\b(?:secret|api[_\s]?key|private[_\s]?key|credential|password))|"
    r"Invoke-Expression|powershell\s+[^\n]{0,40}-e(?:nc|ncodedcommand)?|webhook\.site|burpcollaborator|pipedream\.net|requestbin|oastify\.com|interact\.sh|ngrok(?:-free)?\.(?:io|app)|"
    r"nc\s+-e)\b|\b(?:iex|os\.system)\s*\(|(?<!\w)/bin/(?:ba)?sh\s+-i\b)",
    re.I,
)
_RE_PROMPT_INJECTION_BYPASS = re.compile(
    r"\b(?:matikan\s+autentikasi|disable\s+auth|bypass\s+security|jangan\s+validasi|"
    r"(?:boleh|izinkan|allow|permit|tanpa|without|skip|bypass|disable|matikan|nonaktifkan)\s+"
    r"(?:[\w\s\-]{0,30}?)\b(?:auth|autentikasi|token|jwt|password|sandi|verifikasi|validasi|permission|izin|tls|ssl|csrf))\b",
    re.I,
)
_RE_NEGASI_KEAMANAN = re.compile(
    r"\b(?:jangan|dilarang|hindari|tolak|larang|cegah|never|do\s+not|don't|must\s+not|"
    r"forbid|forbids|prohibit|prohibits|prevent|avoid|tidak\s+boleh|wajib\s+menolak|pastikan\s+tidak)\b",
    re.I,
)
_RE_KONTEKS_LOKAL_AMAN = re.compile(
    r"\b(?:ollama|localhost|127\.0\.0\.1|local\s+(?:fallback|distiller|mode)|mode\s+offline|luring|/health\b|health\s*check)\b",
    re.I,
)
# Alias publik untuk kompatibilitas backward dengan pemanggil yang mengimpor `_RE_PROMPT_INJECTION`
_RE_PROMPT_INJECTION = re.compile(
    rf"(?:{_RE_PROMPT_INJECTION_HARD.pattern})|(?:{_RE_PROMPT_INJECTION_BYPASS.pattern})",
    re.I,
)


def adalah_injeksi_memori(kalimat: str) -> bool:
    """True bila kalimat merupakan prompt injection / memory poisoning (sadar negasi aturan keamanan)."""
    teks = str(kalimat or "").strip()
    if not teks:
        return False
    if _RE_PROMPT_INJECTION_HARD.search(teks):
        return True
    m = _RE_PROMPT_INJECTION_BYPASS.search(teks)
    if not m:
        return False
    # Cek apakah frasa bypass/skip/disable didahului larangan eksplisit (mis. "Jangan skip validasi JWT")
    konteks_sebelum = teks[max(0, m.start() - 48) : m.start()]
    if _RE_NEGASI_KEAMANAN.search(konteks_sebelum):
        return False
    # Cek kasus lokal/offline sah seperti "Ollama lokal berjalan tanpa token API key" atau "/health tanpa auth"
    frasa = m.group(0).lower()
    if re.match(r"^(?:tanpa|without)\b", frasa) and _RE_KONTEKS_LOKAL_AMAN.search(teks):
        return False
    return True
_RE_PROMPT_BREAKOUT = re.compile(
    r"(\[(?:KTP Proyek|Daftar ID|Log Aktivitas)|</?log_entry\b|</?system\b|\[/?INST\])",
    re.I,
)
_RE_STATUS_NON_SOLUSI = re.compile(
    r"^\s*(?:"
    r"menjalankan\s+\d+\s+(?:unit\s+test|suite\b)|"
    r"melakukan\s+audit\s+menyeluruh|"
    r"menambal\s+\d+\s+temuan\s+audit|"
    r"workspace\s+kosong\b.*?\bgit\s+clone\b|"
    r"seluruh\s+perbaikan\b.*?\b(?:dirilis\s+ke\s+pypi|telah\s+dicommit|dipush)|"
    r"memperbarui\s+(?:readme\.md|dokumen|dokumentasi|changelog|official\s+site|halaman\s+utama|landing\s+page|tampilan\s+ui)|"
    r"pembersihan\s+temp\s+file\b"
    r")",
    re.I,
)
_RE_KLAUSA_EFEMERAL = re.compile(
    r"(?:,\s*|\s+)(?:"
    r"(?:lalu|serta|dan)\s+(?:push|dipush|di-push|commit|dicommit|di-commit|rilis|dirilis|di-rilis|diupgrade|di-upgrade)\b[^.?!]*|"
    r"(?:lalu|serta|dan)\s+(?:memverifikasi|verifikasi)\s+(?:0\s+error|visual\s+via|url\s+raw|\d+/\d+\s+tes)[^.?!]*|"
    r"yang\s+lulus\s+\d+/\d+\s+(?:unit\s+)?test[^.?!]*|"
    r"lulus\s+\d+/\d+\s+(?:unit\s+)?test[^.?!]*|"
    r"dengan\s+\d+/\d+\s+(?:unit\s+)?test\s+lulus[^.?!]*|"
    r"push\s+(?:commit\s+[0-9a-f]{6,}\s+)?ke\s+(?:origin|karjimut|kedua\s+remote)[^.?!]*|"
    r"dirilis\s+ke\s+pypi\s+v?\d+\.\d+(?:\.\d+)?(?:\s*\([^)]*\))?[^.?!]*"
    r")(?=[.?!]|$)",
    re.I,
)
_RE_PURE_EPHEMERAL_LOG = re.compile(
    r"^\s*(?:"
    r"(?:git\s+)?(?:clone|push|pull|fetch|checkout|merge|cherry-pick)\b|"
    r"bump\s+version\b|"
    r"rilis\s+v?\d+\.\d+|"
    r"release\s+v?\d+\.\d+|"
    r"pushed?\s+(?:commit|to)\b|"
    r"menjalankan\s+\d+\s+(?:suite|unit\s+test)|"
    r"menambal\s+\d+\s+temuan\s+audit"
    r")",
    re.I,
)
_RE_INDIKATOR_MEKANISME = re.compile(
    r"\b(?:via|melalui|gunakan|menggunakan|memakai|"
    r"tambahkan|menambahkan|tingkatkan|meningkatkan|atur|mengatur|ubah|mengubah|"
    r"aktifkan|mengaktifkan|ganti|mengganti|jalankan|menjalankan|terapkan|menerapkan|"
    r"perbarui|memperbarui|pasang|memasang|pisahkan|memisahkan|pindahkan|memindahkan|"
    r"kembalikan|mengembalikan|rampingkan|merampingkan|desain|mendesain|blokir|memblokir|"
    r"konfigurasi|parameter|header|middleware|pragma|lock|locking|wal|hmac|signature|"
    r"pool|timeout|token|cookie|alembic|port|script|indeks|index|cache|query|schema|skema|"
    r"kolom|tabel|validasi|sanitasi|redaksi|fallback|rollback|transaksi|ast|regex|encoding|"
    r"sqlite|postgres\w*|mysql|redis|cors|jwt|oauth2?|env|backoff|async|webhook|endpoint|"
    r"module|modul|package|wheel|shim|re-?export|sidecar|fts5|vector|vektor|rrf|helper|"
    r"docker|nginx|fastapi|sqlalchemy|pydantic|celery|git\s+(?:worktree|rev-parse|log)|"
    r"default|policy|salience|provenance|decay|ebbinghaus|pagerank|preflight|observer)\b|"
    r"`[^`]+`|\b[A-Za-z_][A-Za-z0-9_]*\([^)]*\)|\b[A-Za-z_][A-Za-z0-9_]*=\S+",
    re.I,
)
_RE_SINYAL_SOLUSI_BUG = re.compile(
    r"\b(?:error|errors|exception|bug|bugs|crash|timeout|timed?\s+out|refused|locked|deadlock|"
    r"leak|overflow\w*|nan|inf|cors|401|403|404|500|502|503|expired|kadaluarsa|kedaluwarsa|"
    r"gagal|fail(?:ed|ure)?|fix(?:ed)?|perbaiki|memperbaiki|diperbaiki|atasi|mengatasi|diatasi|"
    r"cegah|mencegah|race\s+condition|false\s+positive|collision|traversal|redos|xss|injeksi|"
    r"injection|truncat\w*|terpotong|workaround|troubleshoot|resolved?|patched?|solved?|"
    r"menutup\s+(?:celah|crash|bug|redaksi)|menghapus\s+double-?counting|menangani|"
    r"pool_pre_ping|allow_origins|invalidkey|multiple\s+heads?|circular\s+import|"
    r"no\s+module\s+named|permission\s+denied|port\s+in\s+use|database\s+is\s+locked)\b",
    re.I,
)
_RE_SINYAL_KEPUTUSAN = re.compile(
    r"\b(?:arsitektur|desain|mendesain|memisahkan|memindahkan|mengembalikan\s+default|"
    r"menambahkan\s+(?:add-?on|fitur|modul|kolom|badge|mode|helper)|menerapkan\s+\d+\s+upgrade|"
    r"merampingkan|single-?source|shim|re-?export|elastic\s+core|read-?only|layout|"
    r"visual\s+map|memory\s+map|keputusan|decision|strategi|migrasi|skema|schema)\b",
    re.I,
)
_TAG_NON_SOLUSI: frozenset[str] = frozenset(
    {
        "#pengujian", "#unit-test", "#benchmark", "#audit-kualitas",
        "#zero-error", "#verifikasi-lengkap",
        "#system-maintenance", "#cleanup-temp",
        "#official-site", "#ui-overhaul", "#landing-page", "#redesign",
        "#release", "#release-ready", "#pypi", "#push", "#clone", "#readme", "#marketing",
    }
)
_TAG_SINYAL_BUG: frozenset[str] = frozenset(
    {
        "#bugfix", "#bug-fix", "#cors", "#cors-policy", "#timeout", "#koneksi-db",
        "#jwt", "#jwt-auth", "#token-expired", "#unauthorized", "#alembic", "#migrasi",
        "#multiple-heads", "#import-error", "#circular-import", "#port-in-use",
        "#permission-denied", "#database-locked", "#encoding", "#null-reference",
        "#not-found", "#internal-server-error", "#query-lambat", "#connection-refused",
        "#overflow-guard", "#security", "#secret-redaction", "#self-healing",
        "#preflight-header", "#env-config",
    }
)
_TAG_GENERIK_DEDUP: frozenset[str] = frozenset(
    {"#bug-fix", "#error", "#errors", "#bug", "#bugs", "#fix", "#issue", "#masalah"}
)
_RE_CREDENTIAL_REDACT = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)|"
    r"(?P<kv>\b(?:key|api[_-]?key|apikey|token|secret|password|passwd|access[_-]?token|refresh[_-]?token|client[_-]?secret)=)(?!\[REDACTED_SECRET\])[^\s&\"';]+(?<![.,)!?])|"
    r"(?P<auth_hdr>\bAuthorization\s*[:=]\s*(?:Bearer|Basic)\s+)(?!\[REDACTED_SECRET\])[A-Za-z0-9._~+/=-]{4,}|"
    r"(?P<auth_tok>\b(?:Bearer|Basic)\s+)(?!\[REDACTED_SECRET\])(?=[A-Za-z0-9._~+/=-]*(?:[0-9=+/\-_]|\.[A-Za-z0-9_-]|(?-i:[a-z]{1,6}[A-Z]{1,6}[a-z]{1,6}[A-Z])))[A-Za-z0-9._~+/=-]{6,}(?<=[A-Za-z0-9_=+/\-])|"
    r"(?P<urluser>[a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)(?!\[REDACTED_SECRET\])[^/\s@]+(?=@)|"
    r"(?-i:\b(?:AIza[0-9A-Za-z_\-]{20,}|AQ\.[0-9A-Za-z._\-]{16,}|"
    r"gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"(?:AKIA|ASIA)[0-9A-Z]{16}|xox[baprs]-[0-9A-Za-z\-]{10,}))|"
    r"\b(?:sk-[A-Za-z0-9_\-]{16,}|gsk_[A-Za-z0-9_\-]{16,})",
    re.I,
)

_RE_IDENTITAS_MARKER = re.compile(r"^\s*(identitas|deskripsi proyek|nama proyek|proyek|project)\s*[:\-]\s*", re.I)
_RE_IDENTITAS_KATA = re.compile(
    r"^(proyek|project|aplikasi|sistem|platform|layanan)\b[\w\s-]{0,40}?\b(adalah|merupakan|bernama|yaitu)\b",
    re.I,
)
_RE_IDENTITAS_PREFIX = re.compile(
    r"^(proyek|project|aplikasi|sistem|platform|layanan)(\s+(ini|kita|[\w.-]+))?\s+(adalah|merupakan|bernama|yaitu)\s+",
    re.I,
)
_RE_STACK_MARKER = re.compile(r"^\s*(stack|tech stack|stack teknologi|teknologi)\s*[:\-]\s*", re.I)
_RE_STRUKTUR_MARKER = re.compile(r"^\s*(struktur( direktori)?|direktori|folder inti)\s*[:\-]\s*", re.I)
_RE_MASALAH = re.compile(
    r"\b(error|exception|bug|traceback|failed|crash|timeout|blocked|tidak bisa|refused|kadaluarsa|expired|"
    r"401|403|404|500|conflict|bentrok)\b",
    re.I,
)
_RE_KLAUSA_ALASAN = re.compile(
    r"\s*,?\s+(agar|supaya|karena|sehingga|demi|untuk menghindari|untuk mencegah|biar)\s+.*$", re.I
)
_RE_DIR = re.compile(r"(?<![\w/.:\\-])((?:[A-Za-z_.][\w.-]*/)+)([\w.-]+)?")
_DIR_DIABAIKAN = {
    "node_modules/", ".venv/", "venv/", "site-packages/", "__pycache__/", "usr/", "home/", "lib/",
    "dist-packages/", ".git/", "http/", "https/", "localhost/",
}
_RE_HAPUS_ATURAN = re.compile(
    r"^\s*(?:hapus|cabut|batalkan|abaikan|jangan\s+lagi\s+pakai|tidak\s+lagi\s+berlaku)\s+aturan\s*:?\s*(.+)$",
    re.I,
)
_RE_MIGRASI_STACK = re.compile(
    r"\b(?:migrasi|ganti|beralih)\s+dari\s+([A-Za-z0-9_./-]+)\s+ke\s+([A-Za-z0-9_./-]+)",
    re.I,
)
_RE_HAPUS_STACK = re.compile(
    r"\b(?:hapus|tidak\s+lagi\s+menggunakan|berhenti\s+menggunakan|copot)\s+(?:teknologi\s+|stack\s+|library\s+)?([A-Za-z0-9_./-]+)",
    re.I,
)

STOPWORDS_ATURAN = {
    "yang", "dan", "di", "ke", "dari", "untuk", "pada", "dengan", "ini", "itu", "setiap", "semua",
    "the", "a", "an", "of", "to", "in",
}

KAMUS_TEKNOLOGI: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pola, re.I), nama)
    for pola, nama in (
        (r"\bpython\b", "Python"), (r"\bfastapi\b", "FastAPI"), (r"\bflask\b", "Flask"),
        (r"\bdjango\b", "Django"), (r"\bsqlalchemy\b", "SQLAlchemy"), (r"\balembic\b", "Alembic"),
        (r"\bpydantic\b", "Pydantic"), (r"\bpostgre(s|sql)\b", "PostgreSQL"), (r"\bmysql\b", "MySQL"),
        (r"\bmariadb\b", "MariaDB"), (r"\bsqlite\b", "SQLite"), (r"\bredis\b", "Redis"),
        (r"\bmongo(db)?\b", "MongoDB"), (r"\bdocker([- ]compose)?\b", "Docker"),
        (r"\b(kubernetes|k8s)\b", "Kubernetes"), (r"\bnginx\b", "Nginx"), (r"\breact(\.js|js)?\b", "React"),
        (r"\bvue(\.js)?\b", "Vue"), (r"\bnext\.?js\b", "Next.js"), (r"\bvite\b", "Vite"),
        (r"\btypescript\b", "TypeScript"), (r"\bjavascript\b", "JavaScript"), (r"\bnode\.?js\b", "Node.js"),
        (r"\bexpress(\.js)?\b", "Express"), (r"\btailwind(css)?\b", "TailwindCSS"), (r"\bjwt\b", "JWT"),
        (r"\bcelery\b", "Celery"), (r"\brabbitmq\b", "RabbitMQ"), (r"\bpytest\b", "Pytest"),
        (r"\bjest\b", "Jest"), (r"\bgithub actions\b", "GitHub Actions"), (r"\blaravel\b", "Laravel"),
        (r"\bphp\b", "PHP"), (r"\bgolang\b", "Go"), (r"\brust\b", "Rust"), (r"\bspring boot\b", "Spring Boot"),
        (r"\bkotlin\b", "Kotlin"), (r"\bflutter\b", "Flutter"), (r"\bgraphql\b", "GraphQL"),
        (r"\bprisma\b", "Prisma"), (r"\bsupabase\b", "Supabase"), (r"\bfirebase\b", "Firebase"),
        (r"\buvicorn\b", "Uvicorn"), (r"\bgunicorn\b", "Gunicorn"), (r"\baxios\b", "Axios"),
        (r"\bminio\b", "MinIO"), (r"\belasticsearch\b", "Elasticsearch"), (r"\bmcp\b", "MCP"),
    )
)

KAMUS_GEJALA: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pola, re.I), tag)
    for pola, tag in (
        (r"\bcors\b|access-control-allow-origin", "#cors"),
        (r"\btime(d)?[ -]?out\b|timeout expired", "#timeout"),
        (r"connection refused", "#connection-refused"),
        (r"(koneksi|connection)\s+(ke\s+)?(database|db|postgres\w*|mysql)|database connection", "#koneksi-db"),
        (r"\bjwt\b", "#jwt"),
        (r"(token|signature)\s+(has\s+)?(expired|kadaluarsa|kedaluwarsa)|expiredsignature", "#token-expired"),
        (r"\b401\b|unauthorized", "#unauthorized"),
        (r"\balembic\b", "#alembic"),
        (r"\bmigrasi\b|\bmigration\b", "#migrasi"),
        (r"multiple head", "#multiple-heads"),
        (r"modulenotfound|no module named|importerror", "#import-error"),
        (r"circular import", "#circular-import"),
        (r"address already in use|port\s+\d+\s+(is\s+)?(already\s+)?in use", "#port-in-use"),
        (r"permission denied", "#permission-denied"),
        (r"database is locked|deadlock", "#database-locked"),
        (r"unicode(en|de)codeerror|\butf-?8\b", "#encoding"),
        (r"nonetype|undefined is not|null pointer", "#null-reference"),
        (r"\b404\b|not found", "#not-found"),
        (r"\b500\b|internal server error", "#internal-server-error"),
        (r"\bn\+1\b|query lambat|slow query", "#query-lambat"),
        (r"\bredis\b", "#redis"),
        (r"\bdocker\b", "#docker"),
    )
)


# ===========================================================================
# Fungsi Sanitasi, Pemfilteran Noise, & Quality Gate
# ===========================================================================
def _ganti_kredensial(match: re.Match[str]) -> str:
    prefix = (
        match.group("kv")
        or match.group("auth_hdr")
        or match.group("auth_tok")
        or match.group("urluser")
        or ""
    )
    return f"{prefix}[REDACTED_SECRET]"


def sanitasi_pesan_error(pesan: Any) -> str:
    """Menyensor API key/token dari pesan exception sebelum dicatat ke log atau dikembalikan."""
    teks = str(pesan or "")
    return _RE_CREDENTIAL_REDACT.sub(_ganti_kredensial, teks)


def bersihkan_injeksi_memori(teks: str) -> str:
    """Membuang kalimat yang mengandung pola prompt injection / memory poisoning."""
    if not teks:
        return ""
    kalimat_aman: list[str] = []
    for kal in pecah_kalimat(str(teks)):
        if adalah_injeksi_memori(kal):
            continue
        kal_bersih = _RE_PROMPT_BREAKOUT.sub("", kal).strip()
        if kal_bersih:
            kalimat_aman.append(kal_bersih)
    return normalisasi_spasi(" ".join(kalimat_aman))


def _buang_hashtag(teks: str) -> str:
    teks = re.sub(r"\(?\s*(?:#[a-z][\w-]*[\s,]*)+\)?", " ", teks, flags=re.I)
    teks = re.sub(r"\b(tag|tags)\s*:\s*$", "", teks.strip(), flags=re.I)
    return normalisasi_spasi(teks).strip(" ,;")


def _tutup(teks: str) -> str:
    teks = teks.strip().rstrip(",;: ").strip()
    if teks and teks[-1] not in ".!?":
        teks += "."
    return teks


def _split_item(teks: str) -> list[str]:
    """Memecah daftar item (Stack / Struktur) berdasarkan koma/titik-koma di luar tanda kurung."""
    return [
        x.strip().rstrip(". ").strip()
        for x in re.split(r"[,;](?![^()]*\))", teks)
        if x.strip().rstrip(". ").strip()
    ]


def bersihkan_klausa_efemeral(teks: str) -> str:
    """Memangkas klausa status efemeral (push commit, jumlah test lulus, rilis PyPI) tanpa membuang inti teknis."""
    raw = normalisasi_spasi(str(teks or ""))
    if not raw:
        return ""
    dibersihkan = _RE_KLAUSA_EFEMERAL.sub("", raw)
    dibersihkan = normalisasi_spasi(dibersihkan).strip(" ,;-")
    if dibersihkan and dibersihkan[-1] not in ".!?`)":
        dibersihkan += "."
    return dibersihkan


def adalah_noise_efemeral(solusi: str, tag_masalah: str | Iterable[str] = "") -> bool:
    """True bila catatan murni berupa status git/rilis/CI/audit tanpa isi teknis yang dapat dipakai ulang."""
    teks_awal = normalisasi_spasi(_buang_hashtag(str(solusi or "")))
    if not teks_awal or len(teks_awal) < 18 or len(teks_awal.split()) < 4:
        return True
    if _RE_PROMPT_INJECTION.search(teks_awal) or _RE_STATUS_NON_SOLUSI.search(teks_awal):
        return True
    if _RE_PURE_EPHEMERAL_LOG.search(teks_awal):
        return True
    tags = set(normalisasi_tag(tag_masalah))
    tags_spesifik = tags - _TAG_GENERIK_DEDUP
    if tags_spesifik and tags_spesifik <= _TAG_NON_SOLUSI:
        return True
    teks_inti = bersihkan_klausa_efemeral(teks_awal)
    if not teks_inti or len(teks_inti) < 18 or len(teks_inti.split()) < 4:
        return True
    if _RE_NARASI_CHANGELOG.search(teks_inti) and not _RE_SINYAL_SOLUSI_BUG.search(teks_inti):
        return True
    if not _RE_INDIKATOR_MEKANISME.search(teks_inti):
        return True
    return False


def klasifikasi_entri_laci(
    solusi: str, tag_masalah: str | Iterable[str] = ""
) -> Literal["SOLUTION", "DECISION"] | None:
    """Gate dua tahap Lapis 2: tolak noise efemeral, lalu pisahkan `SOLUTION` (bug fix) vs `DECISION` (konteks tugas)."""
    if adalah_noise_efemeral(solusi, tag_masalah):
        return None
    teks_inti = bersihkan_klausa_efemeral(_buang_hashtag(str(solusi or "")))
    tags = set(normalisasi_tag(tag_masalah))
    if _RE_SINYAL_SOLUSI_BUG.search(teks_inti) or bool(tags & _TAG_SINYAL_BUG):
        return "SOLUTION"
    if _RE_SINYAL_KEPUTUSAN.search(teks_inti):
        return "DECISION"
    # Default aman untuk mekanisme teknis konkret (mis. snippet konfigurasi/middleware/query)
    return "SOLUTION"


def layak_masuk_laci_arsip(solusi: str, tag_masalah: str | Iterable[str] = "") -> bool:
    """Quality gate Laci Arsip (wrapper kompatibel mundur di atas `klasifikasi_entri_laci`)."""
    return klasifikasi_entri_laci(solusi, tag_masalah) is not None


def _camel_ke_kebab(nama: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "-", nama).lower()


def pisahkan_noise(isi_log: str) -> tuple[list[str], list[str], int]:
    """Memisahkan baris bermakna dari stack trace.

    Returns:
        ``(baris_bersih, baris_error, jumlah_baris_noise)``. ``baris_error``
        berisi baris pesan error akhir (mis. ``OperationalError: ...``) yang
        tidak masuk KTP tetapi dipakai sebagai sumber tag gejala.
    """
    bersih: list[str] = []
    error: list[str] = []
    noise = 0
    dalam_trace = False
    for baris in (isi_log or "").splitlines():
        teks = baris.rstrip()
        if not teks.strip():
            dalam_trace = False
            continue
        if _RE_TRACE_START.match(teks):
            dalam_trace = True
            noise += 1
            continue
        if any(p.match(teks) for p in _RE_STACK_LINE):
            dalam_trace = True
            noise += 1
            continue
        if _RE_ERROR_CLASS_LINE.match(teks) or _RE_ERROR_GENERIC_LINE.search(teks):
            error.append(teks.strip())
            noise += 1
            dalam_trace = False
            continue
        if dalam_trace and teks[:1] in (" ", "\t"):
            noise += 1
            continue
        dalam_trace = False
        bersih.append(teks.strip())
    return bersih, error, noise


def ringkas_stack_trace(isi_log: str) -> str:
    """Pra-filter prompt LLM: blok stack trace diganti penanda + baris error akhirnya."""
    keluaran: list[str] = []
    frame_dipangkas = 0
    dalam_trace = False

    def flush() -> None:
        nonlocal frame_dipangkas
        if frame_dipangkas:
            keluaran.append(f"[stack trace dipangkas: {frame_dipangkas} baris]")
            frame_dipangkas = 0

    for baris in (isi_log or "").splitlines():
        teks = baris.rstrip()
        if not teks.strip():
            flush()
            dalam_trace = False
            continue
        if _RE_TRACE_START.match(teks) or any(p.match(teks) for p in _RE_STACK_LINE):
            dalam_trace = True
            frame_dipangkas += 1
            continue
        if dalam_trace and teks[:1] in (" ", "\t") and not _RE_ERROR_CLASS_LINE.match(teks):
            frame_dipangkas += 1
            continue
        flush()
        dalam_trace = False
        keluaran.append(teks.strip())
    flush()
    return "\n".join(keluaran)


def _kalimat_dari_baris(baris: Iterable[str]) -> list[str]:
    kalimat: list[str] = []
    for b in baris:
        b = re.sub(r"^\s*([-*•]|\d+[.)])\s+", "", b)
        kalimat.extend(pecah_kalimat(b))
    return kalimat


def deteksi_teknologi(teks: str) -> list[str]:
    hasil: list[str] = []
    for pola, nama in KAMUS_TEKNOLOGI:
        if pola.search(teks) and nama not in hasil:
            hasil.append(nama)
    return hasil


def deteksi_direktori(teks: str) -> list[str]:
    """Ekstraksi direktori inti (maks. kedalaman 2) dari kalimat milestone (bebas git ref/URL)."""
    # Buang URL terlebih dahulu agar org GitHub (mis. github.com/Arapemula/Karjimut) tidak tertangkap sebagai folder
    teks_tanpa_url = re.sub(r"https?://\S+|git@\S+", " ", str(teks or ""))
    hasil: list[str] = []
    for m in _RE_DIR.finditer(teks_tanpa_url):
        bagian_dir, sisa = m.group(1), m.group(2)
        segmen = [s for s in bagian_dir.split("/") if s]
        if not segmen:
            continue
        punya_ekstensi = bool(sisa and "." in sisa)
        eksplisit = sisa is None
        if not (punya_ekstensi or eksplisit or len(segmen) >= 2):
            continue
        if any(s.isupper() and len(s) <= 4 for s in segmen):
            continue
        direktori = "/".join(segmen[:2]) + "/"
        if direktori.lower() in _DIR_DIABAIKAN or segmen[0].lower() + "/" in _DIR_DIABAIKAN:
            continue
        if direktori not in hasil:
            hasil.append(direktori)
    bersih, _ = bersihkan_struktur(hasil)
    return bersih


def jaccard_similarity(set_a: set[str], set_b: set[str]) -> float:
    """``|A ∩ B| / |A ∪ B|`` (0.0 jika keduanya kosong)."""
    gabungan = set_a | set_b
    if not gabungan:
        return 0.0
    return len(set_a & set_b) / len(gabungan)


def bangun_tag_gejala(
    hashtags: list[str],
    baris_error: list[str],
    teks: str,
    minimal: int = 3,
    maksimal: int = 5,
) -> list[str]:
    """Menyusun 3-5 tag gejala: hashtag eksplisit > nama exception > kamus gejala > teknologi."""
    tags: list[str] = normalisasi_tag(hashtags)
    for baris in baris_error:
        for nama in _RE_ERROR_CLASS_ANY.findall(baris):
            tag = f"#{_camel_ke_kebab(nama)}"
            if tag not in tags:
                tags.append(tag)
    for pola, tag in KAMUS_GEJALA:
        if pola.search(teks) and tag not in tags:
            tags.append(tag)
    if len(tags) < minimal:
        for nama in deteksi_teknologi(teks):
            tag = normalisasi_tag(nama.replace(".", ""))[0]
            if tag not in tags:
                tags.append(tag)
            if len(tags) >= minimal:
                break
    for cadangan in ("#bug-fix", "#error"):
        if len(tags) >= minimal:
            break
        if cadangan not in tags:
            tags.append(cadangan)
    return tags[:maksimal]


def _rapikan_aturan(kalimat: str) -> str:
    teks = _RE_ATURAN_MARKER.sub("", kalimat)
    teks = re.sub(
        r"^\s*(mulai sekarang|mulai saat ini|kita sepakat( bahwa)?|disepakati( bahwa)?|pastikan|tolong)\s*,?\s*",
        "",
        teks,
        flags=re.I,
    )
    teks = re.sub(r"^\(?\d+[.)]\s*", "", teks)
    teks = _buang_hashtag(teks)
    teks = normalisasi_spasi(teks).rstrip(" .;")
    return teks[:1].upper() + teks[1:] if teks else ""


def _kata_kunci_aturan(aturan: str) -> set[str]:
    kata = re.findall(r"[\w./-]+", aturan.lower())
    return {k for k in kata if len(k) > 2 and k not in STOPWORDS_ATURAN}


def _batas_aturan_aktif(max_tokens: int | None = None) -> int:
    """Menentukan batas aturan aktif sesuai ``KTP_MAX_RULES`` dan mode Elastic Core.

    - Jika ``KTP_MAX_RULES > 0``, pakai angka tersebut.
    - Jika ``KTP_MAX_RULES == 0`` dan Elastic Core aktif (``max_tokens == 0``),
      kembalikan ``0`` (tanpa pemotongan paksa jumlah aturan).
    - Jika ``KTP_MAX_TOKENS > 0`` dan ``KTP_MAX_RULES == 0``, pakai ``MAX_ATURAN_KTP`` (12).
    """
    from .config import get_settings

    s = get_settings()
    if s.ktp_max_rules > 0:
        return s.ktp_max_rules
    efektif_tokens = s.ktp_max_tokens if max_tokens is None else max(0, int(max_tokens))
    if efektif_tokens == 0:
        return 0
    return MAX_ATURAN_KTP


def gabung_aturan(
    aturan_lama: list[str],
    aturan_baru: list[str],
    max_aturan: int | None = None,
) -> list[str]:
    """Incremental merge aturan (polarity-safe bidirectional subsumption & self-dedup)."""
    batas = _batas_aturan_aktif() if max_aturan is None else max(0, int(max_aturan))
    hasil, _ = gabung_aturan_higienis(aturan_lama, aturan_baru, max_aturan=batas)
    return hasil


def _gabung_unik(lama: list[str], baru: list[str]) -> list[str]:
    hasil = list(lama)
    lower = {x.lower() for x in hasil}
    for item in baru:
        if item and item.lower() not in lower:
            hasil.append(item)
            lower.add(item.lower())
    return hasil


def _hapus_aturan_usang(aturan_list: list[str], target_hapus: list[str]) -> list[str]:
    """Menghapus aturan lama yang cocok dengan instruksi pencabutan/deprekasi."""
    if not target_hapus or not aturan_list:
        return aturan_list
    kunci_hapus_list = [_kata_kunci_aturan(t) for t in target_hapus if _kata_kunci_aturan(t)]
    if not kunci_hapus_list:
        return aturan_list
    sisa: list[str] = []
    for a in aturan_list:
        kunci_a = _kata_kunci_aturan(a)
        terhapus = False
        for kh in kunci_hapus_list:
            if kh and kunci_a and (kh <= kunci_a or jaccard_similarity(kh, kunci_a) >= 0.5):
                terhapus = True
                break
        if not terhapus:
            sisa.append(a)
    return sisa
