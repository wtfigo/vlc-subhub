#!/usr/bin/env python3
"""SubHub helper for the VLC extension subhub.lua.

The VLC extension writes a JSON request file and runs this script with
--request <file>. The script searches subtitle sources, downloads a
subtitle, or translates a subtitle. It prints a simple tab-separated
protocol on stdout that the Lua side can read without a JSON library:

    R    <token> <source> <lang> <release> <downloads>   search result
    W    <source> <message>                              source warning
    OK   <path>                                          file is ready
    ERR  <message>                                       action failed
    INFO <message>                                       information

Only the Python standard library is used, so no pip install is needed.

SECURITY:
- All secrets come from environment variables (or a local .env file
  next to this script). Nothing secret is printed or logged.
- All network requests use HTTPS with certificate verification and a
  timeout. Redirects to non-HTTPS URLs are refused.
- Downloaded archives are never extracted to disk by member name, so
  zip path traversal is not possible. Sizes are limited.
- Output file names are sanitized and must stay inside the target folder.
"""
from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import html
import http.client
import http.cookiejar
import io
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import dataclasses
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import subhub_config  # noqa: E402

VERSION = "0.14.0"
USER_AGENT = f"SubHub v{VERSION}"
TIMEOUT = 15                       # seconds, normal requests
TRANSLATE_TIMEOUT = 120            # seconds, one translation batch
MAX_DOWNLOAD = 10 * 1024 * 1024    # 10 MB, one HTTP response
MAX_SUB_FILE = 5 * 1024 * 1024     # 5 MB, one subtitle file inside a zip
MAX_ZIP_MEMBERS = 300
MAX_RESULTS = 80
MAX_LOG = 1024 * 1024              # 1 MB, then subhub.log -> subhub.log.1
CACHE_DAYS = 120                   # translation cache files older than this are removed

SCRIPT_DIR = subhub_config.SCRIPT_DIR       # subhub\ (also for SubHub.exe in subhub\bin\)
LANG_RE = re.compile(r"^[a-z]{2}(-[a-z0-9]{2,4})?$")
IMDB_RE = re.compile(r"^tt\d{5,10}$")
SUB_EXTS = (".srt", ".ass", ".ssa", ".vtt", ".sub")
VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".mov", ".wmv", ".m4v", ".ts", ".webm", ".flv", ".mpg"}
MAX_BATCH = 40

LANG_NAMES = {
    "he": "Hebrew", "en": "English", "ar": "Arabic", "ru": "Russian",
    "fr": "French", "es": "Spanish", "de": "German", "it": "Italian",
    "pt": "Portuguese", "uk": "Ukrainian", "am": "Amharic", "tr": "Turkish",
    "nl": "Dutch", "pl": "Polish", "ro": "Romanian", "hu": "Hungarian",
}


class SubHubError(Exception):
    """An error with a message that is safe to show to the user."""


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

def load_dotenv(path: Path) -> None:
    """Read KEY=VALUE lines from a .env file. Real env vars win."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and value:
            os.environ.setdefault(key, value)


def env(name: str) -> str:
    return os.environ.get(name, "").strip()


def log_error(work_dir: Path | None, exc: BaseException) -> None:
    """Write technical details to a local log. Never secrets or URLs."""
    if work_dir is None:
        return
    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        tb = "".join(traceback.format_exception_only(type(exc), exc)).strip()
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {redact(tb)}\n"
        log = work_dir / "subhub.log"
        if log.is_file() and log.stat().st_size > MAX_LOG:
            os.replace(log, work_dir / "subhub.log.1")   # keep one old log
        with open(log, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


_SECRETS: set[str] = set()


def remember_secret(value: str) -> None:
    """Register a decrypted secret so that redact() can hide it."""
    if value and len(value) >= 4:
        _SECRETS.add(value)


def redact(text: str) -> str:
    """Remove anything that looks like a secret from a log line."""
    for secret in sorted(_SECRETS, key=len, reverse=True):
        text = text.replace(secret, "***")
    text = re.sub(r"(api_key|token|password)=[^&\s]+", r"\1=***", text, flags=re.I)
    return text


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.lower().startswith("https://"):
            raise SubHubError("A server tried to redirect to a non-HTTPS address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def network_message(reason) -> str:
    """A clear message for a network error (no URL: it can contain a key)."""
    import socket
    import ssl
    if isinstance(reason, socket.gaierror):
        return "The site address was not found (DNS). The site may be closed or blocked."
    if isinstance(reason, ConnectionRefusedError):
        return "The site refused the connection."
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "The site did not answer in time."
    if isinstance(reason, ssl.SSLError):
        return "The secure connection (HTTPS) to the site failed."
    if isinstance(reason, str) and "403" in reason:
        return "The network blocked the connection (proxy or firewall)."
    return f"Network error: {type(reason).__name__}"


class Http:
    """Small HTTPS client with cookies, timeout and size limit."""

    def __init__(self) -> None:
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar), HttpsOnlyRedirect())

    def request(self, url: str, method: str = "GET", headers: dict | None = None,
                json_body=None, timeout: int = TIMEOUT,
                limit: int = MAX_DOWNLOAD, form: dict | None = None,
                error_body_ok: bool = False) -> bytes:
        if not url.lower().startswith("https://"):
            raise SubHubError("Only HTTPS addresses are allowed")
        hdrs = {"User-Agent": USER_AGENT, "Accept": "*/*"}
        hdrs.update(headers or {})
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        elif form is not None:
            data = urllib.parse.urlencode(form).encode("utf-8")
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        # Some sites write raw spaces or non-ASCII letters in their links.
        # Encode them; keep "%xx" and the URL separators as they are.
        url = urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%~")
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            with self.opener.open(req, timeout=timeout) as resp:
                body = resp.read(limit + 1)
        except urllib.error.HTTPError as e:
            if error_body_ok and e.code >= 500:
                # Some sites send a full result page with an error status.
                body = e.read(limit + 1)
                if body and len(body) <= limit:
                    return body
            # SECURITY: do not include the URL. It can contain an API key.
            raise SubHubError(f"HTTP error {e.code}") from None
        except urllib.error.URLError as e:
            raise SubHubError(network_message(e.reason)) from None
        except TimeoutError:
            raise SubHubError("The server did not answer in time") from None
        except (ValueError, http.client.HTTPException):
            # InvalidURL is a ValueError. SECURITY: no URL in the message.
            raise SubHubError("The site sent an address or answer that is not valid") from None
        if len(body) > limit:
            raise SubHubError("The response is too large")
        return body

    def get_json(self, url: str, **kw):
        body = self.request(url, **kw)
        try:
            return json.loads(body.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise SubHubError("The server sent data in an unexpected format") from None

    def get_text(self, url: str, **kw) -> str:
        return self.request(url, **kw).decode("utf-8", errors="replace")


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------

@dataclass
class Query:
    title: str = ""
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    imdb: str = ""
    languages: list[str] = field(default_factory=lambda: ["he", "en"])
    moviehash: str = ""   # OpenSubtitles hash of the local video file
    any_lang: bool = False  # second pass: any language (the result can be translated)

    @property
    def is_episode(self) -> bool:
        return self.season is not None and self.episode is not None


@dataclass
class Result:
    source: str
    lang: str
    release: str
    ref: dict
    downloads: int = 0
    exact: bool = False   # the subtitle was made for this exact video file
    date: str = ""        # upload date YYYY-MM-DD when the source gives it
    hi: bool = False      # for the hearing impaired (SDH)
    score: int = 0        # match with the video file name (see match_score)
    by_name: bool = False  # found by a name search (the site may add other titles)
    context: str = ""     # title text from the site, used with release to check the title
    pct: int = 0          # total match 0-100 (see match_percent)

    def token(self) -> str:
        payload = {"s": self.source, "l": self.lang, "n": self.release[:200], "r": self.ref}
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_token(token: str) -> dict:
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, json.JSONDecodeError):
        raise SubHubError("The selected result is not valid. Search again.") from None
    if not isinstance(data, dict) or not isinstance(data.get("r"), dict):
        raise SubHubError("The selected result is not valid. Search again.")
    if not LANG_RE.match(str(data.get("l", ""))):
        raise SubHubError("The selected result has an invalid language.")
    return data


def parse_release_name(name: str) -> Query:
    """Guess title, year, season and episode from a file or release name."""
    q = Query()
    base = re.sub(r"\.(mkv|mp4|avi|mov|wmv|m4v|ts|webm|flv)$", "", name.strip(), flags=re.I)
    clean = re.sub(r"[._]+", " ", base)
    m = re.search(r"\b[Ss](\d{1,2})[ ._-]?[Ee](\d{1,3})\b", clean) or \
        re.search(r"\b(\d{1,2})x(\d{2,3})\b", clean)
    cut = len(clean)
    if m:
        q.season, q.episode = int(m.group(1)), int(m.group(2))
        cut = m.start()
    y = re.search(r"[\(\[ ]((?:19|20)\d{2})[\)\] ]?", clean[:cut] + " ")
    if y and y.start() > 0:
        q.year = int(y.group(1))
        cut = min(cut, y.start())
    q.title = re.sub(r"\s+", " ", clean[:cut]).strip(" -([")
    return q


_GROUPS = {
    "source": {"web": "web", "webdl": "web", "webrip": "webrip", "bluray": "bluray", "bdrip": "bluray",
               "brrip": "bluray", "bdremux": "bluray", "hdtv": "hdtv", "dvdrip": "dvd", "dvd": "dvd"},
    "codec": {"x264": "264", "h264": "264", "avc": "264", "x265": "265", "h265": "265", "hevc": "265"},
    "service": {"amzn": "amzn", "nf": "nf", "dsnp": "dsnp", "hmax": "hmax", "max": "hmax",
                "atvp": "atvp", "hulu": "hulu", "pcok": "pcok", "pmtp": "pmtp", "ip": "ip"},
}


def release_info(name: str) -> dict:
    """Parse the parts of a release name that tell which video it matches."""
    base = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", name)              # drop [EZTVx.to] etc.
    base = re.sub(r"\.(mkv|mp4|avi|srt|ass|sub|zip)$", "", base.strip(), flags=re.I)
    low = base.lower().replace("web-dl", "webdl").replace("web dl", "webdl")
    tokens = [t for t in re.split(r"[^a-z0-9]+", low) if t]
    info = {"tokens": set(tokens)}
    m = re.search(r"-([a-z0-9]+)\s*$", low)
    info["group"] = m.group(1) if m else ""
    res = re.search(r"\b(480p|576p|720p|1080p|2160p|4k)\b", low)
    info["res"] = res.group(1).replace("4k", "2160p") if res else ""
    ep = re.search(r"\bs(\d{1,2})e(\d{1,3})\b", low)
    info["ep"] = (int(ep.group(1)), int(ep.group(2))) if ep else None
    for key, table in _GROUPS.items():
        info[key] = next((table[t] for t in tokens if t in table), "")
    return info


def match_score(release: str, video_name: str) -> int:
    """How well a subtitle release name matches the video file name (higher = better)."""
    if not release or not video_name:
        return 0
    a, b = release_info(release), release_info(video_name)
    if a["ep"] and b["ep"] and a["ep"] != b["ep"]:
        return -100          # another episode
    score = 0
    if a["group"] and a["group"] == b["group"]:
        score += 50
    for key, points in (("source", 15), ("service", 10), ("res", 10), ("codec", 5)):
        if a[key] and a[key] == b[key]:
            score += points
    return score


# How much a source can be trusted (people made the subtitle, checked by votes).
# SubtitleCat files are machine translations in most languages.
SOURCE_TRUST = {"embedded": 12, "wizdom": 10, "ktuvit": 10, "opensubtitles": 9, "subdl": 9,
                "podnapisi": 8, "yify": 7, "moviesubtitles": 7, "generic": 5, "subtitlecat": 4}


def match_percent(r: "Result", languages: list[str], has_video: bool, src_type: str) -> int:
    """Total match, 0-100%. Shown in the list and used for "best match" sort.

    Made for this exact file (hash): 100.
    Language   40: 1st wanted 40, 2nd 32, other wanted 26, English (to translate) 14, other 6.
    File name  40: same group/source/service/resolution/codec as the video file
                   (match_score, max 90 -> 40). No video file: 20.
    Trust      20: source (up to 12) + downloads (up to 8).
    Other episode: at most 10.
    """
    if r.exact:
        return 100
    if r.lang in languages:
        lang = (40, 32)[languages.index(r.lang)] if languages.index(r.lang) < 2 else 26
    else:
        lang = 14 if r.lang == "en" else 6
    if src_type == "embedded":
        name = 40                       # it is in the video itself: the timing fits
    elif has_video:
        name = round(max(0, min(r.score, 90)) * 40 / 90)
    else:
        name = 20
    downloads = min(8, round(3 * math.log10(r.downloads + 1))) if r.downloads > 0 else 0
    pct = min(99, lang + name + SOURCE_TRUST.get(src_type, 5) + downloads)
    if r.score <= -100:
        pct = min(pct, 10)              # another episode
    return max(1, pct)


TITLE_STOP = {"the", "a", "an", "and", "of", "in", "on", "to", "at", "for", "with"}


def _latin(text: str) -> str:
    """Lower case, accents removed ("Amélie" -> "amelie"). Other scripts drop out."""
    return unicodedata.normalize("NFKD", text.casefold()).encode("ascii", "ignore").decode("ascii")


def title_words(title: str) -> list[str]:
    # Latin words only: release names are in Latin letters. A Hebrew title gives
    # no words, so the filter keeps every result.
    words = re.split(r"[^a-z0-9]+", _latin(title))
    return [w for w in words if len(w) >= 2 and w not in TITLE_STOP and not re.fullmatch(r"(19|20)\d\d", w)]


def title_matches(title: str, *texts: str) -> bool:
    """True when every main word of the title is in the texts.

    Name searches on some sites also return other titles ("Best of the Best"
    for "Jackass Best and Last"). Letters only, so "Goldthwait's" matches
    "Goldthwait s" and "goldthwaits".
    """
    words = title_words(title)
    if not words:
        return True
    hay = re.sub(r"[^a-z0-9]+", "", _latin(" ".join(texts)))
    return all(w in hay for w in words)


def is_hi(release: str) -> bool:
    tokens = set(re.split(r"[^a-z0-9]+", release.lower()))
    return bool(tokens & {"hi", "sdh", "cc"})


# ------------------------------------------------------------------ video

ISO639_2 = {"eng": "en", "heb": "he", "fre": "fr", "fra": "fr", "spa": "es", "ger": "de", "deu": "de",
            "ita": "it", "por": "pt", "rus": "ru", "ara": "ar", "dut": "nl", "nld": "nl", "pol": "pl",
            "tur": "tr", "ukr": "uk", "rum": "ro", "ron": "ro", "hun": "hu", "gre": "el", "ell": "el",
            "per": "fa", "fas": "fa", "chi": "zh", "zho": "zh", "jpn": "ja", "kor": "ko", "swe": "sv",
            "nor": "no", "dan": "da", "fin": "fi", "cze": "cs", "ces": "cs", "yid": "yi", "amh": "am",
            "slo": "sk", "slk": "sk", "slv": "sl", "ice": "is", "isl": "is", "bul": "bg", "hrv": "hr",
            "srp": "sr", "scc": "sr", "bos": "bs", "est": "et", "lav": "lv", "lit": "lt", "cat": "ca",
            "vie": "vi", "tha": "th", "ind": "id", "may": "ms", "msa": "ms", "hin": "hi", "nob": "no",
            "nno": "no", "glg": "gl", "baq": "eu", "eus": "eu", "fil": "tl", "tgl": "tl", "mac": "mk",
            "mkd": "mk", "alb": "sq", "sqi": "sq", "geo": "ka", "kat": "ka", "arm": "hy", "hye": "hy",
            "ben": "bn", "tam": "ta", "tel": "te", "urd": "ur", "kaz": "kk", "aze": "az", "bel": "be"}
TEXT_CODECS = {"S_TEXT/UTF8": "srt", "S_TEXT/ASCII": "srt", "S_TEXT/ASS": "ass", "S_TEXT/SSA": "ass",
               "S_TEXT/WEBVTT": "vtt", "subrip": "srt", "ass": "ass", "ssa": "ass", "webvtt": "vtt",
               "mov_text": "srt", "text": "srt"}


@dataclass
class SubTrack:
    index: int        # n-th subtitle track (0 = first), as ffmpeg's 0:s:n and VLC's Subtitle menu
    lang: str         # 2-letter code, or "" when unknown
    codec: str
    name: str = ""
    default: bool = False
    forced: bool = False

    @property
    def is_text(self) -> bool:
        return self.codec in TEXT_CODECS


@dataclass
class VideoInfo:
    duration: float | None = None   # seconds
    fps: float | None = None
    subs: list = field(default_factory=list)


def _vint(buf: bytes, pos: int, keep_marker: bool) -> tuple[int, int]:
    """Read an EBML variable-size integer. Return (value, new position)."""
    first = buf[pos]
    length = 1
    mask = 0x80
    while length <= 8 and not first & mask:
        mask >>= 1
        length += 1
    if length > 8:
        raise ValueError("bad EBML number")
    value = first if keep_marker else first & (mask - 1)
    for b in buf[pos + 1: pos + length]:
        value = (value << 8) | b
    if pos + length > len(buf):
        raise ValueError("short EBML number")
    return value, pos + length


def _children(buf: bytes, start: int, end: int):
    pos = start
    while pos < end - 1:
        eid, pos = _vint(buf, pos, True)
        size, pos = _vint(buf, pos, False)
        unknown = size in (0xFF, 0x7FFF, 0x3FFFFF, 0x1FFFFFFF) or size >= (1 << 56) - 1
        stop = end if unknown else min(pos + size, end)
        yield eid, pos, stop
        if unknown:
            return
        pos = stop


def mkv_info(path: Path, limit: int = 8 * 1024 * 1024) -> VideoInfo | None:
    """Read duration, frame rate and subtitle tracks from a Matroska/WebM file.

    Only the first MB of the file are read: Info and Tracks come before the
    first Cluster in normal files. Returns None if the file is not Matroska.
    """
    try:
        with open(path, "rb") as f:
            buf = f.read(limit)
    except OSError:
        return None
    if buf[:4] != b"\x1a\x45\xdf\xa3":
        return None
    info = VideoInfo()
    try:
        for eid, a, b in _children(buf, 0, len(buf)):
            if eid != 0x18538067:            # Segment
                continue
            scale, dur = 1_000_000, None
            sub_n = 0
            for cid, ca, cb in _children(buf, a, b):
                if cid == 0x1549A966:        # Info
                    for iid, ia, ib in _children(buf, ca, cb):
                        if iid == 0x2AD7B1:  # TimecodeScale
                            scale = int.from_bytes(buf[ia:ib], "big") or scale
                        elif iid == 0x4489 and ib - ia in (4, 8):   # Duration
                            dur = struct.unpack(">f" if ib - ia == 4 else ">d", buf[ia:ib])[0]
                elif cid == 0x1654AE6B:      # Tracks
                    for tid, ta, tb in _children(buf, ca, cb):
                        if tid != 0xAE:      # TrackEntry
                            continue
                        t = {"lang": "eng", "codec": "", "name": "", "type": 0, "default": True,
                             "forced": False, "dd": 0}
                        for fid, fa, fb in _children(buf, ta, tb):
                            raw = buf[fa:fb]
                            if fid == 0x83:
                                t["type"] = int.from_bytes(raw, "big")
                            elif fid == 0x86:
                                t["codec"] = raw.decode("ascii", "replace").strip("\x00")
                            elif fid == 0x22B59C:
                                t["lang"] = raw.decode("ascii", "replace").strip("\x00")
                            elif fid == 0x536E:
                                t["name"] = raw.decode("utf-8", "replace").strip("\x00")[:60]
                            elif fid == 0x88:
                                t["default"] = bool(int.from_bytes(raw, "big"))
                            elif fid == 0x55AA:
                                t["forced"] = bool(int.from_bytes(raw, "big"))
                            elif fid == 0x23E383:
                                t["dd"] = int.from_bytes(raw, "big")
                        if t["type"] == 1 and t["dd"] and not info.fps:
                            info.fps = round(1e9 / t["dd"], 3)
                        elif t["type"] == 0x11:
                            info.subs.append(SubTrack(sub_n, ISO639_2.get(t["lang"], t["lang"][:2]
                                                      if len(t["lang"]) == 2 else ""), t["codec"],
                                                      t["name"], t["default"], t["forced"]))
                            sub_n += 1
                elif cid == 0x1F43B675:      # Cluster: the headers are done
                    break
            if dur:
                info.duration = dur * scale / 1e9
            break
    except (ValueError, IndexError, struct.error):
        pass   # damaged or unusual file: return what was read
    return info


def find_ffprobe() -> str:
    ff = find_ffmpeg()
    if ff:
        probe = Path(ff).with_name("ffprobe" + Path(ff).suffix)
        if probe.is_file():
            return str(probe)
    return shutil.which("ffprobe") or ""


def _no_window() -> int:
    return 0x08000000 if sys.platform == "win32" else 0   # CREATE_NO_WINDOW


def ffprobe_info(path: Path) -> VideoInfo | None:
    probe = find_ffprobe()
    if not probe:
        return None
    # SECURITY: argument list, no shell.
    cmd = [probe, "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=30, creationflags=_no_window())
        data = json.loads(out.stdout.decode("utf-8", "replace") or "{}")
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return None
    info = VideoInfo()
    try:
        info.duration = float((data.get("format") or {}).get("duration") or 0) or None
    except ValueError:
        pass
    n = 0
    for st in data.get("streams") or []:
        if st.get("codec_type") == "video" and not info.fps:
            m = re.fullmatch(r"(\d+)/(\d+)", str(st.get("r_frame_rate") or ""))
            if m and int(m.group(2)):
                info.fps = round(int(m.group(1)) / int(m.group(2)), 3)
        elif st.get("codec_type") == "subtitle":
            tags = st.get("tags") or {}
            lang = str(tags.get("language") or "")
            disp = st.get("disposition") or {}
            info.subs.append(SubTrack(n, ISO639_2.get(lang, lang if len(lang) == 2 else ""),
                                      str(st.get("codec_name") or ""), str(tags.get("title") or "")[:60],
                                      bool(disp.get("default")), bool(disp.get("forced"))))
            n += 1
    return info


def video_info(path: Path | None) -> VideoInfo | None:
    """Matroska is read directly; other containers need ffprobe."""
    if path is None or not path.is_file():
        return None
    return mkv_info(path) or ffprobe_info(path)


def extract_track(video: Path, track: int, work_dir: Path) -> bytes:
    """Copy an embedded text subtitle out of the video as SRT (needs ffmpeg)."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise SubHubError("Taking a subtitle out of the video needs ffmpeg. Run the installer "
                          "and answer yes to the sync tools (or: scoop install ffmpeg).")
    work_dir.mkdir(parents=True, exist_ok=True)
    out = work_dir / "embedded_out.srt"
    cmd = [ffmpeg, "-v", "error", "-y", "-i", str(video), "-map", f"0:s:{int(track)}", "-c:s", "srt", str(out)]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=300, creationflags=_no_window())
    except subprocess.TimeoutExpired:
        raise SubHubError("Taking the subtitle out of the video took too long") from None
    if proc.returncode != 0 or not out.is_file():
        log_error(work_dir, RuntimeError(proc.stderr.decode("utf-8", "replace")[-300:]))
        raise SubHubError("ffmpeg could not take this subtitle out of the video (see subhub.log)")
    data = out.read_bytes()
    out.unlink()
    if len(data) > MAX_SUB_FILE:
        raise SubHubError("The embedded subtitle is too large")
    return data


