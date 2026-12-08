"""x-curator の入口。本物の取得・LLM・通知・時計をここで詰め、ほかのモジュールは引数で受け取る。

使い方:
  x-curator run --daily          毎朝の実行（launchd の 6:00）
  x-curator run --more           今日の候補を上限（30 本）まで足す（朝の実行の後に手で流す）
  x-curator check                今日の成功の記録が無ければ知らせる（launchd の 7:30）
  x-curator report --days 14     段階 2 の集計
  x-curator open                 確認画面のサーバーを起こしてブラウザで開く
  x-curator serve [--test --data DIR --now ISO]   サーバーだけを起こす（--test は試験の口）
  x-curator send --tick          予約を Buffer へ渡す（launchd の 10 分おき。段階 3）
  x-curator metrics --tick       出た投稿の数字を X API から取り直す（launchd の 30 分おき。SPEC_analytics）
  x-curator send --pause         投稿を止め、Buffer の予約を取り下げる
  x-curator send --enable        出す機能を有効にする（Buffer のチャンネルと上限を確かめる）
  x-curator send --strict on|off 読み戻した本文の不一致で止めるか
  x-curator buffer-setup         Buffer のチャンネルを確かめて data/buffer.json を書く
"""
import argparse
import json
import os
import secrets
import subprocess
import sys
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from x_curator import buffer, fetch, harness, llm, report, run, scheduler, send, server, store
from x_curator import messages as M

JST = ZoneInfo("Asia/Tokyo")
PKG = Path(__file__).resolve().parent
APP = PKG.parent  # 実行用の配置では A/app、リポジトリでは R/src
ROOT = store.PROD_ROOT


def _config() -> dict:
    env_dir = os.environ.get("X_CURATOR_CONFIG_DIR")
    cands = ([Path(env_dir) / "sources.json"] if env_dir else []) + [
        APP.parent / "config/sources.json",
        APP / "config/sources.json",
        PKG.parents[1] / "config/sources.json",
    ]
    for p in cands:
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    raise SystemExit("config/sources.json が見つからない")


def _llm_config() -> dict:
    """config/llm.json と環境変数から LLM 設定を読む。"""
    env_dir = os.environ.get("X_CURATOR_CONFIG_DIR")
    cands = ([Path(env_dir) / "llm.json"] if env_dir else []) + [
        APP.parent / "config/llm.json",
        APP / "config/llm.json",
        PKG.parents[1] / "config/llm.json",
    ]
    for p in cands:
        if p.exists():
            return llm.load_config(p)
    return llm.load_config(PKG / "missing-llm.json")


def _version() -> str:
    p = APP / "VERSION"
    return p.read_text().strip() if p.exists() else "dev"


def notify(text: str) -> None:
    """通知（macOS では通知センター、Linux / Docker では stderr へ記録）。"""
    if sys.platform == "darwin" and Path("/usr/bin/osascript").exists():
        subprocess.run(["/usr/bin/osascript", "-e", "on run argv", "-e",
                        'display notification (item 1 of argv) with title "x-curator"', "-e", "end run", text],
                       check=False, capture_output=True, timeout=10)
    else:
        sys.stderr.write(f"[x-curator] {text}\n")
        sys.stderr.flush()


def _data_dir(arg: str | None) -> Path:
    if arg:
        return Path(arg)
    if os.environ.get("X_CURATOR_DATA_DIR"):
        return Path(os.environ["X_CURATOR_DATA_DIR"])
    if os.environ.get("X_CURATOR_PROD") == "1":
        return ROOT / "data"
    return Path.cwd() / "data"


# 段階 3 の Buffer の口。送り先は buffer.ENDPOINT に固定し、命令・環境変数・設定ファイルに差し替えの口を作らない
# （PLAN_stage3 1 節。試験はこのモジュールの値を差し替える）
KEY_PATH = Path.home() / ".config/x-curator/buffer.env"
BUFFER_ENDPOINT = buffer.ENDPOINT
TRANSPORT = buffer.urllib_transport
BUFFER_TIMEOUT = 20


