"""確認画面のサーバー（SPEC 3.6）。127.0.0.1 だけで待ち受け、合言葉・Host・Origin で確認画面以外からの書き込みを断る。"""
import gzip
import hashlib
import json
import re
import secrets
import sys
import threading
import time
from datetime import date, datetime
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from x_curator import messages as M
from x_curator import analytics, discover, harness, pairing, profile, send, sources, store, xapi

JST = ZoneInfo("Asia/Tokyo")
STATIC_DIR = Path(__file__).resolve().parent / "static"
VERSION_FILE = Path(__file__).resolve().parents[1] / "VERSION"  # install が app/VERSION に書く（S2）
STATIC_NAMES = {"page.js": "text/javascript; charset=utf-8", "page.css": "text/css; charset=utf-8",
                "basecoat.css": "text/css; charset=utf-8",
                "ds-work.css": "text/css; charset=utf-8", "fc-tokens.css": "text/css; charset=utf-8",
                "fc-theme.css": "text/css; charset=utf-8", "avatar.jpg": "image/jpeg",
                # ホーム画面に追加して使う形（SPEC 3.6.2）。記録を含まないので合言葉なしで配る
                "manifest.webmanifest": "application/manifest+json", "icon-180.png": "image/png",
                "icon-192.png": "image/png", "icon-512.png": "image/png", "icon-maskable-512.png": "image/png"}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; img-src 'self'; connect-src 'self'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
MAX_BODY = 64 * 1024
COOKIE = "xc"
DEVICE_COOKIE = "xcd"   # スマートフォンの端末の合言葉（SPEC 3.6.1）
TICKET_COOKIE = "xcp"   # 登録の申し込みの札
X_TOKEN_PATH = xapi.TOKEN_PATH  # 数字の取り込みを使っているか（鍵のファイルがあるか）。試験で差し替える（CONTRACT 7.1）
def PUSH_KEYS(key_path=None):  # noqa: N802  通知の鍵の読み手（試験で差し替える）。公開の鍵だけを画面へ渡す
    from x_curator import push  # 使うときだけ読む（暗号のライブラリが無くてもほかの口は止めない）
    return push.op_keys(key_path=key_path)
MAC_ONLY = {"/api/pair/approve"}  # 端末の登録の許可だけは Mac の口だけ（SPEC 3.6.1）。照合の画面・照合・再開は登録済みの端末からも受ける（2026-12-05 清水さん、SPEC_stage3 3.6・3.7）


GZIP_MIN = 1024  # これより小さい本文は縮めない（見出しの分で得が無い）
GZIP_TYPES = {"text/html", "text/css", "text/javascript", "application/json", "application/manifest+json", "text/plain"}
IMMUTABLE = "max-age=31536000, immutable"
_STAMP = re.compile(r'((?:href|src)=")/static/([\w.-]+\.(?:css|js))"')  # page.html の CSS と JS の参照
_ASSETS: dict = {}  # 静的ファイルの中身・縮めた中身・版。ファイルの更新時刻と大きさが変われば読み直す
_ASSETS_LOCK = threading.Lock()


def _asset(static_dir: Path, name: str) -> dict:
    p = static_dir / name
    st = p.stat()
    key = (str(p), st.st_mtime_ns, st.st_size)
    with _ASSETS_LOCK:
        a = _ASSETS.get(str(p))
        if a and a["key"] == key:
            return a
    raw = p.read_bytes()
    v = hashlib.sha256(raw).hexdigest()[:12]
    a = {"key": key, "raw": raw, "gz": gzip.compress(raw, 9), "v": v, "etag": f'"{v}"'}
    with _ASSETS_LOCK:
        _ASSETS[str(p)] = a
    return a


