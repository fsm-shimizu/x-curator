# x-curator

AI-assisted X (Twitter) curation & publishing tool with a mobile-first PWA.

- **Automated Web Crawling + Site Management**: Crawl RSS / Atom feeds, Hacker News, Lobsters, and newsletters automatically. Add any website URL from the PWA with instant RSS / Atom discovery and validation.
- **Structured Draft Generation + Thread Source Link**: Generates a summary headline, personal opinion draft, bullet points, and attaches the source URL as a reply thread—with deterministic checks for length, unverified numbers, and quote limits.
- **Buffer & X API Integration**: Schedule posts, publish immediately (`shareNow`), and pull read-only post metrics & follower counts from X API v2.
- **iPhone PWA + Web Push Notifications**: Swipe to adopt / reject / schedule from your phone and receive native Web Push notifications (auto-generated VAPID keys).
- **Continuous Feedback Harness**: Learns from your adopt/reject decisions, draft edits, and high-performing posts automatically, proposing versioned rule updates with deterministic safety gates, human approval, one-click rollback, and before/after evaluation (`x-curator harness --propose` / `--report` and PWA **改善ハーネス**).

---

## Quick Start

Choose either **Route A (Grok Bot Cloud Linux + Subscription CLI)** or **Route B (Docker / PaaS + LLM API)**.

### Route A: Grok Bot Cloud Linux (No VPS Required)

Run `x-curator` directly inside your persistent Grok Bot cloud Linux VM using your Claude Code (`claude -p`) or Grok (`grok`) subscription:

```bash
git clone <your-repo-url> x-curator
cd x-curator
pip install cryptography

# 1. Authenticate Claude Code (or Grok CLI) inside the cloud Linux VM
claude login

# 2. Configure environment
cp .env.example .env
# Set X_CURATOR_LLM_PROVIDER=claude-cli (or grok-cli)
# Set X_CURATOR_APP_URL to your HTTPS URL (or Cloudflare Tunnel URL)

# 3. Start web UI + built-in scheduler
export $(grep -v '^#' .env | xargs)
PYTHONPATH=src python3 -m x_curator serve --host 0.0.0.0 --port 8781 --scheduler
```

If your VM does not expose a public HTTPS URL directly, attach a free Cloudflare Tunnel so iPhone PWA & Web Push work over HTTPS:

```bash
cloudflared tunnel --url http://127.0.0.1:8781
```

### Route B: Docker / PaaS + LLM API (BYOK)

Deploy a single lightweight container on any VPS, Fly.io, or Railway with your own API key (`anthropic`, `xai`, or `openai`):

```bash
cp .env.example .env
# Edit .env: set X_CURATOR_LLM_PROVIDER=anthropic and ANTHROPIC_API_KEY=...
docker compose up -d
```

Open `http://localhost:8781/?k=<your-token>` (token is in `.env` or auto-generated at `data/admin.token`).

---

## Configuration

- `config/profile.json` — Persona name, X handle, interest topics, selection preferences, and writing tone (also editable in the PWA menu under **プロフィール設定**).
- `config/sources.json` — Initial seed list of feeds (imported into SQLite on first launch; manage sites anytime in the PWA menu under **巡回サイト**).
- `config/llm.json` — LLM provider & model mapping (`anthropic`, `xai`, `openai`, `claude-cli`, `grok-cli`).

## Running Tests

```bash
PYTHONPATH=src:tests python3 -m unittest discover -s tests
```

## License

MIT
