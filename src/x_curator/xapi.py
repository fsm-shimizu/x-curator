"""X API の読み取りだけの薄い呼び出し（SPEC_analytics 2.1・2.2、SPEC_oss 5.2）。

- 投稿・削除などの書き込みの窓口は持たない。呼ぶのは鍵の発行・更新と、自分のユーザーの読み取り・自分の投稿の一覧だけ。
- OAuth クライアントの id と秘密の値は環境変数（X_CLIENT_ID / X_CLIENT_SECRET）から読む。
- 更新のたびに変わる鍵の組（refresh・access）は権限 600 の x-oauth.json に置く。
- 鍵・クライアントの秘密の値は見出しと本文に入れるだけで、例外・戻り値の文・ログに持ち出さない。
- 送り先は `API` か `http://127.0.0.1[:port]`（偽の X）だけ。
"""
import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import stat
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = "https://api.x.com"
AUTHORIZE_URL = "https://x.com/i/oauth2/authorize"
REDIRECT_URI = "http://localhost:8080/callback"
SCOPES = "tweet.read users.read offline.access"
TOKEN_PATH = Path(os.environ.get("X_CURATOR_X_TOKEN_PATH", str(Path.home() / ".config/x-curator/x-oauth.json")))
REFRESH_MARGIN = timedelta(minutes=5)

_LOCAL = re.compile(r"http://127\.0\.0\.1(?::\d{1,5})?")
_FIELDS = ("access_token", "refresh_token", "expires_at", "user_id", "username")


class TokenFileError(Exception):
    """鍵のファイルが使えない。`reason` は `missing`・`mode`・`format`。文に値を入れない。"""

    def __init__(self, reason: str):
        super().__init__(f"X の鍵のファイルを読めません（{reason}）")
        self.reason = reason


class AuthExpired(Exception):
    """許可が切れた（更新が 400・401 で断られた、または 401・403）。`x-curator-x-auth` のやり直しが要る。"""


class XApiError(Exception):
    """X API の呼び出しの失敗。`kind` は `ratelimit`・`unauthorized`（一覧の 401・403）・`transport`・`http`・`shape`。
    `title` は応答の problem の `title`（80 字まで。秘匿値は入らない）。"""

    def __init__(self, kind: str, status=None, title: str = ""):
        super().__init__(f"X API の呼び出しに失敗しました（{kind}{'' if status is None else f'・{status}'}{f'・{title}' if title else ''}）")
        self.kind = kind
        self.status = status
        self.title = title


# ---------------------------------------------------------------------------
# 鍵のファイル
# ---------------------------------------------------------------------------


def read_token(path=TOKEN_PATH) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY)
    except (FileNotFoundError, NotADirectoryError):
        raise TokenFileError("missing") from None
    except PermissionError:
        raise TokenFileError("mode") from None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise TokenFileError("missing")
        if stat.S_IMODE(st.st_mode) != 0o600:
            raise TokenFileError("mode")
        raw = f.read()
    try:
        tok = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise TokenFileError("format") from None
    if not isinstance(tok, dict) or any(not isinstance(tok.get(k), str) or not tok.get(k) for k in _FIELDS):
        raise TokenFileError("format")
    return tok


