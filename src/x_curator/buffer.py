"""Buffer の GraphQL の薄い呼び出し（docs/CONTRACT.md 6 節、SPEC_stage3 T1・T6・3.2 の 8 の 3・3.9）。

- 送り先は `call` の引数 `endpoint` だけで決まり、`ENDPOINT` か `http://127.0.0.1[:port]`（偽の Buffer）以外は `ValueError`。
  環境変数・設定ファイルから送り先やキーを読む口は持たない。
- API キーは `call` の中で見出しに入れるだけで、`Reply`・例外・ログのどこにも持ち出さない。
- 応答の読みは「予約ができたと言えるときだけ ok」に倒す。言えない応答は `unknown`（`create_post`）か `unreadable`（`get_post`）にする。
"""
import http.client
import json
import os
import re
import stat
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone

ENDPOINT = "https://api.buffer.com"

_LOCAL_ENDPOINT = re.compile(r"http://127\.0\.0\.1(?::\d{1,5})?(?:/[^\s\\]*)?")
_KEY_LINE = re.compile(r"BUFFER_API_KEY=(\S+)")
_REJECT_TYPES = ("InvalidInputError", "LimitReachedError", "UnauthorizedError", "NotFoundError")
_UNAUTH_CODES = {"UNAUTHORIZED", "FORBIDDEN", "UNAUTHENTICATED"}
_SIX = ["draft", "error", "needs_approval", "scheduled", "sending", "sent"]

_POST_FIELDS = "id status dueAt sentAt externalLink text error { message } metadata { ... on TwitterPostMetadata { threadCount thread { text } } }"
_CREATE_Q = ("mutation($i: CreatePostInput!) { createPost(input: $i) { __typename ... on PostActionSuccess { post { " + _POST_FIELDS + " } } "
             "... on InvalidInputError { message } ... on LimitReachedError { message } ... on UnauthorizedError { message } "
             "... on NotFoundError { message } ... on UnexpectedError { message } ... on RestProxyError { message } } }")
_DELETE_Q = "mutation($i: DeletePostInput!) { deletePost(input: $i) { __typename ... on VoidMutationError { message } } }"
_GET_Q = "query($i: PostId!) { post(input: {id: $i}) { " + _POST_FIELDS + " } }"
_LIST_Q = ("query($i: PostsInput!, $f: Int, $a: String) { posts(input: $i, first: $f, after: $a) { edges { node { id status dueAt sentAt "
           "externalLink text channelId error { message } metadata { ... on TwitterPostMetadata { threadCount thread { text } } } } } "
           "pageInfo { hasNextPage endCursor } } }")
_ACCOUNT_Q = "{ account { organizations { id name limits { scheduledPosts scheduledThreadsPerChannel } } } }"
_CHANNELS_Q = "query($i: ChannelsInput!) { channels(input: $i) { id service } }"


# ---------------------------------------------------------------------------
# 鍵の読み口（SPEC 3.9。読み口は buffer.env の 1 つだけ）
# ---------------------------------------------------------------------------


class KeyFileError(Exception):
    """鍵のファイルが使えない。`reason` は `missing`・`mode`・`format` のどれか。文に値を入れない。"""

    def __init__(self, reason: str):
        super().__init__(f"API キーのファイルを読めません（{reason}）")
        self.reason = reason


def _read_key(path):
    """(値, None) か (None, 理由)。例外を握った後で `KeyFileError` を投げると原因の中身（鍵の入った本文）が連鎖で残るので、理由を返して外で投げる。"""
    try:
        fd = os.open(path, os.O_RDONLY)
    except (FileNotFoundError, NotADirectoryError):
        return None, "missing"
    except PermissionError:
        return None, "mode"
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())  # 開いたものそのものの権限を見る（確かめと読みの間の差し替えを避ける）
        if not stat.S_ISREG(st.st_mode):
            return None, "missing"
        if stat.S_IMODE(st.st_mode) != 0o600:
            return None, "mode"
        raw = f.read()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "format"
    if text.endswith("\n"):
        text = text[:-1]
    m = _KEY_LINE.fullmatch(text)
    return (m.group(1), None) if m else (None, "format")


def read_key(path) -> str:
    value, reason = _read_key(path)
    if reason:
        raise KeyFileError(reason)
    return value


def read_env_key(env_name: str = "BUFFER_API_KEY") -> str:
    """環境変数から Buffer API キーを明示的に読む（OSS 統一経路：SPEC_oss 1.2）。"""
    val = os.environ.get(env_name, "").strip()
    if not val or any(c.isspace() for c in val):
        raise KeyFileError("missing")
    return val


# ---------------------------------------------------------------------------
# 送り手と呼び出し
# ---------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # 転送に従わず、3xx をそのまま HTTPError として返させる


