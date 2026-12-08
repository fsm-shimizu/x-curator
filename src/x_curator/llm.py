"""LLM の呼び出しと記録（CLI サブスク枠 / 標準 API 両対応：SPEC_oss 4 節）。

対応プロバイダ:
- CLI: claude / claude-cli（claude -p）, grok / grok-cli（Grok Build CLI）
- API: anthropic（Anthropic Messages API）, xai（xAI Chat Completions）, openai（OpenAI 互換 API）

runner（CLI 用）と http_transport（API 用）は外縁の差し替え口で、テストではネットワーク・実プロセスを呼ばない。
"""
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

TIMEOUT = 300
DEFAULT_CONFIG = {"provider": "claude", "models": {"select": "sonnet", "draft": "opus"}}
CLI_PROVIDERS = ("claude", "claude-cli", "grok", "grok-cli")
API_PROVIDERS = ("anthropic", "xai", "openai")
ALL_PROVIDERS = CLI_PROVIDERS + API_PROVIDERS

API_DEFAULTS = {
    "anthropic": {
        "url": "https://api.anthropic.com/v1/messages",
        "key_env": "ANTHROPIC_API_KEY",
        "models": {"select": "claude-sonnet-4-5", "draft": "claude-sonnet-4-5"},
    },
    "xai": {
        "url": "https://api.x.ai/v1/chat/completions",
        "key_env": "XAI_API_KEY",
        "models": {"select": "grok-4", "draft": "grok-4"},
    },
    "openai": {
        "url": "https://api.openai.com/v1/chat/completions",
        "key_env": "OPENAI_API_KEY",
        "models": {"select": "gpt-4.1-mini", "draft": "gpt-4.1"},
    },
}


def _norm_provider(name: str) -> str:
    if name == "claude-cli":
        return "claude"
    if name == "grok-cli":
        return "grok"
    return name


def load_config(path) -> dict:
    """config/llm.json と環境変数 X_CURATOR_LLM_PROVIDER から LLM 設定を読む。"""
    p = Path(path)
    cfg = json.loads(p.read_text(encoding="utf-8")) if p.exists() else dict(DEFAULT_CONFIG)
    env_prov = os.environ.get("X_CURATOR_LLM_PROVIDER", "").strip()
    if env_prov:
        cfg["provider"] = env_prov
        if env_prov in API_DEFAULTS and "models" not in cfg:
            cfg["models"] = dict(API_DEFAULTS[env_prov]["models"])
    prov = cfg.get("provider")
    if prov not in ALL_PROVIDERS or set(cfg.get("models", {})) != {"select", "draft"}:
        raise ValueError(f"config/llm.json の形が違う: {p}")
    if _norm_provider(prov) == "grok":
        cfg["bin"] = str(Path(cfg.get("bin", "~/.grok/bin/grok")).expanduser())
    if os.environ.get("X_CURATOR_LLM_BASE_URL"):
        cfg["base_url"] = os.environ["X_CURATOR_LLM_BASE_URL"].strip()
    return cfg


_LIMIT = re.compile(r"usage limit|usage_limit_reached|rate limit|weekly limit|\b429\b|quota|insufficient_quota", re.I)
_LIMIT_FIELDS = (("api_error_status", ("429",)), ("api_error", ("usage_limit_reached",)),
                 ("api_error_type", ("rate_limit_error",)))
_STRIP_ENV_KEYS = ("ANTHROPIC_API_KEY", "XAI_API_KEY", "GROK_CODE_XAI_API_KEY", "OPENAI_API_KEY")


def subprocess_runner(argv, stdin, timeout, cwd):
    """本物の CLI runner。テストでは使わない。サブスク外の従量課金を防ぐため API キーを環境から除去する。"""
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV_KEYS}
    try:
        p = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout, cwd=cwd, env=env)
    except subprocess.TimeoutExpired as e:
        raise TimeoutError from e
    return p.returncode, p.stdout, p.stderr


def default_http_transport(url: str, body: bytes, headers: dict, timeout: int) -> tuple[int, str]:
    """標準ライブラリ urllib での HTTP POST。API キーはヘッダ内のみに留める。"""
    req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace") if e.fp else ""
        return e.code, raw
    except TimeoutError:
        raise
    except Exception as e:
        raise RuntimeError(f"HTTP error: {type(e).__name__}") from None


