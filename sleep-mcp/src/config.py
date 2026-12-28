"""Konfigurasi terpusat Karjimut.

Seluruh nilai dibaca dari environment variable (dan file ``.env`` di root
folder proyek). Nilai dibaca ulang setiap kali :func:`get_settings`
dipanggil sehingga unit test maupun benchmark dapat mengganti konfigurasi
(misalnya path database) cukup dengan mengubah ``os.environ``.
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

try:  # python-dotenv bersifat opsional saat runtime
    from dotenv import dotenv_values, load_dotenv
except ImportError:  # pragma: no cover - dependensi wajib di requirements.txt
    dotenv_values = None  # type: ignore[assignment]
    load_dotenv = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# Path dasar proyek
# ---------------------------------------------------------------------------
SRC_DIR: Path = Path(__file__).resolve().parent
IS_INSTALLED_PACKAGE: bool = any(
    p.lower() in ("site-packages", "dist-packages") for p in SRC_DIR.parts
)


def _migrasi_data_legacy_site_packages(user_dir: Path) -> None:
    """Migrasi aman satu kali bila terdapat data lama di site-packages menuju ~/.karjimut."""
    try:
        user_dir.mkdir(parents=True, exist_ok=True)
        target_env = user_dir / ".env"
        if not target_env.exists():
            for kandidat_env in (SRC_DIR.parent / ".env", SRC_DIR / ".env", SRC_DIR.parent / "src" / ".env"):
                if kandidat_env.is_file():
                    shutil.copyfile(kandidat_env, target_env)
                    break

        target_db = user_dir / "data" / "sleep_mcp.db"
        if not target_db.exists():
            for kandidat_db in (
                SRC_DIR.parent / "data" / "sleep_mcp.db",
                SRC_DIR / "data" / "sleep_mcp.db",
                SRC_DIR.parent / "src" / "data" / "sleep_mcp.db",
            ):
                if kandidat_db.is_file():
                    target_db.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(kandidat_db, target_db)
                    break
    except Exception:
        pass


# Mode aplikasi ter-bundle (PyInstaller .exe) atau paket PyPI (site-packages):
# data (.env, database) disimpan di direktori user (~/.karjimut) atau di samping .exe.
def tentukan_project_root() -> Path:
    """Menentukan direktori root data/konfigurasi Karjimut sesuai mode eksekusi."""
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        if (exe_dir / ".env").exists() or (exe_dir / "data").exists():
            return exe_dir
        if (exe_dir.parent / ".env").exists() or (exe_dir.parent / "data").exists():
            return exe_dir.parent
        return exe_dir
    if IS_INSTALLED_PACKAGE:
        user_dir = Path.home() / ".karjimut"
        _migrasi_data_legacy_site_packages(user_dir)
        return user_dir
    return SRC_DIR.parent


_tentukan_project_root = tentukan_project_root

APP_USER_MODEL_ID: str = "karjimut.desktop.v2"

DEFAULT_BASE_URL_BY_PROVIDER: dict[str, str] = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "ollama": "http://localhost:11434",
}

DEFAULT_MODEL_BY_PROVIDER: dict[str, str] = {
    "gemini": "gemini-3.5-flash",
    "groq": "openai/gpt-oss-20b",
    "openrouter": "openrouter/auto",
    "anthropic": "claude-haiku-5-5",
    "openai": "gpt-4o-mini",
    "ollama": "llama3.2",
}


def atur_app_user_model_id_windows(app_id: str = APP_USER_MODEL_ID) -> None:
    """Mengatur Windows AppUserModelID agar ikon taskbar & launcher terkelompok rapi."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


IS_FROZEN: bool = bool(getattr(sys, "frozen", False))
PROJECT_ROOT: Path = tentukan_project_root()
ENV_FILE: Path = PROJECT_ROOT / ".env"

_DOTENV_LOCK = threading.Lock()
_DOTENV_MTIME: float | None = None
_DOTENV_SNAPSHOT: dict[str, str] = {}