def _post(url, body, headers, timeout):
    req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, list(r.headers.items()), r.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, list(e.headers.items()), e.read()
        finally:
            e.close()


def urllib_transport(url: str, body: bytes, headers: dict, timeout: float):
    """本物の送り手。HTTP の 4xx・5xx も 3xx も例外にせず `(状態, [(名前, 値)], 本文)` で返す。接続の失敗・タイムアウト・壊れた応答は `OSError`。"""
    try:
        return _post(url, body, headers, timeout)
    except http.client.HTTPException as e:
        raise OSError(f"HTTP の応答が壊れている（{type(e).__name__}）") from None


@dataclass
class Reply:
    http: "int | None"
    data: "dict | None"
    errors: list
    ratelimit: dict
    kind: str


def norm_text(s: str) -> str:
    return s.replace("\r\n", "\n").replace("\r", "\n").strip()


_WINDOW = re.compile(r"(?:\d+-in-)?(\d+)\s*(minutes|minute|mins|min|m|hours|hour|hrs|hr|h|days|day|d)")
_UNIT_S = {"m": 60, "h": 3600, "d": 86400}


def _window_name(raw: str) -> str:
    m = _WINDOW.fullmatch(raw.strip().lower())
    if not m:
        return raw
    sec = int(m.group(1)) * _UNIT_S[m.group(2)[0]]
    if sec == 0:
        return raw
    if sec == 86400:
        return "24h"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if sec % size == 0:
            return f"{sec // size}{unit}"
    return raw  # 到達しない（60 の倍数でなければ m の数が整数にならないが、unit は m・h・d で割り切れる）


def parse_ratelimit(lines: list) -> dict:
    out = {}
    for line in lines:
        for item in str(line).split(","):
            parts = [p.strip() for p in item.split(";")]
            name = parts[0].strip('"').strip()
            if not name or "=" in name:
                continue
            params = {}
            for p in parts[1:]:
                k, sep, v = p.partition("=")
                if sep:
                    params[k.strip()] = v.strip()
            r, t = params.get("r", ""), params.get("t", "")
            if r.isascii() and r.isdigit() and t.isascii() and t.isdigit():
                out[_window_name(name)] = {"remaining": int(r), "reset_s": int(t)}
    return out


def _codes(errors):
    codes = set()
    for e in errors:
        ext = e.get("extensions")
        if isinstance(ext, dict) and isinstance(ext.get("code"), str):
            codes.add(ext["code"])
    return codes


def call(query: str, variables: dict, *, endpoint: str, key: str, transport, timeout: float) -> Reply:
    if not isinstance(endpoint, str) or not (endpoint == ENDPOINT or _LOCAL_ENDPOINT.fullmatch(endpoint)):
        raise ValueError("Buffer の送り先として許していない URL です")
    body = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "x-curator"}
    try:
        result = transport(endpoint, body, headers, timeout)
    except Exception:  # 例外の文に何が入っているか分からないので持ち出さない
        return Reply(None, None, [], {}, "transport")
    status, resp_headers, raw = result
    ratelimit = parse_ratelimit([v for k, v in resp_headers if str(k).lower() == "ratelimit"])
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        parsed = None
    is_obj = isinstance(parsed, dict)
    data = parsed.get("data") if is_obj and isinstance(parsed.get("data"), dict) else None
    raw_errors = parsed.get("errors") if is_obj else None
    if isinstance(raw_errors, list):
        errors = [e if isinstance(e, dict) else {"message": str(e)} for e in raw_errors]
    elif raw_errors is not None:
        errors = [{"message": str(raw_errors)}]
    else:
        errors = []
    codes = _codes(errors)
    if status == 429 or "RATE_LIMIT_EXCEEDED" in codes:
        kind = "rate_limited"
    elif status in (401, 403) or codes & _UNAUTH_CODES:
        kind = "unauthorized"
    elif "NOT_FOUND" in codes:
        kind = "not_found"
    elif status != 200:
        kind = "http_error"
    elif not is_obj:
        kind = "malformed"
    elif errors:
        kind = "graphql_error"
    else:
        kind = "ok"
    return Reply(status, data, errors, ratelimit, kind)


# ---------------------------------------------------------------------------
# 共通の小道具
# ---------------------------------------------------------------------------


def _utc_str(dt: datetime) -> str:
    if not isinstance(dt, datetime) or dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("日時は timezone 付きで渡す")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _parse_time(s):
    if not isinstance(s, str):
        return None
    try:
        d = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
    except ValueError:
        return None
    return d if d.tzinfo is not None else None


