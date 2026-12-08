"""スマートフォンのホーム画面のアプリへの通知（Web Push。SPEC_notify・SPEC_oss 6.1）。

- 送るのは 2 つだけ：投稿が X に出たと分かったとき（kind=posted）と、そのとき予約済みが残り 1 件のとき（kind=last1）。
- 同じ通知を 2 回送らないよう、送る前に push_sent に印を取る（store.claim_push）。
- 鍵（VAPID）は環境変数 VAPID_PRIVATE_KEY または data/vapid.key（権限 600、初回自動生成）から読む。
- 送り先は通知の窓口（Apple・Google・Mozilla）の host だけ。端末から届いた endpoint がそれ以外なら登録しない。
- 本文の暗号は RFC 8291（aes128gcm）、送り手の名乗りは RFC 8292（VAPID、ES256）。
"""
import base64
import hashlib
import hmac
import json
import os
import struct
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF, HKDFExpand

from . import messages as M
from . import store

SUBJECT = os.environ.get("X_CURATOR_APP_URL", "https://localhost")
PUSH_HOSTS = ("web.push.apple.com", "fcm.googleapis.com", "updates.push.services.mozilla.com")
RECENT = timedelta(hours=2)  # これより前に出た投稿は知らせない
TTL = 24 * 3600


def subject() -> str:
    return os.environ.get("X_CURATOR_APP_URL", "").strip() or SUBJECT


class KeyError_(Exception):
    """通知の鍵を読めない。文に値を入れない。"""


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def push_host_ok(endpoint: str) -> bool:
    p = urlsplit(endpoint)
    return p.scheme == "https" and p.hostname is not None and (
        p.hostname in PUSH_HOSTS or p.hostname.endswith(".push.apple.com"))


# ── 鍵 ──────────────────────────────────────────────

def new_keys() -> tuple[str, str]:
    """(秘密の鍵 32 バイト, 公開の鍵 65 バイト) を base64url で返す。1Password へ置くときに 1 回だけ使う。"""
    k = ec.generate_private_key(ec.SECP256R1())
    priv = k.private_numbers().private_value.to_bytes(32, "big")
    pub = k.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return b64u(priv), b64u(pub)


PREFIX = "vapid1."  # 1Password に置く値の頭（op-store が形を確かめる）。後ろが秘密の鍵 32 バイトの base64url


def public_of(priv_b64: str) -> str:
    k = _private_key(priv_b64)
    return b64u(k.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))


def _parse_priv(raw: str) -> tuple[str, str]:
    v = raw.strip()
    priv = v[len(PREFIX):] if v.startswith(PREFIX) else v
    try:
        ok = len(unb64u(priv)) == 32
        pub = public_of(priv) if ok else ""
    except (ValueError, TypeError):
        ok = False
        pub = ""
    if not ok:
        raise KeyError_("通知の鍵の形が違います")
    return priv, pub


def load_or_create_keys(key_path: Path | None = None) -> tuple[str, str]:
    """VAPID 鍵を環境変数 VAPID_PRIVATE_KEY または key_path（権限 600・無ければ自動生成）から返す（SPEC_oss 6.1）。"""
    env_val = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
    if env_val:
        return _parse_priv(env_val)
    if key_path is None:
        raise KeyError_("通知の鍵が設定されていません")
    p = Path(key_path)
    if p.exists():
        import stat
        st = p.stat()
        if stat.S_IMODE(st.st_mode) != 0o600:
            raise KeyError_("通知の鍵ファイルの権限が 600 ではありません")
        return _parse_priv(p.read_text(encoding="utf-8"))
    priv, pub = new_keys()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(PREFIX + priv + "\n")
    os.chmod(p, 0o600)
    return priv, pub


def op_keys(runner=None, *, key_path: Path | None = None) -> tuple[str, str]:
    """(秘密の鍵, 公開の鍵) を返す。runner 指定時は試験用、通常は環境変数またはローカル自動生成鍵を使う。"""
    if runner is not None:
        v = runner(["read", "credential"]).strip()
        if not v.startswith(PREFIX):
            raise KeyError_("通知の鍵の形が違います")
        return _parse_priv(v)
    return load_or_create_keys(key_path)


def _private_key(priv_b64: str) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int.from_bytes(unb64u(priv_b64), "big"), ec.SECP256R1())


# ── 名乗り（RFC 8292）と暗号（RFC 8291） ──────────────────────

