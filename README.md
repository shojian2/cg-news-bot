# cg-news-bot

毎日 **07:00 JST**（`22:00 UTC`）に、過去7日以内のCG・リアルタイムレンダリング・DCC関連ニュースを収集して Slack へ投稿する GitHub Actions ボットです。

監視する X アカウント・サイト（RSS/Atom 直接取得 + Web 検索併用）・リサーチに使う LLM プロバイダ／モデル（OpenAI / Gemini / Anthropic）を、**設定ファイル（GitHub上で編集）** と **Slackコマンド** の両方から運用調整できます。

## 1. 必要な設定

GitHub リポジトリの **Settings → Secrets and variables → Actions** で以下を登録します。

### Secrets

- `SLACK_BOT_TOKEN`: Slack App の Bot User OAuth Token（`xoxb-...`）
- 使用する LLM プロバイダの API キー（使うプロバイダ分だけで OK）:
  - `OPENAI_API_KEY`: OpenAI Platform の API キー
  - `GEMINI_API_KEY`: Google AI Studio（Gemini API）の API キー
  - `ANTHROPIC_API_KEY`: Anthropic API キー

### Variables（省略可能）

- `SLACK_CHANNEL_ID`: 投稿先チャンネル ID（既定は `C0BF1N5GDFV`）
- `SLACK_OWNER_USER_ID`: 運用コマンドを受け付けるオーナーの Slack ユーザー ID（既定は `U01MSCG4RUJ`）

Slack App には次の Bot Token Scopes を付与し、対象チャンネルへ招待してください。

- `chat:write`
- `channels:history`（プライベートチャンネルの場合は `groups:history`）

## 2. 運用での調整方法

### 方法 A: 設定ファイル（`config/sources.json`）を直接編集する

GitHub の画面上から `config/sources.json` を編集・コミットするだけで、次回実行から反映されます。

```json
{
  "llm": {
    "provider": "openai",
    "model": "gpt-5.6-luna",
    "reasoning_effort": "medium"
  },
  "lookback_days": 7,
  "max_rss_items_per_feed": 8,
  "x_accounts": [
    { "handle": "Blender", "note": "Blender公式" }
  ],
  "sites": [
    {
      "name": "Blender Developers Blog",
      "url": "https://code.blender.org/",
      "rss": "https://code.blender.org/feed/",
      "note": "Blender開発公式ブログ"
    }
  ]
}
```

- `llm.provider`: `openai` / `gemini` / `anthropic`
- `sites[].rss`: RSS/Atom URL を指定すると実行時に直接フィードを取得して最新記事を優先評価します。空文字 `""` のサイトは LLM の Web 検索で優先巡回します。

### 方法 B: Slack コマンドで編集する

対象チャンネルにオーナーが以下の形式で投稿すると、次回実行時に自動で読み取られ、`config/sources.json` や `state/preferences.json` へ保存されます。

```text
# 監視する X アカウントの追加・削除
X追加: @Blender Blender公式
X削除: @Blender

# 監視するサイトの追加・削除（URL単体でも、| 区切りで 名前 | URL | RSS | メモ 指定でも可）
サイト追加: https://80.lv/
サイト追加: CGChannel | https://www.cgchannel.com/ | https://www.cgchannel.com/feed/ | VFXニュース
サイト削除: cgchannel.com

# リサーチに使うモデル・プロバイダの変更（モデル名からプロバイダ自動判定）
モデル: gemini-2.5-pro
モデル: anthropic/claude-sonnet-4-6
モデル: gpt-5.6-luna
プロバイダ: openai

# 編集方針・除外・深掘り
方針: HoudiniとUSDを優先
方針削除: Houdini
除外: 未確認リーク
除外削除: 未確認リーク
深掘り: Blender Cyclesの最新レンダリング更新
```

## 3. 手動テスト（ドライラン・一時モデル変更）

GitHub Actions の **Daily CG news → Run workflow** から手動実行できます。以下の入力オプションが使えます。

- `provider`: 一時的に試したいプロバイダ（`openai` / `gemini` / `anthropic`）
- `model`: 一時的に試したいモデル名
- `dry_run`: `true` にすると Slack へ投稿せずログ出力のみで結果を確認できます

ローカルでの単体テスト:

```bash
python3 -m unittest discover -s tests -v
```
