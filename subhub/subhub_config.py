"""SubHub service configuration.

The file services.json (next to this script) holds the list of subtitle
services in priority order. Non-secret fields are plain JSON. Passwords and
API keys are encrypted with Windows DPAPI for the current Windows user.

SECURITY:
- DPAPI ties the encrypted value to the Windows user account. Another user,
  or a copy of the file on another computer, cannot decrypt it.
- Secret values are never returned to the UI. The UI only sees "stored".
- All service URLs must use HTTPS.
"""
from __future__ import annotations

import base64
import copy
import json
import os
import re
import sys
import uuid
from pathlib import Path

# SubHub.exe (PyInstaller) lives in subhub\bin\; the data stays in subhub\.
FROZEN = bool(getattr(sys, "frozen", False))


def app_dir() -> Path:
    if FROZEN:
        return Path(sys.executable).resolve().parent.parent
    return Path(__file__).resolve().parent


SCRIPT_DIR = app_dir()
CONFIG_PATH = SCRIPT_DIR / "services.json"
ENV_PATH = SCRIPT_DIR / ".env"
SECRET_FIELDS = ("password", "api_key")
ENTROPY = b"SubHub-v1-secrets"

# Each type: label, default URL, fields the user can fill, required fields,
# env var names for import from .env, field labels, help text.
TYPES: dict[str, dict] = {
    "opensubtitles": {
        "label": "OpenSubtitles",
        "url": "https://api.opensubtitles.com/api/v1",
        "fields": ["api_key", "username", "password"],
        "required": ["api_key"],
        "env": {"api_key": "OPENSUBTITLES_API_KEY", "username": "OPENSUBTITLES_USERNAME",
                "password": "OPENSUBTITLES_PASSWORD"},
        "help": "API key is required. User and password are optional (more downloads per day).",
    },
    "subdl": {
        "label": "SubDL",
        "url": "https://api.subdl.com/api/v1/subtitles",
        "fields": ["api_key"],
        "required": ["api_key"],
        "env": {"api_key": "SUBDL_API_KEY"},
        "help": "API key is required. SubDL sends the key in the URL (HTTPS).",
    },
    "wizdom": {
        "label": "Wizdom (Hebrew)",
        "url": "https://wizdom.xyz/api",
        "fields": [],
        "required": [],
        "env": {},
        "help": "No account needed. Needs an IMDb id (found through OpenSubtitles or SubDL).",
    },
    "ktuvit": {
        "label": "Ktuvit (Hebrew, experimental)",
        "url": "https://www.ktuvit.me/",
        "fields": ["username", "password"],
        "required": ["username", "password"],
        "env": {"username": "KTUVIT_EMAIL", "password": "KTUVIT_HASHED_PASSWORD"},
        "labels": {"username": "Email", "password": "Hashed password"},
        "help": "Use the HASHED password from the browser developer tools, not the real one.",
    },
    "subtitlecat": {
        "label": "SubtitleCat",
        "url": "https://www.subtitlecat.com",
        "fields": [],
        "required": [],
        "env": {},
        "help": "No account needed.",
    },
    "podnapisi": {
        "label": "Podnapisi (experimental)",
        "url": "https://www.podnapisi.net",
        "fields": [],
        "required": [],
        "env": {},
        "help": "No account needed. Off by default: podnapisi.net has been down since April 2026.",
    },
    "yify": {
        "label": "YIFY Subtitles (movies)",
        "url": "https://yifysubtitles.ch",
        "fields": [],
        "required": [],
        "env": {},
        "help": "No account needed. Movies only, needs an IMDb id (found through OpenSubtitles or SubDL).",
    },
    "moviesubtitles": {
        "label": "MovieSubtitles.org (movies)",
        "url": "https://www.moviesubtitles.org",
        "fields": [],
        "required": [],
        "env": {},
        "help": "No account needed. Movies only, 13 languages (no Hebrew: translate them).",
    },
    "generic": {
        "label": "Generic site (URL template)",
        "url": "",
        "fields": ["api_key", "username", "password"],
        "required": [],
        "env": {},
        "help": "Define a search URL template and a rule that finds the download links.",
    },
    "anthropic": {
        "label": "Translation - Claude API",
        "url": "https://api.anthropic.com/v1/messages",
        "fields": ["api_key"],
        "required": ["api_key"],
        "env": {"api_key": "ANTHROPIC_API_KEY"},
        "help": "Used for automatic translation. Model is optional (default claude-haiku-5-5).",
    },
}

SUBTITLE_TYPES = [t for t in TYPES if t != "anthropic"]

