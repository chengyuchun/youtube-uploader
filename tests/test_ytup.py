"""离线测试：本地假 YouTube 服务器，不访问外网。  python3 -m unittest discover -s tests"""
import contextlib, datetime as dt, http.server, io, json, os, re, sys, tempfile, threading, time, unittest, urllib.parse
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ytup

KB256 = 256 * 1024


class Fake(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def reply(self, code, data=None, headers=None):
        b = json.dumps(data).encode() if data is not None else b""
        self.send_response(code)
        for k, v in (headers or {}).items(): self.send_header(k, v)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def handle_any(self):
        s, u = self.server, urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(u.query)); body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        s.calls.append((self.command, u.path, q, body)); name = u.path.rsplit("/", 1)[1]
        if u.path == "/token":
            return self.reply(400, {"error": "invalid_grant"}) if s.revoked else self.reply(200, {"access_token": "new", "expires_in": 3600})
        if self.headers.get("Authorization") != "Bearer new":
            return self.reply(401, {"error": {"message": "bad token"}})
        if u.path in s.fail: code, data = s.fail[u.path]; return self.reply(code, data)
        if u.path == "/session": return self.session(body)
        if u.path == "/upload/youtube/v3/videos":
            s.meta = json.loads(body); s.data = b""; return self.reply(200, headers={"Location": f"{ytup.API}/session"})
        if name == "channels":
            return self.reply(200, {"items": [{"id": "UC1", "snippet": {"title": "频道"}, "contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}]})
        if name == "playlistItems" and self.command == "GET":
            return self.reply(200, {"items": [{"contentDetails": {"videoId": i}} for i in s.videos]})
        if name == "playlists": return self.reply(200, {"items": [{"id": "PL1", "snippet": {"title": "系列"}}]})
        if name == "videos" and self.command == "GET":
            return self.reply(200, {"items": [s.videos[i] for i in q["id"].split(",") if i in s.videos]})
        if name == "videos":
            d = json.loads(body)
            if not s.locked: s.videos[d["id"]]["status"] = {**d["status"], "uploadStatus": "processed"}
            return self.reply(200, d)
        if name == "captions" and self.command == "GET": return self.reply(200, {"items": s.captions})
        return self.reply(200, {})
    do_GET = do_POST = do_PUT = handle_any
    def session(self, body):
        s = self.server; rng = self.headers["Content-Range"]; m = re.match(r"bytes (\d+)-(\d+)/(\d+)", rng)
        if s.expired: return self.reply(404)
        if m:
            assert int(m[1]) == len(s.data), "上传位置不连续"
            s.puts += 1
            if s.puts in s.drop:            # 只收下一半就断线
                s.data += body[:KB256]; self.close_connection = True; self.connection.close(); return
            s.data += body
        total = int(rng.rsplit("/", 1)[1])
        if len(s.data) < total: return self.reply(308, headers={"Range": f"bytes=0-{len(s.data) - 1}"} if s.data else {})
        v = {"id": f"vid{len(s.videos) + 1}" if not s.finished else s.finished, "snippet": {**s.meta["snippet"], "publishedAt": "2026-01-01T00:00:00Z"},
             "status": {**s.meta["status"], "uploadStatus": s.upload_status, "embeddable": True, "license": "youtube"}}
        s.finished = v["id"]; s.videos[v["id"]] = v
        if s.lose_final: s.lose_final = False; self.close_connection = True; self.connection.close(); return
        self.reply(201, v)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); d = Path(self.tmp.name)
        s = self.s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake); s.handle_error = lambda *a: None
        s.calls, s.videos, s.captions, s.fail, s.drop = [], {}, [], {}, set()
        s.data, s.puts, s.finished, s.upload_status = b"", 0, None, "processed"
        s.revoked = s.expired = s.lose_final = s.locked = False
        threading.Thread(target=s.serve_forever, daemon=True).start(); base = f"http://127.0.0.1:{s.server_port}"
        (d / "client_secret.json").write_text(json.dumps({"installed": {"client_id": "x", "client_secret": "y", "token_uri": base + "/token"}}))
        (d / "token_t.json").write_text(json.dumps({"access_token": "old", "refresh_token": "r", "expires_at": time.time() + 999, "channel_id": "UC1"}))
        self.video = d / "a.mp4"; self.video.write_bytes(os.urandom(KB256 * 5 + 77))
        self.png = d / "a.png"; self.png.write_bytes(b"\x89PNG\r\n\x1a\nxx"); self.srt = d / "a.srt"; self.srt.write_text("1\n")
        for p in (mock.patch.multiple(ytup, API=base, SECRETS=d, STATE=d / "state", CHUNK=KB256 * 2, _proxies=lambda: {}),
                  mock.patch.object(ytup.time, "sleep", lambda s: None)): p.start(); self.addCleanup(p.stop)
    def tearDown(self): self.s.shutdown(); self.s.server_close(); self.tmp.cleanup()
    def cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()): code = ytup.main([*args, "--account", "t"])
        return code, json.loads(out.getvalue())
    def up(self, *extra, title="Title"): return self.cli("upload", "--video", str(self.video), "--title", title, *extra)
    def starts(self): return [c for c in self.s.calls if c[1] == "/upload/youtube/v3/videos"]


class Upload(Base):
    at = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)).replace(microsecond=0)

    def test_full_scheduled(self):
        code, r = self.up("--schedule-at", self.at.isoformat(), "--thumbnail", str(self.png), "--captions", f"zh-Hans={self.srt}",
                          "--playlist", "系列", "--tags", "a, b", "--channel-id", "UC1")
        self.assertEqual((code, r["stage"], r["thumbnail_set"], r["captions"], r["warnings"]), (0, "scheduled", True, {"zh-Hans": "ok"}, []))
        self.assertEqual(self.s.data, self.video.read_bytes())
        self.assertEqual(self.s.meta["status"]["privacyStatus"], "private")       # 上传时必须显式私享
        self.assertEqual(self.s.meta["snippet"]["tags"], ["a", "b"])
        st = self.s.videos["vid1"]["status"]
        self.assertEqual((st["privacyStatus"], ytup.parse_time(st["publishAt"]), st["embeddable"], st["selfDeclaredMadeForKids"]), ("private", self.at, True, False))
        names = [c[1].rsplit("/", 1)[1] for c in self.s.calls if c[0] != "GET"]
        self.assertLess(names.index("set"), len(names) - 1); self.assertEqual(names[-1], "videos")       # 定时是最后一步
        self.assertEqual(self.cli("recent")[1]["videos"][0]["visibility"], "scheduled")
        if os.name != "nt": self.assertEqual(os.stat(r["state_file"]).st_mode & 0o77, 0)

    def test_default_private_and_public(self):
        self.assertEqual(self.up()[1]["stage"], "private"); self.assertFalse([c for c in self.s.calls if c[0] == "PUT" and c[1].endswith("v3/videos")])
        self.s.finished = None
        self.video.write_bytes(os.urandom(99)); self.assertEqual(self.up("--privacy", "public", title="B")[1]["stage"], "published")
        self.assertEqual(self.s.videos["vid2"]["status"]["privacyStatus"], "public")

    def test_drop_resumes_midway(self):
        self.s.drop = {2}; self.assertEqual(self.up()[0], 0); self.assertEqual(self.s.data, self.video.read_bytes()); self.assertEqual(len(self.starts()), 1)

    def test_rerun_resumes_and_lost_final_reply(self):
        self.s.drop = set(range(1, 99))
        with mock.patch.object(ytup.YouTube, "_probe", side_effect=ytup.YtupError("NETWORK", "x", 5)): self.assertEqual(self.up()[0], 5)
        self.s.drop = set(); self.s.lose_final = True
        self.assertEqual(self.up()[0], 0); self.assertEqual((len(self.starts()), len(self.s.videos)), (1, 1)); self.assertEqual(self.s.data, self.video.read_bytes())

    def test_duplicates(self):
        self.up(); self.assertEqual((self.up()[0], self.up()[1]["code"]), (7, "DUPLICATE_UPLOAD"))
        self.video.write_bytes(b"other"); self.assertEqual(self.up(title="title ")[1]["code"], "DUPLICATE_TITLE")
        self.s.finished = None; self.assertEqual(self.up("--allow-duplicate")[0], 0); self.assertEqual(len(self.starts()), 2)

    def test_expired_session(self):
        self.s.fail["/session"] = (503, {})
        self.assertEqual(self.up()[0], 5); self.s.fail.clear(); self.s.expired = True
        self.assertEqual(self.up()[1]["code"], "SESSION_EXPIRED"); self.s.expired = False      # 没发过最后一段，可以重来
        self.assertEqual(self.up()[0], 0)

    def test_rejected_stays_private(self):
        self.s.upload_status = "rejected"; code, r = self.up("--privacy", "public")
        self.assertEqual((code, r["code"], r["video_id"]), (6, "VIDEO_REJECTED", "vid1")); self.assertEqual(self.s.videos["vid1"]["status"]["privacyStatus"], "private")

    def test_failed_schedule_continues_without_reupload(self):
        self.s.fail["/youtube/v3/videos"] = (403, {"error": {"errors": [{"reason": "quotaExceeded"}], "message": "q"}})
        code, r = self.up("--schedule-at", self.at.isoformat()); self.assertEqual((code, r["code"], r["video_id"]), (6, "quotaExceeded", "vid1"))
        self.s.fail.clear(); later = self.at + dt.timedelta(days=1)
        self.assertEqual(self.up("--schedule-at", later.isoformat())[1]["stage"], "scheduled"); self.assertEqual(len(self.starts()), 1)
        self.assertEqual(ytup.parse_time(self.s.videos["vid1"]["status"]["publishAt"]), later)

    def test_api_unavailable_only_before_upload_starts(self):
        token = ytup.SECRETS / "token_t.json"; saved = token.read_text(); token.unlink()
        self.assertEqual((self.up()[1]["code"], self.up()[1]["api_unavailable"]), ("LOGIN_REQUIRED", True)); token.write_text(saved)
        quota = (403, {"error": {"errors": [{"reason": "quotaExceeded"}], "message": "q"}})
        self.s.fail["/upload/youtube/v3/videos"] = quota; self.assertTrue(self.up()[1]["api_unavailable"]); self.s.fail.clear()
        self.assertFalse(self.up(title="x" * 101)[1]["api_unavailable"])                    # 参数错误不算
        self.s.fail["/session"] = (503, {}); self.assertEqual((self.up()[1]["code"], self.up()[1]["api_unavailable"]), ("NETWORK", False))
        token.unlink(); self.assertFalse(self.up("--channel-id", "UC1")[1]["api_unavailable"])  # 已开始传，授权又丢了

    def test_windows_lock(self):
        """没有 fcntl 时用 msvcrt；被占用就报 BUSY。"""
        calls = []; win = mock.Mock(LK_NBLCK=2, locking=lambda fd, mode, n: calls.append((mode, n)))
        with mock.patch.object(ytup, "fcntl", None), mock.patch.object(ytup, "msvcrt", win, create=True):
            self.assertEqual(self.up()[0], 0); self.assertEqual(calls, [(2, 1)])
            win.locking = mock.Mock(side_effect=OSError); self.assertEqual(self.up()[1]["code"], "BUSY")

    def test_locked_private_is_reported(self):
        self.s.locked = True; code, r = self.up("--privacy", "public"); self.assertEqual((code, r["code"], r["stage"]), (7, "STATUS_UNVERIFIED", "uncertain"))

    def test_thumbnail_failure_is_warning(self):
        self.s.fail["/upload/youtube/v3/thumbnails/set"] = (403, {"error": {"errors": [{"reason": "forbidden"}], "message": "no"}})
        code, r = self.up("--thumbnail", str(self.png)); self.assertEqual((code, r["thumbnail_set"], len(r["warnings"])), (0, False, 1))

    def test_captions_skip_existing(self):
        self.up(); self.s.captions = [{"snippet": {"language": "zh-Hans", "trackKind": "standard"}}]
        r = self.cli("captions", "--video-id", "vid1", "--track", f"zh-Hans={self.srt}", "--track", f"en={self.srt}")[1]
        self.assertEqual(r["captions"], {"zh-Hans": "already_present", "en": "ok"})

    def test_auth_errors(self):
        self.assertEqual(self.cli("check", "--channel-id", "UC2")[1]["code"], "ACCOUNT_MISMATCH")
        self.s.revoked = True; self.assertEqual((self.cli("check")[0], self.cli("check")[1]["code"]), (3, "LOGIN_REQUIRED"))

    def test_bad_arguments(self):
        past = (dt.datetime.now() - dt.timedelta(hours=1)).isoformat()
        for extra, title in (([], "x" * 101), ([], "a<b"), (["--schedule-at", past], "T"), (["--thumbnail", str(self.srt)], "T"),
                             (["--tags", "x" * 501], "T"), (["--captions", "en=none.srt"], "T"), (["--schedule-at", "tomorrow"], "T")):
            self.assertEqual(self.up(*extra, title=title)[0], 2, (extra, title))
        self.assertEqual(self.s.calls, [])


class Login(Base):
    def test_login(self):
        import urllib.request
        def browser(url):
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query)); self.assertEqual(q["code_challenge_method"], "S256")
            def go():
                o = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with contextlib.suppress(Exception): o.open(q["redirect_uri"] + "/?code=evil&state=wrong")
                o.open(q["redirect_uri"] + "/?" + urllib.parse.urlencode({"code": "c", "state": q["state"]})).read()
            threading.Thread(target=go, daemon=True).start()
        tok = {"access_token": "new", "refresh_token": "r2", "scope": ytup.SCOPE, "expires_at": time.time() + 3600}
        with mock.patch.object(ytup.webbrowser, "open", browser), mock.patch.object(ytup, "_token_request", return_value=tok) as t:
            self.assertEqual(self.cli("login", "--channel-id", "UC9")[1]["code"], "ACCOUNT_MISMATCH"); self.assertNotIn("r2", (ytup.SECRETS / "token_t.json").read_text())
            self.assertEqual(self.cli("login", "--channel-id", "UC1")[0], 0); self.assertEqual(t.call_args[0][1]["code"], "c")
        self.assertIn("r2", (ytup.SECRETS / "token_t.json").read_text())


if __name__ == "__main__": unittest.main()
