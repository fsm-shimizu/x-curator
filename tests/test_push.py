"""通知（Web Push。SPEC_notify）の試験。暗号は受け手の側で復号して確かめ、名乗りは公開の鍵で検証する。"""
import base64
import hashlib
import hmac
import json
import struct
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF, HKDFExpand

from x_curator import messages as M
from x_curator import push, store

NOW = datetime(2026, 12, 4, 3, 0, tzinfo=timezone.utc)
APPLE = "https://web.push.apple.com/QGuQ-abc"


def receiver():
    """端末の側の鍵（p256dh）と auth。"""
    k = ec.generate_private_key(ec.SECP256R1())
    pub = k.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return k, push.b64u(pub), push.b64u(b"0123456789abcdef")


def decrypt(body: bytes, k, p256dh: str, auth: str) -> bytes:
    """RFC 8291 の受け手の手順を、送り手の実装と別に書いたもの。"""
    salt, rs, idlen = body[:16], struct.unpack(">I", body[16:20])[0], body[20]
    as_pub = body[21:21 + idlen]
    ct = body[21 + idlen:]
    assert rs == 4096 and idlen == 65
    shared = k.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_pub))
    ua_pub = push.unb64u(p256dh)
    ikm = HKDF(hashes.SHA256(), 32, salt=push.unb64u(auth), info=b"WebPush: info\x00" + ua_pub + as_pub).derive(shared)
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    cek = HKDFExpand(hashes.SHA256(), 16, b"Content-Encoding: aes128gcm\x00").derive(prk)
    nonce = HKDFExpand(hashes.SHA256(), 12, b"Content-Encoding: nonce\x00").derive(prk)
    plain = AESGCM(cek).decrypt(nonce, ct, None)
    assert plain.endswith(b"\x02")
    return plain[:-1]


class CryptoTest(unittest.TestCase):
    def test_encrypt_round_trip(self):
        k, p256dh, auth = receiver()
        body = push.encrypt('{"title":"X に投稿しました"}'.encode(), p256dh, auth)
        self.assertEqual(json.loads(decrypt(body, k, p256dh, auth)), {"title": "X に投稿しました"})
        self.assertNotEqual(push.encrypt(b"same", p256dh, auth)[:16], push.encrypt(b"same", p256dh, auth)[:16])  # salt は毎回変わる

    def test_rfc8291_example(self):
        """RFC 8291 の 5 節の作例（送り手と受け手の鍵・salt・auth を固定）と、出力のバイト列が一致する。"""
        sender = ec.derive_private_key(int.from_bytes(push.unb64u("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"), ec.SECP256R1())
        out = push.encrypt(b"When I grow up, I want to be a watermelon",
                           "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
                           "BTBZMqHH6r4Tts7J_aSIgg", salt=push.unb64u("DGv6ra1nlYgDCS1FRnbzlw"), sender=sender)
        self.assertEqual(push.b64u(out),
                         "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_"
                         "yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")

    def test_vapid_header_verifies_with_public_key(self):
        priv, pub = push.new_keys()
        h = push.vapid_header(APPLE, priv, pub, NOW)
        self.assertTrue(h.startswith("vapid t=") and h.endswith(f", k={pub}"))
        jwt = h[len("vapid t="):].split(",")[0]
        head, claims, sig = jwt.split(".")
        c = json.loads(push.unb64u(claims))
        self.assertEqual(c["aud"], "https://web.push.apple.com")
        self.assertEqual(c["sub"], push.SUBJECT)
        self.assertEqual(c["exp"], int(NOW.timestamp()) + 12 * 3600)
        raw = push.unb64u(sig)
        der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
        key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), push.unb64u(pub))
        key.verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))  # 検証に失敗すると例外

    def test_push_hosts(self):
        for ok in (APPLE, "https://api.push.apple.com/x", "https://fcm.googleapis.com/fcm/send/x",
                   "https://updates.push.services.mozilla.com/wpush/v2/x"):
            self.assertTrue(push.push_host_ok(ok), ok)
        for bad in ("http://web.push.apple.com/x", "https://evil.example/x", "https://web.push.apple.com.evil.example/x",
                    "https://127.0.0.1/x", "file:///etc/passwd"):
            self.assertFalse(push.push_host_ok(bad), bad)

    def test_op_keys_reads_credential_and_derives_public_key(self):
        priv, pub = push.new_keys()
        calls = []

        def runner(args):
            calls.append(args[-1])
            return push.PREFIX + priv + "\n"
        self.assertEqual(push.op_keys(runner), (priv, pub))
        self.assertEqual(calls, ["credential"])
        for bad in ("short", priv, push.PREFIX + "short", push.PREFIX + "!!"):
            with self.assertRaises(push.KeyError_):
                push.op_keys(lambda a, b=bad: b)


