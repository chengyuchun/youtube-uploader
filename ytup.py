#!/usr/bin/env python3
"""ytup：用 YouTube Data API 上传视频。只依赖 Python 标准库（3.10+）。

命令行：  python3 ytup.py login|check|upload|status|thumbnail|captions|recent --help
Python：  from ytup import YouTube, UploadRequest
          YouTube("history").upload(UploadRequest(video="a.mp4", title="标题", privacy="private"))

结果是一行 JSON（stdout），进度写 stderr。用法、错误码见 README.md。

上传按步骤进行，每步写入 state/：私享上传 → 等处理完 → 封面 → 字幕 → 播放列表 → 设定时 / 公开。
中途断掉时重跑同一条命令，会从断点接着做，不会重复上传；没走到最后一步，视频就一直是私享。
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import hashlib
import http.client
import http.server
import json
import mimetypes
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path

try:
    import fcntl
except ImportError:         # Windows
    fcntl = None
    import msvcrt

HOME = Path(__file__).resolve().parent
SECRETS = Path(os.environ.get("YTUP_SECRETS", HOME / "secrets"))
STATE = Path(os.environ.get("YTUP_STATE", HOME / "state"))
API = "https://www.googleapis.com"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"   # 上传、封面、字幕、列表都够用
CHUNK = 16 * 1024 * 1024        # 必须是 256 KB 的整数倍
MIN_LEAD = dt.timedelta(minutes=10)

# 退出码（和 tools/browser-agent 的 cli.youtube 同一套含义）
ARGS, AUTH, FAILED, NETWORK, REJECTED, UNKNOWN = 2, 3, 4, 5, 6, 7


# API 本身用不了（没授权、没启用、配额用完、连不上）；和视频内容无关，调用方可以换别的方式上传
UNAVAILABLE = {"NO_CLIENT_SECRET", "BAD_CLIENT_SECRET", "LOGIN_REQUIRED", "LOGIN_DENIED", "LOGIN_TIMEOUT", "TOKEN_ERROR", "NETWORK",
               "accessNotConfigured", "SERVICE_DISABLED", "insufficientPermissions", "quotaExceeded", "rateLimitExceeded"}


class YtupError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = FAILED, **details):
        super().__init__(message)
        self.code, self.message, self.exit_code, self.details = code, message, exit_code, details


def log(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def write_json(path: Path, data: dict) -> None:
    """原子写入，仅本人可读（里面有令牌或上传会话地址）。"""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


# ---------------------------------------------------------------- HTTP

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """断点续传用 308 表示“还没传完”，不是跳转。"""
    def redirect_request(self, *_args, **_kw):
        return None


def _proxies() -> dict:
    """环境变量里没写 https 代理时用系统代理。标准库只要看到 NO_PROXY 就会忽略系统代理，所以自己判断。"""
    env = urllib.request.getproxies_environment()
    if env.get("https") or env.get("all"):
        return {"http": env.get("http") or env.get("all"), "https": env.get("https") or env["all"]}
    if sys.platform == "darwin":
        return urllib.request.getproxies_macosx_sysconf()
    if sys.platform == "win32":
        return urllib.request.getproxies_registry()
    return {}


NET_ERRORS = (urllib.error.URLError, http.client.HTTPException, OSError)


def http_call(method: str, url: str, headers: dict | None = None, body=None, timeout: int = 120):
    """返回 (状态码, 响应头, 内容)；4xx/5xx 也正常返回，只有断网才抛异常。"""
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({k: v for k, v in _proxies().items() if v}), _NoRedirect)
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.headers, e.read()


class _Part:
    """文件的一段。交给 http.client 分小块发送，超时按小块算，慢网也不会误判超时。"""
    def __init__(self, f, size: int):
        self.f, self.left = f, size

    def read(self, n: int = -1) -> bytes:
        data = self.f.read(self.left if n < 0 else min(n, self.left))
        self.left -= len(data)
        return data


HINTS = {
    "accessNotConfigured": "Google Cloud 项目没有启用 YouTube Data API v3，去控制台启用后等几分钟再试",
    "SERVICE_DISABLED": "Google Cloud 项目没有启用 YouTube Data API v3，去控制台启用后等几分钟再试",
    "quotaExceeded": "今天的 API 配额用完了，太平洋时间零点重置",
    "rateLimitExceeded": "请求太频繁，或当天的上传次数配额用完了",
    "uploadLimitExceeded": "这个频道今天的上传数量到上限了，明天再传",
    "youtubeSignupRequired": "授权的 Google 账号没有 YouTube 频道（授权时选错了频道？）",
    "insufficientPermissions": "授权范围不够，重新 login 并勾选全部权限",
}


def api_error(status: int, body: bytes) -> YtupError:
    try:
        err = json.loads(body)["error"]
        reason = next((e.get("reason") for e in err.get("errors", []) if e.get("reason")), None)
        if any(d.get("reason") == "SERVICE_DISABLED" for d in err.get("details", [])):
            reason = "SERVICE_DISABLED"
        message = re.sub(r"<[^>]+>", "", err.get("message", ""))
    except Exception:
        reason, message = None, body[:300].decode("utf-8", "replace")
    reason = reason or f"HTTP_{status}"
    if reason in HINTS:
        message = f"{HINTS[reason]}（{message}）"
    auth = status == 401 or reason in ("accessNotConfigured", "SERVICE_DISABLED", "youtubeSignupRequired", "insufficientPermissions")
    return YtupError("LOGIN_REQUIRED" if status == 401 else reason, message, AUTH if auth else REJECTED, http_status=status)


# ---------------------------------------------------------------- 授权

def client_config() -> dict:
    """OAuth 客户端：环境变量 YTUP_CLIENT_SECRET → secrets/client_secret*.json。"""
    env = os.environ.get("YTUP_CLIENT_SECRET")
    found = [Path(env)] if env else sorted(SECRETS.glob("client_secret*.json"))
    if not found or not found[0].exists():
        raise YtupError("NO_CLIENT_SECRET", f"找不到 client_secret*.json，放到 {SECRETS}/", AUTH)
    data = json.loads(found[0].read_text(encoding="utf-8"))
    if "installed" not in data:
        raise YtupError("BAD_CLIENT_SECRET", "OAuth 客户端类型必须是“桌面应用”", AUTH)
    return data["installed"]


def _token_request(conf: dict, form: dict) -> dict:
    form = {"client_id": conf["client_id"], "client_secret": conf["client_secret"], **form}
    for attempt in range(4):
        try:
            status, _, body = http_call("POST", conf["token_uri"], {"Content-Type": "application/x-www-form-urlencoded"},
                                        urllib.parse.urlencode(form).encode(), 60)
            if status < 500:
                break
            problem = f"HTTP {status}"
        except NET_ERRORS as e:
            problem = str(e)
        if attempt == 3:
            raise YtupError("NETWORK", f"连不上 Google 授权服务器：{problem}", NETWORK)
        time.sleep(2 ** attempt)
    try:
        data = json.loads(body)
    except ValueError:
        data = {}
    if status != 200:
        if data.get("error") == "invalid_grant":
            raise YtupError("LOGIN_REQUIRED", "授权已过期或被撤销，请重新 login（每 7 天就过期：OAuth 应用还是“测试”状态，见 README）", AUTH)
        raise YtupError("TOKEN_ERROR", data.get("error_description") or data.get("error") or f"HTTP {status}", AUTH)
    data["expires_at"] = time.time() + data.get("expires_in", 3600)
    return data


def login(account: str, channel_id: str | None = None, timeout: int = 600) -> dict:
    """打开浏览器授权，核对频道后保存令牌。"""
    path, conf = token_path(account), client_config()
    verifier, state = secrets.token_urlsafe(64), secrets.token_urlsafe(24)
    got: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).items()}
            ok = q.get("state") == state and ("code" in q or "error" in q)
            if ok:
                got.update(q)
            self.send_response(200 if ok else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            if ok:
                self.wfile.write("<h2>已收到授权结果，可以关掉这个页面，回到终端查看。</h2>".encode())

        def log_message(self, *_args):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
        redirect = f"http://127.0.0.1:{server.server_port}"
        url = AUTH_URL + "?" + urllib.parse.urlencode({
            "client_id": conf["client_id"], "redirect_uri": redirect, "response_type": "code", "scope": SCOPE, "state": state,
            "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode(),
            "code_challenge_method": "S256", "access_type": "offline", "prompt": "select_account consent"})
        log(f"请在浏览器里选择频道并允许授权。没有自动打开就手动访问：\n{url}")
        webbrowser.open(url)
        deadline, server.timeout = time.time() + timeout, 1
        while not got and time.time() < deadline:
            server.handle_request()
    if not got:
        raise YtupError("LOGIN_TIMEOUT", "等待授权超时", AUTH)
    if "code" not in got:
        raise YtupError("LOGIN_DENIED", f"没有授权：{got.get('error')}", AUTH)
    token = _token_request(conf, {"grant_type": "authorization_code", "code": got["code"], "redirect_uri": redirect, "code_verifier": verifier})
    if SCOPE not in token.get("scope", "").split():
        raise YtupError("LOGIN_DENIED", "没有勾选 YouTube 权限，请重新 login 并勾选", AUTH)
    yt = YouTube(account, token=token)
    ch = yt.channel()
    if channel_id and ch["id"] != channel_id:
        raise YtupError("ACCOUNT_MISMATCH", f"授权的是频道「{ch['title']}」（{ch['id']}），不是 {channel_id}；没有保存，请重新 login 选对频道", AUTH)
    token.update(channel_id=ch["id"], channel_title=ch["title"])
    write_json(path, token)
    return {"account": account, "channel_id": ch["id"], "channel_title": ch["title"]}


def token_path(account: str) -> Path:
    if not re.fullmatch(r"[\w-]+", account or ""):
        raise YtupError("BAD_ACCOUNT", "账号名只能用字母、数字、下划线、连字符", ARGS)
    return SECRETS / f"token_{account}.json"


# ---------------------------------------------------------------- 上传请求

@dataclass
class UploadRequest:
    video: str
    title: str
    description: str = ""
    tags: list[str] = field(default_factory=list)
    privacy: str = "private"                    # private / unlisted / public；有 schedule_at 时到点公开
    schedule_at: dt.datetime | None = None      # 没带时区就按本机时区
    thumbnail: str | None = None
    captions: dict[str, str] = field(default_factory=dict)      # {"zh-Hans": "a.srt"}
    playlist: str | None = None                 # 播放列表 ID 或名称（必须已存在）
    category: str | None = None                 # 分类 ID，如 27 = 教育；不填用默认
    language: str | None = None                 # 标题、描述和音轨的语言，如 en
    made_for_kids: bool = False
    synthetic: bool | None = None               # 是否声明“经过加工或合成的内容”；None = 不声明
    notify: bool = True
    allow_duplicate: bool = False
    processing_timeout: int = 1800

    def check(self) -> None:
        def bad(message):
            raise YtupError("INVALID_ARGUMENT", message, ARGS)
        self.title = self.title.strip()
        self.description = self.description.strip()
        self.tags = [t.strip() for t in self.tags if t.strip()]
        if not 1 <= len(self.title) <= 100 or "\n" in self.title:
            bad(f"标题要 1～100 字、单行，现在 {len(self.title)} 字")
        if max(len(self.description), len(self.description.encode())) > 5000:
            bad("描述超过 5000 字节")
        if re.search("[<>]", self.title + self.description):
            bad("标题和描述不能有 < 或 >")
        size = sum(len(t) + (2 if " " in t else 0) for t in self.tags) + max(len(self.tags) - 1, 0)
        if size > 500:
            bad(f"标签总长 {size}，上限 500（带空格的标签多算 2）")
        if self.privacy not in ("private", "unlisted", "public"):
            bad(f"privacy 不认识：{self.privacy}")
        for f in [self.video, self.thumbnail, *self.captions.values()]:
            if f and (not Path(f).is_file() or not Path(f).stat().st_size):
                bad(f"文件不存在或是空的：{f}")
        if self.thumbnail:
            check_image(self.thumbnail)
        if self.schedule_at:
            self.schedule_at = self.schedule_at.astimezone(dt.timezone.utc)
            check_lead(self.schedule_at)

    @property
    def stage(self) -> str:
        return "scheduled" if self.schedule_at else {"public": "published"}.get(self.privacy, self.privacy)

    def snippet(self) -> dict:
        s = {"title": self.title, "description": self.description, "tags": self.tags}
        if self.category:
            s["categoryId"] = self.category
        if self.language:
            s.update(defaultLanguage=self.language, defaultAudioLanguage=self.language)
        return s


def started(video: str, channel_id: str | None) -> bool:
    """这个文件是否已经开始经 API 上传：是的话只能重跑接着传，换别的方式会传两遍。"""
    for path in STATE.glob(f"{sha256(video)[:20]}_{channel_id or '*'}.json"):
        st = json.loads(path.read_text(encoding="utf-8"))
        if st.get("session") or st.get("video_id"):
            return True
    return False


def check_lead(at: dt.datetime) -> None:
    if at < dt.datetime.now(dt.timezone.utc) + MIN_LEAD:    # API 收到过去的时间会立即公开，必须拦住
        raise YtupError("SCHEDULE_TOO_SOON", f"定时时间 {at.astimezone():%Y-%m-%d %H:%M} 已过或不到 10 分钟，没有设置定时；换个时间重跑", ARGS)


def check_image(path: str) -> str:
    p = Path(path)
    if not p.is_file():
        raise YtupError("INVALID_ARGUMENT", f"封面不存在：{path}", ARGS)
    with p.open("rb") as f:
        head = f.read(8)
    mime = "image/png" if head == b"\x89PNG\r\n\x1a\n" else "image/jpeg" if head[:3] == b"\xff\xd8\xff" else None
    if not mime or p.stat().st_size > 50 * 1024 * 1024:
        raise YtupError("INVALID_ARGUMENT", "封面必须是 50 MB 以内的 jpg / png", ARGS)
    return mime


def sha256(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest() if hasattr(hashlib, "file_digest") else _sha_loop(f)


def _sha_loop(f) -> str:        # Python 3.10
    h = hashlib.sha256()
    while block := f.read(1 << 20):
        h.update(block)
    return h.hexdigest()


# ---------------------------------------------------------------- 客户端

class YouTube:
    def __init__(self, account: str = "default", token: dict | None = None, channel_id: str | None = None):
        self.account, self.path = account, token_path(account)
        if token is None:
            if not self.path.exists():
                raise YtupError("LOGIN_REQUIRED", f"账号 {account} 还没授权，先运行 login --account {account}", AUTH)
            token = json.loads(self.path.read_text(encoding="utf-8"))
        self.token = token
        if channel_id and token.get("channel_id") != channel_id:
            raise YtupError("ACCOUNT_MISMATCH", f"账号 {account} 授权的是频道 {token.get('channel_id')}，不是 {channel_id}", AUTH)

    def _auth(self, refresh: bool = False) -> dict:
        if refresh or time.time() > self.token.get("expires_at", 0) - 120:
            if not self.token.get("refresh_token"):
                raise YtupError("LOGIN_REQUIRED", "没有可用的授权，请重新 login", AUTH)
            self.token.update(_token_request(client_config(), {"grant_type": "refresh_token", "refresh_token": self.token["refresh_token"]}))
            if self.token.get("channel_id"):        # login 过程中还没核对频道，不落盘
                write_json(self.path, self.token)
        return {"Authorization": f"Bearer {self.token['access_token']}"}

    def call(self, method: str, path: str, params: dict, body: bytes | None = None, ctype: str = "application/json; charset=UTF-8",
             headers: dict | None = None, retry: bool = True):
        """一次 API 调用，返回 (响应头, JSON)。retry=False 用于重发会产生重复内容的请求。"""
        url, refreshed, attempt = f"{API}{path}?{urllib.parse.urlencode(params)}", False, 0
        while True:
            h = {**self._auth(), **({"Content-Type": ctype} if body is not None else {}), **(headers or {})}
            try:
                status, rh, data = http_call(method, url, h, body)
            except NET_ERRORS as e:
                status, problem = 0, str(e)
            else:
                if status < 300:
                    return rh, json.loads(data) if data else {}
                if status == 401 and not refreshed:
                    self._auth(refresh=True)
                    refreshed = True
                    continue
                if status < 500:
                    raise api_error(status, data)
                problem = f"HTTP {status}"
            attempt += 1
            if not retry or attempt > 4:
                raise YtupError("NETWORK", f"访问 YouTube API 失败：{problem}", NETWORK)
            time.sleep(2 ** attempt)

    def get(self, resource: str, **params) -> dict:
        return self.call("GET", f"/youtube/v3/{resource}", params)[1]

    # ---- 读取
    def channel(self) -> dict:
        items = self.get("channels", part="snippet,contentDetails", mine="true").get("items")
        if not items:
            raise YtupError("youtubeSignupRequired", HINTS["youtubeSignupRequired"], AUTH)
        return {"id": items[0]["id"], "title": items[0]["snippet"]["title"], "uploads": items[0]["contentDetails"]["relatedPlaylists"]["uploads"]}

    def video(self, video_id: str) -> dict:
        items = self.get("videos", part="snippet,status,processingDetails", id=video_id).get("items")
        if not items:
            raise YtupError("VIDEO_NOT_FOUND", f"频道里找不到视频 {video_id}（被删除了？）", UNKNOWN, video_id=video_id)
        return items[0]

    def recent(self, limit: int = 50) -> list[dict]:
        """最近上传的视频，含私享和定时。"""
        uploads, ids, page = self.channel()["uploads"], [], None
        while len(ids) < limit:
            try:
                r = self.get("playlistItems", part="contentDetails", playlistId=uploads, maxResults=min(50, limit - len(ids)),
                             **({"pageToken": page} if page else {}))
            except YtupError as e:
                if e.code == "playlistNotFound":    # 一个视频都没有的新频道
                    break
                raise
            ids += [i["contentDetails"]["videoId"] for i in r.get("items", [])]
            page = r.get("nextPageToken")
            if not page:
                break
        out = []
        for i in range(0, len(ids), 50):
            out += [describe(v) for v in self.get("videos", part="snippet,status", id=",".join(ids[i:i + 50]), maxResults=50).get("items", [])]
        return out

    def find_playlist(self, name: str) -> str:
        page = None
        while True:
            r = self.get("playlists", part="snippet", mine="true", maxResults=50, **({"pageToken": page} if page else {}))
            for p in r.get("items", []):
                if name in (p["id"], p["snippet"]["title"]):
                    return p["id"]
            page = r.get("nextPageToken")
            if not page:
                raise YtupError("PLAYLIST_NOT_FOUND", f"频道里没有播放列表：{name}", ARGS)

    # ---- 写入
    def set_thumbnail(self, video_id: str, image: str) -> None:
        mime = check_image(image)
        self.call("POST", "/upload/youtube/v3/thumbnails/set", {"videoId": video_id, "uploadType": "media"}, Path(image).read_bytes(), mime)

    def add_captions(self, video_id: str, tracks: dict[str, str]) -> dict:
        """已有的语言跳过，所以可以放心重跑。"""
        have = {c["snippet"]["language"].lower() for c in self.get("captions", part="snippet", videoId=video_id).get("items", [])
                if c["snippet"].get("trackKind") != "asr"}
        done = {}
        for lang, path in tracks.items():
            if lang.lower() in have:
                done[lang] = "already_present"
                continue
            meta = json.dumps({"snippet": {"videoId": video_id, "language": lang, "name": "", "isDraft": False}})
            mark = "ytup" + secrets.token_hex(16)
            body = (f"--{mark}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{meta}\r\n"
                    f"--{mark}\r\nContent-Type: application/octet-stream\r\n\r\n").encode() + Path(path).read_bytes() + f"\r\n--{mark}--\r\n".encode()
            self.call("POST", "/upload/youtube/v3/captions", {"part": "snippet", "uploadType": "multipart"}, body,
                      f"multipart/related; boundary={mark}", retry=False)
            done[lang] = "ok"
        return done

    def set_status(self, video_id: str, privacy: str, schedule_at: dt.datetime | None, synthetic: bool | None = None) -> dict:
        """设可见性或定时，再读回来核对。videos.update 会重置没写的字段，所以先带上现有的值。"""
        old = self.video(video_id)["status"]
        status = {k: old[k] for k in ("embeddable", "license", "publicStatsViewable", "selfDeclaredMadeForKids") if k in old}
        status["privacyStatus"] = "private" if schedule_at else privacy
        if synthetic is not None:
            status["containsSyntheticMedia"] = synthetic
        if schedule_at:
            check_lead(schedule_at)
            status["publishAt"] = schedule_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.call("PUT", "/youtube/v3/videos", {"part": "status"}, json.dumps({"id": video_id, "status": status}).encode())
        now = {}
        for wait in (1, 3, 6, 10):
            now = self.video(video_id)["status"]
            when = now.get("publishAt")
            if now["privacyStatus"] == status["privacyStatus"] and (not schedule_at or (when and parse_time(when) == schedule_at.replace(microsecond=0))):
                return now
            time.sleep(wait)
        raise YtupError("STATUS_UNVERIFIED", f"已提交可见性 / 定时，但读回来是 {now.get('privacyStatus')}、{now.get('publishAt')}；"
                        "请到 YouTube Studio 核对（如果被锁定为私享，说明 API 项目需要提审）", UNKNOWN, video_id=video_id)

    # ---- 上传
    def upload(self, req: UploadRequest) -> dict:
        req.check()
        channel = self.channel()
        if self.token.get("channel_id") not in (None, channel["id"]):
            raise YtupError("ACCOUNT_MISMATCH", f"当前授权的频道变成了 {channel['id']}", AUTH)
        playlist = self.find_playlist(req.playlist) if req.playlist else None
        digest = sha256(req.video)
        path = STATE / f"{digest[:20]}_{channel['id']}.json"
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with lock(path.with_suffix(".lock")):
            st = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            if st.get("done"):
                if not req.allow_duplicate:
                    raise YtupError("DUPLICATE_UPLOAD", f"这个文件已经传过：https://youtu.be/{st['video_id']}（确实要再传一遍才加 --allow-duplicate）",
                                    UNKNOWN, video_id=st["video_id"])
                st = {}
            meta = {"snippet": req.snippet(), "made_for_kids": req.made_for_kids, "notify": req.notify}
            if req.allow_duplicate and st.get("video_id"):
                st = {}
            if st.get("video_id") and st["meta"] != meta:
                raise YtupError("METADATA_CHANGED", f"这个文件已传成私享视频 {st['video_id']}，但这次的标题 / 描述 / 标签不同。"
                                "请在 Studio 改好，或删掉那个视频后加 --allow-duplicate 重传", UNKNOWN, video_id=st["video_id"])
            save = lambda: write_json(path, st)
            if not st.get("video_id"):
                self._transfer(req, meta, st, save, digest)
            try:
                return self._finish(req, st, save, playlist, path, channel)
            except YtupError as e:
                e.details.setdefault("video_id", st["video_id"])
                raise

    def _transfer(self, req: UploadRequest, meta: dict, st: dict, save, digest: str) -> None:
        """断点续传，成功后 st["video_id"] 有值。"""
        size, video = Path(req.video).stat().st_size, None
        mime = mimetypes.guess_type(req.video)[0] or "application/octet-stream"
        if not mime.startswith("video/"):
            mime = "application/octet-stream"
        offset = 0
        if st.get("session"):
            found = self._probe(st["session"], size)
            if found is None:
                if st.get("last_sent") and not req.allow_duplicate:
                    raise YtupError("UPLOAD_OUTCOME_UNKNOWN", "上次最后一段已发出但没收到结果，上传会话又已过期。请到 YouTube Studio 看视频在不在；"
                                    "确认不在再加 --allow-duplicate 重传", UNKNOWN)
                st.clear()
            elif isinstance(found, dict):
                video = found
                if st["meta"] != meta:
                    st.update(video_id=video["id"])
                    save()
                    raise YtupError("METADATA_CHANGED", f"上次其实已经传完（{video['id']}，私享），但这次的标题 / 描述 / 标签不同，请在 Studio 处理",
                                    UNKNOWN, video_id=video["id"])
            elif st["meta"] != meta:
                st.clear()                      # 没传完的会话不会产生视频，直接重开
            else:
                offset = found
                log(f"接着上次的进度：{offset * 100 // size}%")
        if not st.get("session"):
            if not req.allow_duplicate:
                same = [v for v in self.recent(50) if norm(v["title"]) == norm(req.title)]
                if same:
                    raise YtupError("DUPLICATE_TITLE", f"频道里已有同名视频 {same[0]['video_id']}（{same[0]['visibility']}）；确实要传才加 --allow-duplicate",
                                    UNKNOWN, video_id=same[0]["video_id"], matches=same)
            # 先一律私享：全部步骤成功后才公开 / 定时。privacyStatus 不写的话 API 默认公开。
            status = {"privacyStatus": "private", "selfDeclaredMadeForKids": req.made_for_kids}
            if req.synthetic is not None:
                status["containsSyntheticMedia"] = req.synthetic
            headers, _ = self.call("POST", "/upload/youtube/v3/videos",
                                   {"uploadType": "resumable", "part": "snippet,status", "notifySubscribers": str(req.notify).lower()},
                                   json.dumps({"snippet": req.snippet(), "status": status}).encode(),
                                   headers={"X-Upload-Content-Length": str(size), "X-Upload-Content-Type": mime})
            st.update(session=headers["Location"], meta=meta, sha256=digest, video=str(Path(req.video).resolve()), created=time.time())
            save()
        errors = 0
        with open(req.video, "rb") as f:
            while video is None:
                end = min(offset + CHUNK, size)
                if end == size and not st.get("last_sent"):
                    st["last_sent"] = True
                    save()
                f.seek(offset)
                began, body, rh = time.time(), b"", {}
                try:
                    status, rh, body = http_call("PUT", st["session"], {
                        **self._auth(), "Content-Type": mime, "Content-Length": str(end - offset),
                        "Content-Range": f"bytes {offset}-{end - 1}/{size}"}, _Part(f, end - offset), 180)
                except NET_ERRORS as e:
                    status, problem = 0, str(e)
                else:
                    problem = f"HTTP {status}"
                if status in (200, 201):
                    video = json.loads(body)
                elif status == 308:
                    new, errors = _received(rh), 0
                    log(f"已上传 {new * 100 // size}%（{(new - offset) / 1048576 / max(time.time() - began, .01):.1f} MB/s）")
                    offset = new
                elif status and status < 500 and status not in (401, 404, 408, 410, 429):
                    st.clear()                  # 被明确拒绝，会话作废
                    save()
                    raise api_error(status, body)
                else:
                    errors += 1
                    if errors > 8:
                        raise YtupError("NETWORK", f"上传中断（{problem}），已传 {offset * 100 // size}%；重跑同一条命令会接着传", NETWORK)
                    log(f"连接中断（{problem}），{min(2 ** errors, 60)} 秒后续传")
                    time.sleep(min(2 ** errors, 60))
                    if status == 401:
                        self._auth(refresh=True)
                    try:
                        found = self._probe(st["session"], size)
                    except YtupError as e:
                        if e.code != "NETWORK":
                            raise
                        continue
                    if found is None:
                        raise YtupError("UPLOAD_OUTCOME_UNKNOWN" if st.get("last_sent") else "SESSION_EXPIRED", "上传会话失效，重跑同一条命令",
                                        UNKNOWN if st.get("last_sent") else NETWORK)
                    if isinstance(found, dict):
                        video = found
                    else:
                        errors = 0 if found > offset else errors
                        offset = found
        st["video_id"] = video["id"]
        st.pop("session", None)
        save()
        log(f"上传完成：https://youtu.be/{video['id']}（目前私享）")

    def _probe(self, session: str, size: int):
        """问服务器收到了多少：已完成 → 视频 dict；未完成 → 字节数；会话过期 → None。"""
        for attempt in range(4):
            try:
                status, rh, body = http_call("PUT", session, {**self._auth(), "Content-Length": "0", "Content-Range": f"bytes */{size}"}, b"", 60)
            except NET_ERRORS:
                status = 0
            if status in (200, 201):
                return json.loads(body)
            if status == 308:
                return _received(rh)
            if status in (404, 410):
                return None
            if status == 401:
                self._auth(refresh=True)
            elif status and status < 500 and status != 429:
                raise api_error(status, body)
            time.sleep(2 ** attempt)
        raise YtupError("NETWORK", "查不到上传进度，网络恢复后重跑同一条命令", NETWORK)

    def _wait_processed(self, video_id: str, timeout: int) -> bool:
        deadline, said = time.time() + timeout, False
        while True:
            s = self.video(video_id)["status"]
            if s["uploadStatus"] == "processed":
                return True
            if s["uploadStatus"] in ("failed", "rejected", "deleted"):
                why = s.get("rejectionReason") or s.get("failureReason") or ""
                raise YtupError("VIDEO_" + s["uploadStatus"].upper(), f"YouTube 没有接受这个视频（{why}），没有公开", REJECTED, video_id=video_id)
            if time.time() >= deadline:
                return False
            if not said:
                log("等待 YouTube 处理视频…")
                said = True
            time.sleep(10)

    def _finish(self, req: UploadRequest, st: dict, save, playlist: str | None, path: Path, channel: dict) -> dict:
        vid, warnings = st["video_id"], []
        if not self._wait_processed(vid, req.processing_timeout):
            warnings.append("等待处理超时，Shorts 的封面可能传不上")
        if req.thumbnail and not st.get("thumbnail_set"):
            try:
                self.set_thumbnail(vid, req.thumbnail)
                st["thumbnail_set"] = True
                save()
                log("封面已设置")
            except YtupError as e:              # 封面、字幕失败不挡发布，事后可以单独补
                warnings.append(f"封面没传上（{e.code}：{e.message}）")
        if req.captions and not st.get("captions_set"):
            try:
                st["captions"] = self.add_captions(vid, req.captions)
                st["captions_set"] = True
                save()
                log("字幕已上传")
            except YtupError as e:
                warnings.append(f"字幕没传完（{e.code}：{e.message}）")
        if playlist and not st.get("playlist_set"):
            try:
                self.call("POST", "/youtube/v3/playlistItems", {"part": "snippet"}, json.dumps({"snippet": {
                    "playlistId": playlist, "resourceId": {"kind": "youtube#video", "videoId": vid}}}).encode(), retry=False)
                st["playlist_set"] = True
                save()
            except YtupError as e:
                warnings.append(f"没加进播放列表（{e.code}：{e.message}）")
        if req.schedule_at or req.privacy != "private":
            self.set_status(vid, req.privacy, req.schedule_at, req.synthetic)
        st.update(done=True, stage=req.stage, schedule_at=req.schedule_at and req.schedule_at.isoformat())
        save()
        for w in warnings:
            log("⚠ " + w)
        return {"stage": req.stage, "video_id": vid, "video_url": f"https://youtu.be/{vid}", "channel_id": channel["id"],
                "schedule_at": st["schedule_at"], "thumbnail_set": bool(st.get("thumbnail_set")), "captions": st.get("captions", {}),
                "warnings": warnings, "state_file": str(path)}


def _received(headers) -> int:
    m = re.search(r"(\d+)$", headers.get("Range") or "")
    return int(m.group(1)) + 1 if m else 0


def norm(title: str) -> str:
    return " ".join(title.split()).casefold()


def parse_time(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(re.sub(r"Z$", "+00:00", text))


def describe(v: dict) -> dict:
    s = v["status"]
    at = s.get("publishAt")
    scheduled = s["privacyStatus"] == "private" and at and parse_time(at) > dt.datetime.now(dt.timezone.utc)
    return {"video_id": v["id"], "title": v["snippet"]["title"], "visibility": "scheduled" if scheduled else s["privacyStatus"],
            "publish_at": at if scheduled else None, "uploaded_at": v["snippet"]["publishedAt"], "upload_status": s.get("uploadStatus")}


@contextlib.contextmanager
def lock(path: Path):
    with open(path, "w") as f:
        try:
            if fcntl:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise YtupError("BUSY", "另一个进程正在上传这个文件", FAILED) from None
        yield


# ---------------------------------------------------------------- 命令行

def _text(value, file, name, required=False):
    if value is not None and file:
        raise YtupError("INVALID_ARGUMENT", f"--{name} 和 --{name}-file 只能写一个", ARGS)
    if file:
        try:
            value = Path(file).read_text(encoding="utf-8-sig")
        except OSError as e:
            raise YtupError("INVALID_ARGUMENT", str(e), ARGS) from None
    if required and not (value or "").strip():
        raise YtupError("INVALID_ARGUMENT", f"缺少 --{name} 或 --{name}-file", ARGS)
    return value or ""


def _tracks(items) -> dict:
    out = {}
    for item in items or []:
        lang, _, path = item.partition("=")
        if not path or not Path(path).is_file():
            raise YtupError("INVALID_ARGUMENT", f"字幕写法是 语言=文件，且文件要存在：{item}", ARGS)
        out[lang] = path
    return out


def _schedule(text):
    if not text:
        return None
    try:
        return parse_time(text)
    except ValueError:
        raise YtupError("INVALID_ARGUMENT", f"时间格式不对：{text}（例：2026-12-20T15:00-05:00）", ARGS) from None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ytup", description="用 YouTube Data API 上传视频")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, text):
        c = sub.add_parser(name, help=text, description=text)
        c.add_argument("--account", default="default", help="授权时起的名字，默认 default")
        c.add_argument("--channel-id", help="核对频道，不是这个频道就停下")
        return c
    add("login", "打开浏览器授权（每个频道一次）")
    add("check", "授权是否可用、是哪个频道")
    u = add("upload", "上传视频；默认私享")
    u.add_argument("--video", required=True)
    u.add_argument("--title")
    u.add_argument("--title-file")
    u.add_argument("--description")
    u.add_argument("--description-file")
    u.add_argument("--tags", default="", help="逗号分隔")
    u.add_argument("--privacy", choices=("private", "unlisted", "public"), default="private")
    u.add_argument("--schedule-at", help="到点自动公开，ISO 时间，如 2026-12-20T15:00-05:00；没写时区按本机")
    u.add_argument("--thumbnail", help="jpg / png")
    u.add_argument("--captions", action="append", metavar="语言=文件.srt", help="可重复，如 zh-Hans=a.srt")
    u.add_argument("--playlist", help="已有播放列表的名称或 ID")
    u.add_argument("--category", help="分类 ID，如 27 教育、24 娱乐")
    u.add_argument("--language", help="标题、描述和音轨的语言，如 en")
    u.add_argument("--made-for-kids", action="store_true", help="面向儿童；默认不是")
    u.add_argument("--synthetic", action="store_true", help="声明含加工 / 合成的逼真内容；默认不声明")
    u.add_argument("--no-notify", action="store_true", help="不通知订阅者")
    u.add_argument("--allow-duplicate", action="store_true", help="跳过重复检查，重新上传")
    u.add_argument("--processing-timeout", type=int, default=1800, metavar="秒")
    u.add_argument("--dry-run", action="store_true", help="只检查参数和文件，不联网")
    s = add("status", "查看一个视频的状态")
    s.add_argument("--video-id", required=True)
    t = add("thumbnail", "给已有视频换封面")
    t.add_argument("--video-id", required=True)
    t.add_argument("--thumbnail", required=True)
    c = add("captions", "给已有视频加字幕轨道，已有的语言跳过")
    c.add_argument("--video-id", required=True)
    c.add_argument("--track", action="append", required=True, metavar="语言=文件.srt")
    r = add("recent", "列出最近上传的视频，含私享和定时")
    r.add_argument("--limit", type=int, default=50)
    return p


def run(a) -> dict:
    if a.cmd == "login":
        return login(a.account, a.channel_id)
    if a.cmd == "upload":
        req = UploadRequest(
            video=a.video, title=_text(a.title, a.title_file, "title", True), description=_text(a.description, a.description_file, "description"),
            tags=a.tags.split(","), privacy=a.privacy, schedule_at=_schedule(a.schedule_at), thumbnail=a.thumbnail, captions=_tracks(a.captions),
            playlist=a.playlist, category=a.category, language=a.language, made_for_kids=a.made_for_kids, synthetic=a.synthetic or None,
            notify=not a.no_notify, allow_duplicate=a.allow_duplicate, processing_timeout=a.processing_timeout)
        req.check()
        if a.dry_run:
            return {"stage": "dry_run", "will_be": req.stage, "title": req.title, "schedule_at": req.schedule_at and req.schedule_at.isoformat()}
        return YouTube(a.account, channel_id=a.channel_id).upload(req)
    yt = YouTube(a.account, channel_id=a.channel_id)
    if a.cmd == "check":
        ch = yt.channel()
        return {"account": a.account, "channel_id": ch["id"], "channel_title": ch["title"]}
    if a.cmd == "recent":
        return {"videos": yt.recent(a.limit)}
    if a.cmd == "status":
        return describe(yt.video(a.video_id))
    if a.cmd == "thumbnail":
        yt.set_thumbnail(a.video_id, a.thumbnail)
        return {"video_id": a.video_id, "thumbnail_set": True}
    return {"video_id": a.video_id, "captions": yt.add_captions(a.video_id, _tracks(a.track))}


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):     # Windows 默认不是 UTF-8，中文会乱码或报错
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    try:
        result, code = {"success": True, "backend": "api", **run(args)}, 0
    except YtupError as e:
        result, code = {"success": False, "backend": "api", "stage": "uncertain" if e.exit_code == UNKNOWN else "failed",
                        "code": e.code, "message": e.message, **e.details}, e.exit_code
        result["api_unavailable"] = e.code in UNAVAILABLE and not (args.cmd == "upload" and started(args.video, args.channel_id))
    except KeyboardInterrupt:
        result, code = {"success": False, "backend": "api", "stage": "failed", "code": "INTERRUPTED", "message": "已中断，重跑同一条命令会接着做"}, 130
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