def calls_today(conn, day: str) -> int:
    """1 日の呼び出し数。running の行も数える（途中で落ちた呼び出しも漏らさない）。"""
    return conn.execute("select count(*) from llm_calls where day=?", (day,)).fetchone()[0]


def _classify(rc: int, data: dict | None, stderr: str, provider: str = "claude") -> str:
    out_key, text_key = ("structuredOutput", "text") if provider == "grok" else ("structured_output", "result")
    if rc == 0 and data is not None and not data.get("is_error") and isinstance(data.get(out_key), dict):
        return "ok"
    if isinstance(data, dict) and any(str(data.get(k) or "") in vals for k, vals in _LIMIT_FIELDS):
        return "limit"
    if rc == 0 and not (isinstance(data, dict) and data.get("is_error")):
        return "failed"
    text = (str(data.get(text_key, "")) if isinstance(data, dict) else "") + "\n" + (stderr or "")
    return "limit" if _LIMIT.search(text) else "failed"


def _grok_argv(cfg: dict, model: str, system: str, schema: dict, prompt_file: Path, cwd: Path) -> list[str]:
    """Grok Build（grok）の 1 回の呼び出し。道具・ウェブ検索・下位の担当・記憶・計画を使わず、空のフォルダで動かす。"""
    return [cfg["bin"], "--prompt-file", str(prompt_file), "--model", model, "--output-format", "json",
            "--json-schema", json.dumps(schema, ensure_ascii=False), "--system-prompt-override", system,
            "--tools", "", "--permission-mode", "dontAsk", "--disable-web-search", "--no-subagents",
            "--no-memory", "--no-plan", "--max-turns", "3", "--cwd", str(cwd), "--no-auto-update"]


def _api_request(provider: str, cfg: dict, model: str, system: str, schema: dict, user_text: str) -> tuple[str, bytes, dict]:
    meta = API_DEFAULTS[provider]
    key_env = cfg.get("api_key_env") or meta["key_env"]
    api_key = os.environ.get(key_env, "").strip()
    if not api_key:
        raise ValueError(f"環境変数 {key_env} が設定されていません")
    url = cfg.get("base_url") or meta["url"]
    if provider == "anthropic":
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        payload = {
            "model": model,
            "max_tokens": int(cfg.get("max_tokens", 4096)),
            "system": system,
            "messages": [{"role": "user", "content": user_text}],
            "tools": [{
                "name": "emit_result",
                "description": "Return structured JSON result matching schema.",
                "input_schema": schema,
            }],
            "tool_choice": {"type": "tool", "name": "emit_result"},
        }
    else:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user_text},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "result", "strict": True, "schema": schema},
            },
        }
    return url, json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers


def _parse_api_response(provider: str, status: int, raw: str) -> tuple[str, dict | None, list[str]]:
    if status == 429:
        return "limit", None, []
    try:
        data = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        return ("limit" if _LIMIT.search(raw or "") else "failed"), None, []
    if status != 200:
        err_blob = json.dumps(data.get("error", data), ensure_ascii=False)
        return ("limit" if _LIMIT.search(err_blob) else "failed"), None, []
    model_used = [str(data["model"])] if isinstance(data.get("model"), str) else []
    if provider == "anthropic":
        for blk in data.get("content") or []:
            if isinstance(blk, dict) and blk.get("type") == "tool_use" and isinstance(blk.get("input"), dict):
                return "ok", blk["input"], model_used
        return "failed", None, model_used
    choices = data.get("choices") or []
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        content = msg.get("content")
        if isinstance(content, str):
            try:
                parsed = json.loads(content)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                return "ok", parsed, model_used
    return "failed", None, model_used