KNOWN_FPS = (23.976, 24.0, 25.0, 29.97, 30.0)


def fps_factor(sub_fps: float | None, video_fps: float | None) -> float | None:
    """Factor to multiply subtitle times when the subtitle was made for another frame rate."""
    if not sub_fps or not video_fps:
        return None
    def snap(v):
        best = min(KNOWN_FPS, key=lambda k: abs(k - v))
        return best if abs(best - v) < 0.05 else None
    a, b = snap(sub_fps), snap(video_fps)
    if not a or not b or a == b or {a, b} == {23.976, 24.0}:
        return None          # 23.976 vs 24 is too small to matter
    return round(a / b, 6)


def scale_srt(text: str, factor: float) -> str:
    def fix(m: re.Match) -> str:
        h, mi, se, mse = (int(x) for x in m.groups())
        t = max(0, round((((h * 60 + mi) * 60 + se) * 1000 + mse) * factor))
        return f"{t // 3600000:02d}:{t // 60000 % 60:02d}:{t // 1000 % 60:02d},{t % 1000:03d}"
    cues = parse_srt(text)
    for c in cues:
        c.timing = TIME_RE.sub(fix, c.timing)
    return compose_srt(cues)


def movie_hash(path: Path) -> str:
    """OpenSubtitles hash: file size + sum of the first and last 64 KB as uint64."""
    try:
        size = path.stat().st_size
        if size < 131072:
            return ""
        h = size
        with open(path, "rb") as f:
            for offset in (0, size - 65536):
                f.seek(offset)
                buf = f.read(65536)
                for (v,) in struct.iter_unpack("<Q", buf[: len(buf) // 8 * 8]):
                    h = (h + v) & 0xFFFFFFFFFFFFFFFF
        return f"{h:016x}"
    except OSError:
        return ""


def episode_tag(q: Query) -> str:
    return f"S{q.season:02d}E{q.episode:02d}" if q.is_episode else ""


# --------------------------------------------------------------------------
# Sources
# --------------------------------------------------------------------------

class Source:
    """Base class. Each instance is one configured service from services.json."""
    type_ = "base"
    needs_imdb = False

    def __init__(self, http: Http, svc: dict | None = None) -> None:
        self.http = http
        self.svc = svc or subhub_config.new_service(self.type_)
        self.name = str(self.svc.get("id") or self.type_)
        self.label = str(self.svc.get("name") or self.name)
        url = str(self.svc.get("url") or "").strip()
        self.base = (url or subhub_config.TYPES.get(self.type_, {}).get("url", "")).rstrip("/")
        if self.base and not self.base.lower().startswith("https://"):
            raise SubHubError(f"{self.label}: the URL must start with https://")

    def secret(self, field: str) -> str:
        try:
            value = subhub_config.get_secret(self.svc, field)
        except subhub_config.ConfigError as e:
            raise SubHubError(f"{self.label}: {e}") from None
        if value:
            remember_secret(value)
        return value

    @property
    def username(self) -> str:
        return str(self.svc.get("username") or "").strip()

    def available(self) -> tuple[bool, str]:
        for field in subhub_config.TYPES.get(self.type_, {}).get("required", []):
            have = self.secret(field) if field in subhub_config.SECRET_FIELDS else self.svc.get(field)
            if not have:
                return False, f"{subhub_config.field_label(self.type_, field)} is not set (open Settings)"
        return True, ""

    def search(self, q: Query) -> list[Result]:
        raise NotImplementedError

    def download(self, ref: dict) -> bytes:
        raise NotImplementedError


class OpenSubtitles(Source):
    """Official REST API. Docs: https://opensubtitles.stoplight.io/"""
    type_ = "opensubtitles"
    quota: tuple[int, str] | None = None     # (downloads left today, reset time) after a download

    def _headers(self) -> dict:
        return {"Api-Key": self.secret("api_key"), "Accept": "application/json"}

    @staticmethod
    def _qs(params: dict) -> str:
        # The API redirects when parameters are not sorted and lowercase.
        items = sorted((k.lower(), str(v).lower()) for k, v in params.items() if v not in (None, ""))
        return urllib.parse.urlencode(items)

    def find_imdb(self, q: Query) -> str:
        params = {"query": q.title, "year": q.year or ""}
        if q.is_episode:
            params["type"] = "tvshow"
        data = self.http.get_json(f"{self.base}/features?{self._qs(params)}", headers=self._headers())
        found = []
        for item in data.get("data") or []:
            a = item.get("attributes") or {}
            imdb = a.get("imdb_id")
            if isinstance(imdb, int) and imdb > 0:
                found.append((not title_matches(q.title, str(a.get("title") or "")), f"tt{imdb:07d}"))
        # Prefer a title with all the words; else the site's first answer.
        return min(found, key=lambda x: x[0])[1] if found else ""

    def _variants(self, q: Query) -> list[dict]:
        """Search like VLSub: by file hash, by IMDb id and by name. Merge the results."""
        base = {} if q.any_lang else {"languages": ",".join(sorted(q.languages))}
        if q.is_episode:
            base.update(season_number=q.season, episode_number=q.episode)
        out = []
        if q.moviehash:
            out.append({k: v for k, v in base.items() if k == "languages"} | {"moviehash": q.moviehash})
        if q.imdb:
            out.append(dict(base, **{"parent_imdb_id" if q.is_episode else "imdb_id": int(q.imdb[2:])}))
        if q.title:
            v = dict(base, query=q.title)
            if q.year:
                v["year"] = q.year
            out.append(v)
        return out

    def search(self, q: Query) -> list[Result]:
        variants = self._variants(q)
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            answers = list(pool.map(self._search_once, variants))
        errors = [a for a in answers if isinstance(a, SubHubError)]
        if errors and len(errors) == len(answers):
            raise errors[0]
        merged: dict[int, Result] = {}
        for answer in answers:
            if isinstance(answer, SubHubError):
                continue
            for r in answer:
                old = merged.get(r.ref["file_id"])
                if old is None or (r.exact and not old.exact):
                    merged[r.ref["file_id"]] = r
        return list(merged.values())

    def _search_once(self, params: dict):
        try:
            data = self.http.get_json(f"{self.base}/subtitles?{self._qs(params)}", headers=self._headers())
        except SubHubError as e:
            return e
        by_hash = "moviehash" in params
        by_name = "query" in params
        results = []
        for item in data.get("data") or []:
            a = item.get("attributes") or {}
            fd = a.get("feature_details") if isinstance(a.get("feature_details"), dict) else {}
            context = " ".join(str(fd.get(k) or "") for k in ("title", "movie_name", "parent_title"))
            files = a.get("files") or []
            if not files or not isinstance(files[0].get("file_id"), int):
                continue
            lang = str(a.get("language") or "").lower()
            if lang == "pt-pt":
                lang = "pt"
            if not LANG_RE.match(lang):
                continue
            exact = bool(a.get("moviehash_match")) or (by_hash and a.get("moviehash_match") is None)
            release = str(a.get("release") or files[0].get("file_name") or "OpenSubtitles")
            ref = {"file_id": files[0]["file_id"]}
            if isinstance(a.get("fps"), (int, float)) and a["fps"] > 0:
                ref["fps"] = round(float(a["fps"]), 3)
            results.append(Result(self.name, lang, release, ref,
                                  int(a.get("download_count") or 0), exact,
                                  date=str(a.get("upload_date") or "")[:10],
                                  hi=bool(a.get("hearing_impaired")),
                                  by_name=by_name and not exact, context=context))
        return results

    def _login(self) -> tuple[str, str]:
        user, password = self.username, self.secret("password")
        if not (user and password):
            return "", self.base
        data = self.http.get_json(f"{self.base}/login", method="POST", headers=self._headers(),
                                  json_body={"username": user, "password": password})
        token = data.get("token") or ""
        if token:
            remember_secret(token)
        base_url = data.get("base_url") or ""
        if base_url and re.match(r"^[a-z0-9.-]+\.opensubtitles\.com$", base_url):
            return token, f"https://{base_url}/api/v1"
        return token, self.base

    def download(self, ref: dict) -> bytes:
        file_id = ref.get("file_id")
        if not isinstance(file_id, int):
            raise SubHubError("Invalid OpenSubtitles file id")
        token, base = self._login()
        headers = self._headers()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = self.http.get_json(f"{base}/download", method="POST", headers=headers,
                                  json_body={"file_id": file_id})
        if isinstance(data.get("remaining"), int):
            self.quota = (data["remaining"], str(data.get("reset_time") or "")[:40])
        link = data.get("link")
        if not isinstance(link, str) or not link.startswith("https://"):
            msg = data.get("message") or "OpenSubtitles did not return a download link"
            raise SubHubError(str(msg)[:200])
        return self.http.request(link)


class SubDL(Source):
    """SubDL API. Docs: https://subdl.com/api-doc"""
    type_ = "subdl"
    dl_base = "https://dl.subdl.com"

    def _call(self, q: Query) -> dict:
        # SECURITY: SubDL accepts the key only as a query parameter. The URL is
        # sent over HTTPS and is never printed or logged (see Http.request).
        params = {"api_key": self.secret("api_key"),
                  "subs_per_page": 30,
                  "type": "tv" if q.is_episode else "movie"}
        if not q.any_lang:
            params["languages"] = ",".join(l.split("-")[0].upper() for l in q.languages)
        if q.imdb:
            params["imdb_id"] = q.imdb
        else:
            params["film_name"] = q.title
            if q.year:
                params["year"] = q.year
        if q.is_episode:
            params["season_number"] = q.season
            params["episode_number"] = q.episode
        data = self.http.get_json(f"{self.base}?{urllib.parse.urlencode(params)}")
        if not isinstance(data, dict):
            raise SubHubError("SubDL sent data in an unexpected format")
        if data.get("status") is False:
            raise SubHubError(str(data.get("error") or "SubDL search failed")[:200])
        return data

    def find_imdb(self, q: Query) -> str:
        data = self._call(q)
        for r in data.get("results") or []:
            imdb = str(r.get("imdb_id") or "")
            if IMDB_RE.match(imdb):
                return imdb
        return ""

    def search(self, q: Query) -> list[Result]:
        by_name = not q.imdb
        try:
            data = self._call(q)
        except SubHubError:
            if not (q.imdb and q.title):
                raise
            by_name = True
            # The IMDb id may belong to another title with the same name: retry by name.
            data = self._call(Query(title=q.title, year=q.year, season=q.season,
                                    episode=q.episode, languages=q.languages, any_lang=q.any_lang))
        context = " ".join(str(r.get("name") or "") for r in (data.get("results") or [])[:1] if isinstance(r, dict))
        results = []
        for s in data.get("subtitles") or []:
            url = str(s.get("url") or "")
            if not re.match(r"^/subtitle/[\w.-]+\.zip$", url):
                continue
            lang = str(s.get("language") or s.get("lang") or "").lower()[:2]
            if not LANG_RE.match(lang):
                continue
            release = s.get("release_name") or s.get("name") or "SubDL"
            results.append(Result(self.name, lang, str(release), {"url": url}, hi=bool(s.get("hi")),
                                  by_name=by_name, context=context))
        return results

    def download(self, ref: dict) -> bytes:
        url = str(ref.get("url") or "")
        if not re.match(r"^/subtitle/[\w.-]+\.zip$", url):
            raise SubHubError("Invalid SubDL download id")
        return self.http.request(self.dl_base + url)


class Wizdom(Source):
    """Wizdom.xyz (Hebrew). Public JSON API, no key."""
    type_ = "wizdom"
    needs_imdb = True

    def search(self, q: Query) -> list[Result]:
        if "he" not in q.languages or not q.imdb:
            return []
        data = self.http.get_json(f"{self.base}/releases/{q.imdb}")
        subs = data.get("subs") if isinstance(data, dict) else None
        if q.is_episode and isinstance(subs, dict):
            subs = (subs.get(str(q.season)) or {}).get(str(q.episode)) or []
        if not isinstance(subs, list):
            return []
        results = []
        for s in subs:
            sid = s.get("id") if isinstance(s, dict) else None
            if isinstance(sid, int):
                results.append(Result(self.name, "he", str(s.get("version") or "Wizdom"), {"id": sid}))
        return results

    def download(self, ref: dict) -> bytes:
        sid = ref.get("id")
        if not isinstance(sid, int):
            raise SubHubError("Invalid Wizdom subtitle id")
        return self.http.request(f"{self.base}/files/sub/{sid}")


class Ktuvit(Source):
    """Ktuvit.me (Hebrew). No official API, so this source is experimental.

    User = the account email. Password = the HASHED password that the site
    sends at login (see the browser developer tools).
    """
    type_ = "ktuvit"

    def __init__(self, http: Http, svc: dict | None = None) -> None:
        super().__init__(http, svc)
        self.base += "/"
        self._logged_in = False

    def _headers(self) -> dict:
        return {"Accept": "application/json, text/javascript, */*; q=0.01",
                "X-Requested-With": "XMLHttpRequest", "Referer": self.base}

    def _post(self, path: str, body: dict) -> dict:
        data = self.http.get_json(self.base + path, method="POST", headers=self._headers(),
                                  json_body=body)
        inner = data.get("d") if isinstance(data, dict) else None
        if isinstance(inner, str):
            try:
                inner = json.loads(inner)
            except json.JSONDecodeError:
                raise SubHubError("Ktuvit sent data in an unexpected format") from None
        if not isinstance(inner, dict):
            raise SubHubError("Ktuvit sent data in an unexpected format")
        return inner

    def _login(self) -> None:
        if self._logged_in:
            return
        res = self._post("Services/MembershipService.svc/Login",
                         {"request": {"Email": self.username,
                                      "Password": self.secret("password")}})
        if not res.get("IsSuccess"):
            raise SubHubError("Ktuvit login failed. Check the email and the hashed password.")
        self._logged_in = True

    def _find_film(self, q: Query) -> str:
        res = self._post("Services/ContentProvider.svc/SearchPage_search", {"request": {
            "FilmName": q.title, "Actors": [], "Studios": None, "Directors": [],
            "Genres": [], "Countries": [], "Languages": [], "Year": str(q.year or ""),
            "Rating": [], "Page": 1, "SearchType": "1" if q.is_episode else "0",
            "WithSubsOnly": False}})
        films = res.get("Films") or []
        if q.imdb:
            for f in films:
                if q.imdb in str(f.get("IMDB_Link") or ""):
                    return str(f.get("ID") or "")
        for f in films:
            if str(f.get("EngName") or "").strip().lower() == q.title.strip().lower():
                return str(f.get("ID") or "")
        return str(films[0].get("ID") or "") if films else ""

    @staticmethod
    def parse_list(page: str) -> list[dict]:
        """Parse a Ktuvit subtitle table.

        Each <tr> has: release name (first div, before <br />), format, size,
        upload date (dd/mm/yyyy), downloads, and links with data-subtitle-id.
        """
        out = []
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, flags=re.S | re.I):
            sid = re.search(r'data-subtitle-id="([A-Za-z0-9-]+)"', row)
            if not sid:
                continue
            rel = re.search(r'<div[^>]*float:\s*right[^>]*>(.*?)<br', row, flags=re.S | re.I) or \
                re.search(r'<div[^>]*font-weight:\s*bold[^>]*>(.*?)<br', row, flags=re.S | re.I)
            release = html.unescape(re.sub(r"<[^>]+>", "", rel.group(1))).strip() if rel else ""
            release = re.sub(r"\s+", " ", release) or "(no release name)"
            cells = [re.sub(r"<[^>]+>|\s+", " ", c).strip()
                     for c in re.findall(r"<td[^>]*>(.*?)</td>", row, flags=re.S | re.I)]
            date, downloads = "", 0
            for i, c in enumerate(cells):
                d = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", c)
                if d:
                    date = f"{d.group(3)}-{d.group(2)}-{d.group(1)}"
                    if i + 1 < len(cells) and cells[i + 1].isdigit():
                        downloads = int(cells[i + 1])
                    break
            out.append({"id": sid.group(1), "release": release, "date": date, "downloads": downloads})
        return out

    def search(self, q: Query) -> list[Result]:
        if "he" not in q.languages or not q.title:
            return []
        self._login()
        film_id = self._find_film(q)
        if not re.match(r"^[A-Za-z0-9-]+$", film_id or ""):
            return []
        if q.is_episode:
            qs = urllib.parse.urlencode({"moduleName": "SubtitlesList", "SeriesID": film_id,
                                         "Season": q.season, "Episode": q.episode})
            page = self.http.get_text(f"{self.base}Services/GetModuleAjax.ashx?{qs}")
        else:
            page = self.http.get_text(f"{self.base}MovieInfo.aspx?ID={urllib.parse.quote(film_id)}")
        return [Result(self.name, "he", r["release"], {"film": film_id, "sub": r["id"]},
                       r["downloads"], date=r["date"])
                for r in self.parse_list(page)]

    def download(self, ref: dict) -> bytes:
        film, sub = str(ref.get("film") or ""), str(ref.get("sub") or "")
        if not (re.match(r"^[A-Za-z0-9-]+$", film) and re.match(r"^[A-Za-z0-9-]+$", sub)):
            raise SubHubError("Invalid Ktuvit subtitle id")
        self._login()
        res = self._post("Services/ContentProvider.svc/RequestSubtitleDownload", {"request": {
            "FilmID": film, "SubtitleID": sub, "FontSize": 0, "FontColor": "",
            "PredefinedLayout": -1}})
        ident = str(res.get("DownloadIdentifier") or "")
        if not re.match(r"^[A-Za-z0-9-]+$", ident):
            raise SubHubError("Ktuvit did not return a download id")
        return self.http.request(f"{self.base}Services/DownloadFile.ashx?DownloadIdentifier={ident}",
                                 headers=self._headers())


class SubtitleCat(Source):
    """subtitlecat.com. No API, so this source reads the HTML pages."""
    type_ = "subtitlecat"
    max_pages = 6

    # The search page writes relative links ("subs/1761/x.html"), the subtitle page
    # writes absolute paths ("/subs/1761/x-en.srt"). Accept both; "/" is added later.
    PAGE_RE = re.compile(r"""href=["'](?:https://[A-Za-z0-9.-]+)?/?(subs/\d+/[^"'#?<>/]+\.html)["']""", re.I)
    SRT_RE = re.compile(r"""href=["'](?:https://[A-Za-z0-9.-]+)?/?(subs/\d+/[^"'#?<>/]+?\.srt)["']""", re.I)
    # The language is the last "-xx" or "-xx-RR" before .srt. Case matters: the site
    # writes languages in lower case and regions in upper case ("-zh-CN", "-es-419"),
    # so a release group such as "-HW" or "-ntb" is not taken for a language.
    LANG_SUFFIX = re.compile(r"-([a-z]{2,3})(?:-([A-Z]{2}|\d{3}))?\.srt$")

    @staticmethod
    def norm_lang(code: str) -> str:
        code = code.lower()
        return {"iw": "he", "zh-cn": "zh", "zh-tw": "zh"}.get(code, code)

    def _find_pages(self, term: str) -> list[str]:
        page = self.http.get_text(f"{self.base}/index.php?{urllib.parse.urlencode({'search': term})}")
        return list(dict.fromkeys("/" + p for p in self.PAGE_RE.findall(page)))

    @staticmethod
    def _same_episode(path: str, q: Query) -> bool:
        name = urllib.parse.unquote(path).lower()
        s_, e_ = q.season, q.episode
        # "S01E05", "s1e5", "1x05", "01x05" (the site writes all of these).
        return bool(re.search(rf"s0?{s_}[ ._-]?e0?{e_}(?!\d)", name)
                    or re.search(rf"(?<![a-z\d])0?{s_}x0?{e_}(?!\d)", name))

    def search(self, q: Query) -> list[Result]:
        if not q.title:
            return []
        pages = self._find_pages(f"{q.title} {episode_tag(q)}".strip())
        if not pages and q.is_episode:
            # Some names use other episode formats: search by title, keep this episode.
            pages = [p for p in self._find_pages(q.title) if self._same_episode(p, q)]
        if q.is_episode:
            pages = [p for p in pages if self._same_episode(p, q)] or pages
        pages = pages[: self.max_pages]
        if not pages:
            return []
        results: list[Result] = []
        failed = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            for links in pool.map(self._page_links, pages):
                if links is None:
                    failed += 1
                    continue
                results.extend(self._pick(links, q))
        if failed == len(pages):
            raise SubHubError("the subtitle pages could not be opened")
        return results

    def _page_links(self, path: str) -> list[tuple[str, str]] | None:
        try:
            text = self.http.get_text(self.base + path)
        except SubHubError:
            return None
        out = []
        for path in dict.fromkeys("/" + p for p in self.SRT_RE.findall(text)):
            m = self.LANG_SUFFIX.search(path)
            if m:
                code = m.group(1) + (f"-{m.group(2)}" if m.group(2) else "")
                out.append((path, self.norm_lang(code)))
        return out

    def _pick(self, links: list[tuple[str, str]], q: Query) -> list[Result]:
        wanted = [(p, l) for p, l in links if l in q.languages]
        if not wanted:
            # Offer English (or the first language) as a source for translation.
            en = [(p, l) for p, l in links if l == "en"]
            wanted = en[:1] or links[:1]
        out = []
        for path, lang in wanted:
            if not LANG_RE.match(lang):
                continue
            release = urllib.parse.unquote(path.rsplit("/", 1)[-1])
            release = self.LANG_SUFFIX.sub("", release)
            out.append(Result(self.name, lang, release, {"path": path}, by_name=True))
        return out

    def download(self, ref: dict) -> bytes:
        path = str(ref.get("path") or "")
        if not re.match(r"^/subs/\d+/[^/?#]+\.srt$", path):
            raise SubHubError("Invalid SubtitleCat path")
        return self.http.request(self.base + path)


YIFY_LANGS = {
    "english": "en", "hebrew": "he", "arabic": "ar", "russian": "ru", "french": "fr",
    "spanish": "es", "german": "de", "italian": "it", "portuguese": "pt", "brazilian-portuguese": "pt",
    "turkish": "tr", "dutch": "nl", "polish": "pl", "romanian": "ro", "hungarian": "hu",
    "ukrainian": "uk", "greek": "el", "persian": "fa", "farsi-persian": "fa",
}


class YifySubtitles(Source):
    """yifysubtitles.ch: movies only, by IMDb id. No API: reads the HTML list."""
    type_ = "yify"
    needs_imdb = True
    LINK_RE = re.compile(r'<a[^>]+href="(?:https?://[A-Za-z0-9.-]+)?/subtitles/([a-z0-9-]+)"[^>]*>(.*?)</a>',
                         re.S | re.I)

    @staticmethod
    def lang_of(slug: str) -> str:
        # Slug: <title>-<year>-<language>-yify-<id>
        m = re.match(r"^(.*)-yify-\d+$", slug)
        if not m:
            return ""
        parts = m.group(1).split("-")
        for n in (2, 1):                 # "brazilian-portuguese" before "portuguese"
            key = "-".join(parts[-n:])
            if key in YIFY_LANGS:
                return YIFY_LANGS[key]
        return ""

    def search(self, q: Query) -> list[Result]:
        if q.is_episode or not q.imdb:
            return []
        page = self.http.get_text(f"{self.base}/movie-imdb/{q.imdb}")
        out, seen = [], set()
        for slug, inner in self.LINK_RE.findall(page):
            lang = self.lang_of(slug)
            if slug in seen or not lang or (lang not in q.languages and not q.any_lang):
                continue
            seen.add(slug)
            text = html.unescape(re.sub(r"<[^>]+>", " ", inner))
            release = re.sub(r"\s+", " ", re.sub(r"^\s*subtitle\s+", "", text, flags=re.I)).strip()
            out.append(Result(self.name, lang, release or slug, {"slug": slug}))
        return out

    def download(self, ref: dict) -> bytes:
        slug = str(ref.get("slug") or "")
        if not re.fullmatch(r"[a-z0-9-]{3,200}", slug):
            raise SubHubError("Invalid YIFY subtitle id")
        return self.http.request(f"{self.base}/subtitle/{slug}.zip")


class Podnapisi(Source):
    """podnapisi.net, old XML search. Experimental: the site may change it."""
    type_ = "podnapisi"

    def search(self, q: Query) -> list[Result]:
        if not q.title:
            return []
        out = []
        for lang in q.languages[:3]:
            params = {"sXML": 1, "sL": lang, "sK": q.title}
            if q.year:
                params["sY"] = q.year
            if q.is_episode:
                params.update(sTS=q.season, sTE=q.episode)
            body = self.http.request(f"{self.base}/subtitles/search/old?{urllib.parse.urlencode(params)}",
                                     limit=2 * 1024 * 1024)
            out += self.parse_xml(body, lang)
        return out

    def parse_xml(self, body: bytes, lang: str) -> list[Result]:
        import xml.etree.ElementTree as ET
        # SECURITY: ElementTree does not resolve external entities. Reject DTDs anyway.
        if b"<!DOCTYPE" in body[:2000] or b"<!ENTITY" in body[:5000]:
            raise SubHubError("Podnapisi sent an unexpected document")
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            raise SubHubError("Podnapisi sent data in an unexpected format") from None
        out = []
        for sub in root.iter("subtitle"):
            pid = (sub.findtext("pid") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", pid):
                continue
            release = (sub.findtext("release") or sub.findtext("title") or "Podnapisi").strip()
            release = release.split()[0] if release else "Podnapisi"
            flags = sub.findtext("flags") or ""
            downloads = sub.findtext("downloads") or "0"
            out.append(Result(self.name, lang, release, {"pid": pid},
                              int(downloads) if downloads.isdigit() else 0, hi="n" in flags))
        return out

    def download(self, ref: dict) -> bytes:
        pid = str(ref.get("pid") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", pid):
            raise SubHubError("Invalid Podnapisi subtitle id")
        return self.http.request(f"{self.base}/subtitles/{pid}/download?container=zip")


class MovieSubtitlesOrg(Source):
    """moviesubtitles.org: movies only, no API (HTML pages), no Hebrew.

    Search: POST search.php (q). Movie page: /movie-<id>.html lists subtitles
    as a flag image (language) + a link /subtitle-<id>.html with the release in
    parentheses. Download: /download-<id>.html redirects to a zip file.
    """
    type_ = "moviesubtitles"
    FLAG_LANG = {"gr": "el", "br": "pt", "ua": "uk"}
    MOVIE_RE = re.compile(r'href="/?(movie-(\d+)\.html)"[^>]*>([^<]{1,200})</a>', re.I)
    SUB_RE = re.compile(r'alt="([a-z]{2})"[^>]*>\s*<a href="/?subtitle-(\d+)\.html"[^>]*>\s*<b>([^<]{1,300})</b>',
                        re.I)
    VOTES_RE = re.compile(r'color:red">(\d+)</span>/<span style="color:green">(\d+)', re.I)

    @staticmethod
    def _norm(text: str) -> str:
        return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()

    def _movies(self, q: Query) -> list[str]:
        page = self.http.request(f"{self.base}/search.php", method="POST", form={"q": q.title},
                                 error_body_ok=True).decode("utf-8", "replace")
        found = []
        want = self._norm(q.title)
        for path, _id, label in self.MOVIE_RE.findall(page):
            m = re.match(r"^(.*?)\s*\((\d{4})\)\s*$", html.unescape(label).strip())
            name, year = (m.group(1), int(m.group(2))) if m else (label, None)
            exact = self._norm(name) == want
            if q.year and year and year != q.year:
                continue
            found.append((0 if exact else 1, path))
        return [p for _, p in sorted(found)][:2]

    def search(self, q: Query) -> list[Result]:
        if q.is_episode or not q.title:
            return []
        out = []
        for path in self._movies(q):
            page = self.http.get_text(f"{self.base}/{path}")
            for m in self.SUB_RE.finditer(page):
                lang = self.FLAG_LANG.get(m.group(1).lower(), m.group(1).lower())
                if lang not in q.languages and not q.any_lang:
                    continue
                text = html.unescape(m.group(3)).strip()
                rel = re.search(r"\(([^()]+)\)\s*$", text)
                votes = self.VOTES_RE.search(page[m.end(): m.end() + 400])
                good = int(votes.group(2)) if votes else 0
                out.append(Result(self.name, lang, rel.group(1) if rel else text, {"id": int(m.group(2))}, good))
        return out

    def download(self, ref: dict) -> bytes:
        sid = ref.get("id")
        if not isinstance(sid, int):
            raise SubHubError("Invalid moviesubtitles.org subtitle id")
        return self.http.request(f"{self.base}/download-{sid}.html")


def dig(obj, path: str):
    """Follow a dot path (a.b.0.c) in parsed JSON. Return None if missing."""
    if not path:
        return obj
    for part in path.split("."):
        if isinstance(obj, dict):
            obj = obj.get(part)
        elif isinstance(obj, list) and part.isdigit() and int(part) < len(obj):
            obj = obj[int(part)]
        else:
            return None
    return obj


class Generic(Source):
    """A site that the user defines with a URL template and a link rule."""
    type_ = "generic"
    max_langs = 3

    def __init__(self, http: Http, svc: dict | None = None) -> None:
        super().__init__(http, svc)
        g = dict(subhub_config.GENERIC_DEFAULTS)
        g.update(self.svc.get("generic") or {})
        self.g = g
        self.needs_imdb = "{imdb}" in g["search_url"] and "{title}" not in g["search_url"]

    def available(self):
        errors = subhub_config.validate_generic(self.g)
        if errors:
            return False, errors[0] + " (open Settings)"
        return True, ""

    def _auth(self) -> dict:
        headers = {}
        if self.g["key_location"] == "header":
            key = self.secret("api_key")
            if key:
                headers[self.g["header_name"]] = self.g["header_value"].replace("{api_key}", key)
        if self.g.get("basic_auth") and self.username:
            raw = f"{self.username}:{self.secret('password')}".encode("utf-8")
            headers["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
        return headers

    def _url(self, q: Query, lang: str) -> str:
        values = {"title": q.title, "year": q.year or "", "season": q.season or "",
                  "episode": q.episode or "", "imdb": q.imdb, "lang": lang,
                  "username": self.username, "api_key": ""}
        if self.g["key_location"] == "query":
            # SECURITY: the user chose to put the key in the URL. HTTPS only, never logged.
            values["api_key"] = self.secret("api_key")
        return re.sub(r"\{(\w+)\}",
                      lambda m: urllib.parse.quote(str(values.get(m.group(1), "")), safe=""),
                      self.g["search_url"])

    def search(self, q: Query) -> list[Result]:
        fixed = self.g.get("fixed_lang") or ""
        if fixed and fixed not in q.languages:
            return []
        if "{lang}" in self.g["search_url"] and not fixed:
            langs = q.languages[: self.max_langs]
        else:
            langs = [fixed or (q.languages[0] if q.languages else "en")]
        results: list[Result] = []
        for lang in langs:
            url = self._url(q, lang)
            if self.g["format"] == "json":
                results += self._from_json(self.http.get_json(url, headers=self._auth()), url, lang)
            else:
                results += self._from_html(self.http.get_text(url, headers=self._auth()), url, lang)
        return results

    def _make(self, link: str, page_url: str, release: str, lang: str) -> Result | None:
        full = urllib.parse.urljoin(page_url, html.unescape(link.strip()))
        if not full.lower().startswith("https://"):
            return None
        lang = lang.lower()[:5]
        if not LANG_RE.match(lang):
            return None
        name = release or urllib.parse.unquote(full.rsplit("/", 1)[-1].split("?")[0])
        return Result(self.name, lang, name[:200], {"url": full})

    def _from_json(self, data, url: str, lang: str) -> list[Result]:
        items = dig(data, self.g["items_path"])
        if not isinstance(items, list):
            raise SubHubError(f"{self.label}: '{self.g['items_path'] or '(root)'}' is not a list")
        out = []
        for item in items[:MAX_RESULTS]:
            link = dig(item, self.g["link_field"])
            if not isinstance(link, str) or not link:
                continue
            release = dig(item, self.g["release_field"]) if self.g["release_field"] else ""
            item_lang = dig(item, self.g["lang_field"]) if self.g["lang_field"] else ""
            r = self._make(link, url, str(release or ""), str(item_lang or lang)[:2] or lang)
            if r:
                out.append(r)
        return out

    def _from_html(self, page: str, url: str, lang: str) -> list[Result]:
        rx = re.compile(self.g["link_regex"], re.I)
        out = []
        for m in list(rx.finditer(page))[:MAX_RESULTS]:
            r = self._make(m.group(1) if rx.groups else m.group(0), url, "", lang)
            if r:
                out.append(r)
        return out

    def download(self, ref: dict) -> bytes:
        url = str(ref.get("url") or "")
        if not url.lower().startswith("https://"):
            raise SubHubError("Invalid download link")
        return self.http.request(url, headers=self._auth())


TYPE_CLASSES = {c.type_: c for c in (OpenSubtitles, SubDL, Wizdom, Ktuvit, SubtitleCat,
                                       Podnapisi, YifySubtitles, MovieSubtitlesOrg, Generic)}


def load_config() -> dict:
    try:
        cfg, _ = subhub_config.load()
    except subhub_config.ConfigError as e:
        raise SubHubError(str(e)) from None
    return cfg


def build_sources(http: Http, cfg: dict | None = None, ids: list[str] | None = None) -> dict[str, Source]:
    """Create the enabled subtitle services in priority order."""
    cfg = load_config() if cfg is None else cfg
    sources: dict[str, Source] = {}
    for svc in cfg.get("services", []):
        cls = TYPE_CLASSES.get(svc.get("type"))
        if cls is None or not svc.get("enabled", True):
            continue
        if ids and svc.get("id") not in ids:
            continue
        try:
            sources[str(svc["id"])] = cls(http, svc)
        except SubHubError:
            continue  # invalid URL: Settings shows the problem
    return sources


# --------------------------------------------------------------------------
# Search
# --------------------------------------------------------------------------

def resolve_imdb(q: Query, sources: dict[str, Source]) -> tuple[str, list[str]]:
    """Find the IMDb id from the title with the first source that can."""
    warnings = []
    if q.imdb or not q.title:
        return q.imdb, warnings
    finders = [s for s in sources.values() if s.type_ in ("opensubtitles", "subdl")]
    finders.sort(key=lambda s: s.type_ != "opensubtitles")
    for src in finders:
        name = src.label
        if not src.available()[0]:
            continue
        try:
            imdb = src.find_imdb(q)  # type: ignore[attr-defined]
            if IMDB_RE.match(imdb or ""):
                return imdb, warnings
        except SubHubError as e:
            warnings.append(f"{name}: IMDb lookup failed ({e})")
    return "", warnings


def search_all(q: Query, sources: dict[str, Source], video_name: str = "",
               memory: dict | None = None) -> tuple[list[Result], list[tuple[str, str]]]:
    warnings: list[tuple[str, str]] = []
    active = {}
    for name, src in sources.items():
        try:
            ok, why = src.available()
        except SubHubError as e:
            ok, why = False, str(e)
        if ok:
            active[name] = src
        else:
            warnings.append((src.label, f"skipped: {why}"))
    imdb, imdb_warn = resolve_imdb(q, active)
    warnings += [("imdb", w) for w in imdb_warn]
    if imdb and not q.imdb:
        q.imdb = imdb
    results: list[Result] = []

    def run(item):
        name, src = item
        if src.needs_imdb and not q.imdb:
            return name, [], "skipped: no IMDb id (type it in the IMDb field)"
        try:
            return name, src.search(q), ""
        except SubHubError as e:
            return name, [], str(e)
        except Exception as e:  # noqa: BLE001 - one bad source must not stop the rest
            return name, [], f"unexpected error ({type(e).__name__})"

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(active) or 1) as pool:
        for name, found, err in pool.map(run, active.items()):
            results.extend(found)
            if err:
                warnings.append((active[name].label, err))

    # Nothing in the wanted languages: search again in any language. Such a
    # subtitle can be translated (the list marks it "translate").
    if not q.any_lang and not any(r.lang in q.languages for r in results):
        q_any = dataclasses.replace(q, any_lang=True)
        second = {n: s for n, s in active.items()
                  if s.type_ in ("opensubtitles", "subdl", "yify", "moviesubtitles")}

        def run_any(item):
            name, src = item
            if src.needs_imdb and not q_any.imdb:
                return []
            try:
                return src.search(q_any)
            except Exception:  # noqa: BLE001 - the first pass already reported errors
                return []
        if second:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(second)) as pool:
                for found in pool.map(run_any, second.items()):
                    results.extend(found)

    # Name searches can bring other titles: keep a result only when its name
    # (or the title the site gives) has every main word of the title.
    if q.title:
        results = [r for r in results
                   if r.exact or not r.by_name or title_matches(q.title, r.release, r.context)]

    order = {lang: i for i, lang in enumerate(q.languages)}
    order.setdefault("en", len(order))      # English first among the others: easy to translate
    priority = {name: i for i, name in enumerate(sources)}  # order in Settings
    types = {name: src.type_ for name, src in sources.items()}
    # Feature 4: the release group and source that worked for this series before.
    entry = (memory or {}).get(series_key(q.title)) if q.is_episode else None
    for r in results:
        r.hi = r.hi or is_hi(r.release)
        r.score = match_score(r.release, video_name or q.title)
        r.pct = match_percent(r, q.languages, bool(video_name), types.get(r.source, ""))
        if entry and r.pct < 100:
            r.pct = min(99, r.pct + memory_bonus(r, entry))
    results.sort(key=lambda r: (-r.pct, order.get(r.lang, 99), priority.get(r.source, 99), -r.downloads))
    seen, unique = set(), []
    for r in results:
        key = (r.source, json.dumps(r.ref, sort_keys=True))
        if key not in seen:
            seen.add(key)
            unique.append(r)
    return unique[:MAX_RESULTS], warnings


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------

def detect_ext(data: bytes) -> str:
    head = data[:200].lstrip(b"\xef\xbb\xbf").lstrip()
    if head.startswith(b"[Script Info]"):
        return ".ass"
    if head.startswith(b"WEBVTT"):
        return ".vtt"
    if head.startswith(b"{") and b"}{" in head[:40]:
        return ".sub"
    return ".srt"


def extract_subtitle(raw: bytes, q: Query | None = None) -> tuple[bytes, str]:
    """Return (subtitle bytes, extension) from a zip or a plain file."""
    if raw[:2] == b"PK":
        try:
            zf = zipfile.ZipFile(io.BytesIO(raw))
        except zipfile.BadZipFile:
            raise SubHubError("The downloaded archive is damaged") from None
        members = [m for m in zf.infolist() if not m.is_dir()]
        if len(members) > MAX_ZIP_MEMBERS:
            raise SubHubError("The archive has too many files")
        subs = [m for m in members if m.filename.lower().endswith(SUB_EXTS)]
        if not subs:
            raise SubHubError("The archive does not contain a subtitle file")
        tag = episode_tag(q).lower() if q else ""
        if tag:
            match = [m for m in subs if tag in m.filename.lower().replace(".", "")]
            subs = match or subs
        subs.sort(key=lambda m: SUB_EXTS.index(os.path.splitext(m.filename.lower())[1]))
        member = subs[0]
        # SECURITY: check the declared and the real size (zip bomb protection).
        if member.file_size > MAX_SUB_FILE:
            raise SubHubError("The subtitle file in the archive is too large")
        with zf.open(member) as f:
            data = f.read(MAX_SUB_FILE + 1)
        if len(data) > MAX_SUB_FILE:
            raise SubHubError("The subtitle file in the archive is too large")
        return data, os.path.splitext(member.filename.lower())[1]
    if b"\x00" in raw[:2000] and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise SubHubError("The downloaded file is not a text subtitle")
    return raw, detect_ext(raw)


def decode_text(data: bytes, lang: str) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    legacy = {"he": "cp1255", "ar": "cp1256", "ru": "cp1251", "uk": "cp1251",
              "pl": "cp1250", "hu": "cp1250", "ro": "cp1250", "tr": "cp1254"}
    for enc in (legacy.get(lang), "cp1252"):
        if enc:
            try:
                return data.decode(enc)
            except UnicodeDecodeError:
                continue
    return data.decode("latin-1")


_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_name(name: str, max_len: int = 150) -> str:
    name = _BAD_CHARS.sub("_", name).strip(" .")
    if name.upper().split(".")[0] in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(10)),
                                      *(f"LPT{i}" for i in range(10))}:
        name = "_" + name
    return (name or "subtitle")[:max_len]


