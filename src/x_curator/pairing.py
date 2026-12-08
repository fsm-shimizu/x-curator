"""スマートフォンの登録（SPEC 3.6.1）。

スマートフォンが常駐のサーバー（tailscale serve の口）で申し込むと 4 桁の番号が出る。Mac の画面（127.0.0.1 の口）で
同じ番号を許可すると、スマートフォンにその端末だけの合言葉を cookie で渡す。2 つのサーバーは別のプロセスなので、
申し込みと登録済みの端末は data/pair/ のファイル（フォルダ 0700・ファイル 0600）で受け渡す。合言葉は sha256 だけを残す。
"""
import fcntl
import hashlib
import json
import os
import secrets
from contextlib import contextmanager
from pathlib import Path

TTL = 600          # 申し込みが効く秒数
MAX_PENDING = 3    # 同時に待てる申し込みの数（古いものから捨てる）


def _sha(v: str) -> str:
    return hashlib.sha256(v.encode("utf-8")).hexdigest()


def _dir(data_dir) -> Path:
    d = Path(data_dir) / "pair"
    d.mkdir(mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    return d


@contextmanager
def _locked(data_dir):
    d = _dir(data_dir)
    fd = os.open(d / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield d
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _write(path: Path, value):
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False)
    os.replace(tmp, path)


def _live(pending, now: float):
    return [p for p in pending if now - p["created"] < TTL]


def request(data_dir, now: float) -> tuple[str, str]:
    """申し込みを作り、(スマートフォンに cookie で持たせる申し込みの札, 画面に出す 4 桁の番号) を返す。"""
    ticket = secrets.token_urlsafe(32)
    with _locked(data_dir) as d:
        pending = _live(_read(d / "pending.json", []), now)
        used = {p["code"] for p in pending}
        code = next(c for c in (f"{secrets.randbelow(10000):04d}" for _ in range(100)) if c not in used)
        pending.append({"ticket": _sha(ticket), "code": code, "created": now, "secret": None})
        _write(d / "pending.json", pending[-MAX_PENDING:])
    return ticket, code


def pending_codes(data_dir, now: float) -> list[str]:
    """Mac の画面に出す、許可を待っている番号（許可済みと期限切れは除く）。"""
    with _locked(data_dir) as d:
        return [p["code"] for p in _live(_read(d / "pending.json", []), now) if p["secret"] is None]


def approve(data_dir, code: str, now: float) -> bool:
    """Mac の画面で番号を許可する。合えば端末の合言葉を作って登録し、受け渡しまで申し込みに置く。"""
    with _locked(data_dir) as d:
        pending = _live(_read(d / "pending.json", []), now)
        hit = [p for p in pending if p["secret"] is None and secrets.compare_digest(p["code"], str(code))]
        if len(hit) != 1:
            return False
        secret = secrets.token_urlsafe(32)
        hit[0]["secret"] = secret
        devices = _read(d / "devices.json", [])
        devices.append({"sha256": _sha(secret), "added": now})
        _write(d / "devices.json", devices)
        _write(d / "pending.json", pending)
    return True


def poll(data_dir, ticket: str, now: float) -> tuple[str, str | None]:
    """スマートフォンが待つ。("waiting", None)・("ok", 端末の合言葉)・("expired", None) のどれか。渡したら申し込みを消す。"""
    with _locked(data_dir) as d:
        pending = _live(_read(d / "pending.json", []), now)
        mine = [p for p in pending if secrets.compare_digest(p["ticket"], _sha(ticket))]
        if not mine:
            _write(d / "pending.json", pending)
            return "expired", None
        if mine[0]["secret"] is None:
            return "waiting", None
        _write(d / "pending.json", [p for p in pending if p is not mine[0]])
        return "ok", mine[0]["secret"]


def device_ok(data_dir, secret: str) -> bool:
    if not secret:
        return False
    h = _sha(secret)
    with _locked(data_dir) as d:
        return any(secrets.compare_digest(x["sha256"], h) for x in _read(d / "devices.json", []))