def _post_shape(node: dict) -> dict:
    md = node.get("metadata")
    raw_thread = md.get("thread") if isinstance(md, dict) else None
    thread = [t.get("text") if isinstance(t, dict) else None for t in raw_thread] if isinstance(raw_thread, list) else []
    err = node.get("error")
    return {"id": node.get("id"), "status": node.get("status"), "dueAt": node.get("dueAt"), "sentAt": node.get("sentAt"),
            "externalLink": node.get("externalLink"), "text": node.get("text"),
            "error": err.get("message") if isinstance(err, dict) else None, "thread": thread}


def _same_text(a, b) -> bool:
    return isinstance(a, str) and isinstance(b, str) and norm_text(a) == norm_text(b)


def _first_message(rep: Reply):
    for e in rep.errors:
        if isinstance(e.get("message"), str) and e["message"]:
            return e["message"]
    return None


def _field(rep: Reply, name: str):
    return rep.data.get(name) if isinstance(rep.data, dict) else None


# ---------------------------------------------------------------------------
# 投稿の操作
# ---------------------------------------------------------------------------


def create_post(bc, *, channel_id: str, text: str, reply: str, due_at: datetime | None = None,
                mode: str = "customScheduled") -> dict:
    if mode not in ("customScheduled", "shareNow"):
        raise ValueError(f"mode が不正です: {mode}")
    inp = {
        "text": text,
        "channelId": channel_id,
        "schedulingType": "automatic",
        "mode": mode,
        "assets": [],
        "needsApproval": False,
        "metadata": {"twitter": {"thread": [{"text": text, "assets": []}, {"text": reply, "assets": []}]}},
    }
    due = None
    if mode == "customScheduled":
        due = _utc_str(due_at)  # naive は送る前に断る
        inp["dueAt"] = due
    rep = bc(_CREATE_Q, {"i": inp})
    node = _field(rep, "createPost")
    node = node if isinstance(node, dict) else {}
    typ = node.get("__typename")
    post_node = node.get("post")

    def result(res, post, message, kind=None):
        return {"result": res, "post": post, "message": message, "kind": kind or rep.kind}

    # post.id が返っているものは、予約・投稿ができているかもしれない。rejected・retry にせず、確かめきれなければ unknown と post を返す。
    if isinstance(post_node, dict) and isinstance(post_node.get("id"), str) and post_node["id"]:
        post = _post_shape(post_node)
        problems = []
        if rep.kind != "ok":
            problems.append(f"応答の状態 {rep.kind}")
        if typ != "PostActionSuccess":
            problems.append(f"型 {typ}")
        if mode == "customScheduled":
            if _parse_time(post["dueAt"]) != _parse_time(due):
                problems.append("dueAt が違う")
            if post["status"] != "scheduled":
                problems.append(f"status が {post['status']}")
        else:
            if post["status"] not in ("sending", "sent", "scheduled"):
                problems.append(f"status が {post['status']}")
        if not _same_text(post["text"], text):
            problems.append("text が違う")
        if len(post["thread"]) != 2 or not (_same_text(post["thread"][0], text) and _same_text(post["thread"][1], reply)):
            problems.append("スレッドの文が違う")
        if problems:
            return result("unknown", post, "、".join(problems))
        return result("ok", post, "")
    # createPost が型を返している（＝要求は処理された）のに post.id が無いものは、誤りの code が付いていても予約ができたかもしれない（交差審査 Claude F1）
    if typ is not None and typ not in _REJECT_TYPES and typ not in ("UnexpectedError", "RestProxyError") and rep.kind != "ok":
        return result("unknown", None, f"型 {typ} と応答の状態 {rep.kind} が併存")
    if typ in _REJECT_TYPES or rep.kind in ("unauthorized", "not_found"):
        msg = node.get("message") if typ in _REJECT_TYPES and isinstance(node.get("message"), str) else None
        return result("rejected", None, msg or _first_message(rep) or rep.kind)
    if rep.kind == "rate_limited":
        return result("retry", None, _first_message(rep) or rep.kind)
    if rep.kind == "ok":
        if typ in ("UnexpectedError", "RestProxyError"):
            return result("unknown", None, f"{typ}: {node.get('message')}")
        return result("unknown", None, f"想定外の応答（型 {typ}）", "malformed")
    return result("unknown", None, _first_message(rep) or rep.kind)


def publish_now(bc, *, channel_id: str, text: str, reply: str) -> dict:
    """Buffer GraphQL の mode=shareNow で即時投稿する（SPEC_oss 5.1）。"""
    return create_post(bc, channel_id=channel_id, text=text, reply=reply, due_at=None, mode="shareNow")