def uri_to_path(uri: str) -> Path | None:
    """Convert a VLC file:// URI to a local path. Return None for streams."""
    if not uri.lower().startswith("file:"):
        return None
    parsed = urllib.parse.urlparse(uri)
    path = urllib.request.url2pathname(parsed.path)
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        path = f"\\\\{parsed.netloc}{path}"   # UNC share on Windows
    return Path(path)


def old_subtitles(folder: Path, stem: str, keep: Path) -> list[Path]:
    """Subtitle files for this video that SubHub replaces.

    Matches <stem>.srt and the older SubHub names <stem>.<lang>[.<n>].srt
    (also .ass/.ssa/.vtt/.sub). Other files are never touched.
    """
    pattern = re.compile(re.escape(stem) + r"(\.[a-z]{2}(-[a-z0-9]{2,4})?)?(\.\d{1,2})?"
                         r"\.(srt|ass|ssa|vtt|sub)$", re.I)
    out = []
    try:
        for entry in folder.iterdir():
            if entry.is_file() and pattern.fullmatch(entry.name) and entry.resolve() != keep:
                out.append(entry)
    except OSError:
        pass
    return out


MAX_BACKUPS = 10           # per video


def backup_key(folder: Path, stem: str) -> str:
    """One backup folder per video (folder + name), without path text in the name."""
    return hashlib.sha256(f"{folder}\n{stem}".lower().encode("utf-8")).hexdigest()[:16]