def _baca_snapshot_dotenv(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    if dotenv_values is not None:
        try:
            raw = dotenv_values(path)
            return {str(k): str(v) for k, v in raw.items() if k and v is not None}
        except Exception:
            pass
    out: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k:
                out[k] = v
    except OSError:
        return {}
    return out


def sinkron_dotenv_jika_berubah(env_path: Path | None = None) -> bool:
    """Sinkronisasi live ringan bila file `.env` diubah proses lain (mis. Desktop GUI <-> MCP Server).

    Hanya memperbarui kunci yang nilainya benar-benar berubah pada file `.env` dibanding
    snapshot terakhir, sehingga override `os.environ` in-process (mis. pytest `patch.dict`)
    tidak pernah tertimpa.
    """
    global _DOTENV_MTIME, _DOTENV_SNAPSHOT
    target = env_path or ENV_FILE
    try:
        mtime = target.stat().st_mtime if target.is_file() else None
    except OSError:
        return False

    with _DOTENV_LOCK:
        if mtime == _DOTENV_MTIME:
            return False
        baru = _baca_snapshot_dotenv(target)
        lama = _DOTENV_SNAPSHOT
        diubah = False
        if _DOTENV_MTIME is None:
            # Inisialisasi awal: override=False (pertahankan os.environ eksplisit)
            for k, v in baru.items():
                if k not in os.environ:
                    os.environ[k] = v
                    diubah = True
        else:
            # Perubahan live lintas proses: perbarui kunci yang berubah di .env
            for k, v in baru.items():
                if lama.get(k) != v:
                    os.environ[k] = v
                    diubah = True
            for k, old_v in lama.items():
                if k not in baru and os.environ.get(k) == old_v:
                    os.environ.pop(k, None)
                    diubah = True
        _DOTENV_SNAPSHOT = baru
        _DOTENV_MTIME = mtime
        return diubah


if load_dotenv is not None and ENV_FILE.exists():
    # override=False -> environment variable eksplisit (mis. dari pytest) menang.
    load_dotenv(ENV_FILE, override=False)
sinkron_dotenv_jika_berubah()

# Nilai jenis_aktivitas yang sah pada tabel log_metrik_token.
AKTIVITAS_READ_KTP = "TOOL_READ_KTP"
AKTIVITAS_WRITE_LOG = "TOOL_WRITE_LOG"
AKTIVITAS_SEARCH_SOLUSI = "TOOL_SEARCH_SOLUSI"
AKTIVITAS_SLEEP = "SLEEP_CONSOLIDATION"
JENIS_AKTIVITAS_VALID = (
    AKTIVITAS_READ_KTP,
    AKTIVITAS_WRITE_LOG,
    AKTIVITAS_SEARCH_SOLUSI,
    AKTIVITAS_SLEEP,
)

# Status state machine antrean_mentah.status_rangkum
STATUS_PENDING = 0
STATUS_PROCESSING = 1
STATUS_PROCESSED = 2


def _env_str(name: str, default: str) -> str:
    value = os.environ.get(name)
    if value is None:
        return default
    cleaned = value.strip()
    return cleaned if cleaned else default


def _env_int(name: str, default: int, minimum: int | None = None) -> int:
    raw = os.environ.get(name)
    try:
        value = int(raw) if raw not in (None, "") else default
    except ValueError:
        value = default
    if minimum is not None and value < minimum:
        value = minimum
    return value


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    try:
        return float(raw) if raw not in (None, "") else default
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


_VALID_DB_SUFFIXES: frozenset[str] = frozenset({".db", ".sqlite", ".sqlite3"})


def _resolve_db_path(raw: str) -> str:
    if raw == ":memory:":
        return raw
    if "\x00" in raw:
        raise ValueError("Path database mengandung karakter null ilegal.")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (PROJECT_ROOT / path).resolve()
    else:
        path = path.resolve()
    if path.suffix.lower() not in _VALID_DB_SUFFIXES:
        raise ValueError(
            f"Ekstensi file database tidak diizinkan: '{path.suffix}' (gunakan .db, .sqlite, atau .sqlite3)."
        )
    return str(path)


@dataclass(frozen=True)
class Settings:
    """Snapshot konfigurasi aktif."""

    db_path: str
    ktp_max_tokens: int
    idle_timeout_seconds: int
    idle_poll_interval_seconds: int
    stale_lock_minutes: int
    sleep_batch_limit: int
    working_window_seconds: int
    embedded_watcher_mcp: bool
    llm_provider: str
    llm_api_base_url: str
    llm_api_key: str
    llm_model_name: str
    llm_timeout_seconds: float
    llm_temperature: float
    use_local_fallback: bool
    fallback_local_on_llm_error: bool
    force_fallback_tokenizer: bool
    log_level: str
    team_secret: str = ""
    require_team_signature: bool = False
    trust_unsigned_team_rules: bool = False
    ktp_max_rules: int = 0
    self_healing_enabled: bool = True
    cross_project_search: bool = False
    llm_max_output_tokens: int = 4096

    @property
    def llm_aktif(self) -> bool:
        """True jika konsolidasi harus memakai LLM eksternal (bukan distiller lokal)."""
        if self.use_local_fallback:
            return False
        if not self.llm_api_base_url or not self.llm_model_name:
            return False
        if self.llm_provider == "ollama":
            return True  # Ollama lokal tidak memerlukan API key
        if "localhost" in self.llm_api_base_url or "127.0.0.1" in self.llm_api_base_url:
            return True  # server OpenAI-compatible lokal (Ollama /v1, LM Studio)
        return bool(self.llm_api_key)


def _resolve_provider_defaults(raw_prov: str, raw_key: str) -> tuple[str, str, str]:
    """Menentukan `(wire_provider, default_base_url, default_model)` secara konsisten."""
    prov = (raw_prov or "").strip().lower()
    key = (raw_key or "").strip()
    logical = prov
    if not logical:
        if key.startswith(("AIza", "AQ.", "AQ")):
            logical = "gemini"
        elif key.startswith("gsk_"):
            logical = "groq"
        elif key.startswith("sk-or-"):
            logical = "openrouter"
        elif key.startswith("sk-ant-"):
            logical = "anthropic"
        elif key.startswith("sk-"):
            logical = "openai"
        else:
            logical = "gemini"

    if logical in ("groq", "openrouter"):
        return "openai", DEFAULT_BASE_URL_BY_PROVIDER[logical], DEFAULT_MODEL_BY_PROVIDER[logical]
    if logical in ("gemini", "anthropic", "ollama"):
        return logical, DEFAULT_BASE_URL_BY_PROVIDER[logical], DEFAULT_MODEL_BY_PROVIDER[logical]
    wire = prov or "openai"
    return wire, DEFAULT_BASE_URL_BY_PROVIDER["openai"], DEFAULT_MODEL_BY_PROVIDER["openai"]


def get_settings() -> Settings:
    """Membaca konfigurasi terkini dari environment (otomatis memuat ulang `.env` jika berubah)."""
    sinkron_dotenv_jika_berubah()
    raw_db = _env_str("KARJIMUT_DB_PATH", "") or _env_str("SLEEP_MCP_DB_PATH", "data/sleep_mcp.db")
    raw_key = _env_str("LLM_API_KEY", "")
    raw_prov = _env_str("LLM_PROVIDER", "").lower()
    wire_prov, default_base, default_model = _resolve_provider_defaults(raw_prov, raw_key)

    return Settings(
        db_path=_resolve_db_path(raw_db),
        ktp_max_tokens=_env_int("KTP_MAX_TOKENS", 0, minimum=0),
        idle_timeout_seconds=_env_int("IDLE_TIMEOUT_SECONDS", 300, minimum=1),
        idle_poll_interval_seconds=_env_int("IDLE_POLL_INTERVAL_SECONDS", 10, minimum=1),
        stale_lock_minutes=_env_int("STALE_LOCK_MINUTES", 3, minimum=1),
        sleep_batch_limit=_env_int("SLEEP_BATCH_LIMIT", 200, minimum=1),
        working_window_seconds=_env_int("WORKING_WINDOW_SECONDS", 60, minimum=1),
        embedded_watcher_mcp=_env_bool("KARJIMUT_EMBEDDED_WATCHER", _env_bool("SLEEP_MCP_EMBEDDED_WATCHER", True)),
        llm_provider=wire_prov,
        llm_api_base_url=_env_str("LLM_API_BASE_URL", default_base).rstrip("/"),
        llm_api_key=raw_key,
        llm_model_name=_env_str("LLM_MODEL_NAME", default_model),
        llm_timeout_seconds=_env_float("LLM_TIMEOUT_SECONDS", 60.0),
        llm_temperature=_env_float("LLM_TEMPERATURE", 0.1),
        use_local_fallback=_env_bool("USE_LOCAL_FALLBACK", False),
        fallback_local_on_llm_error=_env_bool("FALLBACK_LOCAL_ON_LLM_ERROR", False),
        force_fallback_tokenizer=_env_bool("FORCE_FALLBACK_TOKENIZER", False),
        log_level=_env_str("LOG_LEVEL", "INFO").upper(),
        team_secret=_env_str("KARJIMUT_TEAM_SECRET", ""),
        require_team_signature=_env_bool("KARJIMUT_REQUIRE_TEAM_SIGNATURE", False),
        trust_unsigned_team_rules=_env_bool("KARJIMUT_TRUST_UNSIGNED_TEAM_RULES", False),
        ktp_max_rules=_env_int("KTP_MAX_RULES", 0, minimum=0),
        self_healing_enabled=_env_bool("KARJIMUT_SELF_HEALING", True),
        cross_project_search=_env_bool("KARJIMUT_CROSS_PROJECT_SEARCH", False),
        llm_max_output_tokens=_env_int("LLM_MAX_OUTPUT_TOKENS", 4096, minimum=512),
    )


def setup_logging(name: str = "sleep_mcp") -> logging.Logger:
    """Logger ke STDERR (STDOUT dipakai oleh transport stdio MCP)."""
    settings = get_settings()
    root = logging.getLogger("sleep_mcp")
    if not root.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(
            logging.Formatter("%(asctime)s | %(levelname)-7s | %(name)s | %(message)s")
        )
        root.addHandler(handler)
        root.propagate = False
    root.setLevel(getattr(logging, settings.log_level, logging.INFO))
    return logging.getLogger(name if name.startswith("sleep_mcp") else f"sleep_mcp.{name}")
