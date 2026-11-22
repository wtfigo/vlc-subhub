"""SubHub backup and restore: move all settings to another computer.

A backup file (.subhub) holds:
- the services list (the same as Export, without keys),
- preferences (data/prefs.txt), glossary (data/glossary.txt) and series
  memory (data/series.json),
- optional: the passwords and API keys, encrypted with a password that the
  user chooses (AES-256-GCM, key from scrypt). Windows DPAPI cannot be used
  here, because a DPAPI value opens only on the computer that made it.

SECURITY:
- The password is never stored or logged. Without it, the keys cannot be read.
- Restore accepts only the three data files above (fixed names, size limits).
- Restore first copies the current settings to data/settings_backup/<time>/.
- Services from the file go through subhub_config.import_config (https only,
  known types, valid ids).
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import secrets
import shutil
import time
from pathlib import Path

import subhub_config as cfgmod

FORMAT = 1
MAX_FILE = 2 * 1024 * 1024
DATA_FILES = {"prefs.txt": 4 * 1024, "glossary.txt": 200 * 1024, "series.json": 200 * 1024}
MIN_PASSWORD = 8
SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1}
AAD = b"subhub-backup-v1"
KEEP_SNAPSHOTS = 5


class BackupError(Exception):
    """A message that is safe to show to the user."""


def crypto_available() -> bool:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
        return True
    except ImportError:
        return False


def _key(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    if not (2 ** 14 <= n <= 2 ** 20 and 1 <= r <= 16 and 1 <= p <= 4):
        raise BackupError("The backup file has unsafe or unknown encryption settings")
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p,
                          maxmem=256 * 1024 * 1024, dklen=32)


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def _unb64(s) -> bytes:
    try:
        return base64.b64decode(str(s), validate=True)
    except (ValueError, TypeError):
        raise BackupError("The backup file is damaged") from None


def encrypt_secrets(plain: dict, password: str) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    key = _key(password, salt, **SCRYPT)
    data = AESGCM(key).encrypt(nonce, json.dumps(plain).encode("utf-8"), AAD)
    return {"cipher": "AES-256-GCM", "kdf": "scrypt", **SCRYPT,
            "salt": _b64(salt), "nonce": _b64(nonce), "data": _b64(data)}


def decrypt_secrets(box: dict, password: str) -> dict:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if not isinstance(box, dict) or box.get("cipher") != "AES-256-GCM" or box.get("kdf") != "scrypt":
        raise BackupError("The backup file uses an unknown encryption")
    try:
        n, r, p = int(box["n"]), int(box["r"]), int(box["p"])
    except (KeyError, TypeError, ValueError):
        raise BackupError("The backup file is damaged") from None
    key = _key(password, _unb64(box.get("salt")), n, r, p)
    try:
        raw = AESGCM(key).decrypt(_unb64(box.get("nonce")), _unb64(box.get("data")), AAD)
    except InvalidTag:
        raise BackupError("Wrong password, or the backup file was changed") from None
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise BackupError("The backup file is damaged")
    return data


def make_backup(cfg: dict, data_dir: Path, password: str | None, version: str = "") -> dict:
    """Build the backup. password=None: without keys."""
    files = {}
    for name, limit in DATA_FILES.items():
        path = data_dir / name
        try:
            if path.is_file() and path.stat().st_size <= limit:
                files[name] = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            pass
    out = {"subhub_backup": FORMAT, "created": time.strftime("%Y-%m-%d %H:%M"),
           "subhub_version": version, "settings": cfgmod.export_config(cfg), "files": files,
           "secrets": None}
    if password is not None:
        if len(password) < MIN_PASSWORD:
            raise BackupError(f"The password must have at least {MIN_PASSWORD} characters")
        if not crypto_available():
            raise BackupError("Backup with keys needs the Python package 'cryptography'")
        plain = {}
        for svc in cfg.get("services", []):
            vals = {}
            for field in cfgmod.SECRET_FIELDS:
                if cfgmod.has_secret(svc, field):
                    try:
                        vals[field] = cfgmod.get_secret(svc, field)
                    except cfgmod.ConfigError:
                        continue    # cannot read it on this computer: leave it out
            if vals:
                plain[str(svc.get("id"))] = vals
        out["secrets"] = encrypt_secrets(plain, password)
        out["secret_count"] = sum(len(v) for v in plain.values())
    return out


def read_backup(path: Path) -> dict:
    try:
        if path.stat().st_size > MAX_FILE:
            raise BackupError("The file is too large for a SubHub backup")
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise BackupError("The file cannot be read as a SubHub backup") from None
    if not isinstance(data, dict) or data.get("subhub_backup") != FORMAT or \
            not isinstance(data.get("settings"), dict):
        raise BackupError("This is not a SubHub backup file")
    return data


def has_keys(backup: dict) -> bool:
    return isinstance(backup.get("secrets"), dict)


def _check_file(name: str, text) -> str:
    if name not in DATA_FILES or not isinstance(text, str):
        raise BackupError("The backup has a file that SubHub does not accept")
    if len(text.encode("utf-8")) > DATA_FILES[name]:
        raise BackupError(f"{name} in the backup is too large")
    if name == "series.json":
        try:
            if not isinstance(json.loads(text), dict):
                raise ValueError
        except ValueError:
            raise BackupError("series.json in the backup is damaged") from None
    if name == "prefs.txt":
        for line in text.splitlines():
            if line.strip() and not line.strip().replace("=", "", 1).isalnum():
                raise BackupError("prefs.txt in the backup is damaged")
    return text


def snapshot(data_dir: Path, config_path: Path) -> Path:
    """Copy the current settings before a restore. Keeps the last 5 copies."""
    root = data_dir / "settings_backup"
    dest = root / time.strftime("%Y%m%d-%H%M%S")
    dest.mkdir(parents=True, exist_ok=True)
    if config_path.is_file():
        shutil.copy2(config_path, dest / "services.json")
    for name in DATA_FILES:
        if (data_dir / name).is_file():
            shutil.copy2(data_dir / name, dest / name)
    old = sorted(d for d in root.iterdir() if d.is_dir())
    for extra in old[:-KEEP_SNAPSHOTS]:
        shutil.rmtree(extra, ignore_errors=True)
    return dest


def restore(cfg: dict, backup: dict, data_dir: Path, password: str | None) -> tuple[dict, list[str]]:
    """Merge the backup into a copy of cfg and write the data files.

    Returns (new cfg, notes). The caller saves the new cfg (subhub_config.save).
    password=None: restore without keys (the keys on this computer stay).
    """
    new_cfg = copy.deepcopy(cfg)
    files = backup.get("files") if isinstance(backup.get("files"), dict) else {}
    checked = {name: _check_file(name, text) for name, text in files.items()}
    plain = decrypt_secrets(backup["secrets"], password) if (password is not None and has_keys(backup)) else {}
    updated, added, problems = cfgmod.import_config(new_cfg, backup["settings"])
    notes = [f"{updated} services updated, {added} added"]
    keys = 0
    by_id = {s.get("id"): s for s in new_cfg.get("services", [])}
    for sid, vals in plain.items():
        svc = by_id.get(sid)
        if svc is None or not isinstance(vals, dict):
            continue
        for field, value in vals.items():
            if field in cfgmod.SECRET_FIELDS and isinstance(value, str) and value:
                cfgmod.set_secret(svc, field, value)     # stored again with Windows DPAPI
                keys += 1
    if has_keys(backup):
        notes.append(f"{keys} keys restored" if password is not None else "keys were not restored")
    for name, text in checked.items():
        tmp = data_dir / (name + ".tmp")
        data_dir.mkdir(parents=True, exist_ok=True)
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, data_dir / name)
    if checked:
        notes.append("restored: " + ", ".join(sorted(checked)))
    notes += problems[:3]
    return new_cfg, notes