from test_send_tick import TEXT, TickBase  # noqa: E402

TEXT_HEAD = TEXT.split("\n")[0]


class TickTest(TickBase):
    """予約は store.schedule で作る（受け渡しの行は Buffer へ渡すときにできるので、生の行を足さない）。"""

    def setUp(self):
        super().setUp()
        self.keys = push.new_keys()
        self.k, self.p256dh, self.auth = receiver()
        self.sent = []

    def posted(self):
        cid, h = self.handed_row()
        store.move(self.conn, h["id"], "handed", "sent", now=self.now, sent_at=store._utc(self.now - timedelta(minutes=5)),
                   external_link="https://x.com/u/status/1")
        return h["id"]

    def scheduled(self, days):
        cid = self.cand()
        self.sched(cid, self.now + timedelta(days=days))
        return cid

    def transport(self, status=201):
        def t(url, body, headers, timeout):
            self.sent.append((url, json.loads(decrypt(body, self.k, self.p256dh, self.auth)), headers))
            return status
        return t

    def run_push(self, status=201, now=None):
        return push.tick(data_dir=self.dir, now=now or self.now, keys=lambda: self.keys, transport=self.transport(status))

    def test_posted_and_last1_once(self):
        store.add_push_sub(self.conn, APPLE, self.p256dh, self.auth, self.now)
        self.posted()
        self.scheduled(3)  # 受け渡しの行の無い予約（3 日後）
        self.assertIsNone(self.conn.execute("select 1 from handoffs where state in ('sending','handed')").fetchone())
        self.assertEqual(self.run_push(), {"sent": 2})
        self.assertEqual([p["title"] for _, p, _ in self.sent], [M.PUSH_POSTED, M.PUSH_LAST1])
        self.assertEqual(self.sent[0][1]["body"], TEXT_HEAD)
        self.assertEqual(self.sent[0][1]["url"], "/?tab=posted")
        self.assertEqual(self.sent[1][1]["body"], "最後の予約は 12月11日(金) 9:00 です")
        self.assertEqual(self.sent[1][1]["url"], "/?tab=adopted")
        h = self.sent[0][2]
        self.assertEqual((h["Content-Encoding"], h["TTL"]), ("aes128gcm", "86400"))
        self.assertTrue(h["Authorization"].startswith("vapid t="))
        self.sent.clear()
        self.assertEqual(self.run_push(now=self.now + timedelta(minutes=10)), {"sent": 0})  # 2 回は送らない
        self.assertEqual(self.sent, [])

    def test_no_last1_when_two_left(self):
        store.add_push_sub(self.conn, APPLE, self.p256dh, self.auth, self.now)
        self.posted()
        self.scheduled(3)
        self.scheduled(4)
        self.run_push()
        self.assertEqual([p["title"] for _, p, _ in self.sent], [M.PUSH_POSTED])

    def test_old_posts_and_no_subs_send_nothing(self):
        hid = self.posted()
        self.assertEqual(self.run_push(), {"sent": 0})  # 端末が無い（鍵も読まない）
        store.add_push_sub(self.conn, APPLE, self.p256dh, self.auth, self.now)
        self.conn.execute("update handoffs set sent_at=? where id=?", (store._utc(self.now - timedelta(hours=3)), hid))
        self.assertEqual(self.run_push(), {"sent": 0})  # 2 時間より前に出た投稿は知らせない
        self.conn.execute("update handoffs set sent_at=? where id=?", ("2026-12-08T08:55:00", hid))  # 時間帯の無い値は飛ばす
        self.assertEqual(self.run_push(), {"sent": 0})
        self.assertEqual(self.sent, [])

    def test_gone_subscription_is_removed(self):
        store.add_push_sub(self.conn, APPLE, self.p256dh, self.auth, self.now)
        self.posted()
        self.assertEqual(self.run_push(status=410), {"sent": 0})
        self.assertEqual(store.push_subs(self.conn), [])
        self.assertEqual(self.conn.execute("select result from push_sent").fetchone()[0], "410")


