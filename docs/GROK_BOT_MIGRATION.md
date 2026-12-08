# Grok Bot クラウド Linux 環境への移行・実機テスト手順

VPS を契約せず、**Grok Bot に割り当てられた常時稼働クラウド Linux VM** 上で `x-curator`（＋ Claude Code / Grok CLI サブスク枠）を動かすための手順です。

---

## 1. 事前準備（既存 Mac からのデータ移行をする場合）

既存 Mac の本番データを引き継ぐ場合は、まずバックアップを取ります（新規で始める場合はスキップ）。

```bash
# Mac 側でバックアップ
cp -p "$HOME/Library/Application Support/x-curator/data/state.sqlite" ./state.sqlite.bak
# X API アナリティクスを使っている場合
cp -p "$HOME/.config/x-curator/x-oauth.json" ./x-oauth.json.bak
```

---

## 2. Grok Bot クラウド Linux VM でのセットアップ

Grok Bot のターミナル（またはチャット指示）で以下を実行します。

```bash
# 1. リポジトリを取得
git clone <PUBLIC_REPO_URL> x-curator
cd x-curator

# 2. 依存パッケージ導入（最小依存: cryptography のみ）
pip install -e .

# 3. Claude Code（または Grok CLI）のサブスク認証を通す
claude login
# （Grok CLI を使う場合: grok login）

# 4. 環境変数ファイルを作成（権限 600）
cp .env.example .env
chmod 600 .env
```

`.env` を編集して以下を設定します：

```dotenv
X_CURATOR_LLM_PROVIDER=claude-cli
X_CURATOR_DAILY_TIME=06:00
BUFFER_API_KEY=<あなたの Buffer API キー>
X_CLIENT_ID=<X API OAuth Client ID（アナリティクスを使う場合）>
X_CLIENT_SECRET=<X API OAuth Client Secret>
# HTTPS 公開 URL（手順 3 で確定した URL を入れる）
X_CURATOR_APP_URL=https://<あなたの公開ドメイン>
```

既存データを引き継ぐ場合は、`./data/state.sqlite` にバックアップを配置します（初回起動時に自動でスキーマ v7 へマイグレーション＋事前バックアップが作成されます）。

---

## 3. HTTPS 公開経路の確保（iPhone PWA・通知のため）

iPhone のホーム画面追加（PWA）と Web Push 通知には **HTTPS の URL** が必須です。

- **Grok Bot VM に標準の外部 HTTPS URL がある場合**: その URL を `.env` の `X_CURATOR_APP_URL` に設定。
- **無い場合（推奨: Cloudflare Tunnel・無料）**:
  ```bash
  # テスト用（一時 URL）
  cloudflared tunnel --url http://127.0.0.1:8781
  # 常時運用（固定 URL）: Cloudflare Zero Trust の Named Tunnel トークンで起動
  cloudflared tunnel run --token <CLOUDFLARE_TUNNEL_TOKEN>
  ```

---

## 4. 起動（Web UI ＋ 内蔵スケジューラ）

```bash
set -a; source .env; set +a
x-curator serve --host 0.0.0.0 --port 8781 --scheduler
```

初回起動時に管理トークンが `./data/admin.token`（権限 600）へ自動生成され、VAPID 鍵（iPhone 通知用）も `./data/vapid.key`（権限 600）へ自動生成されます。

iPhone の Safari で `https://<あなたの公開ドメイン>/?k=$(cat data/admin.token)` を開き、共有ボタン → **「ホーム画面に追加」** を実行してメニューから通知をオンにします。

---

## 5. 実機スモークチェックリスト

| # | 確認項目 | 確認方法 | 合格基準 |
|---|---|---|---|
| 1 | **Web サイト追加（即時検証）** | PWA メニュー → **巡回サイト** から RSS ありサイトと RSS なしサイトを追加 | RSS ありは一覧に追加され、RSS なしは即時に赤いエラーで拒否（一覧に入らない） |
| 2 | **プロフィール反映** | PWA メニュー → **プロフィール設定** で名前・ハンドルを変更して保存 | プレビュー画面の表示名・ハンドルが即座に切り替わる |
| 3 | **iPhone Web Push 通知** | ホーム画面 PWA からメニュー → **通知をオンにする** | 許可ダイアログ後に通知が有効化される |
| 4 | **Buffer 即時投稿（1 件）** | テスト記事で **今すぐ投稿** を実行 | X に本文＋返信スレッド（元記事 URL）が投稿され、重複投稿が起きない |
| 5 | **改善ハーネス（1 回）** | `x-curator harness --propose` → PWA メニュー → **改善ハーネス** | 編集差分からの提案が表示され、承認→版更新／ロールバックが動作する |
