"""Entry point for SubHub.exe (built with PyInstaller, no Python needed).

One program, several modes:
  SubHub.exe --serve [--resident]      background helper (VLC talks to it)
  SubHub.exe --request <file.json>     one request (fallback)
  SubHub.exe --settings                the Settings window
  SubHub.exe --selftest <out.json>     check the build (used by CI and the installer)

The exe is built "windowed": it has no console, so stdout/stderr are None.
They go to the null device; results go through the request queue files.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _quiet_streams() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def selftest(out: str) -> int:
    """Write what works in this build. Never contains keys or personal data."""
    import ssl

    import subhub
    import subhub_backup
    import subhub_config
    result = {"version": subhub.VERSION, "frozen": subhub_config.FROZEN,
              "app_dir_ok": subhub_config.SCRIPT_DIR.name.lower() == "subhub" or not subhub_config.FROZEN,
              "crypto": subhub_backup.crypto_available(), "ssl": bool(ssl.OPENSSL_VERSION)}
    try:
        import tkinter  # noqa: F401
        result["tkinter"] = True
    except ImportError:
        result["tkinter"] = False
    # SECURITY: the output path is given by the caller (CI or installer); write JSON only.
    Path(out).write_text(json.dumps(result), encoding="utf-8")
    return 0


def main(argv: list[str]) -> int:
    _quiet_streams()
    args = argv[1:]
    if args[:1] == ["--settings"]:
        import subhub_settings
        subhub_settings.main()
        return 0
    if args[:1] == ["--selftest"] and len(args) == 2:
        return selftest(args[1])
    import subhub
    return subhub.main([argv[0]] + args)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