def delete_post(bc, post_id: str) -> dict:
    rep = bc(_DELETE_Q, {"i": {"id": post_id}})
    node = _field(rep, "deletePost")
    node = node if isinstance(node, dict) else {}
    typ = node.get("__typename")
    # 消せたと言えるのは、応答が ok で成功の型で、返った id が消した id と同じときだけ（交差審査 Kimi F2）
    if typ == "DeletePostSuccess" and rep.kind == "ok" and node.get("id") in (None, post_id):
        return {"result": "ok", "message": "", "kind": rep.kind}
    if typ == "DeletePostSuccess":
        return {"result": "unknown", "message": "成功の型だが応答に誤りがある", "kind": rep.kind if rep.kind != "ok" else "malformed"}
    if rep.kind == "ok" and typ != "VoidMutationError":
        return {"result": "unknown", "message": f"想定外の応答（型 {typ}）", "kind": "malformed"}
    msg = node.get("message") if isinstance(node.get("message"), str) else None
    return {"result": "unknown", "message": msg or _first_message(rep) or rep.kind, "kind": rep.kind}


def get_post(bc, post_id: str) -> dict:
    rep = bc(_GET_Q, {"i": post_id})
    if rep.kind == "not_found":
        return {"result": "not_found", "post": None, "kind": rep.kind}
    node = _field(rep, "post")
    if rep.kind == "ok":
        if isinstance(node, dict) and isinstance(node.get("id"), str) and node["id"]:
            return {"result": "ok", "post": _post_shape(node), "kind": "ok"}
        return {"result": "unreadable", "post": None, "kind": "malformed"}
    return {"result": "unreadable", "post": None, "kind": rep.kind}


def list_posts(bc, *, organization_id: str, channel_id: str, start: datetime, end: datetime) -> dict:
    start_s, end_s = _utc_str(start), _utc_str(end)
    posts, after, seen, ratelimit = [], None, set(), {}

    def fail(result, kind):
        return {"result": result, "posts": [], "ratelimit": ratelimit, "kind": kind}

    while True:
        rep = bc(_LIST_Q, {"i": {"organizationId": organization_id, "filter": {"channelIds": [channel_id], "status": list(_SIX),
                                                                              "dueAt": {"start": start_s, "end": end_s}}}, "f": 100, "a": after})
        ratelimit = rep.ratelimit
        if rep.kind != "ok":
            return fail(rep.kind if rep.kind in ("unauthorized", "rate_limited") else "error", rep.kind)
        page = _field(rep, "posts")
        edges = page.get("edges") if isinstance(page, dict) else None
        info = page.get("pageInfo") if isinstance(page, dict) else None
        if not isinstance(edges, list) or not isinstance(info, dict) or not isinstance(info.get("hasNextPage"), bool):
            return fail("error", "malformed")
        for edge in edges:
            node = edge.get("node") if isinstance(edge, dict) else None
            if not isinstance(node, dict):
                return fail("error", "malformed")
            post = _post_shape(node)
            due = _parse_time(post["dueAt"])
            if due is None:
                return fail("error", "malformed")  # いつの予約か分からない投稿は、数え落とさず全体を失敗にする
            if start <= due < end:  # Buffer の絞り込みは両端を含むので、半開区間にする
                posts.append(post)
        if not info["hasNextPage"]:
            return {"result": "ok", "posts": posts, "ratelimit": ratelimit, "kind": "ok"}
        cursor = info.get("endCursor")
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            return fail("error", "malformed")
        seen.add(cursor)
        after = cursor


def account_channels(bc) -> dict:
    def fail(rep, kind=None):
        return {"result": "unauthorized" if rep.kind == "unauthorized" else "error", "organizations": [], "kind": kind or rep.kind}

    rep = bc(_ACCOUNT_Q, {})
    if rep.kind != "ok":
        return fail(rep)
    account = _field(rep, "account")
    orgs = account.get("organizations") if isinstance(account, dict) else None
    if not isinstance(orgs, list):
        return fail(rep, "malformed")
    out = []
    for org in orgs:
        limits = org.get("limits") if isinstance(org, dict) else None
        if (not isinstance(org, dict) or not isinstance(org.get("id"), str) or not org["id"] or not isinstance(limits, dict)
                or "scheduledPosts" not in limits or "scheduledThreadsPerChannel" not in limits):
            return fail(rep, "malformed")
        crep = bc(_CHANNELS_Q, {"i": {"organizationId": org["id"]}})
        if crep.kind != "ok":
            return fail(crep)
        chans = _field(crep, "channels")
        if not isinstance(chans, list) or not all(isinstance(c, dict) and "id" in c and "service" in c for c in chans):
            return fail(crep, "malformed")
        out.append({"id": org["id"], "name": org.get("name"),
                    "limits": {"scheduledPosts": limits["scheduledPosts"], "scheduledThreadsPerChannel": limits["scheduledThreadsPerChannel"]},
                    "channels": [{"id": c["id"], "service": c["service"]} for c in chans]})
    return {"result": "ok", "organizations": out, "kind": "ok"}