import test_server_stage3 as S  # noqa: E402
from unittest import mock  # noqa: E402
from x_curator import server  # noqa: E402


class RoutesTest(S.S3):
    def test_sw_js_is_public_and_key_route_returns_public_key_only(self):
        st, body, _ = self.req("GET", "/sw.js", origin=None, cookie=None)
        self.assertEqual(st, 200)
        priv, pub = push.new_keys()
        with mock.patch.object(server, "PUSH_KEYS", lambda: (priv, pub)):
            self.assertEqual(self.req("GET", "/api/push/key", origin=None, cookie=None)[0], 403)  # 合言葉なしは断る
            st, raw, js = self.req("GET", "/api/push/key", origin=None)
        self.assertEqual((st, js), (200, {"key": pub}))
        self.assertNotIn(priv, str(raw))

    def test_public_key_is_kept_in_a_file(self):
        priv, pub = push.new_keys()
        calls = []
        with mock.patch.object(server, "PUSH_KEYS", lambda: calls.append(1) or (priv, pub)):
            self.assertEqual(self.req("GET", "/api/push/key", origin=None)[2], {"key": pub})
        self.assertEqual((self.dir / "push-public-key.txt").read_text().strip(), pub)
        self.srv.push_pub = None
        with mock.patch.object(server, "PUSH_KEYS", lambda: (_ for _ in ()).throw(push.KeyError_("x"))):
            self.assertEqual(self.req("GET", "/api/push/key", origin=None)[2], {"key": pub})  # ファイルから返す
        self.assertEqual(calls, [1])

    def test_key_unavailable_is_503(self):
        def boom():
            raise push.KeyError_("x")
        with mock.patch.object(server, "PUSH_KEYS", boom):
            self.assertEqual(self.req("GET", "/api/push/key", origin=None)[0], 503)

    def test_subscribe_only_push_hosts_and_unsubscribe(self):
        _, p256dh, auth = receiver()
        bad = self.req("POST", "/api/push/subscribe", {"endpoint": "https://evil.example/x", "keys": {"p256dh": p256dh, "auth": auth}})
        self.assertEqual(bad[0], 400)
        self.assertEqual(self.req("POST", "/api/push/subscribe", {"endpoint": APPLE, "keys": {"p256dh": "AAAA", "auth": auth}})[0], 400)
        self.assertEqual(self.req("POST", "/api/push/subscribe", {"endpoint": APPLE, "keys": {"p256dh": p256dh, "auth": auth}})[0], 200)
        c = self.db()
        self.assertEqual([s["endpoint"] for s in store.push_subs(c)], [APPLE])
        c.close()
        self.assertEqual(self.req("POST", "/api/push/unsubscribe", {"endpoint": APPLE})[0], 200)
        c = self.db()
        self.assertEqual(store.push_subs(c), [])
        c.close()
        self.assertEqual(self.req("POST", "/api/push/subscribe", {"endpoint": APPLE, "keys": {"p256dh": p256dh, "auth": auth}}, origin=None)[0], 403)