def _same(a, b) -> bool:
    """合言葉の比べ。非 ASCII の入力でも例外にせず、偽を返す（500 でなく 403 にする）。"""
    return secrets.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, data_dir, static_dir, test_token, now, idle_timeout, port, token=None, remote=None, send_ctx=None,
                 spawn_add_url=False, host="127.0.0.1", app_url=None, feed_fetcher=None, reusable_token=False):
        super().__init__((host, port), Handler)
        # URL の追加の下書きを作る別のプロセスを起こす口。本物を起こすのは __main__ の serve が spawn_add_url=True を渡したときだけ。
        # それ以外（試験）は起こさず、候補の id を記録するだけ（試験が本物の取得と LLM を呼ばないように）
        self.spawned: list[int] = []
        self.spawn = self._spawn_add_url if spawn_add_url else self.spawned.append
        self.feed_fetcher = feed_fetcher
        self.app_url = (app_url or "").strip().rstrip("/") or None
        self.reusable_token = bool(reusable_token)
        # 段階 3 の Buffer の呼び出し口（call_buffer・key_path・notifier）。__main__ が本物を、試験が偽物を詰める。
        # 無ければキーの無い口になり、Buffer に触る操作は「読めない」で断る（止める印は書ける）
        self.send_ctx = send_ctx or {"call_buffer": None, "key_path": Path(data_dir) / ".no-buffer-key", "notifier": lambda t: None}
        self.data_dir = Path(data_dir)
        self.static_dir = Path(static_dir)
        self.test_token = test_token
        self.token = test_token or token or secrets.token_urlsafe(32)
        self.fixed_now = now
        self.idle_timeout = idle_timeout
        self.last = time.monotonic()
        self.k_used = False
        self.push_pub = None  # 通知の公開の鍵（1 回読んだら持っておく）
        # スマートフォンからの口（SPEC 3.6.1）。tailscale serve の名前と、通してよい Tailscale のログイン名。無ければ今までどおり
        self.remote = remote
        self.pid_name = "server-remote.pid" if remote else "server.pid"
        self.lock = threading.Lock()

    def now(self) -> datetime:
        return self.fixed_now or datetime.now(JST)

    def _spawn_add_url(self, cid: int) -> None:
        """x-curator add-url --candidate <id> を、サーバーから切り離した別のプロセスで起こす（下書きに 10 秒〜5 分かかるため）。"""
        import os
        import subprocess
        logs = self.data_dir.parent / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        with open(logs / "add-url.log", "a") as out:
            subprocess.Popen([sys.executable, "-m", "x_curator", "add-url", "--candidate", str(cid), "--data", str(self.data_dir)],
                             stdout=out, stderr=out, stdin=subprocess.DEVNULL, start_new_session=True, env=dict(os.environ))

    def service_actions(self):
        if self.idle_timeout and time.monotonic() - self.last > self.idle_timeout:
            (self.data_dir / self.pid_name).unlink(missing_ok=True)
            threading.Thread(target=self.shutdown, daemon=True).start()

    def serve_forever(self, poll_interval=0.1):
        super().serve_forever(poll_interval)


def make_server(data_dir, *, static_dir=STATIC_DIR, test_token=None, now=None, idle_timeout=1800, port=0, token=None,
                remote=None, send_ctx=None, spawn_add_url=False, host="127.0.0.1", app_url=None, feed_fetcher=None,
                reusable_token=False) -> Server:
    if test_token and Path(data_dir).resolve().is_relative_to((store.PROD_ROOT / "data").resolve()):
        raise SystemExit("--test は実行用の記録を開かない")
    if remote is not None and not (isinstance(remote.get("host"), str) and remote["host"].endswith(".ts.net")
                                   and isinstance(remote.get("login"), str) and remote["login"]):
        raise ValueError("remote は host（*.ts.net）と login が要る")
    return Server(data_dir, static_dir, test_token, now, idle_timeout, port, token, remote, send_ctx,
                  spawn_add_url and not test_token, host=host, app_url=app_url, feed_fetcher=feed_fetcher,
                  reusable_token=reusable_token)


def _banner(conn, day: str) -> dict:
    runs = conn.execute("select * from runs where kind='daily' order by id desc").fetchall()
    today_ok = any(r["day"] == day and r["status"] == "ok" for r in runs)
    last = runs[0] if runs else None
    # 「2 日続けて 0 件」の知らせは出さない（2026-12-02 清水さん「続けて 0 件報告もいらない」）。情報源ごとの件数は runs.counts に残る
    n_cand = conn.execute("select count(*) from candidates where day=?", (day,)).fetchone()[0]
    n_draft = conn.execute("select count(*) from candidates where day=? and draft_status='ok'", (day,)).fetchone()[0]
    return {"today_ok": today_ok, "last_status": last["status"] if last else None,
            "last_started": store.jst_minute(last["started_at"]) if last else None,
            "candidates": n_cand, "drafts": n_draft}