def call_buffer(query, variables, *, key):
    return buffer.call(query, variables, endpoint=BUFFER_ENDPOINT, key=key, transport=TRANSPORT, timeout=BUFFER_TIMEOUT)


def fetch_fx(status_id: str):
    """fxTwitter の公開の取得（段階 1 の fetch.http_get。許す host は api.fxtwitter.com だけ）。"""
    status, body = fetch.http_get(f"https://api.fxtwitter.com/i/status/{status_id}", {"api.fxtwitter.com"},
                                  {"User-Agent": _config()["user_agent"]}, timeout=20)
    try:
        return status, json.loads(body) if body else None
    except ValueError:
        return status, None


def cmd_send(a) -> int:
    data = _data_dir(a.data)
    now = datetime.now(JST)
    if a.tick:
        r = send.tick(data_dir=data, now=now, call_buffer=call_buffer, fetch_fx=fetch_fx, notifier=notify, key_path=KEY_PATH)
        # スマートフォンへの通知（SPEC_notify）。失敗しても投稿の処理の結果は変えない
        try:
            from x_curator import push  # 使うときだけ読む（暗号のライブラリが無くても投稿の処理は止めない）
            r["push"] = push.tick(data_dir=data, now=now)
        except Exception as e:  # noqa: BLE001
            r["push"] = {"error": type(e).__name__}
        print(json.dumps(r, ensure_ascii=False))
        return 0
    if a.pause:
        r = send.pause_and_withdraw(data_dir=data, now=now, reason=M.P_MANUAL, call_buffer=call_buffer, key_path=KEY_PATH,
                                    notifier=notify)
        print(json.dumps(r, ensure_ascii=False))
        return 0
    conn = store.open_db(data / "state.sqlite")
    try:
        if a.strict:
            store.set_setting(conn, "readback_strict", a.strict == "on", now)
            print(f"readback_strict: {a.strict == 'on'}")
            return 0
        ob = send.open_buffer(conn, data, call_buffer, KEY_PATH, now)
        if ob is None:
            print(M.P_NO_SETTINGS, file=sys.stderr)
            return 1
        try:
            r = send.enable(conn, now, ob[0])
        except send.EnableError as e:
            print(e.reason, file=sys.stderr)
            return 1
        print("すでに有効です" if r["already"] else "出す機能を有効にしました")
        for x in r["dry_run"]:
            print(f"試運転の予約（出さない）\t{x['candidate_id']}\t{x['scheduled_at']}")
        return 0
    finally:
        conn.close()


def cmd_metrics(a) -> int:
    """投稿の数字の取り直し（SPEC_analytics 2.2。launchd の 30 分おき）。"""
    from . import metrics
    r = metrics.tick(data_dir=_data_dir(a.data), now=datetime.now(JST), notifier=notify)
    print(json.dumps(r, ensure_ascii=False))
    return 0


def cmd_feedback(a) -> int:
    """実績の要約を毎朝の入力に添えるかの切り替え（SPEC_feedback 2.4）。次の実行の最初に読まれる。"""
    from . import feedback
    conn = store.open_db(_data_dir(a.data) / "state.sqlite")
    try:
        if a.mode != "status":
            feedback.set_enabled(conn, a.mode == "on", datetime.now(JST))
        print(f"feedback: {'on' if feedback.enabled(conn) else 'off'}")
    finally:
        conn.close()
    return 0


def cmd_add_url(a) -> int:
    """確認画面の「追加」が起こす：渡した URL の候補 1 本の本文を取り、下書きを作る（2026-12-03）。"""
    ua = _config()["user_agent"]
    return run.add_url(data_dir=_data_dir(a.data), now=datetime.now(JST), candidate_id=a.candidate,
                       fetch_article=lambda u: fetch.fetch_article(u, user_agent=ua), runner=llm.subprocess_runner,
                       notifier=notify, code_version=_version(), llm_config=_llm_config())