def backup_file(src: Path, backup_dir: Path, key: str, move: bool) -> Path | None:
    """Keep a copy of a subtitle before SubHub replaces it. Never raises."""
    try:
        folder = backup_dir / key
        folder.mkdir(parents=True, exist_ok=True)
        # Name = time in ns, always larger than the last one (the Windows clock can
        # give the same value twice), so sorting by name gives the order.
        last = max((int(f.name.split("_", 1)[0]) for f in folder.iterdir()
                    if f.name.split("_", 1)[0].isdigit()), default=0)
        dest = folder / f"{max(time.time_ns(), last + 1):020d}_{safe_name(src.name)}"
        dest.write_bytes(src.read_bytes())
        if move:
            try:
                src.unlink()
            except OSError:
                pass  # in use by VLC: the copy is safe, the file goes next time
        old = sorted(folder.iterdir())
        for extra in old[:-MAX_BACKUPS]:
            extra.unlink()
        return dest
    except OSError:
        return None


def latest_backup(backup_dir: Path, key: str) -> Path | None:
    folder = backup_dir / key
    try:
        files = sorted(f for f in folder.iterdir() if f.is_file())
    except OSError:
        return None
    return files[-1] if files else None


def output_targets(media_uri: str, fallback_dir: Path, release: str) -> list[tuple[Path, str]]:
    video = uri_to_path(media_uri) if media_uri else None
    targets = []
    if video is not None and video.parent.is_dir():
        targets.append((video.parent, safe_name(video.stem)))
    targets.append((fallback_dir, safe_name(video.stem if video else release)))
    return targets