def write_token(tok: dict, path=TOKEN_PATH) -> None:
    """同じフォルダの一時ファイル（権限 600）に書いてから置き換える。途中で落ちても古いファイルが残る。"""
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    old = os.umask(0o077)
    try:
        fd, tmp = tempfile.mkstemp(prefix=".x-oauth.", dir=path.parent)
    finally:
        os.umask(old)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(json.dumps({k: tok[k] for k in _FIELDS}, ensure_ascii=False).encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


class ClientError(Exception):
    """X の OAuth クライアント情報（X_CLIENT_ID / X_CLIENT_SECRET）を読めない。文に値を入れない。"""


def env_client() -> tuple[str, str]:
    """(client_id, client_secret) を環境変数 X_CLIENT_ID / X_CLIENT_SECRET から読む（SPEC_oss 1.2）。"""
    cid = os.environ.get("X_CLIENT_ID", "").strip()
    csec = os.environ.get("X_CLIENT_SECRET", "").strip()
    if not cid or not csec or any(c.isspace() for c in cid) or any(c.isspace() for c in csec):
        raise ClientError("環境変数 X_CLIENT_ID / X_CLIENT_SECRET が設定されていません")
    return cid, csec


def op_client(runner=None) -> tuple:
    """互換エントリポイント。runner が無ければ環境変数 X_CLIENT_ID / X_CLIENT_SECRET から読む。"""
    if runner is None:
        return env_client()
    vals = []
    for field in ("username", "credential"):
        v = runner(["read", field]).strip()
        if not v or any(c.isspace() for c in v):
            raise ClientError("X のクライアントの形が違います")
        vals.append(v)
    return vals[0], vals[1]


# ---------------------------------------------------------------------------
# 送り手
# ---------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urllib_transport(method: str, url: str, body, headers: dict, timeout: float):
    """`(状態, 本文の bytes)` を返す。4xx・5xx も例外にしない。接続の失敗・タイムアウトは `OSError`。"""
    req = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read()
        finally:
            e.close()
    except http.client.HTTPException as e:
        raise OSError(f"HTTP の応答が壊れている（{type(e).__name__}）") from None


def _check_base(base: str) -> None:
    if base != API and not _LOCAL.fullmatch(base):
        raise ValueError("X API の送り先が違います")


def _basic(client_id: str, client_secret: str) -> str:
    return "Basic " + base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()


def _json(status, body):
    try:
        return json.loads(body.decode("utf-8")) if body else None
    except (UnicodeDecodeError, ValueError):
        return None


def _call(transport, method, url, body, headers, timeout):
    try:
        return transport(method, url, body, headers, timeout)
    except OSError:
        raise XApiError("transport") from None


# ---------------------------------------------------------------------------
# 許可（x-curator-x-auth から使う）
# ---------------------------------------------------------------------------


def pkce_pair() -> tuple:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def authorize_url(client_id: str, state: str, challenge: str) -> str:
    q = {"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT_URI, "scope": SCOPES,
         "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}
    return AUTHORIZE_URL + "?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote)


def _token_request(form: dict, client_id, client_secret, *, base, transport, now, timeout=30) -> dict:
    _check_base(base)
    body = urllib.parse.urlencode(form).encode()
    headers = {"Content-Type": "application/x-www-form-urlencoded", "Authorization": _basic(client_id, client_secret)}
    status, raw = _call(transport, "POST", base + "/2/oauth2/token", body, headers, timeout)
    if status in (400, 401):
        raise AuthExpired("X の許可が使えません")
    if status == 429:
        raise XApiError("ratelimit", status)
    if status != 200:
        raise XApiError("http", status)
    d = _json(status, raw)
    if not isinstance(d, dict) or not d.get("access_token") or not d.get("refresh_token") or not isinstance(d.get("expires_in"), int):
        raise XApiError("shape", status)
    return {"access_token": d["access_token"], "refresh_token": d["refresh_token"],
            "expires_at": (now + timedelta(seconds=d["expires_in"])).astimezone(timezone.utc).isoformat()}


def exchange_code(code: str, verifier: str, client_id, client_secret, *, base=API, transport=urllib_transport, now) -> dict:
    return _token_request({"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI,
                           "code_verifier": verifier, "client_id": client_id},
                          client_id, client_secret, base=base, transport=transport, now=now)


def me(access_token: str, *, base=API, transport=urllib_transport, timeout=30) -> dict:
    _check_base(base)
    # フォロワー数も一緒に読む（public_metrics。2026-12-04 清水さん。料金は User: Read の 1 回 0.010 ドル）
    status, raw = _call(transport, "GET", base + "/2/users/me?user.fields=public_metrics", None,
                        {"Authorization": f"Bearer {access_token}"}, timeout)
    if status in (401, 403):
        raise AuthExpired("X の許可が使えません")
    if status != 200:
        kind = "ratelimit" if status == 429 else "http"
        raise XApiError(kind, status)
    d = _json(status, raw)
    u = d.get("data") if isinstance(d, dict) else None
    if not isinstance(u, dict) or not u.get("id") or not u.get("username"):
        raise XApiError("shape", status)
    pm = u.get("public_metrics")
    fc = pm.get("followers_count") if isinstance(pm, dict) else None
    followers = fc if isinstance(fc, int) and not isinstance(fc, bool) and fc >= 0 else None
    return {"id": str(u["id"]), "username": str(u["username"]), "followers": followers}


# ---------------------------------------------------------------------------
# 鍵の更新と読み取り（metrics --tick から使う。呼ぶ側が data/metrics.lock を持つ）
# ---------------------------------------------------------------------------


def _parse_utc(s: str) -> datetime:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("時刻にタイムゾーンがありません")
    return dt


def ensure_access(*, path=TOKEN_PATH, base=API, transport=urllib_transport, now, client=op_client, force=False) -> dict:
    """使える鍵の組を返す。期限の 5 分前を過ぎていれば（force なら必ず）更新し、使う前にファイルへ書く（新しい refresh_token を落とさない）。
    呼ぶ側が data/metrics.lock を持つ。"""
    tok = read_token(path)
    try:
        exp = _parse_utc(tok["expires_at"])
    except ValueError:
        raise TokenFileError("format") from None
    if not force and now < exp - REFRESH_MARGIN:
        return tok
    cid, csec = client()
    new = _token_request({"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": cid},
                         cid, csec, base=base, transport=transport, now=now)
    tok = {**tok, **new}
    write_token(tok, path)
    return tok


def _utc_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def user_tweets(tok: dict, start: datetime, end: datetime, *, base=API, transport=urllib_transport, timeout=30) -> list:
    """自分の投稿の一覧（`GET /2/users/{id}/tweets`）を時間の範囲で 1 回読む。返った投稿の dict の一覧を返す。"""
    _check_base(base)
    q = {"start_time": _utc_z(start), "end_time": _utc_z(end), "max_results": "100",
         "tweet.fields": "public_metrics,non_public_metrics,referenced_tweets"}
    url = f"{base}/2/users/{urllib.parse.quote(tok['user_id'])}/tweets?" + urllib.parse.urlencode(q)
    status, raw = _call(transport, "GET", url, None, {"Authorization": f"Bearer {tok['access_token']}"}, timeout)
    if status != 200:
        d = _json(status, raw)
        title = str(d.get("title") or "")[:80] if isinstance(d, dict) else ""
        kind = "unauthorized" if status in (401, 403) else "ratelimit" if status == 429 else "http"
        raise XApiError(kind, status, title)
    d = _json(status, raw)
    if not isinstance(d, dict):
        raise XApiError("shape", status)
    data = d.get("data", [])
    if not isinstance(data, list) or any(not isinstance(t, dict) or not t.get("id") for t in data):
        raise XApiError("shape", status)
    return data
