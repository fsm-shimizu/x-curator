"""偽の Buffer（docs/CONTRACT.md 6.3）。

127.0.0.1 の空いた口で HTTP の試験サーバーを起こし、Buffer の GraphQL の応答を、台本（`script`）か持っている状態から返す。
本物の Buffer・本物のキーには一切触れない。試験の道具で、`buffer.py` の本実装とは別に書く（形の確かめを同じ式で作らない）。
"""
import json
import re
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures" / "buffer"
OPS = ("createPost", "deletePost", "post", "posts", "account", "channels", "dailyPostingLimits")
SIX = ["draft", "error", "needs_approval", "scheduled", "sending", "sent"]
_DUE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.000Z")
_DELETABLE = ("scheduled", "draft", "needs_approval", "error")
_INVALID_KEY = {"errors": [{"message": "Access token is not valid", "extensions": {"code": "UNAUTHENTICATED"}}]}


def root_field(query: str):
    """問い合わせの最初の選択（根の欄の名前）。`channels` や `post` が別の欄の中や前置きにあっても取り違えない。"""
    depth = 0
    for i, ch in enumerate(query):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "{" and depth == 0:
            m = re.match(r"\s*([A-Za-z_]\w*)", query[i + 1:])
            return m.group(1) if m else None
    return None


