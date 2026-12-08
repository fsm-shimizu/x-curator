# x-curator

AI-assisted X (Twitter) curation & publishing tool with a mobile-first PWA (styled with [Basecoat CSS / shadcn/ui](https://basecoatui.com/)).

- **Automated Web Crawling + Site Management**: Crawl RSS / Atom feeds, Hacker News, Lobsters, and newsletters automatically. Add any website URL from the PWA with instant RSS / Atom discovery and validation.
- **Structured Draft Generation + Thread Source Link**: Generates a summary headline, personal opinion draft, bullet points, and attaches the source URL as a reply thread—with deterministic checks for length, unverified numbers, and quote limits.
- **Buffer & X API Integration**: Schedule posts, publish immediately (`shareNow`), and pull read-only post metrics & follower counts from X API v2.
- **iPhone PWA + Web Push Notifications**: Swipe to adopt / reject / schedule from your phone and receive native Web Push notifications (auto-generated VAPID keys).
- **Continuous Feedback Harness**: Learns from your adopt/reject decisions, draft edits, and high-performing posts automatically, proposing versioned rule updates with deterministic safety gates, human approval, one-click rollback, and before/after evaluation (`x-curator harness --propose` / `--report` and PWA **ハーネス**).

---

## Quick Start

Choose either **Route A (Local Mac / PC + Tailscale Serve + Subscription CLI)** or **Route B (Any Cloud / VPS / PaaS / Docker + LLM API)**.

### Route A: Local Mac / PC + Tailscale Serve (Recommended for Subscription Users)

Run `x-curator` on your Mac / Linux PC using your Claude Code (`claude -p`) or Grok (`grok`) subscription. Tailscale Serve gives you a private, permanent `https://<machine>.<tailnet>.ts.net` URL with no custom domain and no public internet exposure:

```bash
git clone https://github.com/fsm-shimizu/x-curator.git && cd x-curator
python3 -m pip install cryptography

# 1. Authenticate Claude Code (run alone to approve workspace trust prompt)
claude login

# 2. Configure environment
cp .env.example .env && chmod 600 .env
# Edit .env:
#   X_CURATOR_LLM_PROVIDER=claude-cli
#   X_CURATOR_APP_URL=https://<your-machine>.<your-tailnet>.ts.net
#   BUFFER_API_KEY=...

# 3. Start web UI + built-in scheduler
set -a && source .env && set +a
PYTHONPATH=src python3 -m x_curator serve --host 127.0.0.1 --port 8781 --scheduler
```

Expose privately over HTTPS with Tailscale Serve:

```bash
tailscale serve --bg 8781
```

Open `https://<your-machine>.<your-tailnet>.ts.net/?k=$(cat data/admin.token)` in iPhone Safari and tap **Share → Add to Home Screen** to enable Web Push notifications.

### Route B: Any Cloud Server / PaaS / Docker + LLM API (24/7 Cloud Hosting, BYOK)

Because `x-curator` is standard Python 3.11+ with SQLite and `cryptography` only, you can deploy it anywhere Python or Docker runs (VPS, Fly.io, Railway, Render, etc.) using your own API key (`anthropic`, `xai`, or `openai` compatible):

```bash
cp .env.example .env
# Edit .env: set X_CURATOR_LLM_PROVIDER=anthropic and ANTHROPIC_API_KEY=...

# Run directly with Python:
set -a && source .env && set +a
PYTHONPATH=src python3 -m x_curator serve --host 0.0.0.0 --port 8781 --scheduler

# Or with Docker:
docker compose up -d
```

Open `https://<your-domain>/?k=<your-token>` (token is in `.env` or auto-generated at `data/admin.token`).

---

## Configuration

- `config/profile.json` — Persona name, X handle, interest topics, selection preferences, and writing tone (also editable in the PWA menu under **プロフィール**).
- `config/sources.json` — Initial seed list of feeds (imported into SQLite on first launch; manage sites anytime in the PWA menu under **Webサイト**).
- `config/llm.json` — LLM provider & model mapping (`anthropic`, `xai`, `openai`, `claude-cli`, `grok-cli`).

## Running Tests

```bash
PYTHONPATH=src:tests python3 -m unittest discover -s tests
node --test tests/js/page.test.mjs
```

## License

MIT
