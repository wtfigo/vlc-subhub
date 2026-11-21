"""Unit tests for subhub.py. Run: python -m unittest discover -s tests

All network calls are replaced by a fake HTTP client. Test data is invented.
"""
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
                with self.assertRaisesRegex(subhub.SubHubError, "WithSync"):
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
        self.assertEqual(types, ["wizdom", "podnapisi", "yify", "anthropic"])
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