def cmd_buffer_setup(a) -> int:
    """data/buffer.json を書く（3.9）。チャンネルがアカウント全体で X の 1 つだけのときだけ。"""
    data = _data_dir(a.data)
    try:
        key = buffer.read_key(KEY_PATH)
    except buffer.KeyFileError as e:
        print(f"Buffer の API キーを読めません（{e.reason}）", file=sys.stderr)
        return 1
    try:
        acc = send.check_account(lambda q, v: call_buffer(q, v, key=key))
    except send.EnableError as e:
        print(e.reason, file=sys.stderr)
        return 1
    data.mkdir(parents=True, exist_ok=True)
    tmp = data / ".buffer.json.tmp"
    tmp.write_text(json.dumps({"organization_id": acc["organization_id"], "channel_id": acc["channel_id"]}), encoding="utf-8")
    os.replace(tmp, data / "buffer.json")
    print(f"書きました: {data / 'buffer.json'}")
    return 0


def cmd_daily(a) -> int:
    cfg = _config()
    ua = cfg["user_agent"]
    data = _data_dir(a.data)
    now = datetime.now(JST)
    conn = store.open_db(data / "state.sqlite")
    try:
        store.seed_sources(conn, cfg.get("sources", []), now)
        active_sources = store.list_sources(conn, enabled_only=True)
    finally:
        conn.close()
    allowed = {urlsplit(s["url"]).hostname for s in active_sources if urlsplit(s["url"]).hostname}
    if any(s.get("kind") == "tldr" for s in active_sources):
        allowed.add("tldr.tech")
    headers = {"User-Agent": ua}

    def fetch_source(entry, url):
        status, body = fetch.http_get(url, allowed, headers, timeout=30)
        if status != 200:
            raise OSError(f"HTTP {status}")
        return body

    return run.daily(data_dir=data, now=now, sources=active_sources, fetch_source=fetch_source,
                     fetch_article=lambda u: fetch.fetch_article(u, user_agent=ua), runner=llm.subprocess_runner,
                     notifier=notify, code_version=_version(), sleep=time.sleep, llm_config=_llm_config())  # 打ち切りは run.daily の既定（120 分）


def cmd_more(a) -> int:
    ua = _config()["user_agent"]
    return run.more(data_dir=_data_dir(a.data), now=datetime.now(JST), fetch_article=lambda u: fetch.fetch_article(u, user_agent=ua),
                    runner=llm.subprocess_runner, notifier=notify, code_version=_version(), llm_config=_llm_config())


def cmd_check(a) -> int:
    return run.check(data_dir=_data_dir(a.data), now=datetime.now(JST), notifier=notify)


def cmd_report(a) -> int:
    conn = store.open_db(_data_dir(a.data) / "state.sqlite")
    try:
        rows = report.table(conn, a.days, datetime.now(JST).date().isoformat())
    finally:
        conn.close()
    cols = ["day", "candidates", "body_none", "draft_none", "scheduled_unedited", "scheduled_edited", "adopted", "rejected",
            "red_numbers", "number_errors", "number_errors_red", "number_errors_other", "number_errors_after_schedule",
            "edits", "edits_with_note", "drops"]
    print("\t".join(cols))
    for r in rows:
        print("\t".join(json.dumps(r[c], ensure_ascii=False) if c == "drops" else str(r[c]) for c in cols))
    print(f"予約した日の数\t{report.days_with_schedule(rows)} / {len(rows)}")
    conn = store.open_db(_data_dir(a.data) / "state.sqlite")
    try:
        if store.get_send_settings(conn)["send_enabled_at"]:  # 段階 3 の集計（SPEC_stage3 3.8）
            print()
            print("\t".join(report.STAGE3_COLS))
            for r in report.stage3_table(conn, a.days, datetime.now(JST).date().isoformat()):
                print("\t".join(str(r[c]) for c in report.STAGE3_COLS))
    finally:
        conn.close()
    return 0


def _load_or_create_admin_token(data: Path) -> str:
    env_tok = os.environ.get("X_CURATOR_ADMIN_TOKEN", "").strip()
    if env_tok:
        return env_tok
    p = data / "admin.token"
    if p.exists():
        val = p.read_text(encoding="utf-8").strip()
        if val:
            return val
    val = secrets.token_urlsafe(24)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(val + "\n")
    os.chmod(p, 0o600)
    return val