class Handler(BaseHTTPRequestHandler):
    server: Server
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def log_request(self, code="-", size="-"):
        # 通知の口と sw.js だけは、結果を記録に残す（実機でオンにできないときの切り分け。2026-12-04）。本文・鍵・endpoint は出さない
        p = urlsplit(self.path).path
        if p == "/sw.js" or p.startswith("/api/push/"):
            sys.stderr.write(f"{datetime.now(JST).strftime('%Y-%m-%dT%H:%M:%S')} {self.command} {p} {code}\n")
            sys.stderr.flush()

    # ── 応答 ──
    def _gzip_ok(self) -> bool:
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _send(self, status, body=b"", ctype="text/plain; charset=utf-8", extra=None, gz=None):
        """応答を返す。extra の見出しは既定（Cache-Control: no-store など）を置き換える。
        文字の応答は、受け手が gzip を受けられれば縮めて返す（iPhone までの往復と転送を減らす。2026-12-04）。
        gz は縮めた本文を先に作ってあるとき（静的ファイル）に渡す。"""
        if isinstance(body, (dict, list)):
            body, ctype = json.dumps(body, ensure_ascii=False).encode(), "application/json; charset=utf-8"
        elif isinstance(body, str):
            body = body.encode()
        h = {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
             "Cache-Control": "no-store", "Content-Type": ctype}
        h.update(extra or {})
        if len(body) >= GZIP_MIN and ctype.split(";")[0] in GZIP_TYPES:
            h["Vary"] = "Accept-Encoding"
            if self._gzip_ok():
                body = gz if gz is not None else gzip.compress(body, 6)
                h["Content-Encoding"] = "gzip"
        h["Content-Length"] = str(len(body))
        self.send_response(status)
        for k, v in h.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _not_modified(self, etag, cache):
        self.send_response(304)
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", cache)
        self.send_header("Vary", "Accept-Encoding")
        self.end_headers()

    # ── 確かめ ──
    def _via_remote(self) -> bool:
        """tailscale serve を通った要求か（Host が設定した *.ts.net の名前）。remote が無いサーバーでは常に False。"""
        r = self.server.remote
        return bool(r) and self.headers.get("Host") == r["host"]

    def _via_app_url(self) -> bool:
        if not self.server.app_url:
            return False
        p = urlsplit(self.server.app_url)
        return bool(p.netloc) and self.headers.get("Host") == p.netloc

    def _host_ok(self) -> bool:
        h = self.headers.get("Host") or ""
        return (
            h == f"127.0.0.1:{self.server.server_address[1]}"
            or h == f"localhost:{self.server.server_address[1]}"
            or self._via_remote()
            or self._via_app_url()
        )

    def _origin(self) -> str:
        if self._via_remote():
            return f"https://{self.server.remote['host']}"
        if self._via_app_url():
            return self.server.app_url
        h = self.headers.get("Host") or f"127.0.0.1:{self.server.server_address[1]}"
        return f"http://{h}"

    def _cookie(self, name):
        c = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        return c[name].value if name in c else ""

    def _identity_ok(self) -> bool:
        """tailscale serve が付ける本人の見出し。serve は手で付けた同じ見出しを上書きする（2026-12-01 実測）が、
        127.0.0.1:<port> へ直接届くプロセスは偽れるので、これだけでは通さない（端末の合言葉と組にする）。"""
        got = self.headers.get("Tailscale-User-Login") or ""
        return bool(got) and _same(got, self.server.remote["login"])

    def _authed(self, query) -> bool:
        s = self.server
        if self._via_remote():  # 本人の見出しと、登録した端末の合言葉の両方が要る
            return self._identity_ok() and pairing.device_ok(s.data_dir, self._cookie(DEVICE_COOKIE))
        if s.test_token:
            got = self.headers.get("X-Curator-Test-Token") or (query.get("k") or [None])[0]
            return bool(got) and _same(got, s.test_token)
        c = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        return COOKIE in c and _same(c[COOKIE].value, s.token)

    def _pre(self):
        self.server.last = time.monotonic()
        parts = urlsplit(self.path)
        if not self._host_ok():
            self._send(400, "bad host")
            return None
        return parts.path, parse_qs(parts.query)

    def _guard(self, fn):
        try:
            fn()
        except Exception:  # 想定外の失敗は 500 で返し、応答を落とさない（中身は logs に出す）
            import traceback
            traceback.print_exc()
            try:
                self._send(500, "internal error")
            except Exception:
                pass

    def do_GET(self):
        self._guard(self._do_get)

    def do_POST(self):
        self._guard(self._do_post)

    # ── GET ──
    def _do_get(self):
        pre = self._pre()
        if pre is None:
            return
        path, q = pre
        s = self.server
        if path == "/" and "k" in q and not s.test_token:
            if self._via_remote():
                return self._send(403, "forbidden")
            with s.lock:
                ok = (s.reusable_token or not s.k_used) and _same(q["k"][0], s.token)
                if not s.reusable_token:
                    s.k_used = s.k_used or ok
            if not ok:
                return self._send(403, "forbidden")
            return self._send(302, "", extra={"Location": "/",
                                              "Set-Cookie": f"{COOKIE}={s.token}; HttpOnly; SameSite=Strict; Path=/"})
        routes = {"/": self._page, "/api/day": self._day, "/api/slots": self._slots, "/api/handoff": self._handoff,
                  "/api/metrics": self._metrics, "/api/analytics": self._analytics, "/api/push/key": self._push_key,
                  "/api/sources": self._get_sources, "/api/profile": self._get_profile, "/api/harness": self._get_harness}
        if path == "/sw.js":
            # 通知を受ける仕組み（Service Worker）。範囲を / にするため根から配る。記録を含まないので合言葉なしで配る
            return self._send(200, (self.server.static_dir / "sw.js").read_bytes(), "text/javascript; charset=utf-8",
                              extra={"Cache-Control": "no-cache"})
        if path.startswith("/static/"):
            name = path[len("/static/"):]
            if name not in STATIC_NAMES:
                return self._send(404, "not found")
            return self._static(name, q)  # 画面の JS と CSS は記録を含まないので合言葉を求めない（SPEC 3.6）
        elif path in routes:
            handler = routes[path]
        else:
            return self._send(404, "not found")
        if path == "/" and self._via_remote() and self._identity_ok():
            return handler(q)  # 画面の HTML は記録を含まない。登録前のスマートフォンにも出し、画面が登録を案内する
        if not self._authed(q):
            if self._via_remote() and self._identity_ok() and path.startswith("/api/"):
                return self._send(403, {"reason": "pair"})
            return self._send(403, "forbidden")
        handler(q)

    def _page(self, q):
        # CSS と JS の参照に中身の版（?v=）を付けて返す。版の付いた参照は端末に 1 年取り置かせ、開くたびの取り直しを無くす。
        # 中身が変われば版が変わるので、入れ直しの後は新しい URL を取りに行く（2026-12-04 読み込みの速さ）
        sd = self.server.static_dir
        html = _STAMP.sub(lambda m: f'{m.group(1)}/static/{m.group(2)}?v={_asset(sd, m.group(2))["v"]}"'
                          if (sd / m.group(2)).exists() else m.group(0), (sd / "page.html").read_text(encoding="utf-8"))
        self._send(200, html, "text/html; charset=utf-8")

    def _static(self, name, q=None):
        a = _asset(self.server.static_dir, name)
        # 版が中身と合うときだけ長く取り置かせる。版の無い参照（アイコン・manifest・画像）は毎回、ETag で確かめさせる
        cache = IMMUTABLE if (q or {}).get("v", [None])[0] == a["v"] else "no-cache"
        if a["etag"] in (self.headers.get("If-None-Match") or ""):
            return self._not_modified(a["etag"], cache)
        self._send(200, a["raw"], STATIC_NAMES[name], extra={"Cache-Control": cache, "ETag": a["etag"]}, gz=a["gz"])

    def _conn(self):
        return store.open_db(self.server.data_dir / "state.sqlite")

    def _day(self, q):
        now = self.server.now()
        d = (q.get("d") or [now.astimezone(JST).date().isoformat()])[0]
        try:
            date.fromisoformat(d)
        except ValueError:
            return self._send(400, "bad day")
        only = (q.get("only") or [d])[0]  # カレンダーで選んだ日。候補はいつも 1 日分（無ければ今日）
        try:
            date.fromisoformat(only)
        except ValueError:
            return self._send(400, "bad day")
        conn = self._conn()
        try:
            view = store.day_view(conn, self.server.data_dir, d, now, only=only)
            for it in view.get("posted", []) + view.get("scheduled", []):  # 投稿済みの行に最新の数字を載せる（2026-12-03 清水さん）
                if it.get("state") == "投稿済み" and it.get("handoff_id"):
                    it["nums"] = analytics.latest_nums(conn, it["handoff_id"])
            last_ok = conn.execute("select ended_at from runs where kind='daily' and status='ok' order by id desc limit 1").fetchone()
            prof = profile.load_profile(conn=conn)
            body = {"now": now.astimezone(JST).strftime("%Y-%m-%dT%H:%M"), "day": d, "only": only, **view,
                    "last_success": store.jst_minute(last_ok["ended_at"]) if last_ok and last_ok["ended_at"] else None,
                    "banner": _banner(conn, d),
                    "version": VERSION_FILE.read_text().strip() if VERSION_FILE.exists() else None,
                    "slots": store.get_slots(conn), "free_slots": store.free_slots(conn, now, store.BULK_MAX),
                    "profile": {"name": prof["author_name"], "handle": prof["handle"]},
                    # スマートフォンの登録の申し込み（Mac の画面だけに出す）
                    "pair_pending": [] if self._via_remote() else pairing.pending_codes(self.server.data_dir, time.time()),
                    "send": self._send_state(conn, now)}
        finally:
            conn.close()
        self._send(200, body)

    def _send_state(self, conn, now) -> dict:
        """出す機能の状態と確認が必要の件数（SPEC_stage3 3.7）。"""
        st = store.get_send_settings(conn)
        on = bool(st["send_enabled_at"])
        n = send.check_count(conn, now) if on else 0
        reason = st["send_paused"].get("reason") or ""
        # 画面の文言はここから渡し、page.js に書かない（合意で変わる箇所を messages.py に閉じる。PLAN J6）
        texts = {"paused_band": M.BAND_PAUSED.format(reason=reason), "check_band": M.BAND_CHECK.format(n=n),
                 "pause": M.BTN_PAUSE, "resume": M.BTN_RESUME, "pause_q": M.Q_PAUSE, "pause_note": M.PAUSE_NOTE,
                 "pause_ok": M.BTN_PAUSE_OK, "timeout": M.TIMEOUT, "choices": dict(M.CHOICES), "related": M.HEAD_RELATED,
                 "foreign": M.HEAD_FOREIGN, "x_link": M.LINK_X, "show": M.BAND_SHOW, "cols": dict(M.COLS),
                 "buffer_status": dict(M.BUFFER_STATUS), "url_label": M.URL_LABEL,
                 "post_now": M.BTN_POST_NOW, "post_now_q": M.Q_POST_NOW, "post_now_ok": M.BTN_POST_NOW_OK,
                 "post_now_done": M.POST_NOW_DONE}
        return {"enabled": on, "paused": bool(st["send_paused"]["paused"]), "reason": reason, "check_count": n,
                "texts": texts}

    def _handoff(self, q):
        try:
            hid = int((q.get("id") or [""])[0])
        except ValueError:
            return self._send(400, {"reason": "bad id"})
        conn = self._conn()
        try:
            body = send.related_posts(conn, hid, data_dir=self.server.data_dir, now=self.server.now(), **self._ctx())
        except store.Conflict as e:
            return self._send(409, {"reason": e.reason})
        except store.BadInput as e:
            return self._send(400, {"reason": e.reason})
        finally:
            conn.close()
        self._send(200, body)

    def _metrics(self, q):
        """記事の 4 種類の数字（CONTRACT 7.2）。読み取りだけ。"""
        try:
            hid = int((q.get("handoff_id") or [""])[0])
        except ValueError:
            return self._send(400, {"reason": "bad handoff_id"})
        conn = self._conn()
        try:
            body = analytics.metrics_of(conn, hid)
        finally:
            conn.close()
        self._send(200, body)

    def _analytics(self, q):
        """ダッシュボードの材料（CONTRACT 7.2）。読み取りだけ。"""
        try:
            days = int((q.get("days") or ["7"])[0])
        except ValueError:
            return self._send(400, {"reason": "bad days"})
        conn = self._conn()
        try:
            body = analytics.summary(conn, days, self.server.now(), connected=X_TOKEN_PATH.exists())
        except store.BadInput as e:
            return self._send(400, {"reason": e.reason})
        finally:
            conn.close()
        self._send(200, body)

    def _ctx(self) -> dict:
        c = self.server.send_ctx
        return {"call_buffer": c["call_buffer"], "key_path": c["key_path"]}

    def _slots(self, q):
        conn = self._conn()
        try:
            body = store.get_slots(conn)
        finally:
            conn.close()
        self._send(200, body)

    # ── POST ──
    def _do_post(self):
        pre = self._pre()
        if pre is None:
            return
        path, q = pre
        # 本文はどの経路でも先に読み切る。読み残すと tailscale serve が使い回す接続で次の要求の頭に混ざる
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if n < 0 or n > MAX_BODY:
            self.close_connection = True
            return self._send(400, {"reason": "too large"})
        raw = self.rfile.read(n) if n else b""
        routes = {"/api/draft": self._post_draft, "/api/schedule": self._post_schedule, "/api/decide": self._post_decide,
                  "/api/slots": self._post_slots, "/api/schedule_bulk": self._post_bulk, "/api/pair/approve": self._post_approve,
                  "/api/handoff/resolve": self._post_resolve, "/api/send/pause": self._post_pause,
                  "/api/send/resume": self._post_resume, "/api/add_url": self._post_add_url, "/api/post_now": self._post_now,
                  "/api/push/subscribe": self._post_push_sub, "/api/push/unsubscribe": self._post_push_unsub,
                  "/api/sources": self._post_source, "/api/sources/toggle": self._post_source_toggle,
                  "/api/sources/remove": self._post_source_remove, "/api/profile": self._post_profile,
                  "/api/harness/approve": self._post_harness_approve, "/api/harness/dismiss": self._post_harness_dismiss,
                  "/api/harness/rollback": self._post_harness_rollback}
        origin_ok = self.headers.get("Origin") == self._origin()
        if path in ("/api/pair/request", "/api/pair/poll"):
            if not (self._via_remote() and origin_ok and self._identity_ok()):
                return self._send(403, "forbidden")
            return self._pair_request() if path == "/api/pair/request" else self._pair_poll()
        if path not in routes:
            return self._send(404, "not found")
        if path in MAC_ONLY and self._via_remote():
            return self._send(403, "forbidden")  # 端末の登録の許可は Mac の画面からだけ
        if not (origin_ok and self._authed(q)):
            return self._send(403, "forbidden")
        try:
            body = json.loads(raw or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._send(400, {"reason": "bad json"})
        conn = self._conn()
        try:
            res = routes[path](conn, body, self.server.now())
        except discover.DiscoveryError as e:
            return self._send(e.status, {"reason": e.message})
        except store.Conflict as e:
            return self._send(409, {"reason": e.reason, "candidate_id": e.candidate_id, **e.extra})
        except (store.BadInput, KeyError, TypeError, ValueError) as e:
            return self._send(400, {"reason": getattr(e, "reason", str(e) or "bad input")})
        finally:
            conn.close()
        self._send(201 if path == "/api/sources" else 200, res)

    def _pair_request(self):
        ticket, code = pairing.request(self.server.data_dir, time.time())
        self._send(200, {"code": code},
                   extra={"Set-Cookie": f"{TICKET_COOKIE}={ticket}; Secure; HttpOnly; SameSite=Strict; Path=/; Max-Age={pairing.TTL}"})

    def _pair_poll(self):
        status, secret = pairing.poll(self.server.data_dir, self._cookie(TICKET_COOKIE), time.time())
        if status != "ok":
            return self._send(200, {"status": status})
        self._send(200, {"status": "ok"},
                   extra={"Set-Cookie": f"{DEVICE_COOKIE}={secret}; Secure; HttpOnly; SameSite=Strict; Path=/; Max-Age=31536000"})

    def _post_approve(self, conn, b, now):
        if not pairing.approve(self.server.data_dir, _str(b.get("code", "")), time.time()):
            raise store.BadInput("no such code")
        return {"ok": True}

    def _post_draft(self, conn, b, now):
        return store.save_draft(conn, self.server.data_dir, _int(b["candidate_id"]), _int(b["base_version"]),
                                _str(b["text"]), _str(b["reply"]), _str(b.get("note", "")), _int(b.get("number_fix", 0)), now)

    def _stage3(self, conn) -> bool:
        return bool(store.get_send_settings(conn)["send_enabled_at"])

    def _change(self, conn, cid, action, now, **kw):
        """出す機能が有効な間の予約の更新と取り消しは send.change を通す（Buffer の取り下げを挟む。SPEC_stage3 3.3）。"""
        c = self.server.send_ctx
        return send.change(conn, cid, action, now=now, data_dir=self.server.data_dir, call_buffer=c["call_buffer"],
                           key_path=c["key_path"], notifier=c["notifier"], **kw)

    def _post_schedule(self, conn, b, now):
        if self._stage3(conn):
            return self._change(conn, _int(b["candidate_id"]), "schedule", now, base_version=_int(b["base_version"]),
                                text=_str(b["text"]), reply=_str(b["reply"]), when_str=_str(b.get("scheduled_at", "")),
                                number_fix=_int(b.get("number_fix", 0)))
        return store.schedule(conn, _int(b["candidate_id"]), _int(b["base_version"]), _str(b["text"]), _str(b["reply"]),
                              _str(b.get("scheduled_at", "")), _int(b.get("number_fix", 0)), now,
                              data_dir=self.server.data_dir)

    def _post_resolve(self, conn, b, now):
        link = b.get("external_link")
        return send.resolve(conn, _int(b["handoff_id"]), _str(b["choice"]), None if link in (None, "") else _str(link),
                            data_dir=self.server.data_dir, now=now, **self._ctx())

    def _post_pause(self, conn, b, now):
        c = self.server.send_ctx
        return send.pause_and_withdraw(data_dir=self.server.data_dir, now=now, reason=M.P_MANUAL, notifier=c["notifier"],
                                       **self._ctx())

    def _post_add_url(self, conn, b, now):
        """清水さんが渡した URL を今日の候補に足し、下書きを別のプロセスで作る（2026-12-03）。"""
        url = _str(b["url"]).strip()
        key = sources.url_key(url) if url.startswith(("http://", "https://")) else url
        cid = store.add_manual(conn, url, key, now.astimezone(JST).date().isoformat(), now)
        self.server.spawn(cid)
        return {"candidate_id": cid}

    def _post_now(self, conn, b, now):
        """「今すぐ投稿」（2026-12-03 清水さん）。Mac とスマートフォンの両方の口で受ける。"""
        return send.post_now(conn, _int(b["candidate_id"]), base_version=_int(b["base_version"]), now=now,
                             data_dir=self.server.data_dir, notifier=self.server.send_ctx["notifier"], **self._ctx())

    def _get_sources(self, q):
        conn = self._conn()
        try:
            rows = store.list_sources(conn)
        finally:
            conn.close()
        self._send(200, {"sources": rows})

    def _post_source(self, conn, b, now):
        url = _str(b["url"]).strip()
        found = discover.discover_feed(url, fetcher=self.server.feed_fetcher)
        existing_ids = {s["id"] for s in store.list_sources(conn)}
        sid = discover.make_source_id(found["feed_url"], existing_ids)
        return store.add_source(
            conn, id=sid, name=found["name"], site_url=found["site_url"], feed_url=found["feed_url"],
            kind=found["kind"], window=found["window"], now=now,
        )

    def _post_source_toggle(self, conn, b, now):
        sid = _str(b["id"]).strip()
        if not isinstance(b.get("enabled"), bool):
            raise store.BadInput("enabled は真偽値で指定してください")
        return store.toggle_source(conn, sid, b["enabled"], now)

    def _post_source_remove(self, conn, b, now):
        sid = _str(b["id"]).strip()
        if not store.remove_source(conn, sid):
            raise store.Conflict("指定されたサイトが見つかりません")
        return {"ok": True}

    def _get_profile(self, q):
        conn = self._conn()
        try:
            prof = profile.load_profile(conn=conn)
        finally:
            conn.close()
        self._send(200, prof)

    def _post_profile(self, conn, b, now):
        return profile.save_profile(conn, b, now)

    def _get_harness(self, q):
        conn = self._conn()
        try:
            body = harness.summary(conn, self.server.now())
        finally:
            conn.close()
        self._send(200, body)

    def _post_harness_approve(self, conn, b, now):
        return harness.approve_suggestion(conn, _int(b["id"]), now)

    def _post_harness_dismiss(self, conn, b, now):
        return harness.dismiss_suggestion(conn, _int(b["id"]), now)

    def _post_harness_rollback(self, conn, b, now):
        return harness.rollback_version(conn, _int(b["version"]), now)

    def _push_key(self, q):
        """通知の公開の鍵（SPEC_notify）。秘密の鍵は返さない。読めなければ 503。"""
        from x_curator import push
        # 公開の鍵は秘密でないので、一度読んだら data/push-public-key.txt に持つ（毎回 1Password を読むと、Mac が重いときに
        # 画面の待ち時間を超える。2026-12-04 12:10 に load average 236 の中でオンにできなかった）
        f = self.server.data_dir / "push-public-key.txt"
        pub = self.server.push_pub or (f.read_text().strip() if f.exists() else None)
        if not pub:
            try:
                try:
                    pub = PUSH_KEYS(self.server.data_dir / "vapid.key")[1]
                except TypeError:
                    pub = PUSH_KEYS()[1]
            except push.KeyError_:
                return self._send(503, {"reason": "no key"})
            f.write_text(pub + "\n")
        self.server.push_pub = pub
        self._send(200, {"key": pub})

    def _post_push_sub(self, conn, b, now):
        """端末の通知の登録（SPEC_notify）。送り先は通知の窓口の host だけ受ける。"""
        from x_curator import push
        ep, keys = b["endpoint"], b["keys"]
        if not (isinstance(ep, str) and len(ep) <= 1000 and push.push_host_ok(ep)):
            raise store.BadInput("endpoint")
        p256dh, auth = keys["p256dh"], keys["auth"]
        try:
            ok = len(push.unb64u(p256dh)) == 65 and len(push.unb64u(auth)) == 16
        except (TypeError, ValueError):
            ok = False
        if not ok:
            raise store.BadInput("keys")
        store.add_push_sub(conn, ep, p256dh, auth, now)
        return {"ok": True}

    def _post_push_unsub(self, conn, b, now):
        ep = b["endpoint"]
        if not isinstance(ep, str):
            raise store.BadInput("endpoint")
        store.remove_push_sub(conn, ep)
        return {"ok": True}

    def _post_resume(self, conn, b, now):
        return send.resume(conn, now)

    def _post_slots(self, conn, b, now):
        return store.set_slots(conn, _int(b["start"]), _int(b["end"]), _int(b["step"]), now)

    def _post_bulk(self, conn, b, now):
        items = b["items"]
        if not isinstance(items, list):
            raise TypeError("items")
        return store.schedule_bulk(conn, [{"candidate_id": _int(i["candidate_id"]), "base_version": _int(i["base_version"]),
                                           "scheduled_at": _str(i["scheduled_at"])} for i in items], now)

    def _post_decide(self, conn, b, now):
        if _str(b["action"]) == "unschedule" and self._stage3(conn):
            return self._change(conn, _int(b["candidate_id"]), "unschedule", now, base_version=_int(b["draft_version"]))
        return store.decide(conn, _int(b["candidate_id"]), _int(b["draft_version"]), _str(b["action"]), now)


def _int(v) -> int:
    if isinstance(v, bool) or not isinstance(v, int):
        raise TypeError("int")
    return v


def _str(v) -> str:
    if not isinstance(v, str):
        raise TypeError("str")
    return v
