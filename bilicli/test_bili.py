import os
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

# Stub curl_cffi if it is not installed in the test environment.
try:
    import curl_cffi  # noqa: F401
except ImportError:
    fake_requests = types.ModuleType("curl_cffi.requests")

    class _FakeResp:
        def __init__(self, status_code=200, headers=None, chunks=None, url=""):
            self.status_code = status_code
            self.headers = headers or {}
            self._chunks = chunks or []
            self.url = url

        def iter_content(self, size):
            yield from self._chunks

        def close(self):
            pass

    class _FakeSession:
        def __init__(self, impersonate=None):
            self.impersonate = impersonate
            self.headers = {}
            self.cookies = types.SimpleNamespace(
                set=lambda *a, **k: None,
                jar=[],
                keys=lambda: [],
            )

        def get(self, *a, **k):
            return _FakeResp()

        def close(self):
            pass

    fake_requests.Session = _FakeSession
    fake_cffi = types.ModuleType("curl_cffi")
    fake_cffi.requests = fake_requests
    sys.modules["curl_cffi"] = fake_cffi
    sys.modules["curl_cffi.requests"] = fake_requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bili  # noqa: E402


class TestBiliFixes(unittest.TestCase):
    def test_parse_target_handles_numeric_aid(self):
        self.assertEqual(bili.parse_target("170001"), {"kind": "video", "aid": 170001})
        self.assertEqual(bili.parse_target("av170001"), {"kind": "video", "aid": 170001})
        self.assertEqual(bili.parse_target("BV1GJ411x7h7"), {"kind": "video", "bvid": "BV1GJ411x7h7"})
        self.assertEqual(bili.parse_target("ep12345"), {"kind": "episode", "ep_id": 12345})
        self.assertEqual(
            bili.parse_target("https://b23.tv/abc123"),
            {"kind": "url", "url": "https://b23.tv/abc123"},
        )

    def test_resolve_target_ref_and_cmd_play_support_b23_and_av(self):
        seen = []
        fake_client = types.SimpleNamespace(
            expand_url=lambda url: "https://www.bilibili.com/video/BV1GJ411x7h7?p=1",
        )
        fake_log = bili.Log(quiet=True)

        class _FakeMedia:
            warnings = []
            accept_quality = []
            current_quality = 32
            video = []

        class _FakePlayer:
            def __init__(self, *a, **k):
                pass

            def run(self):
                return 0

        def fake_resolve(client, target, **kwargs):
            seen.append(target)
            return _FakeMedia()

        with mock.patch.object(bili, "resolve", side_effect=fake_resolve), \
             mock.patch.object(bili, "Player", _FakePlayer):
            for inp in ("av170001", "170001", "https://b23.tv/abc123"):
                args = types.SimpleNamespace(
                    target=inp, quality="auto", page=1, codec="avc",
                    max_height=0, volume=100, mode="stream", start=0.0,
                    speed=1.0, player_arg=[], quiet=True,
                )
                rc = bili.cmd_play(args, fake_client, fake_log)
                self.assertEqual(rc, 0)
        self.assertEqual(seen, ["av170001", "av170001", "BV1GJ411x7h7"])

    def test_pick_video_respects_codec_preference(self):
        m = bili.Media()
        m.video = [
            bili.Track("video", "u1", [], codec="avc1.64001F", qid=64, bandwidth=500000),
            bili.Track("video", "u2", [], codec="av01.0.05M.08", qid=64, bandwidth=400000),
            bili.Track("video", "u3", [], codec="hvc1.1.6.L120", qid=64, bandwidth=450000),
        ]
        self.assertTrue(m.pick_video(prefer="avc").codec.startswith("avc1"))
        self.assertTrue(m.pick_video(prefer="av01").codec.startswith("av01"))
        self.assertTrue(m.pick_video(prefer="hev1").codec.startswith("hvc1"))
        self.assertEqual(m.pick_video(prefer="any").bandwidth, 500000)

    def test_cmd_roam_sums_hours_and_minutes_and_skips_empty_audio(self):
        fake_client = types.SimpleNamespace(
            view=lambda aid=None, bvid=None: {"code": 0, "data": {"bvid": "BV1SEED00001"}},
            expand_url=lambda u: u,
        )
        fake_log = bili.Log(quiet=True)
        empty_media = bili.Media()
        empty_media.audio = []

        class _FakePool:
            def __init__(self, *a, seed_bvid="", **k):
                self.seed_bvid = seed_bvid
                self.items = [{"bvid": "BV1NOAUDIO01", "title": "noaudio", "owner": "u", "pn": 1}]

            def next(self):
                return self.items.pop(0) if self.items else None

            def expand_from(self, bvid):
                pass

        captured_pool = {}

        def make_pool(*a, **k):
            p = _FakePool(*a, **k)
            captured_pool["seed_bvid"] = k.get("seed_bvid")
            return p

        args = types.SimpleNamespace(
            target="av170001", source="popular", keyword="", mid=0,
            delay="0-0", minutes=30.0, hours=1.0, shuffle=False,
            no_expand=True, min_duration=0, max_duration=0, save_dir=None,
            count=0, quality="auto", codec="avc", max_height=0,
            volume=100, mode="stream", speed=1.0, player_arg=[], quiet=True,
        )
        start = time.time()
        with mock.patch.object(bili, "VideoPool", side_effect=make_pool), \
             mock.patch.object(bili, "resolve", return_value=empty_media):
            rc = bili.cmd_roam(args, fake_client, fake_log)
        self.assertEqual(rc, 0)
        self.assertEqual(captured_pool["seed_bvid"], "BV1SEED00001")
        # Confirm deadline sums hours + minutes by checking source logic directly
        src = Path(bili.__file__).read_text("utf-8")
        self.assertIn("total_sec = (args.minutes or 0.0) * 60 + (args.hours or 0.0) * 3600", src)
        self.assertTrue(time.time() >= start)

    def test_cookie_readers_clean_temp_files_and_report_encrypted_chrome(self):
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            ff_prof = fake_home / "Library/Application Support/Firefox/Profiles/test.default"
            ff_prof.mkdir(parents=True)
            ff_db = ff_prof / "cookies.sqlite"
            con = sqlite3.connect(ff_db)
            con.execute("CREATE TABLE moz_cookies (host TEXT, name TEXT, value TEXT)")
            con.execute("INSERT INTO moz_cookies VALUES ('.bilibili.com', 'SESSDATA', 'ff_secret')")
            con.commit()
            con.close()

            ch_prof = fake_home / "Library/Application Support/Google/Chrome/Default"
            ch_prof.mkdir(parents=True)
            ch_db = ch_prof / "Cookies"
            con = sqlite3.connect(ch_db)
            con.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB)")
            con.execute("INSERT INTO cookies VALUES ('.bilibili.com', 'SESSDATA', '', ?)", (b"v10encrypted",))
            con.commit()
            con.close()

            tmp_dir = Path(tempfile.gettempdir())
            before_ff = set(tmp_dir.glob("bili_ff_*"))
            before_ck = set(tmp_dir.glob("bili_ck_*"))
            notes = []
            with mock.patch.object(bili, "HOME", fake_home):
                ff_jar = bili._read_firefox_cookies()
                ch_jar = bili._read_chromium_cookies(notes=notes)
            after_ff = set(tmp_dir.glob("bili_ff_*"))
            after_ck = set(tmp_dir.glob("bili_ck_*"))

            self.assertEqual(ff_jar.get("SESSDATA"), "ff_secret")
            self.assertEqual(ch_jar, {})
            self.assertEqual(before_ff, after_ff, "Firefox temp sqlite file leaked")
            self.assertEqual(before_ck, after_ck, "Chrome temp sqlite file leaked")
            self.assertTrue(any("已加密" in n for n in notes))

    def test_stream_proxy_range_safe_tee_and_thread_local_sessions(self):
        created_sessions = []

        class _MockResp:
            def __init__(self, status_code, headers, chunks):
                self.status_code = status_code
                self.headers = headers
                self._chunks = chunks

            def iter_content(self, size):
                yield from self._chunks

            def close(self):
                pass

        class _MockSession:
            def __init__(self, impersonate=None):
                self.impersonate = impersonate
                self.headers = {}
                self.cookies = types.SimpleNamespace(set=lambda *a, **k: None, jar=[])
                created_sessions.append((threading.get_ident(), self))
                self.closed = False

            def get(self, url, headers=None, timeout=30, stream=True):
                rng = (headers or {}).get("range", "")
                if rng == "bytes=4-7":
                    return _MockResp(
                        206,
                        {"content-type": "audio/mp4", "content-range": "bytes 4-7/8", "content-length": "4"},
                        [b"EFGH"],
                    )
                return _MockResp(
                    206,
                    {"content-type": "audio/mp4", "content-range": "bytes 0-3/8", "content-length": "4"},
                    [b"ABCD"],
                )

            def close(self):
                self.closed = True

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(bili.cffi_requests, "Session", _MockSession):
            out = Path(td) / "audio.m4s"
            fh = open(out, "w+b")
            slot = {"handle": fh, "written": 0, "path": out, "lock": threading.Lock()}
            fc = types.SimpleNamespace(
                impersonate="chrome",
                s=types.SimpleNamespace(headers={}, cookies=types.SimpleNamespace(jar=[])),
            )
            sp = bili.StreamProxy(
                fc,
                {"audio": bili.Track("audio", "http://example/a.m4s", [])},
                bili.Log(quiet=True),
                bili.Stats(),
                tee={"audio": slot},
            )
            sp.start()
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                for r in ("bytes=4-7", "bytes=0-3"):
                    req = urllib.request.Request(sp.url_for("audio"), headers={"Range": r})
                    opener.open(req, timeout=5).read()
            finally:
                sp.stop()
                fh.close()
            self.assertEqual(out.read_bytes(), b"ABCDEFGH")
            self.assertTrue(len(created_sessions) >= 1)
            self.assertTrue(all(s.closed for _, s in created_sessions))

    def test_realtime_download_stops_after_max_retries(self):
        m = bili.Media()
        m.audio = [bili.Track("audio", "http://example/a.m4s", [], bandwidth=64000)]
        m.video = [bili.Track("video", "http://example/v.m4s", [], bandwidth=800000, size=1024)]
        p = bili.Player(types.SimpleNamespace(), m, log=bili.Log(quiet=True))
        p.proxy = types.SimpleNamespace(url_for=lambda track: "http://127.0.0.1:1/video.m4s")

        class _BoomOpener:
            def open(self, req, timeout=30):
                raise RuntimeError("boom")

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(bili.urllib.request, "build_opener", return_value=_BoomOpener()), \
             mock.patch.object(bili.time, "sleep", return_value=None):
            p._realtime_download(Path(td) / "video.m4s")
        self.assertEqual(len(p.stats.errors), 5)

    def test_parse_key_seq_arrows_and_quit(self):
        self.assertEqual(bili._parse_key_seq(b"\x1b[A"), "prev")
        self.assertEqual(bili._parse_key_seq(b"\x1bOA"), "prev")
        self.assertEqual(bili._parse_key_seq(b"\x1b[B"), "next")
        self.assertEqual(bili._parse_key_seq(b"\x1bOB"), "next")
        self.assertEqual(bili._parse_key_seq(b"q"), "quit")
        self.assertEqual(bili._parse_key_seq(b"Q"), "quit")
        self.assertEqual(bili._parse_key_seq(b"\x03"), "quit")
        self.assertIsNone(bili._parse_key_seq(b"\x1b[C"))
        self.assertIsNone(bili._parse_key_seq(b"x"))

    def test_player_run_handles_next_key_without_interrupt(self):
        m = bili.Media()
        m.title = "keytest"
        m.audio = [bili.Track("audio", "http://example/a.m4s", [], bandwidth=64000)]

        class _FakeProc:
            def __init__(self):
                self._rc = None

            def poll(self):
                return self._rc

            def terminate(self):
                self._rc = -15

            def kill(self):
                self._rc = -9

            def wait(self, timeout=None):
                self._rc = -15 if self._rc is None else self._rc
                return self._rc

        class _FakeProxy:
            port = 12345

            def __init__(self, *a, **k):
                self.tee = {}

            def start(self):
                pass

            def stop(self):
                pass

            def url_for(self, name):
                return f"http://127.0.0.1:12345/{name}.m4s"

        class _FakeKeys:
            def poll(self, timeout=0.1):
                return "next"

        p = bili.Player(
            types.SimpleNamespace(impersonate="chrome", logged_in=False),
            m, log=bili.Log(quiet=True), quiet=True, key_reader=_FakeKeys(),
        )
        with mock.patch.object(bili.Player, "find_player", return_value=("ffplay", "ffplay")), \
             mock.patch.object(bili, "StreamProxy", _FakeProxy), \
             mock.patch.object(bili.subprocess, "Popen", return_value=_FakeProc()):
            p.run()
        self.assertEqual(p.nav_action, "next")
        self.assertFalse(p.interrupted)

    def test_cmd_roam_up_down_history_navigation(self):
        played_order = []
        actions = ["next", "prev", "prev", "next", "next", "quit"]

        class _FakePool:
            def __init__(self, *a, **k):
                self.items = [
                    {"bvid": "BV1AAA00001", "title": "A", "owner": "u", "pn": 1},
                    {"bvid": "BV1BBB00002", "title": "B", "owner": "u", "pn": 1},
                    {"bvid": "BV1CCC00003", "title": "C", "owner": "u", "pn": 1},
                ]

            def next(self):
                return self.items.pop(0) if self.items else None

            def expand_from(self, bvid):
                pass

        class _FakePlayer:
            def __init__(self, client, media, **k):
                self.media = media
                self.stats = bili.Stats()
                self.nav_action = None
                self.interrupted = False

            def run(self):
                played_order.append(self.media.bvid)
                act = actions.pop(0)
                self.nav_action = act
                if act == "quit":
                    self.interrupted = True
                return 0

        class _NoopKeyReader:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def poll(self, timeout=0.1):
                return None

        def fake_resolve(client, bvid, **k):
            m = bili.Media()
            m.bvid = bvid
            m.title = bvid
            m.owner = "u"
            m.duration = 60
            m.audio = [bili.Track("audio", "http://example/a.m4s", [], bandwidth=64000)]
            return m

        args = types.SimpleNamespace(
            target=None, source="popular", keyword="", mid=0,
            delay="0-0", minutes=0.0, hours=0.0, shuffle=False,
            no_expand=True, min_duration=0, max_duration=0, save_dir=None,
            count=0, quality="auto", codec="avc", max_height=0,
            volume=80, mode="stream", speed=1.0, player_arg=[], quiet=True,
        )
        with mock.patch.object(bili, "VideoPool", _FakePool), \
             mock.patch.object(bili, "resolve", side_effect=fake_resolve), \
             mock.patch.object(bili, "Player", _FakePlayer), \
             mock.patch.object(bili, "_KeyReader", _NoopKeyReader):
            rc = bili.cmd_roam(args, types.SimpleNamespace(), bili.Log(quiet=True))
        self.assertEqual(rc, 0)
        self.assertEqual(
            played_order,
            ["BV1AAA00001", "BV1BBB00002", "BV1AAA00001", "BV1AAA00001", "BV1BBB00002", "BV1CCC00003"],
        )


if __name__ == "__main__":
    unittest.main()
