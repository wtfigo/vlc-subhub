"""Unit tests for subhub.py. Run: python -m unittest discover -s tests

All network calls are replaced by a fake HTTP client. Test data is invented.
"""
import base64
import io
import os
import json
import sys
import time
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "subhub"))
import subhub  # noqa: E402
import subhub_config  # noqa: E402
import subhub_backup  # noqa: E402


class FakeProtector:
    """Reversible fake for DPAPI (tests run on Linux)."""

    def protect(self, text):
        return "fake:" + text[::-1]

    def unprotect(self, value):
        return value[5:][::-1]


_TMP = tempfile.TemporaryDirectory()


def setUpModule():
    subhub_config.set_protector(FakeProtector())
    subhub_config.CONFIG_PATH = Path(_TMP.name) / "services.json"
    subhub_config.ENV_PATH = Path(_TMP.name) / ".env"


def cfg_with(*services):
    return {"version": 1, "services": list(services)}


class FakeHttp:
    """Return canned answers by URL prefix and record the calls."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def _find(self, url):
        self.calls.append(url)
        for prefix, value in self.routes.items():
            if url.startswith(prefix):
                if isinstance(value, Exception):
                    raise value
                return value
        raise subhub.SubHubError("HTTP error 404")

    def request(self, url, **kw):
        v = self._find(url)
        return v if isinstance(v, bytes) else json.dumps(v).encode()

    def get_json(self, url, **kw):
        v = self._find(url)
        return json.loads(v) if isinstance(v, bytes) else v

    def get_text(self, url, **kw):
        v = self._find(url)
        return v.decode() if isinstance(v, bytes) else v


SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello\n\n2\n00:00:03,000 --> 00:00:04,000\n<i>Two</i>\nlines\n"


def make_zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


class ParseTests(unittest.TestCase):
    def test_episode_name(self):
        q = subhub.parse_release_name("The.Example.Show.S01E04.1080p.WEB-DL.mkv")
        self.assertEqual((q.title, q.season, q.episode), ("The Example Show", 1, 4))

    def test_movie_with_year(self):
        q = subhub.parse_release_name("Some.Movie.2010.1080p.BluRay.x264.mp4")
        self.assertEqual((q.title, q.year, q.season), ("Some Movie", 2010, None))

    def test_imdb_in_title_field(self):
        q = subhub.build_query({"title": "tt1375666"})
        self.assertEqual((q.imdb, q.title), ("tt1375666", ""))

    def test_bad_imdb_rejected(self):
        with self.assertRaises(subhub.SubHubError):
            subhub.build_query({"title": "x", "imdb": "1; drop"})

    def test_bad_languages_dropped(self):
        q = subhub.build_query({"title": "x", "languages": ["he", "../etc", 5]})
        self.assertEqual(q.languages, ["he"])

    def test_token_roundtrip(self):
        r = subhub.Result("wizdom", "he", "Rel", {"id": 5})
        d = subhub.decode_token(r.token())
        self.assertEqual((d["s"], d["l"], d["r"]), ("wizdom", "he", {"id": 5}))

    def test_bad_token(self):
        with self.assertRaises(subhub.SubHubError):
            subhub.decode_token("not-base64!!")


class FileTests(unittest.TestCase):
    def test_zip_picks_srt_and_episode(self):
        raw = make_zip({"a.S01E01.srt": "one", "a.S01E02.srt": "two", "readme.txt": "x"})
        q = subhub.Query(title="a", season=1, episode=2)
        data, ext = subhub.extract_subtitle(raw, q)
        self.assertEqual((data, ext), (b"two", ".srt"))

    def test_zip_traversal_name_is_not_used_on_disk(self):
        raw = make_zip({"../../evil.srt": SRT})
        data, ext = subhub.extract_subtitle(raw)
        self.assertEqual(ext, ".srt")
        self.assertIn(b"Hello", data)

    def test_zip_without_subtitle(self):
        with self.assertRaises(subhub.SubHubError):
            subhub.extract_subtitle(make_zip({"x.exe": "MZ"}))

    def test_binary_rejected(self):
        with self.assertRaises(subhub.SubHubError):
            subhub.extract_subtitle(b"MZ\x00\x00\x00binary")

    def test_decode_hebrew_cp1255(self):
        raw = "שלום עולם".encode("cp1255")
        self.assertEqual(subhub.decode_text(raw, "he"), "שלום עולם")

    def test_safe_name(self):
        self.assertEqual(subhub.safe_name('a<b>:"c/d\\e|f?*'), "a_b___c_d_e_f__")
        self.assertEqual(subhub.safe_name("CON"), "_CON")

    def test_same_name_as_video_and_replace_old(self):
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "Movie.2010.mkv"
            video.write_bytes(b"")
            for old in ("Movie.2010.en.srt", "Movie.2010.he.1.srt", "Movie.2010.ass"):
                (Path(d) / old).write_text("old")
            (Path(d) / "Other.srt").write_text("keep")          # other video: not touched
            (Path(d) / "Movie.2010.notes.txt").write_text("keep")  # not a subtitle
            p1 = subhub.write_output(SRT, video.as_uri(), Path(d) / "fb", ".srt", "r")
            self.assertEqual(p1.name, "Movie.2010.srt")
            self.assertTrue(p1.read_bytes().startswith(b"\xef\xbb\xbf"))
            p2 = subhub.write_output(SRT.replace("Hello", "Second"), video.as_uri(), Path(d) / "fb", ".srt", "r")
            self.assertEqual(p1, p2)
            self.assertIn("Second", p2.read_text(encoding="utf-8-sig"))
            names = sorted(x.name for x in Path(d).iterdir() if x.is_file())
            self.assertEqual(names, ["Movie.2010.mkv", "Movie.2010.notes.txt", "Movie.2010.srt", "Other.srt"])

    def test_stream_goes_to_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            p = subhub.write_output(SRT, "https://example.com/v.mp4", Path(d), ".srt", "../../x")
            self.assertEqual(p.parent, Path(d).resolve())

    def test_bad_ext_becomes_srt(self):
        with tempfile.TemporaryDirectory() as d:
            p = subhub.write_output(SRT, "", Path(d), ".exe", "r")
            self.assertEqual(p.suffix, ".srt")


class SourceTests(unittest.TestCase):
    def setUp(self):
        subhub.os.environ.update({"OPENSUBTITLES_API_KEY": "test-key-os",
                                  "SUBDL_API_KEY": "test-key-subdl"})

    def test_opensubtitles_search(self):
        http = FakeHttp({"https://api.opensubtitles.com/api/v1/subtitles?": {"data": [
            {"attributes": {"language": "he", "release": "Rel.HE", "download_count": 7,
                            "files": [{"file_id": 11}]}},
            {"attributes": {"language": "en", "files": []}}]}})
        res = subhub.OpenSubtitles(http).search(subhub.Query(imdb="tt1375666", languages=["he", "en"]))
        self.assertEqual([(r.lang, r.ref) for r in res], [("he", {"file_id": 11})])
        self.assertIn("imdb_id=1375666", http.calls[0])
        self.assertIn("languages=en%2Che", http.calls[0])

    def test_subdl_search_filters_bad_urls(self):
        http = FakeHttp({"https://api.subdl.com/": {"status": True, "subtitles": [
            {"url": "/subtitle/1-2.zip", "language": "HE", "release_name": "R1"},
            {"url": "https://evil.example/x.zip", "language": "EN"}]}})
        res = subhub.SubDL(http).search(subhub.Query(title="X", languages=["he"]))
        self.assertEqual([(r.lang, r.ref["url"]) for r in res], [("he", "/subtitle/1-2.zip")])

    def test_wizdom_episode(self):
        http = FakeHttp({"https://wizdom.xyz/api/releases/tt0000001": {
            "subs": {"1": {"2": [{"id": 9, "version": "Show.S01E02"}]}}}})
        q = subhub.Query(imdb="tt0000001", season=1, episode=2, languages=["he"])
        res = subhub.Wizdom(http).search(q)
        self.assertEqual([(r.ref, r.release) for r in res], [({"id": 9}, "Show.S01E02")])

    def test_wizdom_skips_without_hebrew(self):
        self.assertEqual(subhub.Wizdom(FakeHttp({})).search(subhub.Query(imdb="tt0000001",
                                                                         languages=["en"])), [])

    def test_ktuvit_parse_list(self):
        # Structure copied from a real Ktuvit list (values changed).
        page = """<tr>
                <td class="ltr text-right">
                    <div style="float: right; width: 95%;">
                        The Show S02E02 1080p AMZN WEB-DL DDP5 1 H 264-RAWR<br />
                        <small class='text-danger'>x</small>
                    </div>
                    <div style="width: 5%; float: left;"><img src="/images/errorIcon.gif" /></div>
                </td>
                <td>srt</td>
                <td class="ltr">34.87 KB</td>
                <td>16/11/2026</td>
                <td>134</td>
                <td><a class="fa fa-sliders" data-subtitle-id="40A72948203BAB99"></a></td>
            </tr><tr><td>no id</td></tr>"""
        self.assertEqual(subhub.Ktuvit.parse_list(page), [
            {"id": "40A72948203BAB99", "release": "The Show S02E02 1080p AMZN WEB-DL DDP5 1 H 264-RAWR",
             "date": "2026-11-16", "downloads": 134}])

    def test_subtitlecat(self):
        search_html = ('<a href="https://www.subtitlecat.com/subs/1604/Movie.2010.html">x</a>'
                       '<a href="/subs/1700/Other.html">y</a>')
        page1 = ('<a href="/subs/1604/Movie.2010-en.srt">en</a>'
                 '<a href="https://www.subtitlecat.com/subs/1613/Movie.2010-iw.srt">he</a>')
        page2 = '<a href="/subs/1700/Other-fr.srt">fr</a>'
        http = FakeHttp({"https://www.subtitlecat.com/index.php?": search_html,
                         "https://www.subtitlecat.com/subs/1604/Movie.2010.html": page1,
                         "https://www.subtitlecat.com/subs/1700/Other.html": page2})
        res = subhub.SubtitleCat(http).search(subhub.Query(title="Movie", languages=["he"]))
        got = sorted((r.lang, r.ref["path"]) for r in res)
        self.assertEqual(got, [("fr", "/subs/1700/Other-fr.srt"),
                               ("he", "/subs/1613/Movie.2010-iw.srt")])

    def test_one_failing_source_does_not_stop_search(self):
        http = FakeHttp({
            "https://api.opensubtitles.com/api/v1/features?": {"data": [{"attributes": {"imdb_id": 1375666}}]},
            "https://api.opensubtitles.com/api/v1/subtitles?": subhub.SubHubError("HTTP error 503"),
            "https://wizdom.xyz/api/releases/tt1375666": {"subs": [{"id": 1, "version": "W"}]},
        })
        os_svc = subhub_config.new_service("opensubtitles")
        subhub_config.set_secret(os_svc, "api_key", "k")
        wz = subhub_config.new_service("wizdom")
        sources = subhub.build_sources(http, cfg_with(os_svc, wz))
        res, warn = subhub.search_all(subhub.Query(title="Inception", languages=["he"]), sources)
        self.assertEqual([r.source for r in res], [wz["id"]])
        self.assertIn(("OpenSubtitles", "HTTP error 503"), warn)

    def test_missing_keys_are_skipped(self):
        subhub.os.environ.pop("KTUVIT_EMAIL", None)
        sources = subhub.build_sources(FakeHttp({}), cfg_with(subhub_config.new_service("ktuvit")))
        res, warn = subhub.search_all(subhub.Query(title="x"), sources)
        self.assertEqual(res, [])
        self.assertTrue(warn[0][1].startswith("skipped"))


class TranslateTests(unittest.TestCase):
    def test_parse_compose(self):
        cues = subhub.parse_srt(SRT)
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[1].lines, ["<i>Two</i>", "lines"])
        self.assertEqual(subhub.parse_srt(subhub.compose_srt(cues))[1].lines, cues[1].lines)

    def test_translate_keeps_timing(self):
        class Upper:
            def translate(self, texts, target):
                return [t.upper() for t in texts]
        out, failed = subhub.translate_srt(SRT, "he", Upper(), batch_size=1)
        self.assertEqual(failed, 0)
        self.assertIn("00:00:03,000 --> 00:00:04,000\n<I>TWO</I>\nLINES", out)

    def test_failed_batch_keeps_original(self):
        class Broken:
            def translate(self, texts, target):
                raise subhub.SubHubError("bad")
        out, failed = subhub.translate_srt(SRT, "he", Broken())
        self.assertEqual(failed, 2)
        self.assertIn("Hello", out)

    def test_anthropic_answer_validation(self):
        subhub.os.environ["ANTHROPIC_API_KEY"] = "test-key-a"
        http = FakeHttp({"https://api.anthropic.com/": {"content": [{"type": "text", "text": '["א","ב"]'}]}})
        t = subhub.AnthropicTranslator(http)
        self.assertEqual(t.translate(["a", "b"], "he"), ["א", "ב"])
        with self.assertRaises(subhub.SubHubError):
            t.translate(["a", "b", "c"], "he")


class ActionTests(unittest.TestCase):
    def test_download_action_writes_next_to_video(self):
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "Show.S01E02.mkv"
            video.write_bytes(b"")
            raw = make_zip({"Show.S01E02.srt": "שלום".encode("cp1255").join([b"1\n00:00:01,000 --> 00:00:02,000\n", b"\n"])})
            http = FakeHttp({"https://wizdom.xyz/api/files/sub/9": raw})
            tok = subhub.Result("wizdom", "he", "Show.S01E02", {"id": 9}).token()
            buf, old = io.StringIO(), sys.stdout
            sys.stdout = buf
            try:
                subhub.action_download({"token": tok, "media_uri": video.as_uri()}, http, Path(d) / "data")
            finally:
                sys.stdout = old
            out = Path(buf.getvalue().split("\t", 1)[1].strip())
            self.assertEqual(out.name, "Show.S01E02.srt")
            self.assertIn("שלום", out.read_text(encoding="utf-8-sig"))

    def test_translate_action_status_file(self):
        class Fake:
            model = "fake-model"

            def __init__(self, http):
                pass

            def make_glossary(self, texts, target):
                return {}

            def translate(self, texts, target, glossary=None):
                return ["[he] " + t for t in texts]
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "Movie.mkv"
            video.write_bytes(b"")
            src = Path(d) / "Movie.srt"
            src.write_text(SRT, encoding="utf-8")
            old_cls, old_out = subhub.AnthropicTranslator, sys.stdout
            subhub.AnthropicTranslator = Fake
            sys.stdout = io.StringIO()
            try:
                subhub.action_translate({"path": str(src), "target": "he", "media_uri": video.as_uri()},
                                        FakeHttp({}), Path(d) / "data")
            finally:
                subhub.AnthropicTranslator, sys.stdout = old_cls, old_out
            status = (Path(d) / "data" / "translate_status.txt").read_text(encoding="utf-8").split("\t")
            self.assertEqual(status[0], "DONE")
            self.assertEqual(Path(status[1]).name, "Movie.srt")  # replaces the original
            self.assertIn("[he] Hello", Path(status[1]).read_text(encoding="utf-8-sig"))


class SecurityTests(unittest.TestCase):
    def test_http_refuses_plain_http(self):
        with self.assertRaises(subhub.SubHubError):
            subhub.Http().request("http://example.com/")

    def test_redact(self):
        subhub.os.environ["SUBDL_API_KEY"] = "secret-123"
        line = subhub.redact("failed https://api.subdl.com/x?api_key=secret-123&a=1")
        self.assertNotIn("secret-123", line)

    def test_main_end_to_end_bad_action(self):
        with tempfile.TemporaryDirectory() as d:
            req = Path(d) / "req.json"
            req.write_text(json.dumps({"action": "nope", "work_dir": d}))
            buf = io.StringIO()
            old = sys.stdout
            sys.stdout = buf
            try:
                rc = subhub.main(["x", "--request", str(req)])
            finally:
                sys.stdout = old
            self.assertEqual(rc, 1)
            self.assertIn("ERR\tUnknown action", buf.getvalue())
            self.assertFalse(req.exists())


if __name__ == "__main__":
    unittest.main()


class ConfigTests(unittest.TestCase):
    def test_secret_roundtrip_and_public_view(self):
        svc = subhub_config.new_service("subdl")
        subhub_config.set_secret(svc, "api_key", "my-secret-key")
        self.assertNotIn("my-secret-key", json.dumps(svc))
        self.assertEqual(subhub_config.get_secret(svc, "api_key"), "my-secret-key")
        self.assertEqual(subhub_config.public_view(svc)["secrets"], {"api_key": "stored"})
        subhub_config.set_secret(svc, "api_key", "")
        self.assertFalse(subhub_config.has_secret(svc, "api_key"))

    def test_default_config_imports_dotenv(self):
        cfg, imported = subhub_config.default_config({"SUBDL_API_KEY": "abc123", "KTUVIT_EMAIL": "a@b.c"})
        self.assertTrue(imported)
        by_id = {s["id"]: s for s in cfg["services"]}
        self.assertEqual(subhub_config.get_secret(by_id["subdl"], "api_key"), "abc123")
        self.assertEqual(by_id["ktuvit"]["username"], "a@b.c")
        self.assertEqual([s["id"] for s in cfg["services"]][:2], ["opensubtitles", "subdl"])

    def test_validation(self):
        svc = subhub_config.new_service("generic", "My site")
        svc["generic"]["search_url"] = "http://x/{bad}"
        errs = " ".join(subhub_config.validate_service(svc))
        self.assertIn("https://", errs)
        self.assertIn("Unknown placeholders", errs)
        svc["generic"]["search_url"] = "https://x.example/s?q={title}"
        self.assertEqual(subhub_config.validate_service(svc), [])
        svc["generic"]["format"] = "html"
        svc["generic"]["link_regex"] = "(a)(b)"
        self.assertTrue(subhub_config.validate_service(svc))
        os_svc = subhub_config.new_service("opensubtitles")
        subhub_config.os.environ.pop("OPENSUBTITLES_API_KEY", None)
        self.assertIn("API key is required", subhub_config.validate_service(os_svc))

    def test_save_rejects_duplicate_ids(self):
        a = subhub_config.new_service("wizdom")
        with self.assertRaises(subhub_config.ConfigError):
            subhub_config.save(cfg_with(a, dict(a)))

    def test_disabled_and_order(self):
        a, b, c = (subhub_config.new_service(t) for t in ("subtitlecat", "wizdom", "anthropic"))
        b["enabled"] = False
        sources = subhub.build_sources(FakeHttp({}), cfg_with(a, b, c))
        self.assertEqual(list(sources), [a["id"]])  # disabled and translator are not sources


class GenericTests(unittest.TestCase):
    def make(self, **g):
        svc = subhub_config.new_service("generic", "Gen")
        svc["generic"].update(g)
        subhub_config.set_secret(svc, "api_key", "gen-key")
        return svc

    def test_json_header_auth(self):
        svc = self.make(search_url="https://subs.example/api?q={title}&l={lang}", items_path="data.items",
                        link_field="file.url", release_field="name", lang_field="lang")
        captured = {}

        class H(FakeHttp):
            def get_json(self, url, **kw):
                captured["headers"] = kw.get("headers")
                return super().get_json(url, **kw)
        http = H({"https://subs.example/api?q=The%20Movie&l=he": {"data": {"items": [
            {"file": {"url": "/dl/1.srt"}, "name": "Rel 1", "lang": "he"},
            {"file": {"url": "http://insecure/x.srt"}, "name": "bad"}]}}})
        src = subhub.Generic(http, svc)
        res = src.search(subhub.Query(title="The Movie", languages=["he"]))
        self.assertEqual([(r.lang, r.ref["url"], r.release) for r in res],
                         [("he", "https://subs.example/dl/1.srt", "Rel 1")])
        self.assertEqual(captured["headers"], {"Authorization": "Bearer gen-key"})
        self.assertNotIn("gen-key", http.calls[0])

    def test_html_regex_and_fixed_lang(self):
        svc = self.make(search_url="https://h.example/s/{title}", format="html", fixed_lang="he",
                        key_location="none")
        page = '<a href="/f/Movie.HE.srt">x</a> <a href="https://cdn.example/z.zip">y</a>'
        http = FakeHttp({"https://h.example/s/Movie": page})
        res = subhub.Generic(http, svc).search(subhub.Query(title="Movie", languages=["he", "en"]))
        self.assertEqual(sorted(r.ref["url"] for r in res),
                         ["https://cdn.example/z.zip", "https://h.example/f/Movie.HE.srt"])
        self.assertEqual(subhub.Generic(http, svc).search(subhub.Query(title="Movie", languages=["en"])), [])

    def test_query_key_is_encoded(self):
        svc = self.make(search_url="https://q.example/s?q={title}&key={api_key}", key_location="query",
                        items_path="", link_field="u")
        http = FakeHttp({"https://q.example/s?q=A%26B&key=gen-key": [{"u": "https://q.example/1.srt"}]})
        res = subhub.Generic(http, svc).search(subhub.Query(title="A&B", languages=["en"]))
        self.assertEqual(len(res), 1)

    def test_service_test_function(self):
        svc = subhub_config.new_service("wizdom")
        http = FakeHttp({"https://wizdom.xyz/api/releases/tt1375666": {"subs": [{"id": 1, "version": "V"}]}})
        self.assertTrue(subhub.test_service(svc, http).startswith("OK. 1 results"))


class HashAndVariantTests(unittest.TestCase):
    def test_movie_hash(self):
        with tempfile.TemporaryDirectory() as d:
            small = Path(d) / "small.mkv"
            small.write_bytes(b"x" * 1000)
            self.assertEqual(subhub.movie_hash(small), "")
            big = Path(d) / "big.mkv"
            big.write_bytes(bytes(range(256)) * 1024)  # 256 KB
            h = subhub.movie_hash(big)
            # Independent calculation of the same algorithm
            import struct as st
            data = big.read_bytes()
            exp = len(data)
            for chunk in (data[:65536], data[-65536:]):
                for (v,) in st.iter_unpack("<Q", chunk):
                    exp = (exp + v) & 0xFFFFFFFFFFFFFFFF
            self.assertEqual(h, f"{exp:016x}")

    def test_opensubtitles_variants_merge_and_exact(self):
        subhub_config.os.environ["OPENSUBTITLES_API_KEY"] = "k"
        item = lambda fid, match=None: {"attributes": {"language": "en", "release": f"R{fid}",
                                                       "moviehash_match": match, "files": [{"file_id": fid}]}}

        class H(FakeHttp):
            def get_json(self, url, **kw):
                self.calls.append(url)
                if "moviehash=" in url:
                    return {"data": [item(1, True)]}
                if "parent_imdb_id=" in url:
                    raise subhub.SubHubError("HTTP error 500")
                return {"data": [item(1), item(2)]}
        http = H({})
        q = subhub.Query(title="the institute", year=2025, season=2, episode=2, imdb="tt0000001",
                         languages=["en"], moviehash="0123456789abcdef")
        res = subhub.OpenSubtitles(http).search(q)
        self.assertEqual(sorted((r.ref["file_id"], r.exact) for r in res), [(1, True), (2, False)])
        self.assertEqual(len(http.calls), 3)
        self.assertTrue(any("year=2025" in c and "query=the+institute" in c for c in http.calls))

    def test_build_query_keeps_year_and_hash(self):
        with tempfile.TemporaryDirectory() as d:
            v = Path(d) / "the.institute.2025.s02e02.mkv"
            v.write_bytes(b"\0" * 200000)
            q = subhub.build_query({"title": "the institute 2025", "season": "2", "episode": "2",
                                    "media_uri": v.as_uri()})
            self.assertEqual((q.title, q.year, q.season, q.episode), ("the institute", 2025, 2, 2))
            self.assertEqual(len(q.moviehash), 16)

    def test_subdl_retries_by_name(self):
        subhub_config.os.environ["SUBDL_API_KEY"] = "k"

        class H(FakeHttp):
            def get_json(self, url, **kw):
                self.calls.append(url)
                if "imdb_id=" in url:
                    return {"status": False, "error": "can't find movie or tv"}
                return {"status": True, "subtitles": [{"url": "/subtitle/1-1.zip", "language": "EN"}]}
        res = subhub.SubDL(H({})).search(subhub.Query(title="X", imdb="tt0000001", languages=["en"]))
        self.assertEqual(len(res), 1)


class MatchTests(unittest.TestCase):
    VIDEO = "the.institute.2025.s02e02.1080p.web.h264-cakes[EZTVx.to].mkv"

    def test_scores_rank_group_first(self):
        same = subhub.match_score("The.Institute.2025.S02E02.1080p.WEB.H264-CAKES", self.VIDEO)
        other = subhub.match_score("The.Institute.2025.S02E02.1080p.HEVC.x265-MeGusta[EZTVx.to]", self.VIDEO)
        ktuvit = subhub.match_score("The Institute S02E02 The Sanctuary 1080p AMZN WEB-DL DDP5 1 H 264-RAWR", self.VIDEO)
        wrong_ep = subhub.match_score("The.Institute.2025.S02E03.1080p.WEB.H264-CAKES", self.VIDEO)
        self.assertEqual(same, 50 + 15 + 10 + 5)
        self.assertGreater(same, ktuvit)
        self.assertGreater(ktuvit, other)
        self.assertEqual(wrong_ep, -100)

    def test_hi_detection(self):
        self.assertTrue(subhub.is_hi("The.Institute.2025.S02E02.1080p.WEB.H264-CAKES.Hi.srt"))
        self.assertTrue(subhub.is_hi("Movie 2010 SDH"))
        self.assertFalse(subhub.is_hi("This.Is.Hidden.2010"))

    def test_search_sorts_by_score_and_emits_fields(self):
        subhub_config.os.environ["OPENSUBTITLES_API_KEY"] = "k"
        data = {"data": [
            {"attributes": {"language": "en", "release": "Show.S02E02.1080p.HEVC.x265-MeGusta",
                            "download_count": 900, "upload_date": "2026-11-15T10:00:00Z",
                            "files": [{"file_id": 1}]}},
            {"attributes": {"language": "en", "release": "Show.S02E02.1080p.WEB.H264-CAKES",
                            "download_count": 10, "hearing_impaired": True, "files": [{"file_id": 2}]}}]}
        http = FakeHttp({"https://api.opensubtitles.com/api/v1/subtitles?": data})
        svc = subhub_config.new_service("opensubtitles")
        sources = subhub.build_sources(http, cfg_with(svc))
        q = subhub.Query(title="Show", season=2, episode=2, languages=["en"])
        res, _ = subhub.search_all(q, sources, "show.s02e02.1080p.web.h264-cakes.mkv")
        self.assertEqual([r.ref["file_id"] for r in res], [2, 1])
        self.assertTrue(res[0].hi)
        self.assertEqual(res[1].date, "2026-11-15")

    def test_existing_subtitle_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "Movie.mkv"
            video.write_bytes(b"")
            (Path(d) / "Movie.srt").write_text("x")
            buf, old = io.StringIO(), sys.stdout
            sys.stdout = buf
            try:
                subhub.action_search({"title": "Movie", "media_uri": video.as_uri(), "sources": ["none"]},
                                     FakeHttp({}))
            finally:
                sys.stdout = old
            self.assertIn("E\t", buf.getvalue())


class TranslateExtrasTests(unittest.TestCase):
    def test_rtl_fix(self):
        out = subhub.rtl_fix(SRT)
        cue = subhub.parse_srt(out)[0]
        self.assertEqual(cue.lines, ["\u200fHello\u200f"])
        self.assertEqual(subhub.rtl_fix(out), out)  # no double marks

    def test_dual(self):
        tr = SRT.replace("Hello", "שלום")
        cues = subhub.parse_srt(subhub.make_dual(SRT, tr))
        self.assertEqual(cues[0].lines, ["Hello", "שלום"])
        self.assertEqual(cues[0].timing, "00:00:01,000 --> 00:00:02,000")

    def test_estimate_and_price(self):
        cues, chars, usd = subhub.estimate_cost(SRT, "claude-haiku-5-5")
        self.assertEqual(cues, 2)
        self.assertGreater(usd, 0)
        self.assertLess(usd, 0.01)
        self.assertIsNone(subhub.estimate_cost(SRT, "unknown-model")[2])

    def _run_translate(self, d, fake_cls, extra=None):
        video = Path(d) / "Movie.mkv"
        video.write_bytes(b"")
        src = Path(d) / "Movie.srt"
        src.write_text(SRT, encoding="utf-8")
        old_cls, old_out = subhub.AnthropicTranslator, sys.stdout
        subhub.AnthropicTranslator = fake_cls
        sys.stdout = io.StringIO()
        try:
            req = {"path": str(src), "target": "he", "media_uri": video.as_uri()}
            req.update(extra or {})
            subhub.action_translate(req, FakeHttp({}), Path(d) / "data")
        finally:
            subhub.AnthropicTranslator, sys.stdout = old_cls, old_out
        return src.read_text(encoding="utf-8-sig")

    def test_cache_glossary_dual(self):
        calls = {"translate": 0, "glossary": None}

        class Fake:
            model = "fake-model"

            def __init__(self, http):
                pass

            def make_glossary(self, texts, target):
                return {"Hello": "הלו"}

            def translate(self, texts, target, glossary=None):
                calls["translate"] += 1
                calls["glossary"] = glossary
                return ["[he] " + t for t in texts]
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "data").mkdir()
            (Path(d) / "data" / "glossary.txt").write_text("Joe = יוסי\n", encoding="utf-8")
            first = self._run_translate(d, Fake)
            self.assertEqual(calls["glossary"], {"Hello": "הלו", "Joe": "יוסי"})
            self.assertIn("\u200f[he] Hello\u200f", first)
            n = calls["translate"]
            dual = self._run_translate(d, Fake, {"dual": "1"})   # same source: from cache
            self.assertEqual(calls["translate"], n)
            self.assertIn("Hello\n\u200f[he] Hello\u200f", dual.replace("\r\n", "\n"))

    def test_estimate_action_reports_cache(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "Movie.srt"
            src.write_text(SRT, encoding="utf-8")
            buf, old = io.StringIO(), sys.stdout
            sys.stdout = buf
            try:
                subhub.action_estimate({"path": str(src), "target": "he"}, FakeHttp({}), Path(d))
            finally:
                sys.stdout = old
            f = buf.getvalue().strip().split("\t")
            self.assertEqual((f[0], f[1], f[4]), ("EST", "2", "0"))


def _quiet(func, *a, **kw):
    """Run an action and return its output lines (split by tab)."""
    buf, old = io.StringIO(), sys.stdout
    sys.stdout = buf
    try:
        func(*a, **kw)
    finally:
        sys.stdout = old
    return [l.split("\t") for l in buf.getvalue().splitlines() if l]


class Features090Tests(unittest.TestCase):
    """Features 8, 4, 10, 14, 6, 9 from Moti's list (0.9.0)."""

    def test_8_backup_and_undo(self):
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "Movie.mkv"
            video.write_bytes(b"")
            manual = Path(d) / "Movie.he.srt"                 # a file the user put there
            manual.write_text("manual", encoding="utf-8")
            work = Path(d) / "data"
            first = subhub.write_output(SRT, video.as_uri(), work / "subs", ".srt", "r")
            self.assertFalse(manual.exists())
            subhub.write_output(SRT.replace("Hello", "Second"), video.as_uri(), work / "subs", ".srt", "r")
            backups = list((work / "backup").rglob("*.srt"))
            self.assertEqual(len(backups), 2)                 # manual file + first SubHub file
            out = _quiet(subhub.action_undo, {"media_uri": video.as_uri()}, FakeHttp({}), work)
            self.assertEqual(out[0][0], "OK")
            self.assertIn("Hello", first.read_text(encoding="utf-8-sig"))
            _quiet(subhub.action_undo, {"media_uri": video.as_uri()}, FakeHttp({}), work)
            self.assertIn("Second", first.read_text(encoding="utf-8-sig"))   # a second click toggles back
            with tempfile.TemporaryDirectory() as e:
                v2 = Path(e) / "Other.mkv"
                v2.write_bytes(b"")
                with self.assertRaisesRegex(subhub.SubHubError, "no previous subtitle"):
                    subhub.action_undo({"media_uri": v2.as_uri()}, FakeHttp({}), Path(e) / "data")

    def test_8_backup_keeps_last_ten(self):
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "Movie.mkv"
            video.write_bytes(b"")
            for i in range(14):
                subhub.write_output(SRT.replace("Hello", f"V{i}"), video.as_uri(), Path(d) / "data" / "subs", ".srt", "r")
            self.assertEqual(len(list((Path(d) / "data" / "backup").rglob("*"))) - 1, subhub.MAX_BACKUPS)

    def test_4_series_memory_bonus(self):
        with tempfile.TemporaryDirectory() as d:
            work = Path(d)
            video = Path(d) / "The.Show.S01E01.1080p.WEB.h264-GOOD.mkv"
            tok = {"s": "opensubtitles", "n": "The.Show.S01E01.1080p.WEB.h264-GOOD", "l": "he"}
            subhub.remember_series(work, video.as_uri(), tok)
            memory = subhub.load_memory(work)
            self.assertEqual(memory["show"]["group"], "good")
            q = subhub.Query(title="The Show", season=1, episode=2, languages=["he"])

            class Src(subhub.Source):
                type_ = "subtitlecat"
                def search(self, q):
                    return [subhub.Result("x", "he", "The.Show.S01E02.720p.HDTV-OTHER", {"i": 1}),
                            subhub.Result("x", "he", "The.Show.S01E02.720p.HDTV-GOOD", {"i": 2})]
            res, _ = subhub.search_all(q, {"x": Src(FakeHttp({}))}, "", memory=memory)
            self.assertEqual([r.ref["i"] for r in res], [2, 1])
            self.assertEqual(res[0].pct - res[1].pct, 8)
            subhub.remember_series(work, "", {"s": "x", "n": "Movie.2020.1080p-GRP", "l": "he"})  # not a series
            self.assertEqual(list(subhub.load_memory(work)), ["show"])

    def test_6_quality_check(self):
        good = "".join(f"{i}\n00:{i:02d}:00,000 --> 00:{i:02d}:03,000\nשלום לך {i}\n\n" for i in range(1, 60))
        score, warn = subhub.quality_check(good, ".srt", "he", duration=3700)
        self.assertEqual((score, warn), (100, []))
        score, warn = subhub.quality_check(good, ".srt", "he", duration=6000)
        self.assertTrue(any("ends at 0:59" in w for w in warn))
        english = good.replace("שלום לך", "Hello there")
        self.assertTrue(any("not in Hebrew" in w for w in subhub.quality_check(english, ".srt", "he")[1]))
        fast = good.replace("שלום לך", "x" * 120)
        self.assertTrue(any("fast to read" in w for w in subhub.quality_check(fast, ".srt", "he")[1]))
        broken = good.replace("שלום לך", "×©×œ×•×")
        self.assertIn("broken encoding", subhub.quality_check(broken, ".srt", "he")[1])
        self.assertIn("machine translation (SubtitleCat)", subhub.quality_check(good, ".srt", "he", src_type="subtitlecat")[1])

    def test_14_preview_then_download_uses_one_download(self):
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "Movie.mkv"
            video.write_bytes(b"")
            http = FakeHttp({"https://wizdom.xyz/api/files/sub/9": SRT.encode()})
            tok = subhub.Result("wizdom", "he", "Movie", {"id": 9}).token()
            work = Path(d) / "data"
            out = _quiet(subhub.action_preview, {"token": tok, "media_uri": video.as_uri()}, http, work)
            self.assertEqual(out[0][0], "PV")
            self.assertEqual(out[0][3:], ["Hello", "Two lines"])
            _quiet(subhub.action_download, {"token": tok, "media_uri": video.as_uri()}, http, work)
            self.assertEqual(len(http.calls), 1)                     # no second download
            self.assertTrue((Path(d) / "Movie.srt").is_file())

    def test_10_resume_and_9_context(self):
        srt = "".join(f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},500\nLine {i}\n\n" for i in range(1, 11))
        calls = []

        class Flaky:
            supports_context = True
            fail = True

            def translate(self, texts, target, glossary=None, context=None, cast=None):
                calls.append((list(texts), context, cast))
                if self.fail and texts[0] == "Line 5":
                    raise subhub.SubHubError("network")
                return ["he " + t for t in texts]
        saved = {}
        t = Flaky()
        _out, failed = subhub.translate_srt(srt, "he", t, batch_size=4, workers=1,
                                            save=lambda done: saved.update(done), cast={"Anna": "f"})
        self.assertGreater(failed, 0)
        self.assertEqual(calls[1][1], ["Line 2", "Line 3", "Line 4"])   # 3 lines of context
        self.assertEqual(calls[0][2], {"Anna": "f"})
        done_before = len(saved)
        calls.clear()
        t.fail = False
        out, failed = subhub.translate_srt(srt, "he", t, batch_size=4, workers=1, resume=dict(saved))
        self.assertEqual(failed, 0)
        sent = sum(len(c[0]) for c in calls)
        self.assertEqual(sent, 10 - done_before)                  # only the missing lines
        self.assertIn("he Line 1", out)
        self.assertIn("he Line 10", out)

    def test_9_prompt_has_gender_rules(self):
        seen = {}

        class H(FakeHttp):
            def get_json(self, url, **kw):
                seen["body"] = kw["json_body"]
                return {"content": [{"type": "text", "text": '["א"]'}]}
        subhub.os.environ["ANTHROPIC_API_KEY"] = "test-key-a"
        t = subhub.AnthropicTranslator(H({}))
        t.translate(["you"], "he", context=["Anna: hi"], cast={"Anna": "f"})
        self.assertIn("masculine or feminine", seen["body"]["system"])
        self.assertIn("Anna (female)", seen["body"]["system"])
        self.assertEqual(json.loads(seen["body"]["messages"][0]["content"])["before"], ["Anna: hi"])