GENERIC_DEFAULTS = {
    "search_url": "",          # https://site/api/search?q={title}&lang={lang}
    "key_location": "header",  # header | query | none
    "header_name": "Authorization",
    "header_value": "Bearer {api_key}",
    "basic_auth": False,       # send username/password as HTTP Basic auth
    "format": "json",          # json | html
    "items_path": "",          # dot path to the list in JSON, e.g. data.subtitles
    "link_field": "url",       # field in each JSON item with the download link
    "release_field": "name",
    "lang_field": "",
    "link_regex": r'href="([^"]+\.(?:srt|zip))"',
    "fixed_lang": "",          # set when the site has only one language
}

PLACEHOLDERS = {"title", "year", "season", "episode", "imdb", "lang", "api_key", "username"}
LANG_RE = re.compile(r"^[a-z]{2}(-[a-z0-9]{2,4})?$")


class ConfigError(Exception):
    """A configuration problem with a message that is safe to show."""


# --------------------------------------------------------------------------
# Secret protection (Windows DPAPI)
# --------------------------------------------------------------------------

class _DpapiProtector:
    """Encrypt and decrypt with CryptProtectData for the current user."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise ConfigError("Encrypted secret storage works only on Windows")
        import ctypes
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        self.ctypes, self.DATA_BLOB = ctypes, DATA_BLOB
        self.crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        blob_p = ctypes.POINTER(DATA_BLOB)
        self.crypt32.CryptProtectData.argtypes = [blob_p, wintypes.LPCWSTR, blob_p, ctypes.c_void_p,
                                                  ctypes.c_void_p, wintypes.DWORD, blob_p]
        self.crypt32.CryptProtectData.restype = wintypes.BOOL
        self.crypt32.CryptUnprotectData.argtypes = [blob_p, ctypes.c_void_p, blob_p, ctypes.c_void_p,
                                                    ctypes.c_void_p, wintypes.DWORD, blob_p]
        self.crypt32.CryptUnprotectData.restype = wintypes.BOOL
        self.kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        self.kernel32.LocalFree.restype = ctypes.c_void_p

    def _blob(self, data: bytes):
        buf = self.ctypes.create_string_buffer(data, len(data))
        blob = self.DATA_BLOB(len(data), self.ctypes.cast(buf, self.ctypes.POINTER(self.ctypes.c_char)))
        return blob, buf  # keep buf alive while blob is used

    def _run(self, func, data: bytes, *extra) -> bytes:
        ctypes = self.ctypes
        inp, _b1 = self._blob(data)
        ent, _b2 = self._blob(ENTROPY)
        out = self.DATA_BLOB()
        CRYPTPROTECT_UI_FORBIDDEN = 0x1
        ok = func(ctypes.byref(inp), *extra, ctypes.byref(ent), None, None,
                  CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
        if not ok:
            raise ConfigError("Windows could not encrypt or decrypt a secret")
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            self.kernel32.LocalFree(out.pbData)

    def protect(self, text: str) -> str:
        raw = self._run(self.crypt32.CryptProtectData, text.encode("utf-8"), "SubHub")
        return "dpapi:" + base64.b64encode(raw).decode("ascii")

    def unprotect(self, value: str) -> str:
        if not value.startswith("dpapi:"):
            raise ConfigError("Unknown secret format")
        raw = base64.b64decode(value[6:])
        return self._run(self.crypt32.CryptUnprotectData, raw, None).decode("utf-8")


_protector = None


def protector():
    global _protector
    if _protector is None:
        _protector = _DpapiProtector()
    return _protector


def set_protector(p) -> None:
    """Replace the protector (unit tests only)."""
    global _protector
    _protector = p


# --------------------------------------------------------------------------
# .env import
# --------------------------------------------------------------------------

def read_dotenv(path: Path | None = None) -> dict[str, str]:
    path = path or ENV_PATH
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip().strip('"').strip("'")
        if v:
            values[k.strip()] = v
    return values


def env_value(name: str, dotenv: dict[str, str]) -> str:
    return os.environ.get(name, "").strip() or dotenv.get(name, "")


# --------------------------------------------------------------------------
# Services
# --------------------------------------------------------------------------

def new_service(type_: str, name: str = "") -> dict:
    if type_ not in TYPES:
        raise ConfigError(f"Unknown service type: {type_}")
    svc = {"id": f"{type_}-{uuid.uuid4().hex[:6]}", "type": type_,
           "name": name or TYPES[type_]["label"], "enabled": True,
           "url": TYPES[type_]["url"], "username": "", "secrets": {}}
    if type_ == "generic":
        svc["generic"] = dict(GENERIC_DEFAULTS)
    if type_ == "anthropic":
        svc["model"] = ""
    return svc


def default_config(dotenv: dict[str, str] | None = None) -> tuple[dict, bool]:
    """Build the first config. Import values from env vars / .env.

    Returns (config, imported_any_secret).
    """
    dotenv = read_dotenv() if dotenv is None else dotenv
    services, imported = [], False
    for type_ in ("opensubtitles", "subdl", "wizdom", "ktuvit", "subtitlecat", "podnapisi", "yify",
                  "moviesubtitles", "anthropic"):
        svc = new_service(type_)
        svc["id"] = type_  # stable ids for the built-in services
        svc["enabled"] = type_ not in OFF_BY_DEFAULT
        for field, var in TYPES[type_]["env"].items():
            value = env_value(var, dotenv)
            if not value:
                continue
            if field in SECRET_FIELDS:
                set_secret(svc, field, value)
                imported = True
            else:
                svc[field] = value
        services.append(svc)
    return {"version": CONFIG_VERSION, "services": services}, imported


CONFIG_VERSION = 4
OFF_BY_DEFAULT = {"podnapisi"}   # podnapisi.net is down since April 2026


def migrate(cfg: dict) -> bool:
    """Add services that new versions bring. Return True when cfg changed."""
    changed = False
    version = int(cfg.get("version") or 1)
    if version < 2:
        ids = {s.get("id") for s in cfg["services"]}
        pos = next((i for i, s in enumerate(cfg["services"]) if s.get("type") == "anthropic"),
                   len(cfg["services"]))
        for type_ in ("podnapisi", "yify"):
            if type_ not in ids:
                svc = new_service(type_)
                svc["id"] = type_
                svc["enabled"] = type_ not in OFF_BY_DEFAULT
                cfg["services"].insert(pos, svc)
                pos += 1
        changed = True
    if version < 3:
        for svc in cfg["services"]:
            if svc.get("id") == "podnapisi":
                svc["enabled"] = False      # site down; the user can turn it on again
        changed = True
    if version < 4:
        if "moviesubtitles" not in {s.get("id") for s in cfg["services"]}:
            pos = next((i for i, s in enumerate(cfg["services"]) if s.get("type") == "anthropic"),
                       len(cfg["services"]))
            svc = new_service("moviesubtitles")
            svc["id"] = "moviesubtitles"
            cfg["services"].insert(pos, svc)
        changed = True
    if changed:
        cfg["version"] = CONFIG_VERSION
    return changed


def set_secret(svc: dict, field: str, value: str) -> None:
    if field not in SECRET_FIELDS:
        raise ConfigError("Not a secret field")
    secrets = svc.setdefault("secrets", {})
    if value:
        secrets[field] = protector().protect(value)
    else:
        secrets.pop(field, None)


def get_secret(svc: dict, field: str) -> str:
    """Decrypt a secret. Fall back to the env var of a built-in service."""
    value = (svc.get("secrets") or {}).get(field, "")
    if value:
        return protector().unprotect(value)
    var = TYPES.get(svc.get("type", ""), {}).get("env", {}).get(field)
    return os.environ.get(var, "").strip() if var else ""


def has_secret(svc: dict, field: str) -> bool:
    return bool((svc.get("secrets") or {}).get(field))


def public_view(svc: dict) -> dict:
    """A copy without secret values, for display."""
    view = copy.deepcopy(svc)
    view["secrets"] = {k: "stored" for k in (svc.get("secrets") or {})}
    return view


def validate_service(svc: dict) -> list[str]:
    errors = []
    type_ = svc.get("type")
    if type_ not in TYPES:
        return [f"Unknown type: {type_}"]
    name = str(svc.get("name") or "").strip()
    if not name or len(name) > 60:
        errors.append("Name is required (max 60 characters)")
    url = str(svc.get("url") or "").strip()
    if url and not url.lower().startswith("https://"):
        errors.append("URL must start with https://")
    if type_ != "generic" and not url:
        errors.append("URL is required")
    if len(str(svc.get("username") or "")) > 200:
        errors.append("User name is too long")
    for field in TYPES[type_]["required"]:
        if field in SECRET_FIELDS:
            if not has_secret(svc, field) and not get_secret(svc, field):
                errors.append(f"{field_label(type_, field)} is required")
        elif not str(svc.get(field) or "").strip():
            errors.append(f"{field_label(type_, field)} is required")
    if type_ == "generic":
        errors += validate_generic(svc.get("generic") or {})
    if type_ == "anthropic":
        model = str(svc.get("model") or "")
        if model and not re.match(r"^[A-Za-z0-9._:-]{1,80}$", model):
            errors.append("Model name has invalid characters")
    return errors


def validate_generic(g: dict) -> list[str]:
    errors = []
    tpl = str(g.get("search_url") or "")
    if not tpl.lower().startswith("https://"):
        errors.append("Search URL must start with https://")
    found = set(re.findall(r"\{(\w+)\}", tpl))
    unknown = found - PLACEHOLDERS
    if unknown:
        errors.append("Unknown placeholders: " + ", ".join(sorted(unknown)))
    if not found & {"title", "imdb"}:
        errors.append("Search URL must contain {title} or {imdb}")
    loc = g.get("key_location", "header")
    if loc not in ("header", "query", "none"):
        errors.append("API key location must be header, query or none")
    if loc == "header":
        if not re.match(r"^[A-Za-z0-9-]{1,64}$", str(g.get("header_name") or "")):
            errors.append("Header name is not valid")
        if "\n" in str(g.get("header_value") or "") or "\r" in str(g.get("header_value") or ""):
            errors.append("Header value cannot contain line breaks")
    if g.get("format") not in ("json", "html"):
        errors.append("Response format must be json or html")
    if g.get("format") == "json":
        for key in ("items_path", "link_field", "release_field", "lang_field"):
            v = str(g.get(key) or "")
            if v and not re.match(r"^[A-Za-z0-9_.]+$", v):
                errors.append(f"{key} may contain only letters, digits, _ and .")
        if not g.get("link_field"):
            errors.append("Link field is required for JSON")
    if g.get("format") == "html":
        try:
            rx = re.compile(str(g.get("link_regex") or ""))
            if rx.groups > 1:
                errors.append("Link regex may have at most one group")
        except re.error as e:
            errors.append(f"Link regex is not valid: {e}")
    fl = str(g.get("fixed_lang") or "")
    if fl and not LANG_RE.match(fl):
        errors.append("Fixed language must be a code like he or en")
    return errors


def field_label(type_: str, field: str) -> str:
    labels = TYPES.get(type_, {}).get("labels", {})
    default = {"api_key": "API key", "username": "User", "password": "Password", "url": "URL"}
    return labels.get(field, default.get(field, field))


# --------------------------------------------------------------------------
# Load / save
# --------------------------------------------------------------------------

def load(path: Path | None = None, create: bool = True) -> tuple[dict, bool]:
    """Load the config. Create it on first use. Returns (config, imported)."""
    path = path or CONFIG_PATH
    if path.is_file():
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise ConfigError("services.json is damaged. Rename it and open Settings again.") from None
        if not isinstance(cfg, dict) or not isinstance(cfg.get("services"), list):
            raise ConfigError("services.json has an unexpected format")
        if migrate(cfg) and create:
            try:
                save(cfg, path)
            except (OSError, ConfigError):
                pass  # use the migrated config in memory
        return cfg, False
    cfg, imported = default_config()
    if create:
        save(cfg, path)
    return cfg, imported


def save(cfg: dict, path: Path | None = None) -> None:
    path = path or CONFIG_PATH
    ids = [s.get("id") for s in cfg.get("services", [])]
    if len(ids) != len(set(ids)):
        raise ConfigError("Two services have the same id")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Export / import (never with secrets)
# --------------------------------------------------------------------------

def export_config(cfg: dict) -> dict:
    """A copy for another computer: services and options, no passwords or keys."""
    out = {"subhub_export": 1, "version": cfg.get("version", CONFIG_VERSION), "services": []}
    if cfg.get("update_url"):
        out["update_url"] = cfg["update_url"]
    for svc in cfg.get("services", []):
        clean = copy.deepcopy(svc)
        clean["secrets"] = {}
        out["services"].append(clean)
    return out


def import_config(cfg: dict, data: dict) -> tuple[int, int, list[str]]:
    """Merge an export into cfg. Existing services keep their secrets.

    Returns (updated, added, problems). Invalid services are left out.
    """
    if not isinstance(data, dict) or data.get("subhub_export") != 1 or \
            not isinstance(data.get("services"), list):
        raise ConfigError("This is not a SubHub settings file")
    by_id = {s.get("id"): s for s in cfg.get("services", [])}
    updated = added = 0
    problems = []
    for item in data["services"][:100]:
        if not isinstance(item, dict) or item.get("type") not in TYPES:
            problems.append("unknown service type")
            continue
        sid = str(item.get("id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", sid):
            problems.append("invalid service id")
            continue
        clean = {k: copy.deepcopy(v) for k, v in item.items()
                 if k in ("id", "type", "name", "enabled", "url", "username", "generic", "model")}
        if sid in by_id:
            clean["secrets"] = by_id[sid].get("secrets", {})
            by_id[sid].clear()
            by_id[sid].update(clean)
            updated += 1
        else:
            clean["secrets"] = {}
            cfg["services"].append(clean)
            by_id[sid] = clean
            added += 1
        url = str(clean.get("url") or "")
        if url and not url.lower().startswith("https://"):
            clean["enabled"] = False
            problems.append(f"{clean.get('name')}: URL is not https, turned off")
    if str(data.get("update_url") or "").lower().startswith("https://"):
        cfg["update_url"] = data["update_url"]
    return updated, added, problems