def write_output(text: str | bytes, media_uri: str, fallback_dir: Path, ext: str, release: str,
                 backup_dir: Path | None = None) -> Path:
    """Save the subtitle as <video name><ext> next to the video.

    VLC loads a subtitle with the same name as the video automatically. The
    subtitles that it replaces (also a file the user put there) go to
    data/backup/<video key>/, so "Previous subtitle" can bring them back.
    """
    if ext not in SUB_EXTS:
        ext = ".srt"
    backup_dir = backup_dir or fallback_dir.parent / "backup"
    fallback_dir.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        payload = text
    else:
        payload = text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8-sig")
    for folder, stem in output_targets(media_uri, fallback_dir, release):
        folder = folder.resolve()
        target = (folder / f"{stem}{ext}").resolve()
        # SECURITY: the file must stay inside the chosen folder.
        if target.parent != folder:
            raise SubHubError("Invalid output path")
        key = backup_key(folder, stem)
        try:
            if target.is_file() and target.read_bytes() != payload:
                backup_file(target, backup_dir, key, move=False)
            # Overwrite in place ("wb"), not replace: VLC may hold the old file
            # open, and Windows allows writing to it but not deleting it.
            with open(target, "wb") as f:
                f.write(payload)
        except OSError:
            continue  # folder not writable: try the fallback folder
        for old in old_subtitles(folder, stem, target):
            backup_file(old, backup_dir, key, move=True)
        return target
    raise SubHubError("Could not save the subtitle file")


def action_undo(req: dict, http: Http, work_dir: Path) -> None:
    """Bring back the subtitle that SubHub replaced last (feature 8).

    The current subtitle goes to the backup, so a second click brings it back.
    """
    media_uri = str(req.get("media_uri") or "")
    if not media_uri:
        raise SubHubError("Open the video first")
    backup_dir = work_dir / "backup"
    for folder, stem in output_targets(media_uri, work_dir / "subs", "subtitle"):
        folder = folder.resolve()
        last = latest_backup(backup_dir, backup_key(folder, stem))
        if last is None:
            continue
        data = last.read_bytes()
        ext = Path(last.name.split("_", 1)[-1]).suffix.lower()
        last.unlink()
        out = write_output(data, media_uri, work_dir / "subs", ext, stem, backup_dir)
        emit("OK", out, "previous subtitle restored")
        return
    raise SubHubError("There is no previous subtitle for this video")


# --------------------------------------------------------------------------
# Translation
# --------------------------------------------------------------------------

@dataclass
class Cue:
    index: str
    timing: str
    lines: list[str]


def parse_srt(text: str) -> list[Cue]:
    cues = []
    blocks = re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n").strip())
    for block in blocks:
        lines = block.split("\n")
        t = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if t is None:
            continue
        index = lines[t - 1].strip() if t > 0 else str(len(cues) + 1)
        cues.append(Cue(index, lines[t].strip(), [l for l in lines[t + 1:]]))
    return cues


def compose_srt(cues: list[Cue]) -> str:
    out = []
    for i, c in enumerate(cues, 1):
        out.append(f"{i}\n{c.timing}\n" + "\n".join(c.lines))
    return "\n\n".join(out) + "\n"


# Languages where "you" and verbs change with the gender of the speaker or listener.
GENDERED_LANGS = {"he", "ar", "fr", "es", "it", "pt", "ru", "uk", "pl", "cs", "ro"}


class AnthropicTranslator:
    """Translate subtitle lines with the Claude API (Anthropic)."""
    url = "https://api.anthropic.com/v1/messages"
    supports_context = True     # translate() takes context lines and the cast (feature 9)

    def __init__(self, http: Http, svc: dict | None = None) -> None:
        self.http = http
        if svc is None:
            svc = next((s for s in load_config().get("services", [])
                        if s.get("type") == "anthropic" and s.get("enabled", True)), None)
        if svc is None:
            svc = subhub_config.new_service("anthropic")
        try:
            self.key = subhub_config.get_secret(svc, "api_key")
        except subhub_config.ConfigError as e:
            raise SubHubError(str(e)) from None
        remember_secret(self.key)
        self.model = str(svc.get("model") or "") or env("SUBHUB_TRANSLATE_MODEL") or DEFAULT_MODEL
        url = str(svc.get("url") or self.url)
        if not url.lower().startswith("https://"):
            raise SubHubError("The translation URL must start with https://")
        self.url = url
        if not self.key:
            raise SubHubError("The Claude API key is not set. Open Settings to add it.")

    def _ask(self, system: str, user: str, max_tokens: int = 8000) -> str:
        body = {"model": self.model, "max_tokens": max_tokens, "system": system,
                "messages": [{"role": "user", "content": user}]}
        headers = {"x-api-key": self.key, "anthropic-version": "2023-06-01",
                   "Accept": "application/json"}
        data = self.http.get_json(self.url, method="POST", headers=headers, json_body=body,
                                  timeout=TRANSLATE_TIMEOUT)
        return "".join(part.get("text", "") for part in data.get("content") or []
                       if isinstance(part, dict))

    def make_glossary(self, texts: list[str], target: str) -> dict[str, str]:
        """Ask once for the names in the subtitle and one fixed translation for each."""
        lang = LANG_NAMES.get(target, target)
        sample = "\n".join(texts)[:20000]
        system = (f"List the proper names (people, places, organizations, nicknames) in these "
                  f"subtitles and give ONE {lang} spelling for each, to use everywhere. "
                  "Return only a JSON object: {\"Name\": \"translation\"}. At most 80 names.")
        text = self._ask(system, sample, max_tokens=3000)
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return {}
        try:
            data = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return {}
        return {str(k)[:60]: str(v)[:60] for k, v in data.items()
                if isinstance(k, str) and isinstance(v, str)} if isinstance(data, dict) else {}

    def make_cast(self, texts: list[str]) -> dict[str, str]:
        """Feature 9: the main characters and their gender ("m" / "f"), asked once."""
        sample = "\n".join(texts)[:20000]
        system = ("From these subtitles, list the main characters and their gender. "
                  "Return only a JSON object: {\"Name\": \"m\" or \"f\"}. At most 20 names. "
                  "Leave out a name when the gender is not clear.")
        text = self._ask(system, sample, max_tokens=800)
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return {}
        try:
            data = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k)[:40]: v for k, v in list(data.items())[:20] if v in ("m", "f")}

    def translate(self, texts: list[str], target: str, glossary: dict | None = None,
                  context: list[str] | None = None, cast: dict | None = None) -> list[str]:
        lang = LANG_NAMES.get(target, target)
        system = (f"You translate movie and TV subtitles into {lang}. "
                  "Translate each item of the JSON array. Keep the meaning and the tone. "
                  "Keep each item short enough for a subtitle. Keep line breaks (\\n) and "
                  "HTML tags such as <i> unchanged. Do not merge or split items. "
                  f"Return only a JSON array of exactly {len(texts)} strings, in the same order.")
        if glossary:
            names = "; ".join(f"{k} = {v}" for k, v in list(glossary.items())[:80])
            system += f" Always write these names exactly like this: {names}."
        if target in GENDERED_LANGS:
            system += (" Choose masculine or feminine forms (for example 'you' and verbs) from who "
                       "speaks and who is spoken to. Use the earlier lines to decide. Keep the same "
                       "form for the same person.")
            if cast:
                people = ", ".join(f"{k} ({'female' if v == 'f' else 'male'})" for k, v in cast.items())
                system += f" Characters: {people}."
        if context:
            system += (" The input is a JSON object. 'before' has the lines just before, only to "
                       "understand who speaks: do not translate or return them. Translate 'items'.")
            user = json.dumps({"before": context, "items": texts}, ensure_ascii=False)
        else:
            user = json.dumps(texts, ensure_ascii=False)
        text = self._ask(system, user)
        start, end = text.find("["), text.rfind("]")
        if start < 0 or end <= start:
            raise SubHubError("The translation answer has no JSON array")
        try:
            items = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            raise SubHubError("The translation answer is not valid JSON") from None
        if not isinstance(items, list) or len(items) != len(texts) \
                or not all(isinstance(i, str) for i in items):
            raise SubHubError("The translation answer has the wrong number of lines")
        return items