def call(purpose: str, model: str, system: str, schema: dict, stdin: str, *, runner, conn, run_id: int, day: str,
         logs_dir, cwd, examples_sha256: str | None = None, config: dict | None = None,
         http_transport=None) -> dict:
    """1 回呼び、{"result": ok|failed|limit, "output": 構造化出力か None} を返す。"""
    cfg = config or DEFAULT_CONFIG
    raw_provider = cfg["provider"]
    provider = _norm_provider(raw_provider)

    if provider in API_PROVIDERS:
        use_model = cfg.get("models", {}).get(purpose) or cfg.get("models", {}).get("draft") or model
        cur = conn.execute(
            "insert into llm_calls(run_id, day, purpose, model, system_sha256, examples_sha256, cwd, result)"
            " values (?,?,?,?,?,?,?, 'running')",
            (run_id, day, purpose, use_model, hashlib.sha256(system.encode()).hexdigest(), examples_sha256, str(cwd)),
        )
        call_id = cur.lastrowid
        started = time.monotonic()
        transport = http_transport or default_http_transport
        status, raw, err, output, models = -1, "", "", None, []
        try:
            url, body, headers = _api_request(provider, cfg, use_model, system, schema, stdin)
            status, raw = transport(url, body, headers, TIMEOUT)
            result, output, models = _parse_api_response(provider, status, raw)
        except TimeoutError:
            result, err = "failed", "timeout"
        except Exception as e:
            result, err = "failed", f"{type(e).__name__}: {e}"
        conn.execute(
            "update llm_calls set result=?, responded_models=?, seconds=? where id=?",
            (result, json.dumps(models), round(time.monotonic() - started, 2), call_id),
        )
        if result != "ok":
            logs = Path(logs_dir)
            logs.mkdir(parents=True, exist_ok=True)
            (logs / f"llm-{call_id}.txt").write_text(
                f"at={datetime.now(timezone.utc).isoformat()} provider={provider} status={status}\n--- body\n{raw[:2000]}\n--- err\n{err}\n",
                encoding="utf-8",
            )
        return {"result": result, "output": output if result == "ok" else None}

    prompt_file = None
    if provider == "grok":
        model = cfg["models"].get(purpose) or cfg["models"]["draft"]
        work = Path(cwd) / "grok-cwd"
        work.mkdir(parents=True, exist_ok=True)
        inbox = Path(cwd) / "grok-in"
        inbox.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=inbox, suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(stdin)
        prompt_file = Path(name)
        argv = _grok_argv(cfg, model, system, schema, prompt_file, work)
        stdin = None
    else:
        if cfg is not DEFAULT_CONFIG and purpose in cfg.get("models", {}):
            model = cfg["models"][purpose]
        argv = ["claude", "-p", "--safe-mode", "--model", model, "--tools", "", "--setting-sources", "",
                "--strict-mcp-config", "--no-session-persistence", "--output-format", "json",
                "--system-prompt", system, "--json-schema", json.dumps(schema, ensure_ascii=False)]
    cur = conn.execute("insert into llm_calls(run_id, day, purpose, model, system_sha256, examples_sha256, cwd, result)"
                       " values (?,?,?,?,?,?,?, 'running')",
                       (run_id, day, purpose, model, hashlib.sha256(system.encode()).hexdigest(), examples_sha256, str(cwd)))
    call_id = cur.lastrowid
    started = time.monotonic()
    out, err, rc, data = "", "", -1, None
    try:
        rc, out, err = runner(argv, stdin, TIMEOUT, str(cwd))
        try:
            data = json.loads(out) if out else None
        except json.JSONDecodeError:
            data = None
        if not isinstance(data, dict):
            data = None
        result = _classify(rc, data, err, provider)
    except TimeoutError:
        result, err = "failed", "timeout"
    finally:
        if prompt_file is not None:
            prompt_file.unlink(missing_ok=True)
    models = sorted((data or {}).get("modelUsage", {}).keys()) if isinstance(data, dict) else []
    conn.execute("update llm_calls set result=?, responded_models=?, seconds=? where id=?",
                 (result, json.dumps(models), round(time.monotonic() - started, 2), call_id))
    if result != "ok":
        logs = Path(logs_dir)
        logs.mkdir(parents=True, exist_ok=True)
        (logs / f"llm-{call_id}.txt").write_text(
            f"at={datetime.now(timezone.utc).isoformat()} rc={rc}\n--- stdout\n{out}\n--- stderr\n{err}\n", encoding="utf-8")
    out_key = "structuredOutput" if provider == "grok" else "structured_output"
    return {"result": result, "output": data.get(out_key) if result == "ok" else None}