def _parse(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _same_type_value(a, b) -> bool:
    return type(a) is type(b) and a == b


def check_create_input(inp):
    """`createPost` の入力が `fixtures/buffer/create-input.json`（実物の要求）と同じ鍵と固定値かを確かめる。違えば理由の文字列、よければ None。"""
    ref = json.loads((FIXTURES / "create-input.json").read_text(encoding="utf-8"))
    if not isinstance(inp, dict) or set(inp) != set(ref):
        return "入力の鍵が実物と違う"
    for k in ("schedulingType", "mode", "assets", "needsApproval"):
        if not _same_type_value(inp[k], ref[k]):
            return f"{k} が固定値と違う"
    if not isinstance(inp["text"], str) or not isinstance(inp["channelId"], str) or not inp["channelId"]:
        return "text か channelId の型が違う"
    if not isinstance(inp["dueAt"], str) or not _DUE.fullmatch(inp["dueAt"]):
        return "dueAt の形が違う"
    md = inp["metadata"]
    if not isinstance(md, dict) or set(md) != {"twitter"} or not isinstance(md["twitter"], dict) or set(md["twitter"]) != {"thread"}:
        return "metadata の形が違う"
    thread = md["twitter"]["thread"]
    if not isinstance(thread, list) or len(thread) != 2:
        return "thread が 2 件でない"
    for t in thread:
        if not isinstance(t, dict) or set(t) != {"text", "assets"} or not isinstance(t["text"], str) or not _same_type_value(t["assets"], []):
            return "thread の要素の形が違う"
    if thread[0]["text"] != inp["text"]:
        return "thread の先頭の text が text と違う"
    return None


class _Handler(BaseHTTPRequestHandler):
    wbufsize = 65536  # 見出しと本文を 1 回で送る（別々に送ると Nagle と遅延 ACK で 1 要求 40ms 余計にかかる）

    def log_message(self, *args):
        pass

    def do_POST(self):
        fb = self.server.fb
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        status, headers, body = fb._handle(raw, self.headers.get("Authorization"))
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass


class FakeBuffer:
    def __init__(self):
        self.url = ""
        self.organization_id = "org1"
        self.channel_id = "ch1"
        self.channels = [{"id": "ch1", "service": "twitter"}]
        self.limits = {"scheduledPosts": 2000, "scheduledThreadsPerChannel": 2000}
        self.posts = {}
        self.page_size = 100
        self.ratelimit = ['"15m"; r=1000; t=900', '"24h"; r=1000; t=86400', '"30d"; r=1000; t=2592000']
        self.requests = []
        self._lock = threading.RLock()
        self._scripts = {}
        self._gates = {}
        self._seq = 0
        self._closed = threading.Event()
        self._server = None
        self._thread = None

    # --- 起こす・止める -------------------------------------------------
    def __enter__(self):
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self._server.block_on_close = False
        self._server.fb = self
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/"
        self._thread = threading.Thread(target=lambda: self._server.serve_forever(poll_interval=0.01), daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._closed.set()
        with self._lock:
            for ev in self._gates.values():
                ev.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(5)
        return False

    # --- 試験から使う口 -------------------------------------------------
    def add_post(self, **fields) -> str:
        with self._lock:
            self._seq += 1
            post = {"id": f"post{self._seq}", "status": "scheduled", "dueAt": "2026-12-10T00:00:00.000Z", "sentAt": None,
                    "externalLink": None, "text": "", "error": None, "thread": [], "channelId": self.channel_id}
            post.update(fields)
            self.posts[post["id"]] = post
            return post["id"]

    def script(self, op: str, *responses):
        with self._lock:
            self._scripts.setdefault(op, []).extend(responses)

    def gate(self, op: str) -> threading.Event:
        ev = threading.Event()
        with self._lock:
            self._gates[op] = ev
        return ev

    def calls(self, op: str) -> list:
        with self._lock:
            return [r for r in self.requests if r["op"] == op]

    # --- 要求の処理 -----------------------------------------------------
    def _default_headers(self):
        return [("ratelimit", line) for line in self.ratelimit]

    def _error(self, status, message, code="BAD_USER_INPUT"):
        return status, self._default_headers(), {"errors": [{"message": message, "extensions": {"code": code}}], "data": None}

    def _handle(self, raw, auth):
        try:
            req = json.loads(raw)
            query = req["query"]
            variables = req.get("variables") or {}
        except (ValueError, KeyError, TypeError, AttributeError):
            with self._lock:
                self.requests.append({"op": None, "query": None, "variables": None, "auth": auth})
            return self._error(400, "要求の本文が読めない")
        op = root_field(query)
        rec = {"op": op, "query": query, "variables": variables, "auth": auth}
        with self._lock:
            self.requests.append(rec)
        if not auth or not auth.startswith("Bearer ") or len(auth) <= len("Bearer "):
            return 401, [], _INVALID_KEY
        if op not in OPS:
            return self._error(400, f"知らない操作 {op}")
        problem = self._validate(op, variables)
        if problem:
            return self._error(400, problem)
        hang = 0
        with self._lock:
            item = None
            queue = self._scripts.get(op)
            if queue:
                item = queue.pop(0)
                if callable(item):
                    item = item(self, rec)
            if item is not None:
                status = item.get("http", 200)
                headers = item["headers"] if "headers" in item else self._default_headers()
                body = item["body"]
                hang = item.get("hang", 0)
            else:
                status, headers, body = self._state(op, variables)
        if hang:
            self._closed.wait(hang)
        with self._lock:
            gate = self._gates.get(op)
        if gate is not None:
            gate.wait(60)
        return status, list(headers), body

    def _validate(self, op, variables):
        if op == "createPost":
            return check_create_input(variables.get("i"))
        if op == "posts":
            i = variables.get("i")
            if not isinstance(i, dict) or not isinstance(i.get("organizationId"), str) or not i["organizationId"]:
                return "organizationId が無い"
            f = i.get("filter")
            if not isinstance(f, dict) or not isinstance(f.get("status"), list) or sorted(f["status"]) != sorted(SIX):
                return "filter.status に 6 つの状態が無い"
        return None

    # --- 状態から返す既定の振る舞い -------------------------------------
    def _wire(self, p):
        thread = p.get("thread") or []
        return {"id": p["id"], "status": p["status"], "dueAt": p["dueAt"], "sentAt": p.get("sentAt"),
                "externalLink": p.get("externalLink"), "text": p["text"], "channelId": p.get("channelId"),
                "error": {"message": p["error"]} if p.get("error") else None,
                "metadata": {"threadCount": len(thread), "thread": [{"text": t} for t in thread]}}

    def _state(self, op, variables):
        ok = (200, self._default_headers())
        if op == "createPost":
            inp = variables["i"]
            pid = self.add_post(text=inp["text"], dueAt=inp["dueAt"], channelId=inp["channelId"], status="scheduled",
                                thread=[t["text"] for t in inp["metadata"]["twitter"]["thread"]])
            return (*ok, {"data": {"createPost": {"__typename": "PostActionSuccess", "post": self._wire(self.posts[pid])}}})
        if op == "deletePost":
            i = variables.get("i")
            pid = i.get("id") if isinstance(i, dict) else i
            p = self.posts.get(pid)
            if p is not None and p["status"] in _DELETABLE:
                del self.posts[pid]
                return (*ok, {"data": {"deletePost": {"__typename": "DeletePostSuccess"}}})
            msg = "投稿が見つからない" if p is None else f"状態 {p['status']} の投稿は消せない"
            return (*ok, {"data": {"deletePost": {"__typename": "VoidMutationError", "message": msg}}})
        if op == "post":
            p = self.posts.get(variables.get("i"))
            if p is None:
                return (*ok, {"errors": [{"message": f"Post not found for id: {variables.get('i')}", "path": ["post"],
                                          "extensions": {"code": "NOT_FOUND"}}], "data": None})
            return (*ok, {"data": {"post": self._wire(p)}})
        if op == "posts":
            return (*ok, self._posts_page(variables))
        if op == "account":
            return (*ok, {"data": {"account": {"organizations": [{"id": self.organization_id, "name": "My organization",
                                                                    "limits": dict(self.limits)}]}}})
        if op == "channels":
            return (*ok, {"data": {"channels": [dict(c) for c in self.channels]}})
        # dailyPostingLimits
        scheduled = sum(1 for p in self.posts.values() if p["status"] == "scheduled")
        sent = sum(1 for p in self.posts.values() if p["status"] == "sent")
        return (*ok, {"data": {"dailyPostingLimits": [{"channelId": self.channel_id, "isAtLimit": False, "limit": 100,
                                                       "scheduled": scheduled, "sent": sent}]}})

    def _posts_page(self, variables):
        f = variables["i"]["filter"]
        chs = f.get("channelIds")
        due = f.get("dueAt")
        sel = []
        for p in self.posts.values():
            if chs is not None and p.get("channelId") not in chs:
                continue
            if p["status"] not in f["status"]:
                continue
            if due:  # Buffer の絞り込みは両端を含む
                t = _parse(p["dueAt"])
                if t < _parse(due["start"]) or t > _parse(due["end"]):
                    continue
            sel.append(p)
        sel.sort(key=lambda p: (_parse(p["dueAt"]), p["id"]))
        n = min(variables.get("f") or 100, self.page_size)
        off = int(variables.get("a") or 0)
        page = sel[off:off + n]
        return {"data": {"posts": {"edges": [{"node": self._wire(p)} for p in page],
                                   "pageInfo": {"hasNextPage": off + n < len(sel),
                                                "endCursor": str(off + len(page)) if page else None}}}}
