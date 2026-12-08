"""取得の 2 つの関数（SPEC S11、docs/CONTRACT.md 3 節）。

- `http_get`: 情報源の取得。model-radar の `src/model_radar/sources.py` の 35〜36 行（`HostNotAllowed`）・
  43〜52 行（`_NoForeignRedirect`）・55〜66 行（`http_get`）の形を写した。設定にある host だけへ接続し、別の host への転送を断る。
- `fetch_article`: 元記事の取得。host が決まらないので、host の制限の代わりに接続先の IP を判定する（S11 の (1)〜(6)）。
"""
import codecs
import http.client
import ipaddress
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urljoin, urlsplit

# ---------------------------------------------------------------------------
# 情報源の取得（model-radar の写し）
# ---------------------------------------------------------------------------


class HostNotAllowed(Exception):
    pass


class _NoForeignRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed):
        self.allowed = allowed

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme not in ("http", "https"):  # 写しへの足し: ftp:// など同じ host の別スキームへの転送を断る
            raise HostNotAllowed(f"スキーム {urlsplit(newurl).scheme}")
        if urlsplit(newurl).hostname not in self.allowed:
            raise HostNotAllowed(urlsplit(newurl).hostname)
        if req.has_header("Authorization") and urlsplit(newurl).netloc != urlsplit(req.full_url).netloc:
            raise HostNotAllowed(f"キー付きの要求の転送先 {urlsplit(newurl).hostname}")  # キーを別の場所へ送らない
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def http_get(url: str, allowed: set, headers: dict, timeout: float = 30):
    """表にある host だけへ接続する。(状態コード, 本文) を返す。接続できなければ例外。

    写しとの違い: `User-Agent` は呼び出し側が `headers` で渡す（固定の値は設定の先頭の `user_agent`）。
    環境変数のプロキシを使わない。最初の URL のスキームも http・https に限る。
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or parts.hostname not in allowed:
        raise HostNotAllowed(parts.hostname)
    req = urllib.request.Request(url, headers=dict(headers))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoForeignRedirect(allowed))
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        e.close()
        return e.code, b""


# ---------------------------------------------------------------------------
# 元記事の取得（S11）
# ---------------------------------------------------------------------------

# 中に IPv4 を埋められる範囲。`is_global` が真と答えるものがあるので、一律に断る（S11 (2)）。
# 最後の 2 つ（::/96 の IPv4 互換、::ffff:0:0:0/96 の IPv4 変換）は S11 の列挙に無いが、同じ型の抜け道なので足した。
_EMBEDS_IPV4 = tuple(
    ipaddress.ip_network(n)
    for n in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "::/96", "::ffff:0:0:0/96")
)


def _blocked(ip: str) -> bool:
    """接続してはいけない IP なら真。判定できない文字列も断る。"""
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return True
    if addr.version == 6:
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped  # IPv4 を写した IPv6 は写した IPv4 で判定する
        elif addr.is_site_local or any(addr in net for net in _EMBEDS_IPV4):
            return True
    return (not addr.is_global) or addr.is_multicast


def default_resolver(host: str) -> list:
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [info[4][0].split("%", 1)[0] for info in infos]


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """`ip` に接続する。`Host` の見出しには `host` を使う。接続の直前に名前を引かない（S11 (3)）。"""

    def __init__(self, ip, port, host, timeout):
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """`ip` に接続し、TLS の SNI と証明書の host 名の検査には `host` を使う（S11 (3)(5)）。"""

    def __init__(self, ip, port, host, timeout, context):
        super().__init__(host, port, timeout=timeout, context=context)
        self._ip = ip

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def default_connector(ip: str, port: int, host: str, tls: bool, timeout: float, cafile=None):
    """`ip` につなぐ接続を返す。環境変数のプロキシは読まない（`http.client` で直に接続する。S11 (4)）。

    `cafile` は試験で自己署名の証明書を信頼するための足し。渡さなければ OS の信頼の集まりだけを使う。
    """
    if not tls:
        return _PinnedHTTPConnection(ip, port, host, timeout)
    context = ssl.create_default_context(cafile=cafile)  # 証明書と host 名の検査は既定のまま（S11 (5)）
    return _PinnedHTTPSConnection(ip, port, host, timeout, context)


_PATH_SAFE = "/%:@!$&'()*+,;=~-._"
_ACCEPT = "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"


def _fail(error, url, status=None):
    return {"ok": False, "text": "", "final_url": url, "status": status, "error": error}


def _classify(exc):
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "tls"
    if isinstance(exc, TimeoutError):  # socket.timeout はこの別名
        return "timeout"
    return "network"


def _codec(name):
    try:
        b"".decode(name)  # 文字コードでない名前（hex など）は LookupError になる
        codec = codecs.lookup(name).name
    except (LookupError, ValueError):
        return None
    # Shift_JIS と名乗る応答の多くは機種依存の字（①など）を含む Windows-31J。ブラウザと同じに読む
    return {"shift_jis": "cp932", "utf-8": "utf-8-sig"}.get(codec, codec)


def _decode(raw: bytes, content_type) -> str:
    """文字コードは `Content-Type` の charset、無ければ HTML の meta charset、無ければ UTF-8（読めない字は置き換え）。"""
    names = []
    m = re.search(r"charset\s*=\s*[\"']?([^\"';\s]+)", content_type or "", re.I)
    if m:
        names.append(m.group(1))
    m = re.search(rb"<meta[^>]+?charset\s*=\s*[\"']?\s*([A-Za-z0-9_.:-]+)", raw[:4096], re.I)
    if m:
        names.append(m.group(1).decode("ascii"))
    for name in names:
        codec = _codec(name)
        if codec:
            return raw.decode(codec, errors="replace")
    return raw.decode("utf-8-sig", errors="replace")


def _resolve(resolver, host, remaining):
    """名前解決にも全体の期限を当てる。getaddrinfo は期限を受けないので、別のスレッドで待つ（S11、20 秒）。"""
    box = {}

    def work():
        try:
            box["ips"] = resolver(host)
        except BaseException as e:  # 呼び出し側で語に写す
            box["err"] = e
    th = threading.Thread(target=work, daemon=True)
    th.start()
    th.join(max(0.0, remaining))
    if th.is_alive():
        raise TimeoutError("名前解決が期限を過ぎた")
    if "err" in box:
        raise box["err"]
    return box["ips"]


def _read_body(resp, max_bytes, deadline, conn=None):
    """本文を読む。2MB を超えたら "size"、全体の期限を過ぎたら "timeout" を返す。

    1 回の受信の待ちにも残りの時間だけを当て、読み終わった時点でも期限を見る（期限を過ぎて届いた終わりを成功にしない）。
    """
    declared = (resp.getheader("Content-Length") or "").strip()
    if declared.isdigit() and int(declared) > max_bytes:
        return None, "size"
    chunks, total = [], 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "timeout"
        sock = getattr(conn, "sock", None)
        if sock is not None:
            sock.settimeout(remaining)
        try:
            chunk = resp.read1(65536)
        except TimeoutError:
            return None, "timeout"  # 1 回の受信で返る。read(n) は n 字そろうまで待つので全体の期限を見られない
        if not chunk:
            if time.monotonic() > deadline:
                return None, "timeout"
            if declared.isdigit() and total < int(declared):
                return None, "network"  # 宣言した長さより前で切れた本文を成功にしない
            return b"".join(chunks), None
        total += len(chunk)
        if total > max_bytes:
            return None, "size"
        chunks.append(chunk)


def _watchdog(holder, seconds):
    """全体の期限に達したら、今の接続のソケットを切る（見出しを少しずつ送る相手にも 20 秒を守らせる）。"""
    def cut():
        holder["expired"] = True
        conn = holder.get("conn")
        sock = getattr(conn, "sock", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
    timer = threading.Timer(max(0.0, seconds), cut)
    timer.daemon = True
    timer.start()
    return timer


def fetch_article(
    url: str,
    *,
    user_agent: str,
    resolver=None,
    connector=None,
    timeout: float = 20,
    max_bytes: int = 2_000_000,
    max_redirects: int = 5,
) -> dict:
    """元記事を取る。例外は投げず、失敗は `ok=False` と `error` の語（docs/CONTRACT.md 3 節）で返す。"""
    resolver = resolver or default_resolver
    connector = connector or default_connector
    deadline = time.monotonic() + timeout
    holder = {}
    timer = _watchdog(holder, timeout)
    try:
        r = _fetch(url, user_agent, resolver, connector, deadline, max_bytes, max_redirects, holder)
    finally:
        timer.cancel()
    if not r["ok"] and holder.get("expired") and r["error"] in ("network", "timeout"):
        r["error"] = "timeout"
    return r


def _fetch(url, user_agent, resolver, connector, deadline, max_bytes, max_redirects, holder):
    headers = {"User-Agent": user_agent, "Accept": _ACCEPT, "Accept-Encoding": "identity", "Connection": "close"}
    current, redirects = url, 0
    while True:
        # (1) 最初の URL と転送先のスキームは http か https だけ
        try:
            parts = urlsplit(current)
            scheme = parts.scheme.lower()
            if scheme not in ("http", "https"):
                return _fail("scheme", current)
            host = parts.hostname
            port = parts.port or (443 if scheme == "https" else 80)
            if not host:
                return _fail("network", current)
            if not host.isascii():
                host = host.encode("idna").decode("ascii")
            target = quote(parts.path or "/", safe=_PATH_SAFE)
            if parts.query:
                target += "?" + quote(parts.query, safe=_PATH_SAFE + "?")
        except ValueError:  # 不正な URL・範囲外のポート・変換できない名前
            return _fail("network", current)

        # (2) 最初の接続と転送のたびに 1 回だけ名前を解決し、判定を通る IP だけを順に試す
        try:
            ipaddress.ip_address(host)
            ips = [host]  # IP の直書きは名前解決をしない
        except ValueError:
            try:
                ips = list(dict.fromkeys(_resolve(resolver, host, deadline - time.monotonic())))
            except TimeoutError:
                return _fail("timeout", current)
            except (OSError, ValueError):
                return _fail("network", current)
        if not ips:
            return _fail("network", current)
        usable = [ip for ip in ips if not _blocked(ip)]
        if not usable:
            return _fail("address", current)

        # (3) 確かめた IP にそのまま接続する（接続の口に IP を渡す。名前は渡すが引き直さない）
        error, conn, resp = "network", None, None
        for ip in usable:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _fail("timeout", current)
            try:
                conn = connector(ip, port, host, scheme == "https", remaining)
                holder["conn"] = conn
                conn.request("GET", target, headers=headers)
                resp = conn.getresponse()
                break
            except (OSError, http.client.HTTPException, ValueError) as exc:
                error = _classify(exc)
                if conn is not None:
                    conn.close()
                conn = None
        if resp is None:
            return _fail(error, current)

        try:
            status = resp.status
            if 300 <= status < 400:
                location = (resp.getheader("Location") or "").strip()
                if not location:
                    return _fail("status", current, status)
                redirects += 1
                if redirects > max_redirects:
                    return _fail("redirects", current, status)
                try:
                    current = urljoin(current, location)
                except ValueError:
                    return _fail("network", current, status)
                continue
            if not 200 <= status < 300:
                return _fail("status", current, status)
            try:
                body, error = _read_body(resp, max_bytes, deadline, conn)
            except (OSError, http.client.HTTPException) as exc:
                return _fail(_classify(exc), current, status)
            if error:
                return _fail(error, current, status)
            text = _decode(body, resp.getheader("Content-Type"))
            return {"ok": True, "text": text, "final_url": current, "status": status, "error": None}
        finally:
            resp.close()
            conn.close()