def translate_srt(text: str, target: str, translator, batch_size: int = 60,
                  workers: int = 4, progress=None, glossary: dict | None = None,
                  resume: dict | None = None, save=None, cast: dict | None = None,
                  context_lines: int = 3, start_at: float = 0.0, window: float = 300.0,
                  on_window=None) -> tuple[str, int]:
    """Translate an SRT text. Return (new text, number of failed cues).

    resume: {cue index (str): translated lines} from a run that stopped (feature 10).
    Only the other cues are sent. save(done) is called after each batch.
    Each batch also gets the original lines just before it (feature 9).
    """
    cues = parse_srt(text)
    if not cues:
        raise SubHubError("The subtitle file has no SRT cues")
    originals = ["\n".join(c.lines) for c in cues]
    done: dict[str, list[str]] = {}
    for k, v in (resume or {}).items():
        if str(k).isdigit() and int(k) < len(cues) and isinstance(v, list) and all(isinstance(x, str) for x in v):
            done[str(k)] = v
    # Grocery item 8: start where the user watches. Cues from start_at (a little
    # before) go first, then the rest of the film, then the part already seen.
    starts = [_ts(c.timing.split("-->")[0]) or 0.0 for c in cues]
    begin = max(0.0, start_at - 30)
    first = next((i for i, t in enumerate(starts) if t >= begin), len(cues))
    order = list(range(first, len(cues))) + list(range(0, first))
    todo = [i for i in order if str(i) not in done]
    batches = [todo[i:i + batch_size] for i in range(0, len(todo), batch_size)]
    in_window = {i for i, t in enumerate(starts) if begin <= t <= start_at + window}
    window_sent = False
    failed = 0
    count = len(done)

    kw = {"glossary": glossary} if glossary else {}
    with_context = getattr(translator, "supports_context", False)
    if with_context and cast:
        kw["cast"] = cast

    def call(texts: list[str], first: int):
        extra = dict(kw)
        if with_context and first > 0:
            extra["context"] = originals[max(0, first - context_lines):first]
        return translator.translate(texts, target, **extra)

    def work(idx: list[int]) -> tuple[list[int], list[str] | None]:
        texts = [originals[i] for i in idx]
        try:
            return idx, call(texts, idx[0])
        except SubHubError:
            if len(idx) == 1:
                return idx, None
            half = len(idx) // 2  # retry once with smaller batches
            try:
                a = call(texts[:half], idx[0])
                b = call(texts[half:], idx[half])
                return idx, a + b
            except SubHubError:
                return idx, None

    if progress and count:
        progress(count, len(cues))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for idx, out in pool.map(work, batches):
            if out is None:
                failed += len(idx)
            else:
                for i, t in zip(idx, out):
                    done[str(i)] = t.replace("\r", "").split("\n")
                if save:
                    save(done)
                if on_window and not window_sent and in_window and all(str(i) in done for i in in_window) \
                        and len(done) < len(cues):
                    window_sent = True
                    early = [Cue(c.index, c.timing, list(c.lines)) for c in cues]
                    for k, lines in done.items():
                        early[int(k)].lines = lines
                    on_window(compose_srt(early))
            count += len(idx)
            if progress:
                progress(count, len(cues))
    for k, lines in done.items():
        cues[int(k)].lines = lines
    return compose_srt(cues), failed


DEFAULT_MODEL = "claude-haiku-5-5"
# USD per million tokens (input, output). Source: anthropic.com, November 2026.
# Unknown models get no price in the estimate.
MODEL_PRICES = {"claude-haiku-5-5": (0.10, 0.50), "claude-haiku-4-5": (1.00, 5.00)}
RTL_LANGS = {"he", "ar", "fa", "ur", "yi"}
RLM = "\u200f"


def rtl_fix(text: str) -> str:
    """Add a right-to-left mark at both ends of each line.

    VLC then shows punctuation and numbers on the correct side in Hebrew.
    """
    cues = parse_srt(text)
    for c in cues:
        c.lines = [l if not l.strip() or l.startswith(RLM) else f"{RLM}{l}{RLM}" for l in c.lines]
    return compose_srt(cues)


def make_dual(original: str, translated: str) -> str:
    """Original lines on top, translation below, with the original timing."""
    a, b = parse_srt(original), parse_srt(translated)
    if len(a) != len(b):
        raise SubHubError("Cannot build dual subtitles: the line counts differ")
    for ca, cb in zip(a, b):
        ca.lines = [l for l in ca.lines if l.strip()] + [l for l in cb.lines if l.strip()]
    return compose_srt(a)


def cache_path(work_dir: Path, text: str, target: str, model: str) -> Path:
    key = hashlib.sha256(f"{model}\n{target}\n{text}".encode("utf-8")).hexdigest()[:32]
    return work_dir / "cache" / f"{key}.srt"


def load_glossary_file(work_dir: Path) -> dict[str, str]:
    """User glossary: data/glossary.txt, one 'Name = translation' per line."""
    path = work_dir / "glossary.txt"
    out: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                if k.strip() and v.strip():
                    out[k.strip()[:60]] = v.strip()[:60]
    return out


def estimate_cost(text: str, model: str) -> tuple[int, int, float | None]:
    """Return (cues, characters, estimated USD or None).

    Rough rule: 1 token per 3 characters of input; the output is about 1.5 times
    the input text tokens (Hebrew needs more tokens). Plus prompt overhead per batch
    and one glossary request.
    """
    cues = parse_srt(text)
    chars = sum(len("\n".join(c.lines)) for c in cues)
    # Text + prompt per batch + 3 context lines per batch + glossary and cast requests.
    tokens_in = chars / 3 * 1.05 + 500 * (len(cues) // 60 + 1) + 2 * min(chars, 20000) / 3
    tokens_out = chars / 3 * 1.5 + 1500
    price = MODEL_PRICES.get(model)
    usd = None if price is None else (tokens_in * price[0] + tokens_out * price[1]) / 1_000_000
    return len(cues), chars, usd


def translator_model() -> str:
    svc = next((s for s in load_config().get("services", [])
                if s.get("type") == "anthropic" and s.get("enabled", True)), None) or {}
    return str(svc.get("model") or "") or env("SUBHUB_TRANSLATE_MODEL") or DEFAULT_MODEL


# --------------------------------------------------------------------------
# Actions
# --------------------------------------------------------------------------

_TLS = threading.local()


def emit(*fields) -> None:
    clean = [re.sub(r"[\t\r\n]+", " ", str(f)) for f in fields]
    line = "\t".join(clean)
    out = getattr(_TLS, "out", None)
    if out is not None:
        out.append(line)        # the background helper collects the lines
    elif sys.stdout is not None:
        print(line, flush=True)


def build_query(req: dict) -> Query:
    title = str(req.get("title") or "").strip()[:200]
    imdb = str(req.get("imdb") or "").strip()
    if IMDB_RE.match(title):
        imdb, title = title, ""
    guess = parse_release_name(title) if title else Query()

    def num(key: str):
        v = str(req.get(key) or "").strip()
        return int(v) if v.isdigit() and 0 < int(v) < 10000 else None

    if imdb and not IMDB_RE.match(imdb):
        raise SubHubError("The IMDb id must look like tt1234567")
    langs = [l for l in (req.get("languages") or []) if isinstance(l, str) and LANG_RE.match(l)]
    q = Query(title=guess.title or title, year=num("year") or guess.year,
              season=num("season") or guess.season, episode=num("episode") or guess.episode,
              imdb=imdb, languages=langs or ["he", "en"])
    if not q.title and not q.imdb:
        raise SubHubError("Type a title or an IMDb id")
    video = uri_to_path(str(req.get("media_uri") or ""))
    if video is not None and video.is_file():
        q.moviehash = movie_hash(video)
    return q


def action_search(req: dict, http: Http, work_dir: Path | None = None) -> None:
    q = build_query(req)
    ids = req.get("sources") if isinstance(req.get("sources"), list) else None
    sources = build_sources(http, ids=ids)
    video = uri_to_path(str(req.get("media_uri") or ""))
    video_name = video.name if video is not None else ""
    results, warnings = search_all(q, sources, video_name, memory=load_memory(work_dir))
    info = video_info(video)
    embedded = []
    for t in (info.subs if info else []):
        emit("M", t.index + 1, t.lang or "?", t.codec, t.name, int(t.default), int(t.is_text))
        if t.is_text:
            label = f"track {t.index + 1}" + (f" {t.name}" if t.name else "")
            embedded.append(Result("embedded", t.lang if LANG_RE.match(t.lang or "") else "xx",
                                   label, {"track": t.index}))
    # Tracks in the video: a track in a wanted language goes first. Other tracks
    # are already in VLC (Subtitle > Sub Track), so list them (at the end, to
    # translate) only when no subtitle in a wanted language was found.
    order = {l: i for i, l in enumerate(q.languages)}
    order.setdefault("en", len(order))
    wanted = [r for r in embedded if r.lang in q.languages]
    others = sorted((r for r in embedded if r.lang not in q.languages), key=lambda r: order.get(r.lang, 99))
    if wanted or any(r.lang in q.languages for r in results):
        others = []
    for r in wanted + others:
        r.pct = match_percent(r, q.languages, True, "embedded")
    results = sorted(wanted, key=lambda r: order.get(r.lang, 99)) + results + others
    year = f"({q.year})" if q.year else ""
    emit("INFO", " ".join(x for x in (q.title, year, episode_tag(q), q.imdb) if x))
    counts: dict[str, int] = {}
    for r in results:
        counts[r.source] = counts.get(r.source, 0) + 1
    for name, src in sources.items():
        if name in counts:
            emit("C", src.label, counts[name])
    for name, msg in warnings:
        emit("W", name, msg)
    for r in results:
        label = sources[r.source].label if r.source in sources else (
            "In the video" if r.source == "embedded" else r.source)
        emit("R", r.token(), label, r.lang, r.release, r.downloads, r.date,
             int(r.hi), r.score, int(r.exact), r.pct)
    if video is not None and video.parent.is_dir():
        for ext in SUB_EXTS:
            existing = video.with_suffix(ext)
            if existing.is_file():
                emit("E", existing)   # a subtitle with the video name already exists
                break
    if not results:
        emit("ERR", "No subtitles found")


def _fetch_cache(work_dir: Path, tok: dict) -> Path:
    key = hashlib.sha256(json.dumps({"s": tok.get("s"), "r": tok.get("r")}, sort_keys=True)
                         .encode("utf-8")).hexdigest()[:24]
    return work_dir / "cache" / "preview" / f"{key}.json"


def fetch_subtitle(tok: dict, http: Http, media_uri: str, work_dir: Path,
                   sources: dict | None = None) -> tuple[str, str, Source | None, str]:
    """Get the subtitle text of one result: (text, ext, source, source type).

    A preview keeps the text for one day, so "Download + load" after a preview
    does not download again (and does not use OpenSubtitles quota twice).
    """
    cache = _fetch_cache(work_dir, tok)
    try:
        if cache.is_file() and time.time() - cache.stat().st_mtime < 86400:
            d = json.loads(cache.read_text(encoding="utf-8"))
            if isinstance(d.get("text"), str) and d.get("ext") in SUB_EXTS:
                return d["text"], d["ext"], None, str(d.get("type") or "")
    except (OSError, ValueError):
        pass
    video = uri_to_path(media_uri) if media_uri else None
    src = None
    if tok.get("s") == "embedded":
        if video is None or not video.is_file():
            raise SubHubError("The video file is not available")
        data, ext, src_type = extract_track(video, int(tok["r"].get("track", 0)), work_dir), ".srt", "embedded"
    else:
        sources = sources if sources is not None else build_sources(http)
        src = sources.get(str(tok.get("s")))
        if src is None:
            raise SubHubError("This service was removed or turned off in Settings. Search again.")
        q = build_query({"title": tok.get("n") or "x"})
        data, ext = extract_subtitle(src.download(tok["r"]), q)
        src_type = src.type_
    text = decode_text(data, tok["l"])
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"text": text, "ext": ext, "type": src_type}), encoding="utf-8")
    except OSError:
        pass
    return text, ext, src, src_type


# ------------------------------------------------------------ quality check

MOJIBAKE_RE = re.compile(r"Ã[\x80-\xbf]|×[\x80-\xbf\u0090-\u00bf]|Ø[\x80-\xbf]|Ã©|Ã¨|â€")
HEBREW_RE = re.compile(r"[\u05d0-\u05ea]")
LATIN_WORD_RE = re.compile(r"[A-Za-z]{3,}")
TAG_RE = re.compile(r"<[^>]{1,40}>|\{[^}]{0,80}\}")


def _ts(text: str) -> float | None:
    m = TIME_RE.search(text)
    if not m:
        return None
    h, mi, se, ms = (int(x) for x in m.groups())
    return h * 3600 + mi * 60 + se + ms / 1000


def _clock(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}"