def cmd_serve(a) -> int:
    data = _data_dir(a.data)
    data.mkdir(parents=True, exist_ok=True)
    now = datetime.fromisoformat(a.now) if a.now else None
    if a.test:
        if data.resolve().is_relative_to((ROOT / "data").resolve()):
            raise SystemExit("--test は実行用の記録を開かない")
        token = os.environ.get("X_CURATOR_TEST_TOKEN")
        if not token:
            raise SystemExit("--test には X_CURATOR_TEST_TOKEN が要る")
    else:
        token = os.environ.get("X_CURATOR_SERVE_TOKEN") or (
            _load_or_create_admin_token(data) if (a.scheduler or a.host != "127.0.0.1") else None
        )
        # 初回起動時に config/sources.json を DB へ取り込む（空のときのみ）
        conn = store.open_db(data / "state.sqlite")
        try:
            try:
                store.seed_sources(conn, _config().get("sources", []), now or datetime.now(JST))
            except SystemExit:
                pass
        finally:
            conn.close()
    remote = None
    if a.remote:
        # スマートフォンからの口（SPEC 3.6.1）。data/remote.json（host・login）が無ければ起動しない。止まらずに待ち受け続ける
        if a.test:
            raise SystemExit("--remote と --test は一緒に使わない")
        remote = json.loads((data / "remote.json").read_text(encoding="utf-8"))
    send_ctx = None if a.test else {"call_buffer": call_buffer, "key_path": KEY_PATH, "notifier": notify}
    app_url = os.environ.get("X_CURATOR_APP_URL", "").strip() or None
    persistent = bool(remote or a.scheduler or a.host != "127.0.0.1")
    srv = server.make_server(
        data,
        test_token=token if a.test else None,
        now=now,
        port=a.port,
        token=None if a.test else token,
        remote=remote,
        idle_timeout=0 if persistent else 1800,
        send_ctx=send_ctx,
        spawn_add_url=not a.test,
        host=a.host,
        app_url=app_url,
        reusable_token=persistent and not remote,
    )
    sched = None
    if a.scheduler and not a.test:
        daily_ns = argparse.Namespace(data=str(data))
        send_ns = argparse.Namespace(data=str(data), tick=True, pause=False, enable=False, strict=None)
        metrics_ns = argparse.Namespace(data=str(data), tick=True)
        harness_ns = argparse.Namespace(data=str(data), propose=True, report=False)
        sched = scheduler.Scheduler(
            daily_fn=lambda: cmd_daily(daily_ns),
            send_fn=lambda: cmd_send(send_ns),
            metrics_fn=lambda: cmd_metrics(metrics_ns),
            harness_fn=lambda: cmd_harness(harness_ns),
            daily_time=os.environ.get("X_CURATOR_DAILY_TIME", "06:00"),
            harness_time=os.environ.get("X_CURATOR_HARNESS_TIME", "07:00"),
        )
        sched.start()
    pid = data / srv.pid_name
    pid.write_text(str(os.getpid()))
    print(f"http://{a.host}:{srv.server_address[1]}/", flush=True)
    try:
        srv.serve_forever()
    finally:
        if sched is not None:
            sched.stop()
        srv.server_close()
        pid.unlink(missing_ok=True)
    return 0


def cmd_open(a) -> int:
    """前のサーバーを（x_curator serve のときだけ）止め、新しいサーバーを起こしてブラウザで開く（SPEC 3.6）。"""
    data = _data_dir(a.data)
    data.mkdir(parents=True, exist_ok=True)
    pid_file = data / "server.pid"
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text().strip())
            cmd = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
            if "x_curator serve" in cmd:
                os.kill(pid, 15)
        except (ValueError, ProcessLookupError):
            pass
        pid_file.unlink(missing_ok=True)
    token = secrets.token_urlsafe(32)
    env = {**os.environ, "X_CURATOR_SERVE_TOKEN": token}
    logs = data.parent / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    err = open(logs / "serve.err.log", "a")  # サーバーの 500 の traceback を残す
    p = subprocess.Popen([sys.executable, "-m", "x_curator", "serve", "--data", str(data)], env=env,
                         stdout=subprocess.PIPE, stderr=err, text=True, start_new_session=True)
    url = p.stdout.readline().strip()
    if not url.startswith("http://127.0.0.1:"):
        raise SystemExit("サーバーを起こせなかった")
    webbrowser.open(f"{url}?k={token}")
    return 0