def vapid_header(endpoint: str, priv_b64: str, pub_b64: str, now: datetime) -> str:
    p = urlsplit(endpoint)
    head = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    claims = {"aud": f"{p.scheme}://{p.netloc}", "exp": int(now.timestamp()) + 12 * 3600, "sub": subject()}
    body = b64u(json.dumps(claims, separators=(",", ":")).encode())
    der = _private_key(priv_b64).sign(f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    sig = b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={head}.{body}.{sig}, k={pub_b64}"


def encrypt(plain: bytes, p256dh_b64: str, auth_b64: str, *, salt: bytes | None = None,
            sender: ec.EllipticCurvePrivateKey | None = None) -> bytes:
    """aes128gcm の 1 レコード。salt と sender は試験用（既定は毎回新しく作る）。"""
    ua_pub = unb64u(p256dh_b64)
    auth = unb64u(auth_b64)
    salt = salt or os.urandom(16)
    sender = sender or ec.generate_private_key(ec.SECP256R1())
    as_pub = sender.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    shared = sender.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub))
    ikm = HKDF(hashes.SHA256(), 32, salt=auth, info=b"WebPush: info\x00" + ua_pub + as_pub).derive(shared)
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()  # HKDF の Extract
    cek = HKDFExpand(hashes.SHA256(), 16, b"Content-Encoding: aes128gcm\x00").derive(prk)
    nonce = HKDFExpand(hashes.SHA256(), 12, b"Content-Encoding: nonce\x00").derive(prk)
    ct = AESGCM(cek).encrypt(nonce, plain + b"\x02", None)
    return salt + struct.pack(">I", 4096) + bytes([len(as_pub)]) + as_pub + ct


def urllib_transport(url: str, body: bytes, headers: dict, timeout: float):
    if not push_host_ok(url):
        raise ValueError("通知の窓口でない宛先")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        e.close()
        return e.code


def send_one(sub: dict, payload: dict, priv: str, pub: str, now: datetime, transport=urllib_transport) -> int:
    body = encrypt(json.dumps(payload, ensure_ascii=False).encode(), sub["p256dh"], sub["auth"])
    headers = {"Authorization": vapid_header(sub["endpoint"], priv, pub, now), "TTL": str(TTL),
               "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream", "Urgency": "normal"}
    return transport(sub["endpoint"], body, headers, 10)


# ── 何を送るか ──────────────────────────────────────────

def due(conn, now: datetime) -> list[tuple[str, str, dict]]:
    """送る通知の (kind, key, payload) の一覧。印はまだ取らない。"""
    out = []
    rows = conn.execute("select id, candidate_id, draft_version, sent_at from handoffs where state='sent' and sent_at is not null"
                        " order by id").fetchall()
    for h in rows:
        try:
            if store._parse(h["sent_at"]) < now - RECENT:  # X に出た時刻で見る（後の数字の取り込みで updated_at が動いても古い投稿を知らせない）
                continue
        except (TypeError, ValueError):
            continue
        if conn.execute("select 1 from push_sent where kind='posted' and key=?", (str(h["id"]),)).fetchone():
            continue
        v = conn.execute("select text from drafts where candidate_id=? and version=?", (h["candidate_id"], h["draft_version"])).fetchone()
        head = v["text"].split("\n")[0] if v else ""
        out.append(("posted", str(h["id"]), {"title": M.PUSH_POSTED, "body": head[:120], "url": "/?tab=posted"}))
    if out:
        # 予約済みのタブと同じ数え方（予約の判断が最新で、状態が「予約済み」、時刻がこれから）。受け渡しの行は Buffer へ渡すときに
        # できるので、handoffs の状態だけでは数えない
        left = sorted((t, c) for c, t in store._scheduled_all(conn, now).items()
                      if t > now and store._state_and_tag(conn, c, now)[0] == "予約済み")
        if len(left) == 1:
            t, c = left[0]
            out.append(("last1", f"c{c}:{store._utc(t)}", {"title": M.PUSH_LAST1, "body": M.PUSH_LAST1_BODY.format(when=_fmt(t)),
                                                          "url": "/?tab=adopted"}))
    return out


def _fmt(t: datetime) -> str:
    j = t.astimezone(store.JST)
    return f"{j.month}月{j.day}日({'月火水木金土日'[j.weekday()]}) {j.hour}:{j.minute:02d}"


def tick(*, data_dir, now: datetime, keys=op_keys, transport=urllib_transport) -> dict:
    """send --tick の後に呼ぶ。通知の失敗で投稿の処理は止めない（呼ぶ側が例外を握る）。"""
    conn = store.open_db(Path(data_dir) / "state.sqlite")
    try:
        subs = store.push_subs(conn)
        todo = due(conn, now)
        if not subs or not todo:
            return {"sent": 0}
        priv, pub = keys()
        n = 0
        for kind, key, payload in todo:
            if not store.claim_push(conn, kind, key, now):
                continue
            results = []
            for sub in subs:
                try:
                    st = send_one(sub, payload, priv, pub, now, transport)
                except Exception as e:  # noqa: BLE001  1 台の失敗でほかの端末を止めない
                    st = type(e).__name__
                if st in (404, 410):  # 端末が通知を切った・アプリを消した
                    store.remove_push_sub(conn, sub["endpoint"])
                results.append(str(st))
                n += st in (200, 201, 202)
            store.set_push_result(conn, kind, key, ",".join(results))
        return {"sent": n}
    finally:
        conn.close()