def quality_check(text: str, ext: str, lang: str, duration: float | None = None,
                  src_type: str = "") -> tuple[int, list[str]]:
    """Check a subtitle before the user watches it (feature 6). Return (0-100, warnings).

    - Length: ends much earlier or later than the video (other version or frame rate).
    - Reading speed: many lines faster than 25 characters per second.
    - Machine translation / broken text: SubtitleCat, broken encoding, lines not
      in the expected language, many repeated lines.
    """
    warnings: list[str] = []
    if MOJIBAKE_RE.search(text[:20000]) and len(MOJIBAKE_RE.findall(text[:20000])) > 5:
        warnings.append("broken encoding")
    if ext != ".srt":
        return max(0, 100 - 25 * len(warnings)), warnings
    cues = parse_srt(text)
    if not cues:
        return 0, ["no subtitle lines"]
    texts = [TAG_RE.sub("", " ".join(c.lines)).strip() for c in cues]
    end = _ts(cues[-1].timing.split("-->")[-1])
    if duration and end:
        if end < duration * 0.85 - 60:
            warnings.append(f"ends at {_clock(end)}, the video is {_clock(duration)}")
        elif end > duration + 90:
            warnings.append(f"longer than the video ({_clock(end)} / {_clock(duration)})")
    fast = 0
    for c, t in zip(cues, texts):
        a, b = c.timing.split("-->")[0], c.timing.split("-->")[-1]
        sa, sb = _ts(a), _ts(b)
        if sa is not None and sb is not None and sb > sa and len(t) / (sb - sa) > 25:
            fast += 1
    if fast > len(cues) * 0.15:
        warnings.append(f"fast to read ({fast * 100 // len(cues)}% of lines)")
    if lang == "he":
        foreign = sum(1 for t in texts if t and not HEBREW_RE.search(t) and LATIN_WORD_RE.search(t))
        if foreign > len(cues) * 0.25:
            warnings.append(f"{foreign * 100 // len(cues)}% of lines are not in Hebrew")
    repeats = sum(1 for a, b in zip(texts, texts[1:]) if a and a == b)
    if repeats > len(cues) * 0.2:
        warnings.append("many repeated lines")
    if src_type == "subtitlecat":
        warnings.append("machine translation (SubtitleCat)")
    return max(0, 100 - 25 * len(warnings)), warnings


def preview_lines(text: str, ext: str, n: int = 3) -> list[str]:
    if ext == ".srt":
        items = [TAG_RE.sub("", " ".join(l.strip() for l in c.lines)).strip() for c in parse_srt(text)]
    else:   # .ass/.ssa: the text is after the 9th comma of a Dialogue line
        items = [TAG_RE.sub("", l.split(",", 9)[-1]).replace("\\N", " ").strip()
                 for l in text.splitlines() if l.startswith("Dialogue:")]
    return [t[:90] for t in items if t][:n]


def action_preview(req: dict, http: Http, work_dir: Path) -> None:
    """First lines + quality check before loading (features 14 and 6)."""
    tok = decode_token(str(req.get("token") or ""))
    media_uri = str(req.get("media_uri") or "")
    text, ext, _src, src_type = fetch_subtitle(tok, http, media_uri, work_dir)
    info = video_info(uri_to_path(media_uri) if media_uri else None)
    score, warnings = quality_check(text, ext, str(tok.get("l") or ""), info.duration if info else None, src_type)
    emit("PV", score, " | ".join(warnings), *preview_lines(text, ext))


# ----------------------------------------------------------- series memory

MAX_SERIES = 200


def series_key(title: str) -> str:
    return " ".join(title_words(title))


def load_memory(work_dir: Path | None) -> dict:
    if work_dir is None:
        return {}
    try:
        data = json.loads((work_dir / "series.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def remember_series(work_dir: Path, media_uri: str, tok: dict) -> None:
    """Feature 4: remember which release group and source worked for a series."""
    if tok.get("s") == "embedded":
        return
    video = uri_to_path(media_uri) if media_uri else None
    q = parse_release_name(video.name if video else str(tok.get("n") or ""))
    key = series_key(q.title)
    if not (q.is_episode and key):
        return
    memory = load_memory(work_dir)
    memory[key] = {"group": release_info(str(tok.get("n") or ""))["group"],
                   "source": str(tok.get("s") or ""), "t": int(time.time())}
    newest = sorted(memory.items(), key=lambda kv: kv[1].get("t", 0) if isinstance(kv[1], dict) else 0)
    memory = dict(newest[-MAX_SERIES:])
    try:
        write_atomic(work_dir / "series.json", json.dumps(memory, ensure_ascii=False))
    except OSError:
        pass


def memory_bonus(r: "Result", entry: dict | None) -> int:
    if not isinstance(entry, dict) or r.exact:
        return 0
    bonus = 0
    if entry.get("group") and release_info(r.release)["group"] == entry["group"]:
        bonus += 8
    if entry.get("source") and r.source == entry["source"]:
        bonus += 4
    return bonus


def download_result(tok: dict, http: Http, media_uri: str, work_dir: Path,
                    sources: dict | None = None) -> tuple[Path, str, Source | None]:
    """Download (or extract) one result and save it next to the video.

    Returns (path, note, source). The note says what SubHub fixed (frame rate)
    and what the quality check found.
    """
    video = uri_to_path(media_uri) if media_uri else None
    notes = []
    text, ext, src, src_type = fetch_subtitle(tok, http, media_uri, work_dir, sources)
    info = video_info(video)
    if ext == ".srt" and tok["r"].get("fps"):
        factor = fps_factor(tok["r"].get("fps"), info.fps if info else None)
        if factor:
            text = scale_srt(text, factor)
            notes.append(f"frame rate fixed ({tok['r']['fps']:g} -> {info.fps:g} fps)")
    score, warnings = quality_check(text, ext, str(tok.get("l") or ""), info.duration if info else None, src_type)
    if warnings:
        notes.append(f"quality {score}%: " + ", ".join(warnings))
    path = write_output(text, media_uri, work_dir / "subs", ext, str(tok.get("n") or "subtitle"))
    return path, "; ".join(notes), src


def action_download(req: dict, http: Http, work_dir: Path) -> None:
    tok = decode_token(str(req.get("token") or ""))
    path, note, src = download_result(tok, http, str(req.get("media_uri") or ""), work_dir)
    remember_series(work_dir, str(req.get("media_uri") or ""), tok)
    emit("OK", path, note)
    if isinstance(src, OpenSubtitles) and src.quota:
        emit("Q", src.label, src.quota[0], src.quota[1])


def action_batch(req: dict, http: Http, work_dir: Path) -> None:
    """Background job: subtitles for every video in the folder of the open video.

    A video is skipped when it already has a subtitle file with its name, or an
    embedded track in the first language. Only EXACT or BEST matches in the
    first language are downloaded: a wrong subtitle is worse than none.
    """
    name = "batch_status.txt"
    video = uri_to_path(str(req.get("media_uri") or ""))
    if video is None or not video.parent.is_dir():
        raise SubHubError("Open a local video first: SubHub uses its folder")
    langs = [l for l in (req.get("languages") or []) if isinstance(l, str) and LANG_RE.match(l)] or ["he", "en"]
    files = sorted(f for f in video.parent.iterdir() if f.is_file() and f.suffix.lower() in VIDEO_EXTS)
    files = files[:MAX_BATCH]
    sources = build_sources(http)
    loaded = skipped = missing = 0
    stopped = ""
    for i, f in enumerate(files):
        write_status(work_dir, "RUNNING", f"{i}/{len(files)}", name=name)
        if any(f.with_suffix(ext).is_file() for ext in SUB_EXTS):
            skipped += 1
            continue
        info = mkv_info(f)
        if info and any(t.lang == langs[0] for t in info.subs):
            skipped += 1
            continue
        q = build_query({"title": f.name, "languages": langs, "media_uri": f.as_uri()})
        results, _ = search_all(q, sources, f.name)
        best = next((r for r in results if r.lang == langs[0] and r.source != "embedded"
                     and (r.exact or r.score >= 50)), None)
        if best is None:
            missing += 1
            continue
        try:
            _, _, src = download_result({"s": best.source, "l": best.lang, "n": best.release, "r": best.ref},
                                        http, f.as_uri(), work_dir, sources)
            loaded += 1
            if isinstance(src, OpenSubtitles) and src.quota and src.quota[0] <= 0:
                stopped = "OpenSubtitles daily limit reached"
                break
        except SubHubError:
            missing += 1
        time.sleep(1)     # be polite to the sites
    summary = f"{loaded} loaded, {missing} without a good match, {skipped} already had subtitles"
    if stopped:
        summary += f" ({stopped})"
    write_status(work_dir, "DONE", str(video.parent), summary, name=name)
    emit("OK", summary)


def action_scale(req: dict, http: Http, work_dir: Path) -> None:
    """Manual frame-rate fix: multiply all times by from_fps / to_fps."""
    path = _sub_path(req)
    try:
        a, b = float(req.get("from_fps") or 0), float(req.get("to_fps") or 0)
    except ValueError:
        raise SubHubError("Invalid frame rate") from None
    if not (10 < a < 121 and 10 < b < 121):
        raise SubHubError("Invalid frame rate")
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    overwrite_text(path, scale_srt(text, a / b))
    emit("OK", path)


def write_status(work_dir: Path, *fields, name: str = "translate_status.txt") -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    tmp = work_dir / (name + ".tmp")
    tmp.write_text("\t".join(re.sub(r"[\t\r\n]+", " ", str(f)) for f in fields) + "\n", encoding="utf-8")
    os.replace(tmp, work_dir / name)


def _translate_source(req: dict) -> tuple[str, Path, str]:
    target = str(req.get("target") or "")
    if not LANG_RE.match(target):
        raise SubHubError("Invalid target language")
    src_path = Path(str(req.get("path") or ""))
    if src_path.suffix.lower() != ".srt" or not src_path.is_file():
        raise SubHubError("Translation needs a downloaded .srt file")
    if src_path.stat().st_size > MAX_SUB_FILE:
        raise SubHubError("The subtitle file is too large to translate")
    text = src_path.read_text(encoding="utf-8-sig", errors="replace").replace(RLM, "")
    return target, src_path, text


def action_estimate(req: dict, http: Http, work_dir: Path) -> None:
    """Fast, local: how big is the job and what does it cost (estimate)."""
    target, _src, text = _translate_source(req)
    model = translator_model()
    cues, chars, usd = estimate_cost(text, model)
    cached = cache_path(work_dir, text, target, model).is_file()
    emit("EST", cues, chars, "" if usd is None else f"{usd:.4f}", int(cached), model)


def action_translate(req: dict, http: Http, work_dir: Path) -> None:
    """Background job: translate a downloaded SRT and write a status file."""
    target, src_path, text = _translate_source(req)
    write_status(work_dir, "RUNNING", "0%")
    translator = AnthropicTranslator(http)
    cache = cache_path(work_dir, text, target, translator.model)
    failed = 0
    partial = cache.with_suffix(".partial.json")
    if cache.is_file():
        new_text = cache.read_text(encoding="utf-8")
    else:
        # Feature 10: a translation that stopped continues from where it stopped.
        state: dict = {}
        try:
            loaded = json.loads(partial.read_text(encoding="utf-8"))
            state = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            pass
        lines = ["\n".join(c.lines) for c in parse_srt(text)]
        glossary = state.get("glossary") if isinstance(state.get("glossary"), dict) else None
        if glossary is None:
            glossary = {}
            try:
                glossary = translator.make_glossary(lines, target)
            except SubHubError:
                pass  # translate without a glossary
        cast = state.get("cast") if isinstance(state.get("cast"), dict) else None
        if cast is None:
            cast = {}
            if target in GENDERED_LANGS and hasattr(translator, "make_cast"):
                try:
                    cast = translator.make_cast(lines)
                except SubHubError:
                    pass
        resume = state.get("done") if isinstance(state.get("done"), dict) else {}
        use_glossary = dict(glossary)
        use_glossary.update(load_glossary_file(work_dir))   # the user's names win
        prefix = "continued, " if resume else ""

        def save(done: dict) -> None:
            try:
                partial.parent.mkdir(parents=True, exist_ok=True)
                write_atomic(partial, json.dumps({"glossary": glossary, "cast": cast, "done": done},
                                                 ensure_ascii=False))
            except OSError:
                pass

        try:
            position = max(0.0, min(float(req.get("position") or 0), 86400.0))
        except (TypeError, ValueError):
            position = 0.0
        progress_note = {"early": ""}

        def on_window(early_text: str) -> None:
            # The next minutes are ready: VLC can show them while the rest runs.
            out_early = work_dir / "subs" / "translation_early.srt"
            try:
                out_early.parent.mkdir(parents=True, exist_ok=True)
                body = rtl_fix(early_text) if target in RTL_LANGS else early_text
                out_early.write_bytes(body.replace("\n", "\r\n").encode("utf-8-sig"))
                progress_note["early"] = str(out_early)
            except OSError:
                pass

        def progress(d: int, t: int) -> None:
            if progress_note["early"]:
                write_status(work_dir, "PARTIAL", progress_note["early"], f"{prefix}{d * 100 // t}%")
            else:
                write_status(work_dir, "RUNNING", f"{prefix}{d * 100 // t}%")

        new_text, failed = translate_srt(
            text, target, translator, glossary=use_glossary, resume=resume, save=save, cast=cast,
            start_at=position, on_window=on_window, progress=progress)
        if not failed:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(new_text, encoding="utf-8")
            try:
                partial.unlink()
            except OSError:
                pass
    if target in RTL_LANGS:
        new_text = rtl_fix(new_text)
    if str(req.get("dual") or "") == "1":
        new_text = make_dual(text, new_text)
    media_uri = str(req.get("media_uri") or "")
    video = uri_to_path(media_uri) if media_uri else None
    if video is None or video.parent.resolve() != src_path.resolve().parent:
        # The video changed or is a stream: keep the result next to the source file.
        stem = re.sub(r"\.[a-z]{2}(-[a-z0-9]{2,4})?(\.\d+)?$", "", src_path.stem)
        media_uri = src_path.resolve().with_name(stem + ".video").as_uri()
    # The translation replaces the original: one subtitle file per video.
    out = write_output(new_text, media_uri, work_dir / "subs", ".srt", src_path.stem)
    note = f"{failed} lines were not translated" if failed else ""
    write_status(work_dir, "DONE", out, note)
    emit("OK", out)


def test_service(svc: dict, http: Http | None = None) -> str:
    """Run a small live test for one service. Used by the Settings window."""
    http = http or Http()
    type_ = svc.get("type")
    if type_ == "anthropic":
        out = AnthropicTranslator(http, svc).translate(["Hello, how are you?"], "he")
        return f"OK. Test translation: {out[0]}"
    cls = TYPE_CLASSES.get(type_)
    if cls is None:
        raise SubHubError("Unknown service type")
    src = cls(http, svc)
    ok, why = src.available()
    if not ok:
        raise SubHubError(why)
    q = Query(title="Inception", year=2010, imdb="tt1375666", languages=["he", "en"])
    results = src.search(q)
    if not results:
        return "Connected, but no results for the test title (Inception, 2010)."
    return f"OK. {len(results)} results. First: [{results[0].lang}] {results[0].release[:80]}"


# ------------------------------------------------------------------ timing

TIME_RE = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})")