def cmd_harness(a) -> int:
    data = _data_dir(a.data)
    data.mkdir(parents=True, exist_ok=True)
    now = datetime.now(JST)
    conn = store.open_db(data / "state.sqlite")
    try:
        if a.propose:
            res = harness.propose_improvements(
                conn,
                now=now,
                runner=llm.subprocess_runner,
                logs_dir=data.parent / "logs",
                cwd=data,
                llm_config=_llm_config(),
            )
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res.get("status") in ("ok", "skipped") else 1
        print(json.dumps(harness.summary(conn, now), ensure_ascii=False, indent=2))
        return 0
    finally:
        conn.close()


def _load_env_file(path: Path) -> None:
    """権限 600 の .env ファイルを読み込み、未設定の環境変数だけ補う（launchd 常駐用）。"""
    import stat
    if not path.is_file():
        return
    st = path.stat()
    if stat.S_IMODE(st.st_mode) != 0o600:
        raise SystemExit(f"環境変数ファイルの権限を 600 にしてください: {path}")
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k and k not in os.environ:
            os.environ[k] = v


def main(argv=None) -> int:
    env_file = os.environ.get("X_CURATOR_ENV_FILE")
    if env_file:
        _load_env_file(Path(env_file))
    elif os.environ.get("X_CURATOR_PROD") == "1":
        _load_env_file(Path.home() / ".config/x-curator/prod.env")
    ap = argparse.ArgumentParser(prog="x-curator")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    g = r.add_mutually_exclusive_group(required=True)
    g.add_argument("--daily", action="store_true")
    g.add_argument("--more", action="store_true", help="今日の候補が上限に足りないとき、判定に回らなかった記事を判定して足す")
    r.add_argument("--data")
    c = sub.add_parser("check")
    c.add_argument("--data")
    rp = sub.add_parser("report")
    rp.add_argument("--days", type=int, default=14)
    rp.add_argument("--data")
    s = sub.add_parser("serve")
    s.add_argument("--test", action="store_true")
    s.add_argument("--data")
    s.add_argument("--now")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=0)
    s.add_argument("--remote", action="store_true")
    s.add_argument("--scheduler", action="store_true", help="内蔵スケジューラ（巡回・送信・分析）を同時に動かす")
    o = sub.add_parser("open")
    o.add_argument("--data")
    sd = sub.add_parser("send")
    g = sd.add_mutually_exclusive_group(required=True)
    g.add_argument("--tick", action="store_true")
    g.add_argument("--pause", action="store_true")
    g.add_argument("--enable", action="store_true")
    g.add_argument("--strict", choices=["on", "off"])
    sd.add_argument("--data")
    mt = sub.add_parser("metrics")
    mt.add_argument("--tick", action="store_true", required=True)
    mt.add_argument("--data")
    bs = sub.add_parser("buffer-setup")
    bs.add_argument("--data")
    au = sub.add_parser("add-url")
    au.add_argument("--candidate", type=int, required=True)
    au.add_argument("--data")
    fbp = sub.add_parser("feedback", help="実績の要約を毎朝の入力に添えるか（on・off）と今の値（status）")
    fbp.add_argument("mode", choices=["on", "off", "status"])
    fbp.add_argument("--data")
    hrp = sub.add_parser("harness", help="自動改善ハーネス（週次の改善案生成・評価レポート）")
    hg = hrp.add_mutually_exclusive_group(required=True)
    hg.add_argument("--propose", action="store_true")
    hg.add_argument("--report", action="store_true")
    hrp.add_argument("--data")
    a = ap.parse_args(argv)
    return {"run": lambda a: cmd_more(a) if a.more else cmd_daily(a), "check": cmd_check, "report": cmd_report, "serve": cmd_serve,
            "open": cmd_open, "send": cmd_send, "buffer-setup": cmd_buffer_setup, "add-url": cmd_add_url,
            "metrics": cmd_metrics, "feedback": cmd_feedback, "harness": cmd_harness}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