class Grocery011Tests(unittest.TestCase):
    """Grocery list items 8 (translate from the play position) and 9 (sync to a track)."""

    SRT20 = "".join(f"{i + 1}\n00:{(i * 30) // 60:02d}:{(i * 30) % 60:02d},000 --> "
                    f"00:{(i * 30) // 60:02d}:{(i * 30) % 60:02d},900\nLine {i}\n\n" for i in range(40))

    def test_8_order_starts_at_position_and_early_part(self):
        sent, early = [], []

        class T:
            def translate(self, texts, target, glossary=None):
                sent.append(list(texts))
                return ["he " + t for t in texts]
        # 40 cues, one every 30 s (0:00 ... 19:30). Position 10:00 -> start at 9:30.
        out, failed = subhub.translate_srt(self.SRT20, "he", T(), batch_size=5, workers=1,
                                           start_at=600, window=300, on_window=early.append)
        self.assertEqual(failed, 0)
        self.assertEqual(sent[0][0], "Line 19")             # 9:30 first
        self.assertEqual(sent[-1][-1], "Line 18")           # the part already seen comes last
        self.assertEqual(len(early), 1)
        cues = subhub.parse_srt(early[0])
        self.assertEqual(cues[20].lines, ["he Line 20"])    # 10:00 is translated
        self.assertEqual(cues[0].lines, ["Line 0"])          # 0:00 not yet
        self.assertIn("he Line 0", out)

    def test_8_translate_action_writes_partial_status(self):
        states = []
        old = subhub.write_status

        class Fake:
            model = "fake"
            def __init__(self, http): pass
            def make_glossary(self, texts, target): return {}
            def translate(self, texts, target, glossary=None): return ["he " + t for t in texts]
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "Movie.mkv"
            video.write_bytes(b"")
            src = Path(d) / "Movie.srt"
            long = "".join(f"{i + 1}\n{i * 30 // 3600:02d}:{i * 30 % 3600 // 60:02d}:{i * 30 % 60:02d},000 --> "
                           f"{i * 30 // 3600:02d}:{i * 30 % 3600 // 60:02d}:{i * 30 % 60:02d},900\nLine {i}\n\n"
                           for i in range(200))                 # 200 cues, 100 minutes: 4 batches of 60
            src.write_text(long, encoding="utf-8")
            subhub.write_status = lambda w, state, *a, **k: states.append((state, a))
            old_cls, subhub.AnthropicTranslator = subhub.AnthropicTranslator, Fake
            try:
                _quiet(subhub.action_translate, {"path": str(src), "target": "he", "media_uri": video.as_uri(),
                                                 "position": "300"}, FakeHttp({}), Path(d) / "data")
            finally:
                subhub.write_status, subhub.AnthropicTranslator = old, old_cls
            partial = [a for s_, a in states if s_ == "PARTIAL"]
            self.assertTrue(partial)
            early = Path(partial[0][0])
            self.assertTrue(early.is_file())
            self.assertIn("\u200fhe Line 10\u200f", early.read_text(encoding="utf-8-sig"))
            self.assertEqual(states[-1][0], "DONE")

    def test_9_reference_track_choice(self):
        T = subhub.SubTrack
        info = subhub.VideoInfo(subs=[T(0, "fr", "S_TEXT/UTF8"), T(1, "en", "S_TEXT/UTF8", "English SDH"),
                                      T(2, "en", "S_TEXT/UTF8", "English"), T(3, "en", "S_HDMV/PGS"),
                                      T(4, "en", "S_TEXT/UTF8", forced=True)])
        self.assertEqual(subhub.reference_track(info).index, 2)
        self.assertEqual(subhub.reference_track(subhub.VideoInfo(subs=[T(0, "fr", "S_TEXT/UTF8")])).index, 0)
        self.assertIsNone(subhub.reference_track(subhub.VideoInfo(subs=[T(0, "en", "S_HDMV/PGS")])))
        self.assertIsNone(subhub.reference_track(None))

    def test_9_sync_tries_track_then_audio(self):
        cmds = []

        class Proc:
            def __init__(self, rc): self.returncode, self.stderr = rc, b"err"
        def fake_run(cmd, **kw):
            cmds.append(cmd)
            if "--reference-stream" in cmd:
                return Proc(1)                               # the track does not work
            Path(cmd[cmd.index("-o") + 1]).write_text("1\n00:00:01,000 --> 00:00:02,000\nX\n", encoding="utf-8")
            return Proc(0)
        saved = (subhub.subprocess.run, subhub.has_ffsubsync, subhub.find_ffmpeg, subhub.video_info)
        subhub.subprocess.run = fake_run
        subhub.has_ffsubsync = lambda: True
        subhub.find_ffmpeg = lambda: "/usr/bin/ffmpeg"
        subhub.video_info = lambda v: subhub.VideoInfo(subs=[subhub.SubTrack(1, "en", "S_TEXT/UTF8")])
        try:
            with tempfile.TemporaryDirectory() as d:
                video = Path(d) / "Movie.mkv"
                video.write_bytes(b"x")
                sub = Path(d) / "Movie.srt"
                sub.write_text(SRT, encoding="utf-8")
                out = _quiet(subhub.action_sync, {"path": str(sub), "media_uri": video.as_uri()}, FakeHttp({}), Path(d))
        finally:
            subhub.subprocess.run, subhub.has_ffsubsync, subhub.find_ffmpeg, subhub.video_info = saved
        self.assertEqual(cmds[0][-2:], ["--reference-stream", "0:s:1"])
        self.assertNotIn("--reference-stream", cmds[1])
        self.assertEqual(out[0][2], "audio")