def shift_srt(text: str, ms: int) -> str:
    """Move every cue by ms milliseconds (negative = earlier). Times stop at 0."""
    def fix(m: re.Match) -> str:
        h, mi, se, mse = (int(x) for x in m.groups())
        t = max(0, ((h * 60 + mi) * 60 + se) * 1000 + mse + ms)
        return f"{t // 3600000:02d}:{t // 60000 % 60:02d}:{t // 1000 % 60:02d},{t % 1000:03d}"
    cues = parse_srt(text)
    for c in cues:
        c.timing = TIME_RE.sub(fix, c.timing)
    return compose_srt(cues)


def _sub_path(req: dict) -> Path:
    path = Path(str(req.get("path") or ""))
    if path.suffix.lower() != ".srt" or not path.is_file():
        raise SubHubError("This works only with a downloaded .srt subtitle")
    if path.stat().st_size > MAX_SUB_FILE:
        raise SubHubError("The subtitle file is too large")
    return path


def overwrite_text(path: Path, text: str) -> None:
    # Write in place: VLC may hold the file open (see write_output).
    payload = text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8-sig")
    with open(path, "wb") as f:
        f.write(payload)


def action_shift(req: dict, http: Http, work_dir: Path) -> None:
    path = _sub_path(req)
    try:
        ms = int(str(req.get("ms") or "0"))
    except ValueError:
        raise SubHubError("Invalid offset") from None
    if abs(ms) > 3_600_000:
        raise SubHubError("The offset is too large")
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    overwrite_text(path, shift_srt(text, ms))
    emit("OK", path)


def find_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    # VLC may run with an old PATH: also look where scoop and winget put ffmpeg.
    for candidate in (Path.home() / "scoop" / "shims" / "ffmpeg.exe",
                      Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe"):
        if candidate.is_file():
            return str(candidate)
    return ""


_SYNC_PY: list | None = None


def sync_python() -> list[str] | None:
    """The Python that runs ffsubsync.

    From source: this Python. SubHub.exe has no ffsubsync inside (numpy is large),
    so it uses an installed Python that has it: python_path.txt, then python / py.
    """
    global _SYNC_PY
    if not subhub_config.FROZEN:
        import importlib.util
        return [sys.executable] if importlib.util.find_spec("ffsubsync") else None
    if _SYNC_PY is not None:
        return _SYNC_PY or None
    candidates = []
    saved = SCRIPT_DIR / "python_path.txt"
    try:
        p = saved.read_text(encoding="utf-8").strip() if saved.is_file() else ""
        if p.lower().endswith("python.exe") and Path(p).is_file():
            candidates.append([p])
    except OSError:
        pass
    for name, extra in (("python", []), ("py", ["-3"])):
        found = shutil.which(name)
        if found:
            candidates.append([found] + extra)
    _SYNC_PY = []
    for cand in candidates:
        try:
            # SECURITY: argument list, no shell.
            r = subprocess.run(cand + ["-c", "import ffsubsync"], capture_output=True, timeout=60,
                               creationflags=_no_window())
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode == 0:
            _SYNC_PY = cand
            break
    return _SYNC_PY or None


def has_ffsubsync() -> bool:
    return sync_python() is not None


def action_sync(req: dict, http: Http, work_dir: Path) -> None:
    """Background job: align the subtitle to the audio with ffsubsync."""
    name = "sync_status.txt"
    sub = _sub_path(req)
    video = uri_to_path(str(req.get("media_uri") or ""))
    if video is None or not video.is_file():
        raise SubHubError("Sync needs a local video file")
    if not has_ffsubsync():
        raise SubHubError("Sync needs Python with ffsubsync: python -m pip install --user ffsubsync")
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise SubHubError("ffmpeg is not installed. Run: scoop install ffmpeg")
    write_status(work_dir, "RUNNING", "", name=name)
    out = work_dir / "sync_out.srt"
    env_vars = dict(os.environ)
    env_vars["PATH"] = str(Path(ffmpeg).parent) + os.pathsep + env_vars.get("PATH", "")
    flags = 0x08000000 if sys.platform == "win32" else 0      # CREATE_NO_WINDOW
    # Grocery item 9: a text subtitle inside the video is a better and faster
    # reference than the audio. Try it first, then the audio.
    ref = reference_track(video_info(video))
    attempts = ([("subtitle", ref)] if ref is not None else []) + [("audio", None)]
    used, last_err = None, ""
    for kind, track in attempts:
        if out.exists():
            out.unlink()
        # SECURITY: argument list, no shell. The paths come from VLC and our own folder.
        cmd = (sync_python() or [sys.executable]) + [
            "-c", "import sys; from ffsubsync.ffsubsync import main; sys.exit(main())",
            str(video), "-i", str(sub), "-o", str(out)]
        if track is not None:
            cmd += ["--reference-stream", f"0:s:{int(track.index)}"]
        write_status(work_dir, "RUNNING", kind, name=name)
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=900, env=env_vars,
                                  creationflags=flags)
        except subprocess.TimeoutExpired:
            last_err = "timeout"
            continue
        if proc.returncode == 0 and out.is_file():
            used = (kind, track)
            break
        last_err = proc.stderr.decode("utf-8", "replace")[-500:]
    if used is None:
        log_error(work_dir, RuntimeError(last_err))
        raise SubHubError("ffsubsync could not sync this subtitle (see subhub.log)")
    overwrite_text(sub, out.read_text(encoding="utf-8-sig", errors="replace"))
    out.unlink()
    kind, track = used
    note = (f"subtitle track {track.index + 1}" + (f" ({track.lang})" if track.lang else "")) \
        if kind == "subtitle" else "audio"
    write_status(work_dir, "DONE", sub, note, name=name)
    emit("OK", sub, note)


def reference_track(info: "VideoInfo | None") -> "SubTrack | None":
    """The best embedded text subtitle to sync against: English first, not forced.

    Any language works for timing, but forced tracks have only a few lines.
    """
    if not info:
        return None
    tracks = [t for t in info.subs if t.is_text and not t.forced]
    if not tracks:
        return None
    tracks.sort(key=lambda t: (t.lang != "en", "sdh" in t.name.lower(), not t.default))
    return tracks[0]


# ------------------------------------------------------------- update check

def parse_version(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3]) or (0,)


def action_update_check(req: dict, http: Http, work_dir: Path) -> None:
    """Once a day: is there a newer version in the install folder (your Git clone)?"""
    stamp = work_dir / "update_check.txt"
    today = time.strftime("%Y-%m-%d")
    if stamp.is_file() and not req.get("force"):
        day, _, latest = stamp.read_text(encoding="utf-8").strip().partition("\t")
        if day == today:
            if latest and parse_version(latest) > parse_version(VERSION):
                emit("UPD", latest, "")
            return
    latest, where = "", ""
    src_file = work_dir / "install_source.txt"
    if src_file.is_file():
        src = Path(src_file.read_text(encoding="utf-8-sig").strip())
        vfile = src / "VERSION"
        if vfile.is_file():
            latest, where = vfile.read_text(encoding="utf-8-sig").strip()[:20], str(src)
    url = str(load_config().get("update_url") or "")
    if url.lower().startswith("https://"):
        try:
            remote = http.request(url, limit=1000).decode("utf-8", "replace").strip()[:20]
            if parse_version(remote) > parse_version(latest or "0"):
                latest, where = remote, url
        except SubHubError:
            pass
    stamp.write_text(f"{today}\t{latest}\n", encoding="utf-8")
    if latest and parse_version(latest) > parse_version(VERSION):
        emit("UPD", latest, where)


def cleanup(work_dir: Path) -> None:
    """Remove old cache files and leftovers in the queue."""
    now = time.time()
    folders = [(work_dir / "cache", CACHE_DAYS * 86400), (work_dir / "queue", 86400),
               (work_dir / "cache" / "preview", 86400)]
    backup = work_dir / "backup"
    if backup.is_dir():
        folders += [(d, CACHE_DAYS * 86400) for d in backup.iterdir() if d.is_dir()]
    for folder, max_age in folders:
        if not folder.is_dir():
            continue
        for f in folder.iterdir():
            try:
                if f.is_file() and f.name != "stop" and now - f.stat().st_mtime > max_age:
                    f.unlink()
            except OSError:
                pass


ACTIONS = {"search": action_search, "preview": lambda r, h, w: action_preview(r, h, w),
           "download": action_download, "translate": action_translate,
           "estimate": action_estimate, "shift": action_shift, "sync": action_sync,
           "update_check": action_update_check, "scale": action_scale, "batch": action_batch,
           "undo": action_undo}


def run_request(req: dict, work_dir: Path) -> bool:
    """Run one request. The result goes out through emit(). Return True on success."""
    action = str(req.get("action") or "")
    try:
        func = ACTIONS.get(action)
        if func is None:
            raise SubHubError("Unknown action")
        func(req, Http(), work_dir)
        return True
    except SubHubError as e:
        log_error(work_dir, e)
        if action == "translate":
            write_status(work_dir, "ERROR", str(e))
        if action in ("sync", "batch"):
            write_status(work_dir, "ERROR", str(e), name=f"{action}_status.txt")
        emit("ERR", str(e))
    except Exception as e:  # noqa: BLE001
        # SECURITY: show a generic message. Details go to the local log only.
        log_error(work_dir, e)
        if action in ("translate", "sync", "batch"):
            write_status(work_dir, "ERROR", "Unexpected error. See subhub.log", name=f"{action}_status.txt")
        emit("ERR", "Unexpected error. See subhub.log in the SubHub data folder")
    return False


def read_request(path: Path) -> dict:
    req = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(req, dict):
        raise SubHubError("The request file is not valid")
    return req


def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _take_lock(path: Path):
    """Only one helper may run. Returns the open lock file, or None if taken."""
    try:
        f = open(path, "a+b")
    except OSError:
        return None
    try:
        if sys.platform == "win32":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def _drop_lock(f) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        f.close()
    except OSError:
        pass


def _respawn(script: Path) -> None:
    """Start the new version of the helper with no console window."""
    flags = (0x08000000 | 0x00000200) if sys.platform == "win32" else 0  # CREATE_NO_WINDOW | NEW_PROCESS_GROUP
    try:
        # SECURITY: argument list, no shell. sys.executable is pythonw.exe or SubHub.exe.
        args = [sys.executable] + ([] if subhub_config.FROZEN else [str(script)]) + ["--serve", "--resident"]
        subprocess.Popen(args,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         close_fds=True, creationflags=flags, cwd=str(script.parent))
    except OSError:
        pass


def serve(work_dir: Path, idle_seconds: int = 900, poll: float = 0.2, max_loops: int | None = None,
          resident: bool = False) -> None:
    """Background helper: take requests from data/queue, answer in <id>.out.

    Requests come as files, so there is no new process (and no console window)
    for each search or download. No network port is opened.
    Normal mode (started by VLC): stops after idle_seconds without requests.
    Resident mode (started hidden at Windows sign-in): does not stop when idle,
    and checks the queue less often when idle (1 s).
    Both modes stop when data/queue/stop exists. When subhub.py changes on disk,
    normal mode stops; resident mode starts the new version, then stops.
    """
    queue_dir = work_dir / "queue"
    queue_dir.mkdir(parents=True, exist_ok=True)
    lock = _take_lock(work_dir / "helper.lock")
    if lock is None:
        return                                  # another helper runs
    alive = work_dir / "helper.alive"
    stop = queue_dir / "stop"
    # A new version = this file changed (from source) or SubHub.exe changed.
    me = Path(sys.executable if subhub_config.FROZEN else __file__).resolve()
    start_mtime = me.stat().st_mtime
    last_work = time.time()
    loops = 0
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=4)
    cleanup(work_dir)

    def handle(job: Path) -> None:
        _TLS.out = []
        try:
            try:
                req = read_request(job)
            except (OSError, ValueError, SubHubError):
                emit("ERR", "The request file is not valid")
            else:
                run_request(req, Path(str(req.get("work_dir") or work_dir)))
                if req.get("action") in ("translate", "sync", "batch"):
                    return       # the result is in the status file
            write_atomic(job.with_suffix(".out"), "\n".join(_TLS.out) + "\n")
        finally:
            _TLS.out = None
            try:
                job.unlink()
            except OSError:
                pass

    changed = False
    last_beat = 0.0
    try:
        while True:
            loops += 1
            now = time.time()
            if now - last_beat >= 2:            # VLC treats the helper as dead after 10 s
                write_atomic(alive, f"{os.getpid()}\t{now:.0f}\n")
                last_beat = now
            for req in sorted(queue_dir.glob("*.json")):
                job = req.with_suffix(".work")
                try:
                    os.replace(req, job)       # claim the request
                except OSError:
                    continue
                last_work = time.time()
                pool.submit(handle, job)
            idle = time.time() - last_work
            if stop.exists() or (not resident and idle > idle_seconds):
                break
            try:
                if me.stat().st_mtime != start_mtime:
                    changed = True              # a new version was installed
                    break
            except OSError:
                pass
            if max_loops is not None and loops >= max_loops:
                break
            time.sleep(poll if (not resident or idle < 60) else max(poll, 1.0))
    finally:
        pool.shutdown(wait=True)
        for f in (alive, stop):
            try:
                f.unlink()
            except OSError:
                pass
        _drop_lock(lock)
    if resident and changed:
        _respawn(me)


def main(argv: list[str]) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass
    load_dotenv(SCRIPT_DIR / ".env")
    work_dir = SCRIPT_DIR / "data"
    if len(argv) in (2, 3) and argv[1] == "--serve" and argv[2:] in ([], ["--resident"]):
        serve(work_dir, resident=argv[2:] == ["--resident"])
        return 0
    if len(argv) != 3 or argv[1] != "--request":
        emit("ERR", "Usage: subhub.py --request <file.json> | --serve [--resident]")
        return 2
    req_path = Path(argv[2])
    try:
        req = read_request(req_path)
    except (OSError, ValueError, SubHubError):
        emit("ERR", "The request file is not valid")
        return 1
    try:
        req_path.unlink()  # the request is used once
    except OSError:
        pass
    if req.get("work_dir"):
        work_dir = Path(str(req["work_dir"]))
    return 0 if run_request(req, work_dir) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