@unittest.skipUnless(subhub_backup.crypto_available(), "needs the cryptography package")
class BackupTests(unittest.TestCase):
    """Backup and restore of all settings, keys encrypted with a password."""

    def _setup(self, d):
        data = Path(d) / "data"
        data.mkdir()
        (data / "prefs.txt").write_text("langs=1\nmode=2\n", encoding="utf-8")
        (data / "glossary.txt").write_text("Joe = יוסי\n", encoding="utf-8")
        (data / "series.json").write_text('{"show": {"group": "good"}}', encoding="utf-8")
        a = subhub_config.new_service("opensubtitles")
        subhub_config.set_secret(a, "api_key", "os-key-123")
        b = subhub_config.new_service("anthropic")
        subhub_config.set_secret(b, "api_key", "sk-test-abc")
        return data, cfg_with(a, b)

    def test_round_trip_with_keys(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as e:
            data, cfg = self._setup(d)
            box = subhub_backup.make_backup(cfg, data, "correct horse", "0.13.0")
            text = json.dumps(box)
            self.assertNotIn("os-key-123", text)               # keys are encrypted
            self.assertNotIn("sk-test-abc", text)
            self.assertEqual(box["secret_count"], 2)
            # Another computer: empty settings.
            new_data = Path(e) / "data"
            path = Path(e) / "b.subhub"
            path.write_text(text, encoding="utf-8")
            loaded = subhub_backup.read_backup(path)
            new_cfg, notes = subhub_backup.restore(cfg_with(), loaded, new_data, "correct horse")
            keys = {s["type"]: subhub_config.get_secret(s, "api_key") for s in new_cfg["services"]}
            self.assertEqual(keys, {"opensubtitles": "os-key-123", "anthropic": "sk-test-abc"})
            self.assertEqual((new_data / "glossary.txt").read_text(encoding="utf-8"), "Joe = יוסי\n")
            self.assertIn("mode=2", (new_data / "prefs.txt").read_text(encoding="utf-8"))
            self.assertTrue(any("2 keys restored" in n for n in notes))

    def test_wrong_password_and_tampering(self):
        with tempfile.TemporaryDirectory() as d:
            data, cfg = self._setup(d)
            box = subhub_backup.make_backup(cfg, data, "correct horse")
            with self.assertRaisesRegex(subhub_backup.BackupError, "Wrong password"):
                subhub_backup.restore(cfg_with(), box, data, "wrong password")
            bad = json.loads(json.dumps(box))
            raw = bytearray(base64.b64decode(bad["secrets"]["data"]))
            raw[0] ^= 1
            bad["secrets"]["data"] = base64.b64encode(bytes(raw)).decode()
            with self.assertRaisesRegex(subhub_backup.BackupError, "Wrong password"):
                subhub_backup.restore(cfg_with(), bad, data, "correct horse")
            weak = json.loads(json.dumps(box))
            weak["secrets"]["n"] = 2                            # a cheap key: refused
            with self.assertRaisesRegex(subhub_backup.BackupError, "unsafe"):
                subhub_backup.restore(cfg_with(), weak, data, "correct horse")
            with self.assertRaisesRegex(subhub_backup.BackupError, "at least 8"):
                subhub_backup.make_backup(cfg, data, "short")

    def test_without_keys_and_file_rules(self):
        with tempfile.TemporaryDirectory() as d:
            data, cfg = self._setup(d)
            box = subhub_backup.make_backup(cfg, data, None)
            self.assertIsNone(box["secrets"])
            new_cfg, _ = subhub_backup.restore(cfg_with(), box, Path(d) / "other", None)
            self.assertTrue(all(not s.get("secrets") for s in new_cfg["services"]))
            evil = json.loads(json.dumps(box))
            evil["files"]["../../evil.txt"] = "x"
            with self.assertRaisesRegex(subhub_backup.BackupError, "does not accept"):
                subhub_backup.restore(cfg_with(), evil, data, None)
            self.assertFalse((Path(d) / "evil.txt").exists())
            bad_prefs = json.loads(json.dumps(box))
            bad_prefs["files"]["prefs.txt"] = "langs=1; rm -rf\n"
            with self.assertRaises(subhub_backup.BackupError):
                subhub_backup.restore(cfg_with(), bad_prefs, data, None)

    def test_snapshot_keeps_five(self):
        with tempfile.TemporaryDirectory() as d:
            data, cfg = self._setup(d)
            conf = Path(d) / "services.json"
            conf.write_text("{}", encoding="utf-8")
            root = data / "settings_backup"
            for i in range(7):
                (root / f"2026010{i}-000000").mkdir(parents=True)
            snap = subhub_backup.snapshot(data, conf)
            self.assertTrue((snap / "services.json").is_file())
            self.assertTrue((snap / "prefs.txt").is_file())
            self.assertEqual(len([x for x in root.iterdir() if x.is_dir()]), 5)


class ServeTests(unittest.TestCase):
    def test_queue_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            work = Path(d)
            q = work / "queue"
            q.mkdir()
            (q / "r1.json").write_text(json.dumps({"action": "nope", "work_dir": d}))
            subhub.serve(work, poll=0.01, max_loops=3)
            out = (q / "r1.out").read_text(encoding="utf-8")
            self.assertIn("ERR\tUnknown action", out)
            self.assertFalse((q / "r1.json").exists() or (q / "r1.work").exists())
            self.assertFalse((work / "helper.alive").exists())   # removed on exit

    def test_stop_file(self):
        with tempfile.TemporaryDirectory() as d:
            work = Path(d)
            (work / "queue").mkdir()
            (work / "queue" / "stop").write_text("")
            t0 = time.time()
            subhub.serve(work, poll=0.01)
            self.assertLess(time.time() - t0, 2)


    def test_resident_ignores_idle_limit(self):
        with tempfile.TemporaryDirectory() as d:
            work = Path(d)
            t0 = time.time()
            subhub.serve(work, idle_seconds=0, poll=0.01, max_loops=20, resident=True)
            # Normal mode stops at once (idle_seconds=0); resident mode runs all 20 loops.
            self.assertGreaterEqual(time.time() - t0, 0.15)

    def test_second_helper_exits_when_lock_is_taken(self):
        with tempfile.TemporaryDirectory() as d:
            work = Path(d)
            (work / "queue").mkdir()
            lock = subhub._take_lock(work / "helper.lock")
            self.assertIsNotNone(lock)
            try:
                (work / "queue" / "r1.json").write_text(json.dumps({"action": "nope", "work_dir": d}))
                t0 = time.time()
                subhub.serve(work, poll=0.01, resident=True)
                self.assertLess(time.time() - t0, 1)
                self.assertTrue((work / "queue" / "r1.json").exists())   # not taken
            finally:
                subhub._drop_lock(lock)
            again = subhub._take_lock(work / "helper.lock")
            self.assertIsNotNone(again)
            subhub._drop_lock(again)

class TimingTests(unittest.TestCase):
    def test_shift(self):
        out = subhub.shift_srt(SRT, 1500)
        self.assertIn("00:00:02,500 --> 00:00:03,500", out)
        back = subhub.shift_srt(SRT, -5000)
        self.assertIn("00:00:00,000 --> 00:00:00,000", back)   # stops at zero

    def test_shift_action_in_place(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "Movie.srt"
            p.write_text(SRT, encoding="utf-8")
            old = sys.stdout
            sys.stdout = io.StringIO()
            try:
                subhub.action_shift({"path": str(p), "ms": "-500"}, FakeHttp({}), Path(d))
            finally:
                sys.stdout = old
            self.assertIn("00:00:00,500 --> 00:00:01,500", p.read_text(encoding="utf-8-sig"))

    def test_sync_reports_missing_tools(self):
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "Movie.mkv"
            video.write_bytes(b"x")
            sub = Path(d) / "Movie.srt"
            sub.write_text(SRT, encoding="utf-8")
            old_has, old_ff = subhub.has_ffsubsync, subhub.find_ffmpeg
            try:
                subhub.has_ffsubsync = lambda: False
                with self.assertRaisesRegex(subhub.SubHubError, "ffsubsync"):
                    subhub.action_sync({"path": str(sub), "media_uri": video.as_uri()}, FakeHttp({}), Path(d))
                subhub.has_ffsubsync = lambda: True
                subhub.find_ffmpeg = lambda: ""
                with self.assertRaisesRegex(subhub.SubHubError, "scoop install ffmpeg"):
                    subhub.action_sync({"path": str(sub), "media_uri": video.as_uri()}, FakeHttp({}), Path(d))
            finally:
                subhub.has_ffsubsync, subhub.find_ffmpeg = old_has, old_ff


class NewSourceTests(unittest.TestCase):
    def test_yify(self):
        page = ('<tr><td>44</td><td>English</td><td><a href="/subtitles/inception-2010-english-yify-1">'
                '<span>subtitle</span> Inception.2010.720p.BrRip.x264.YIFY</a></td></tr>'
                '<tr><td><a href="https://yifysubtitles.ch/subtitles/inception-2010-arabic-yify-2">'
                'subtitle Inception.Ar</a></td></tr>'
                '<a href="/subtitles/inception-2010-brazilian-portuguese-yify-3">x</a>')
        http = FakeHttp({"https://yifysubtitles.ch/movie-imdb/tt1375666": page})
        res = subhub.YifySubtitles(http).search(subhub.Query(imdb="tt1375666", languages=["en", "pt"]))
        self.assertEqual([(r.lang, r.release, r.ref["slug"]) for r in res], [
            ("en", "Inception.2010.720p.BrRip.x264.YIFY", "inception-2010-english-yify-1"),
            ("pt", "x", "inception-2010-brazilian-portuguese-yify-3")])
        self.assertEqual(subhub.YifySubtitles(http).search(
            subhub.Query(imdb="tt1375666", season=1, episode=1, languages=["en"])), [])

    def test_podnapisi_xml(self):
        xml = (b"<results><pagination><results>1</results></pagination>"
               b"<subtitle><pid>AbC1</pid><title>Inception</title><release>Inception.2010.1080p.BluRay"
               b" Other.Release</release><flags>nh</flags><downloads>77</downloads></subtitle>"
               b"<subtitle><pid>bad/pid</pid></subtitle></results>")
        res = subhub.Podnapisi(FakeHttp({})).parse_xml(xml, "en")
        self.assertEqual([(r.ref["pid"], r.release, r.hi, r.downloads) for r in res],
                         [("AbC1", "Inception.2010.1080p.BluRay", True, 77)])
        with self.assertRaises(subhub.SubHubError):
            subhub.Podnapisi(FakeHttp({})).parse_xml(b'<!DOCTYPE x [<!ENTITY a "b">]><x/>', "en")

    def test_migration_adds_new_sources(self):
        cfg = {"version": 1, "services": [subhub_config.new_service("wizdom"),
                                          subhub_config.new_service("anthropic")]}
        self.assertTrue(subhub_config.migrate(cfg))
        types = [s["type"] for s in cfg["services"]]
        self.assertEqual(types, ["wizdom", "podnapisi", "yify", "moviesubtitles", "anthropic"])
        self.assertFalse(next(s for s in cfg["services"] if s["type"] == "podnapisi")["enabled"])
        self.assertFalse(subhub_config.migrate(cfg))

    def test_migration_v3_turns_off_podnapisi(self):
        p = subhub_config.new_service("podnapisi")
        p["id"] = "podnapisi"
        cfg = {"version": 2, "services": [p]}
        self.assertTrue(subhub_config.migrate(cfg))
        self.assertFalse(p["enabled"])

    def test_network_messages(self):
        import socket
        self.assertIn("DNS", subhub.network_message(socket.gaierror(11001, "x")))
        self.assertIn("refused", subhub.network_message(ConnectionRefusedError()))


class MaintenanceTests(unittest.TestCase):
    def test_update_check_from_install_folder(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "repo"
            src.mkdir()
            (src / "VERSION").write_text("9.9.0\n")
            work = Path(d) / "data"
            work.mkdir()
            (work / "install_source.txt").write_text(str(src))
            buf, old = io.StringIO(), sys.stdout
            sys.stdout = buf
            try:
                subhub.action_update_check({}, FakeHttp({}), work)
                subhub.action_update_check({}, FakeHttp({}), work)   # second time: from the daily stamp
            finally:
                sys.stdout = old
            self.assertEqual(buf.getvalue().count("UPD\t9.9.0"), 2)

    def test_log_rotation(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "subhub.log"
            log.write_text("x" * (subhub.MAX_LOG + 10))
            subhub.log_error(Path(d), subhub.SubHubError("new"))
            self.assertTrue((Path(d) / "subhub.log.1").is_file())
            self.assertLess(log.stat().st_size, 1000)

    def test_cleanup(self):
        with tempfile.TemporaryDirectory() as d:
            q = Path(d) / "queue"
            q.mkdir()
            old, new = q / "old.out", q / "new.out"
            old.write_text("x")
            new.write_text("x")
            t = time.time() - 3 * 86400
            os.utime(old, (t, t))
            subhub.cleanup(Path(d))
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())


def ebml(eid: int, payload: bytes) -> bytes:
    """Tiny EBML writer for tests: id bytes + 8-byte size + payload."""
    idb = eid.to_bytes((eid.bit_length() + 7) // 8, "big")
    return idb + bytes([0x01]) + len(payload).to_bytes(7, "big") + payload


def make_mkv(subs, fps_ns=41708333, duration_ms=2700000.0):
    import struct as st
    info = ebml(0x1549A966, ebml(0x2AD7B1, (1000000).to_bytes(3, "big")) + ebml(0x4489, st.pack(">d", duration_ms)))
    video = ebml(0xAE, ebml(0xD7, b"\x01") + ebml(0x83, b"\x01") + ebml(0x86, b"V_MPEG4/ISO/AVC")
                 + ebml(0x23E383, fps_ns.to_bytes(4, "big")))
    tracks = video
    for i, (lang, codec, name) in enumerate(subs):
        tracks += ebml(0xAE, ebml(0xD7, bytes([i + 2])) + ebml(0x83, b"\x11") + ebml(0x86, codec.encode())
                       + ebml(0x22B59C, lang.encode()) + ebml(0x536E, name.encode()))
    segment = ebml(0x18538067, info + ebml(0x1654AE6B, tracks) + ebml(0x1F43B675, b"\x00" * 16))
    return ebml(0x1A45DFA3, ebml(0x4282, b"matroska")) + segment


class VideoInfoTests(unittest.TestCase):
    def test_mkv_tracks_fps_duration(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.mkv"
            p.write_bytes(make_mkv([("eng", "S_TEXT/UTF8", "English"), ("heb", "S_HDMV/PGS", ""),
                                    ("fre", "S_TEXT/ASS", "Forced")]))
            info = subhub.mkv_info(p)
            self.assertAlmostEqual(info.fps, 23.976, places=2)
            self.assertAlmostEqual(info.duration, 2700.0, places=1)
            self.assertEqual([(t.index, t.lang, t.is_text) for t in info.subs],
                             [(0, "en", True), (1, "he", False), (2, "fr", True)])

    def test_not_mkv(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.mp4"
            p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 100)
            self.assertIsNone(subhub.mkv_info(p))

    def test_fps_factor_and_scale(self):
        self.assertAlmostEqual(subhub.fps_factor(25.0, 23.976), 25 / 23.976, places=5)
        self.assertIsNone(subhub.fps_factor(23.976, 24.0))
        self.assertIsNone(subhub.fps_factor(None, 25))
        out = subhub.scale_srt(SRT, 2.0)
        self.assertIn("00:00:02,000 --> 00:00:04,000", out)

    def test_search_lists_embedded_tracks(self):
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "Show.S01E02.mkv"
            video.write_bytes(make_mkv([("eng", "S_TEXT/UTF8", "")]))
            buf, old = io.StringIO(), sys.stdout
            sys.stdout = buf
            try:
                subhub.action_search({"title": "Show S01E02", "media_uri": video.as_uri(), "sources": ["none"]},
                                     FakeHttp({}))
            finally:
                sys.stdout = old
            out = buf.getvalue()
            self.assertIn("M\t1\ten\tS_TEXT/UTF8", out)
            r_line = next(l for l in out.splitlines() if l.startswith("R\t"))
            self.assertIn("In the video", r_line)
            tok = subhub.decode_token(r_line.split("\t")[1])
            self.assertEqual((tok["s"], tok["r"]), ("embedded", {"track": 0}))

    def test_extract_needs_ffmpeg(self):
        old = subhub.find_ffmpeg
        subhub.find_ffmpeg = lambda: ""
        try:
            with self.assertRaisesRegex(subhub.SubHubError, "ffmpeg"):
                subhub.extract_track(Path("/nonexistent.mkv"), 0, Path(tempfile.gettempdir()))
        finally:
            subhub.find_ffmpeg = old


class CoverageTests(unittest.TestCase):
    def test_subtitlecat_episode_fallback_and_quotes(self):
        none_html = "<p>0 subtitles found</p>"
        title_html = ("<a href='/subs/1761/Le.Charles.2026.S01E02.FRENCH.AD.1080p-HW.html'>a</a>"
                      "<a href='/subs/1761/Le.Charles.2026.S01E03.FRENCH.AD.1080p-HW.html'>b</a>")
        page = "<a href='https://www.subtitlecat.com/subs/1761/Le.Charles.2026.S01E02.FRENCH.AD.1080p-HW-en.srt'>en</a>"

        class H(FakeHttp):
            def get_text(self, url, **kw):
                self.calls.append(url)
                if "search=Le+Charles+S01E02" in url:
                    return none_html
                if "search=Le+Charles" in url:
                    return title_html
                if "S01E02" in url:
                    return page
                raise subhub.SubHubError("HTTP error 404")
        http = H({})
        res = subhub.SubtitleCat(http).search(subhub.Query(title="Le Charles", season=1, episode=2, languages=["he"]))
        self.assertEqual([(r.lang, r.ref["path"]) for r in res],
                         [("en", "/subs/1761/Le.Charles.2026.S01E02.FRENCH.AD.1080p-HW-en.srt")])
        self.assertFalse(any("S01E03" in c for c in http.calls))

    def test_subtitlecat_relative_links_live_format(self):
        # Real markup (checked on the site 2026-11-21): the search page uses relative
        # links without "/", the subtitle page uses "/subs/..." paths.
        name = "Le.Charles.2026.S01E02.FRENCH.AD.1080p.AMZN.WEB-DL.DDP.5.1.H264-HeavyWeight"
        search_html = f'\t\t<td><a href="subs/1761/{name}.html">x</a>'
        page = (f'<a href="/subs/1761/{name}-en.srt" class="green-link">en</a>'
                f'<a href="/subs/1761/{name}-es-419.srt" class="green-link">es</a>')

        class H(FakeHttp):
            def get_text(self, url, **kw):
                self.calls.append(url)
                if "index.php" in url:
                    return search_html
                if url.endswith(f"/subs/1761/{name}.html"):
                    return page
                raise subhub.SubHubError("HTTP error 404")
        http = H({})
        res = subhub.SubtitleCat(http).search(
            subhub.Query(title="Le Charles", season=1, episode=2, languages=["he", "en"]))
        self.assertEqual([(r.lang, r.ref["path"]) for r in res], [("en", f"/subs/1761/{name}-en.srt")])
        self.assertIn(f"https://www.subtitlecat.com/subs/1761/{name}.html", http.calls)

    def test_subtitlecat_spaces_and_NNxNN_episodes(self):
        # Real markup (2026-11-21): raw spaces in the .srt link, episodes as "01x05".
        search_html = "".join(f'<a href="subs/1645/Show - 01x0{n} - Name.YesTV.html">x</a>' for n in (4, 5, 6))
        page = '<a href="/subs/1645/Show   Monsters - 01x05 - Mermaid.YesTV-en.srt">en</a>'

        class H(FakeHttp):
            def get_text(self, url, **kw):
                self.calls.append(url)
                return search_html if "index.php" in url else page
        http = H({})
        res = subhub.SubtitleCat(http).search(subhub.Query(title="Show", season=1, episode=5, languages=["en"]))
        self.assertEqual([r.ref["path"] for r in res], ["/subs/1645/Show   Monsters - 01x05 - Mermaid.YesTV-en.srt"])
        self.assertFalse(any("01x04" in c or "01x06" in c for c in http.calls))
        self.assertFalse(subhub.SubtitleCat._same_episode("/subs/1/Show - 11x05.html", subhub.Query(title="S", season=1, episode=5)))

    def test_http_encodes_spaces_in_url(self):
        seen = []

        class Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False

        class Opener:
            def open(self, req, timeout=None):
                seen.append(req.full_url)
                return Resp(b"ok")
        h = subhub.Http()
        h.opener = Opener()
        self.assertEqual(h.request("https://www.subtitlecat.com/subs/1645/A b%20c - 01x05.srt"), b"ok")
        self.assertEqual(seen, ["https://www.subtitlecat.com/subs/1645/A%20b%20c%20-%2001x05.srt"])

    def test_title_filter_drops_other_titles(self):
        t = "Jackass Best and Last"
        self.assertTrue(subhub.title_matches(t, "Jackass.Best.and.Last.2026.1080p.WEBRip-PSA"))
        self.assertTrue(subhub.title_matches(t, "* תרגום אולפנים * jackass.best.and.last.2026.720p"))
        self.assertFalse(subhub.title_matches(t, "Best.Of.The.Best.2026.1080p.WEBRip"))
        self.assertFalse(subhub.title_matches(t, "My.Best.Friend.His.Girlfriend.And.Me.2026"))
        self.assertTrue(subhub.title_matches(t, "WEB 1080p", "Jackass: Best and Last"))   # site title
        self.assertTrue(subhub.title_matches("Bobcat Goldthwait's Misfits and Monsters",
                                             "Bobcat Goldthwait s Misfits   Monsters - 01x05"))
        self.assertTrue(subhub.title_matches("עבודה ערבית", "Avoda.Aravit.S01E01"))   # no Latin words: keep
        self.assertTrue(subhub.title_matches("Amélie", "Amelie.2001.1080p"))

        class Src(subhub.Source):
            type_ = "subtitlecat"
            def search(self, q):
                return [subhub.Result("x", "he", "Best.Of.The.Best.2026", {"i": 1}, by_name=True),
                        subhub.Result("x", "he", "Jackass.Best.and.Last.2026", {"i": 2}, by_name=True),
                        subhub.Result("x", "he", "WEB-DL", {"i": 3}),                 # by IMDb id: keep
                        subhub.Result("x", "he", "Other", {"i": 4}, exact=True, by_name=True)]
        res, _ = subhub.search_all(subhub.Query(title=t, year=2026, languages=["he"]), {"x": Src(FakeHttp({}))})
        self.assertEqual(sorted(r.ref["i"] for r in res), [2, 3, 4])

    def test_match_percent(self):
        R, mp, langs = subhub.Result, subhub.match_percent, ["he", "en"]
        self.assertEqual(mp(R("o", "en", "x", {}, exact=True), langs, True, "opensubtitles"), 100)
        best = mp(R("w", "he", "x", {}, score=90), langs, True, "wizdom")             # 40+40+10
        self.assertEqual(best, 90)
        machine = mp(R("c", "he", "x", {}, score=0), langs, True, "subtitlecat")      # 40+0+4
        self.assertEqual(machine, 44)
        english = mp(R("o", "en", "x", {}, score=45, downloads=1000), langs, True, "opensubtitles")
        self.assertEqual(english, 32 + 20 + 9 + 8)
        translate = mp(R("o", "fr", "x", {}), langs, False, "opensubtitles")         # 6+20+9
        self.assertEqual(translate, 35)
        self.assertEqual(mp(R("o", "he", "x", {}, score=-100), langs, True, "wizdom"), 10)
        self.assertEqual(mp(R("e", "he", "track 1", {}), langs, True, "embedded"), 92)
        self.assertLessEqual(mp(R("w", "he", "x", {}, score=90, downloads=10**6), langs, True, "wizdom"), 99)

    def test_subtitlecat_reports_blocked_pages(self):
        class H(FakeHttp):
            def get_text(self, url, **kw):
                if "index.php" in url:
                    return '<a href="/subs/1/X.S01E01.html">x</a>'
                raise subhub.SubHubError("HTTP error 403")
        with self.assertRaisesRegex(subhub.SubHubError, "could not be opened"):
            subhub.SubtitleCat(H({})).search(subhub.Query(title="X", season=1, episode=1, languages=["en"]))

    def test_any_language_second_pass(self):
        subhub_config.os.environ["OPENSUBTITLES_API_KEY"] = "k"
        calls = []

        class H(FakeHttp):
            def get_json(self, url, **kw):
                calls.append(url)
                if "languages=" in url:
                    return {"data": []}
                return {"data": [{"attributes": {"language": "fr", "release": "Le.Charles.S01E02",
                                                 "files": [{"file_id": 5}]}}]}
        svc = subhub_config.new_service("opensubtitles")
        sources = subhub.build_sources(H({}), cfg_with(svc))
        res, _ = subhub.search_all(subhub.Query(title="Le Charles", season=1, episode=2, languages=["he"]), sources)
        self.assertEqual([(r.lang, r.ref["file_id"]) for r in res], [("fr", 5)])
        self.assertTrue(any("languages=" not in c for c in calls))

    def test_download_fixes_fps_and_reports_quota(self):
        subhub_config.os.environ["OPENSUBTITLES_API_KEY"] = "k"
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "Movie.mkv"
            video.write_bytes(make_mkv([]))          # 23.976 fps
            http = FakeHttp({"https://api.opensubtitles.com/api/v1/download":
                             {"link": "https://dl.example/x.srt", "remaining": 7, "reset_time": "11 hours"},
                             "https://dl.example/x.srt": SRT.encode()})
            svc = subhub_config.new_service("opensubtitles")
            svc["id"] = "opensubtitles"
            subhub_config.save(cfg_with(svc))
            tok = subhub.Result("opensubtitles", "en", "Movie", {"file_id": 1, "fps": 25.0}).token()
            buf, old = io.StringIO(), sys.stdout
            sys.stdout = buf
            try:
                subhub.action_download({"token": tok, "media_uri": video.as_uri()}, http, Path(d) / "data")
            finally:
                sys.stdout = old
                subhub_config.CONFIG_PATH.unlink()
            out = buf.getvalue()
            self.assertIn("frame rate fixed (25 -> 23.976 fps)", out)
            self.assertIn("Q\tOpenSubtitles\t7\t11 hours", out)
            self.assertIn("00:00:01,043 --> 00:00:02,085", (Path(d) / "Movie.srt").read_text(encoding="utf-8-sig"))

    def test_batch(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            for n in ("Show.S01E01.WEB-GRP.mkv", "Show.S01E02.WEB-GRP.mkv", "Show.S01E03.WEB-GRP.mkv"):
                (folder / n).write_bytes(b"")
            (folder / "Show.S01E03.WEB-GRP.srt").write_text("x")          # already has one

            class Src:
                type_, name, label, needs_imdb = "fake", "fake", "Fake", False

                def available(self):
                    return True, ""

                def search(self, q):
                    if q.episode == 1:
                        return [subhub.Result("fake", "he", "Show.S01E01.WEB-GRP", {"id": 1})]
                    return [subhub.Result("fake", "he", "Other.Release-XYZ", {"id": 2})]   # no good match

                def download(self, ref):
                    return SRT.encode()
            old_build, old_sleep = subhub.build_sources, subhub.time.sleep
            subhub.build_sources = lambda http, cfg=None, ids=None: {"fake": Src()}
            subhub.time.sleep = lambda s: None
            out = io.StringIO()
            old = sys.stdout
            sys.stdout = out
            try:
                subhub.action_batch({"media_uri": (folder / "Show.S01E01.WEB-GRP.mkv").as_uri(),
                                     "languages": ["he"]}, FakeHttp({}), folder / "data")
            finally:
                sys.stdout = old
                subhub.build_sources, subhub.time.sleep = old_build, old_sleep
            self.assertTrue((folder / "Show.S01E01.WEB-GRP.srt").is_file())
            self.assertFalse((folder / "Show.S01E02.WEB-GRP.srt").exists())
            status = (folder / "data" / "batch_status.txt").read_text(encoding="utf-8")
            self.assertIn("1 loaded, 1 without a good match, 1 already had subtitles", status)


class ExportImportTests(unittest.TestCase):
    def test_export_has_no_secrets_and_import_keeps_existing(self):
        a = subhub_config.new_service("subdl")
        a["id"] = "subdl"
        subhub_config.set_secret(a, "api_key", "keep-me-123")
        cfg = cfg_with(a)
        exported = subhub_config.export_config(cfg)
        self.assertNotIn("keep-me", json.dumps(exported))
        self.assertNotIn("fake:", json.dumps(exported))
        exported["services"][0]["name"] = "SubDL renamed"
        g = subhub_config.new_service("generic", "New site")
        g["id"] = "generic-abc"
        g["url"] = "http://insecure.example"
        exported["services"].append(subhub_config.export_config(cfg_with(g))["services"][0])
        updated, added, problems = subhub_config.import_config(cfg, exported)
        self.assertEqual((updated, added), (1, 1))
        self.assertEqual(cfg["services"][0]["name"], "SubDL renamed")
        self.assertEqual(subhub_config.get_secret(cfg["services"][0], "api_key"), "keep-me-123")
        self.assertFalse(cfg["services"][1]["enabled"])
        self.assertTrue(problems)

    def test_import_rejects_other_files(self):
        with self.assertRaises(subhub_config.ConfigError):
            subhub_config.import_config(cfg_with(), {"services": []})


class MovieSubtitlesOrgTests(unittest.TestCase):
    SEARCH = ('<a href="/movie-12199.html">Paddington (2015)</a><br>'
              '<a href="/movie-23716.html">Paddington 2 (2017)</a>')
    MOVIE = ('<tr><td><a href="/subtitle-90396.html" title="Download english subtitles"><div class="subtitle">'
             '<div style="margin-bottom:0.5em; padding:3px;"><img src="images/flags/en.gif" width="18" height="12" '
             'alt="en" border=0 hspace=4><a href="/subtitle-90396.html"><b>Paddington 2 2017 english subtitles '
             '(WEB.ShAaNiG)</b><div style="float:right; margin:0 2px;"><span style="color:black; font-weight:bold">'
             '<span style="color:red">89</span>/<span style="color:green">46</span></span></div>'
             '<img src="images/flags/gr.gif" alt="gr" border=0><a href="/subtitle-90400.html"><b>Paddington 2 greek '
             'subtitles (BluRay)</b>')

    def test_search_and_download(self):
        class H(FakeHttp):
            def request(self, url, **kw):
                self.calls.append((url, kw.get("method"), kw.get("form")))
                if url.endswith("/search.php"):
                    return MovieSubtitlesOrgTests.SEARCH.encode()
                if url.endswith("/download-90396.html"):
                    return b"PK\x03\x04zip"
                raise subhub.SubHubError("HTTP error 404")

            def get_text(self, url, **kw):
                self.calls.append((url, None, None))
                return MovieSubtitlesOrgTests.MOVIE if url.endswith("movie-23716.html") else ""
        http = H({})
        src = subhub.MovieSubtitlesOrg(http)
        res = src.search(subhub.Query(title="Paddington 2", year=2017, languages=["en", "el"]))
        self.assertEqual([(r.lang, r.release, r.ref, r.downloads) for r in res],
                         [("en", "WEB.ShAaNiG", {"id": 90396}, 46), ("el", "BluRay", {"id": 90400}, 0)])
        self.assertEqual(http.calls[0], ("https://www.moviesubtitles.org/search.php", "POST", {"q": "Paddington 2"}))
        self.assertTrue(src.download({"id": 90396}).startswith(b"PK"))
        self.assertEqual(src.search(subhub.Query(title="X", season=1, episode=1)), [])

    def test_migration_v4(self):
        cfg = {"version": 3, "services": [subhub_config.new_service("anthropic")]}
        self.assertTrue(subhub_config.migrate(cfg))
        self.assertEqual([s["type"] for s in cfg["services"]], ["moviesubtitles", "anthropic"])
