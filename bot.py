#!/usr/bin/env python3
"""Generate a CG news digest with configurable LLM providers and sources, and post it to Slack."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import llm_client
import rss_fetcher

JST = timezone(timedelta(hours=9))
STATE_PATH = Path(os.getenv("STATE_PATH", "state/preferences.json"))
CONFIG_PATH = Path(os.getenv("CONFIG_PATH", "config/sources.json"))
DEFAULT_CHANNEL_ID = "C0BF1N5GDFV"
DEFAULT_OWNER_ID = "U01MSCG4RUJ"
URL_RE = re.compile(r"https?://[^\s<>|]+")
SLACK_LINK_RE = re.compile(r"<(https?://[^|>]+)(?:\|([^>]+))?>")
DIRECTIVE_RE = re.compile(
    r"^\s*(方針削除|除外削除|方針|設定|除外|深掘り|X追加|X削除|サイト追加|サイト削除|モデル|プロバイダ)\s*[:：]\s*(.+?)\s*$",
    re.IGNORECASE,
)

# Backwards-compatible alias for existing callers/tests.
extract_output_text = llm_client.extract_openai_output_text
http_json = llm_client.http_json


def require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Required environment variable is missing: {name}")
    return value


def is_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def slack_api(
    method: str,
    token: str,
    *,
    query: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    url = f"https://slack.com/api/{method}"
    if query:
        url += "?" + urllib.parse.urlencode(query)
    result = http_json(
        url,
        method="POST" if payload is not None else "GET",
        headers={"Authorization": f"Bearer {token}"},
        payload=payload,
    )
    if not result.get("ok"):
        raise RuntimeError(f"Slack API {method} failed: {result.get('error', result)}")
    return result


def default_config() -> dict[str, Any]:
    return {
        "llm": {
            "provider": "openai",
            "model": "gpt-5.6-luna",
            "reasoning_effort": "medium",
        },
        "lookback_days": 7,
        "max_rss_items_per_feed": 8,
        "x_accounts": [],
        "sites": [],
    }


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    base = default_config()
    if not path.exists():
        return base
    loaded = json.loads(path.read_text(encoding="utf-8"))
    merged = {**base, **loaded}
    merged["llm"] = {**base["llm"], **(loaded.get("llm") or {})}
    merged["x_accounts"] = list(loaded.get("x_accounts") or [])
    merged["sites"] = list(loaded.get("sites") or [])
    return merged


def save_config(config: dict[str, Any], path: Path = CONFIG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def load_state(path: Path = STATE_PATH) -> dict[str, Any]:
    default = {
        "last_slack_ts": "0",
        "guidance": [],
        "exclusions": [],
        "deep_dive_queue": [],
        "recent_urls": [],
    }
    if not path.exists():
        return default
    loaded = json.loads(path.read_text(encoding="utf-8"))
    return {**default, **loaded}


def save_state(state: dict[str, Any], path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _unwrap_slack_links(text: str) -> str:
    """Replace Slack <https://url|label> or <https://url> markup with the raw URL."""
    return SLACK_LINK_RE.sub(lambda m: m.group(1), text)


def _normalize_x_handle(raw: str) -> str:
    cleaned = _unwrap_slack_links(raw).strip()
    cleaned = re.sub(r"^https?://(?:www\.)?(?:x\.com|twitter\.com)/", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.split("/", 1)[0].split("?", 1)[0]
    return cleaned.lstrip("@").strip()


def _parse_site_add(value: str) -> dict[str, str] | None:
    """Parse 'Site Name | https://url | https://rss | note' or bare 'https://url'."""
    unwrapped = _unwrap_slack_links(value).strip()
    parts = [part.strip() for part in unwrapped.split("|")]
    if len(parts) == 1:
        url = parts[0]
        if not URL_RE.match(url):
            return None
        parsed = urllib.parse.urlparse(url)
        name = parsed.netloc or url
        return {"name": name, "url": url, "rss": "", "note": ""}

    if URL_RE.match(parts[0]):
        url = parts[0]
        parsed = urllib.parse.urlparse(url)
        name = parsed.netloc or url
        rss = parts[1] if len(parts) > 1 and URL_RE.match(parts[1]) else ""
        note = parts[2] if len(parts) > 2 else (parts[1] if len(parts) > 1 and not rss else "")
        return {"name": name, "url": url, "rss": rss, "note": note}

    name = parts[0]
    url = parts[1] if len(parts) > 1 else ""
    if not URL_RE.match(url):
        return None
    rss = parts[2] if len(parts) > 2 else ""
    note = parts[3] if len(parts) > 3 else ""
    return {"name": name, "url": url, "rss": rss, "note": note}


def parse_directives(messages: list[dict[str, Any]], owner_id: str) -> list[tuple[str, str, str]]:
    directives: list[tuple[str, str, str]] = []
    for message in sorted(messages, key=lambda item: float(item.get("ts", 0))):
        if message.get("user") != owner_id:
            continue
        for line in str(message.get("text", "")).splitlines():
            match = DIRECTIVE_RE.match(line)
            if match:
                kind = match.group(1)
                if kind.lower() == "x追加":
                    kind = "X追加"
                elif kind.lower() == "x削除":
                    kind = "X削除"
                directives.append((kind, match.group(2).strip(), str(message["ts"])))
    return directives


def apply_directives(
    directives: list[tuple[str, str, str]],
    state: dict[str, Any],
    config: dict[str, Any],
) -> tuple[list[str], bool]:
    """Apply parsed Slack directives to state and config. Returns (applied_log, config_changed)."""
    applied: list[str] = []
    config_changed = False

    for kind, value, ts in directives:
        if kind in ("方針", "設定"):
            if value not in state["guidance"]:
                state["guidance"].append(value)
            applied.append(f"{kind}: {value}")
        elif kind == "方針削除":
            before = len(state["guidance"])
            state["guidance"] = [g for g in state["guidance"] if value not in g]
            if len(state["guidance"]) != before:
                applied.append(f"方針削除: {value}")
        elif kind == "除外":
            if value not in state["exclusions"]:
                state["exclusions"].append(value)
            applied.append(f"除外: {value}")
        elif kind == "除外削除":
            before = len(state["exclusions"])
            state["exclusions"] = [e for e in state["exclusions"] if value not in e]
            if len(state["exclusions"]) != before:
                applied.append(f"除外削除: {value}")
        elif kind == "深掘り":
            state["deep_dive_queue"].append(value)
            applied.append(f"深掘り: {value}")
        elif kind == "X追加":
            tokens = value.split(None, 1)
            handle = _normalize_x_handle(tokens[0])
            note = tokens[1].strip() if len(tokens) > 1 else ""
            if handle:
                existing = next(
                    (a for a in config["x_accounts"] if a.get("handle", "").lower() == handle.lower()),
                    None,
                )
                if existing is not None:
                    if note:
                        existing["note"] = note
                else:
                    config["x_accounts"].append({"handle": handle, "note": note})
                config_changed = True
                applied.append(f"X追加: @{handle}")
        elif kind == "X削除":
            handle = _normalize_x_handle(value)
            before = len(config["x_accounts"])
            config["x_accounts"] = [
                a for a in config["x_accounts"] if a.get("handle", "").lower() != handle.lower()
            ]
            if len(config["x_accounts"]) != before:
                config_changed = True
                applied.append(f"X削除: @{handle}")
        elif kind == "サイト追加":
            site_entry = _parse_site_add(value)
            if site_entry is not None:
                existing = next(
                    (
                        s
                        for s in config["sites"]
                        if s.get("url", "").rstrip("/").lower()
                        == site_entry["url"].rstrip("/").lower()
                    ),
                    None,
                )
                if existing is not None:
                    existing.update({k: v for k, v in site_entry.items() if v})
                else:
                    config["sites"].append(site_entry)
                config_changed = True
                applied.append(f"サイト追加: {site_entry['name']} ({site_entry['url']})")
        elif kind == "サイト削除":
            target = _unwrap_slack_links(value).strip().lower()
            before = len(config["sites"])
            config["sites"] = [
                s
                for s in config["sites"]
                if target not in s.get("name", "").lower()
                and target not in s.get("url", "").lower()
            ]
            if len(config["sites"]) != before:
                config_changed = True
                applied.append(f"サイト削除: {value}")
        elif kind == "モデル":
            current_provider = str(config.get("llm", {}).get("provider", "openai"))
            provider, model = llm_client.parse_model_spec(value, current_provider=current_provider)
            config.setdefault("llm", {})["provider"] = provider
            config["llm"]["model"] = model
            config_changed = True
            applied.append(f"モデル変更: {provider}/{model}")
        elif kind == "プロバイダ":
            try:
                provider = llm_client.normalize_provider(value)
            except ValueError:
                continue
            config.setdefault("llm", {})["provider"] = provider
            current_model = str(config["llm"].get("model", ""))
            if not current_model or llm_client.infer_provider(current_model, fallback=provider) != provider:
                config["llm"]["model"] = llm_client.DEFAULT_MODELS[provider]
            config_changed = True
            applied.append(f"プロバイダ変更: {provider} (model={config['llm']['model']})")

        state["last_slack_ts"] = max(
            str(state.get("last_slack_ts", "0")), ts, key=float
        )

    return applied, config_changed


def read_new_directives(
    token: str,
    channel_id: str,
    owner_id: str,
    state: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> tuple[list[str], bool]:
    result = slack_api(
        "conversations.history",
        token,
        query={
            "channel": channel_id,
            "oldest": str(state.get("last_slack_ts", "0")),
            "inclusive": "false",
            "limit": "200",
        },
    )
    messages = result.get("messages", [])
    target_config = config if config is not None else default_config()
    directives = parse_directives(messages, owner_id)
    applied, config_changed = apply_directives(directives, state, target_config)
    if messages:
        state["last_slack_ts"] = max(
            str(state.get("last_slack_ts", "0")),
            *(str(message.get("ts", "0")) for message in messages),
            key=float,
        )
    return applied, config_changed


def resolve_llm_settings(config: dict[str, Any]) -> tuple[str, str, str | None]:
    """Resolve effective (provider, model, reasoning_effort) with env overrides."""
    llm_cfg = config.get("llm") or {}
    provider = str(llm_cfg.get("provider") or os.getenv("LLM_PROVIDER") or "openai").strip()
    model = str(llm_cfg.get("model") or "").strip()
    reasoning_effort = str(llm_cfg.get("reasoning_effort") or "medium").strip() or None

    override_provider = os.getenv("OVERRIDE_LLM_PROVIDER", "").strip()
    override_model = os.getenv("OVERRIDE_LLM_MODEL", "").strip()

    if override_model:
        provider, model = llm_client.parse_model_spec(
            override_model,
            current_provider=override_provider or provider,
        )
        if override_provider:
            provider = llm_client.normalize_provider(override_provider)
    elif override_provider:
        provider = llm_client.normalize_provider(override_provider)
        if not model or llm_client.infer_provider(model, fallback=provider) != provider:
            model = llm_client.DEFAULT_MODELS[provider]
    else:
        provider = llm_client.normalize_provider(provider)
        if not model:
            env_model_map = {
                "openai": os.getenv("OPENAI_MODEL", "").strip(),
                "gemini": os.getenv("GEMINI_MODEL", "").strip(),
                "anthropic": os.getenv("ANTHROPIC_MODEL", "").strip(),
            }
            model = env_model_map.get(provider) or llm_client.DEFAULT_MODELS[provider]

    return provider, model, reasoning_effort


def build_prompt(
    *,
    now: datetime,
    config: dict[str, Any],
    state: dict[str, Any],
    rss_items: list[dict[str, str]],
    applied: list[str],
    provider: str,
    model: str,
) -> str:
    lookback_days = int(config.get("lookback_days", 7))
    start = now - timedelta(days=lookback_days)
    deep_dive = state["deep_dive_queue"][0] if state["deep_dive_queue"] else "なし"
    recent_urls = [entry["url"] for entry in state["recent_urls"] if entry.get("url")]

    x_lines = [
        f"- @{acc['handle']}" + (f" ({acc['note']})" if acc.get("note") else "")
        for acc in config.get("x_accounts", [])
        if acc.get("handle")
    ]
    site_lines = [
        f"- {site.get('name', site.get('url', ''))}: {site.get('url', '')}"
        + (f" ({site['note']})" if site.get("note") else "")
        for site in config.get("sites", [])
        if site.get("url") and site.get("enabled", True) is not False
    ]

    x_section = "\n".join(x_lines) if x_lines else "（指定なし）"
    site_section = "\n".join(site_lines) if site_lines else "（指定なし）"
    rss_section = (
        json.dumps(rss_items[:40], ensure_ascii=False, indent=2)
        if rss_items
        else "（RSSからの新着候補なし）"
    )
    interests = config.get("interests") or []
    custom_prompt = str(config.get("custom_prompt") or "").strip()

    return f"""
現在日時は {now:%Y-%m-%d %H:%M} JST。対象期間は {start:%Y-%m-%d %H:%M} から {now:%Y-%m-%d %H:%M} JST（過去{lookback_days}日間）。

CG、リアルタイムレンダリング、グラフィックスプログラミング、ゲームエンジン、DCCツール、制作パイプラインの日本語朝刊を作成してください。
下記の「RSS取得済みの新着候補」と「監視対象Xアカウント・サイト」を優先的にチェックし、Web検索を使って各候補の公開日または実質更新日を一次情報で確認してください。

関心領域:
{json.dumps(interests, ensure_ascii=False)}

追加方針:
{custom_prompt or "なし"}

監視対象のXアカウント（Web検索で `site:x.com/<handle>` 等を使って最近の重要ポスト・発表も確認）:
{x_section}

監視対象のサイト:
{site_section}

RSS/Atomフィードから直接取得した過去{lookback_days}日以内の候補（一次情報候補として優先評価し、重要度の高いものを採用）:
{rss_section}

厳守事項:
- 通常トピックは上記{lookback_days}日間に初回公開または実質更新された情報だけ。日付を確認できない候補は除外。
- 公式リリースノート、公式ブログ、論文原典、標準団体、開発元・著者を優先。
- 二次情報は「報道」と明記。噂や性能主張を事実と混同しない。
- 同じ製品やAI/3DGSだけに偏らない。新着が少なければ3件未満でもよい。
- 過去の掲載URLは再掲載しない: {json.dumps(recent_urls[-100:], ensure_ascii=False)}
- Slack向けに簡潔にし、表は使わない。別のSlackへコピペしてもリンクが機能するよう、`<URL|ラベル>` 形式は使わず、必ず生のURL（`https://...`）をそのまま記載する（例: `原典: 公式ブログ https://example.com/...`）。
- 本文は原則2,500字以内。

現在の恒久方針:
{json.dumps(state['guidance'], ensure_ascii=False)}

除外対象:
{json.dumps(state['exclusions'], ensure_ascii=False)}

今回の深掘り指示: {deep_dive}
深掘りがある場合も中心ニュースは{lookback_days}日以内に限定。古い公式資料は「背景資料（{lookback_days}日以前）」と明記。

形式:
*CG / Real-Time / DCC 朝刊 — {now:%Y-%m-%d}*
対象期間: {start:%Y-%m-%d} 〜 {now:%Y-%m-%d} JST（過去{lookback_days}日間）

*今日の要点*
2〜3文

*注目トピック*
重要度順に3〜6件。各件にタイトル・種別、公開/更新日、最大2文の要約、実務への影響、原典URL。

深掘り指示がある場合だけ *深掘り* を追加し、400〜700字で仕組み・実務への影響・検証点を説明。

*今日のチェックポイント*
1〜3件

今回Slackから新しく反映した指示があれば末尾に *反映した指示* として記載: {json.dumps(applied, ensure_ascii=False)}

最後に1行だけ `_Model: {provider}/{model}_` を記載。
""".strip()


def generate_digest(
    *,
    config: dict[str, Any],
    state: dict[str, Any],
    applied: list[str],
    provider: str,
    model: str,
    reasoning_effort: str | None = "medium",
    api_key: str | None = None,
    now: datetime | None = None,
) -> str:
    current_time = now or datetime.now(JST)
    lookback_days = int(config.get("lookback_days", 7))
    max_rss_items = int(config.get("max_rss_items_per_feed", 8))
    exclude_urls = {
        entry["url"] for entry in state.get("recent_urls", []) if entry.get("url")
    }
    rss_items = rss_fetcher.fetch_recent_rss_items(
        config.get("sites", []),
        now=current_time,
        lookback_days=lookback_days,
        max_items_per_feed=max_rss_items,
        exclude_urls=exclude_urls,
        exclude_keywords=config.get("exclude_keywords") or [],
    )
    prompt = build_prompt(
        now=current_time,
        config=config,
        state=state,
        rss_items=rss_items,
        applied=applied,
        provider=provider,
        model=model,
    )
    return llm_client.generate_text(
        prompt,
        provider=provider,
        model=model,
        api_key=api_key,
        reasoning_effort=reasoning_effort,
        timeout=300,
    )


def post_digest(token: str, channel_id: str, text: str) -> str:
    result = slack_api(
        "chat.postMessage",
        token,
        payload={
            "channel": channel_id,
            "text": text[:39000],
            "unfurl_links": False,
            "unfurl_media": False,
        },
    )
    return str(result.get("ts", ""))


def update_recent_urls(state: dict[str, Any], digest: str) -> None:
    now = int(time.time())
    cutoff = now - 30 * 24 * 60 * 60
    existing = {
        entry["url"]: entry
        for entry in state["recent_urls"]
        if entry.get("url") and int(entry.get("seen_at", 0)) >= cutoff
    }
    for raw_url in URL_RE.findall(digest):
        url = raw_url.rstrip(".,。、）」)]}")
        existing[url] = {"url": url, "seen_at": now}
    state["recent_urls"] = sorted(existing.values(), key=lambda item: item["seen_at"])[-200:]


def prepare_context() -> dict[str, Any]:
    """Sync Slack directives, fetch recent RSS items, and return structured context for agent runs."""
    slack_token = os.getenv("SLACK_BOT_TOKEN", "").strip()
    channel_id = os.getenv("SLACK_CHANNEL_ID", DEFAULT_CHANNEL_ID)
    owner_id = os.getenv("SLACK_OWNER_USER_ID", DEFAULT_OWNER_ID)

    config = load_config()
    state = load_state()

    applied: list[str] = []
    config_changed = False
    if slack_token:
        applied, config_changed = read_new_directives(
            slack_token, channel_id, owner_id, state, config
        )
        save_state(state)
        if config_changed:
            save_config(config)

    now = datetime.now(JST)
    lookback_days = int(config.get("lookback_days", 7))
    max_rss_items = int(config.get("max_rss_items_per_feed", 15))
    exclude_urls = {
        entry["url"] for entry in state.get("recent_urls", []) if entry.get("url")
    }
    rss_items = rss_fetcher.fetch_recent_rss_items(
        config.get("sites", []),
        now=now,
        lookback_days=lookback_days,
        max_items_per_feed=max_rss_items,
        exclude_urls=exclude_urls,
        exclude_keywords=config.get("exclude_keywords") or [],
    )

    return {
        "now_jst": now.strftime("%Y-%m-%d %H:%M JST"),
        "lookback_days": lookback_days,
        "slack_connected": bool(slack_token),
        "channel_id": channel_id,
        "applied_directives": applied,
        "config_changed": config_changed,
        "interests": config.get("interests") or [],
        "custom_prompt": config.get("custom_prompt") or "",
        "guidance": state.get("guidance") or [],
        "exclusions": state.get("exclusions") or [],
        "deep_dive": state["deep_dive_queue"][0] if state.get("deep_dive_queue") else None,
        "x_accounts": config.get("x_accounts") or [],
        "enabled_sites": [
            s for s in config.get("sites", []) if s.get("enabled", True) is not False
        ],
        "recent_urls": [e["url"] for e in state.get("recent_urls", []) if e.get("url")][-100:],
        "rss_items": rss_items,
    }


def post_from_file(digest_path: Path) -> int:
    """Post a pre-generated digest file to Slack and persist updated state."""
    slack_token = require_env("SLACK_BOT_TOKEN")
    channel_id = os.getenv("SLACK_CHANNEL_ID", DEFAULT_CHANNEL_ID)
    digest = digest_path.read_text(encoding="utf-8").strip()
    if not digest:
        raise RuntimeError(f"Digest file is empty: {digest_path}")

    state = load_state()
    post_digest(slack_token, channel_id, digest)
    update_recent_urls(state, digest)
    if state["deep_dive_queue"]:
        state["deep_dive_queue"].pop(0)
    save_state(state)
    print("Digest posted successfully.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CG News Bot")
    parser.add_argument(
        "--prepare",
        action="store_true",
        help="Sync Slack directives, fetch RSS candidates, and print JSON context for agent runs.",
    )
    parser.add_argument(
        "--post",
        type=Path,
        metavar="DIGEST_FILE",
        help="Post a generated digest markdown/text file to Slack and update state.",
    )
    args = parser.parse_args(argv)

    if args.prepare:
        context = prepare_context()
        print(json.dumps(context, ensure_ascii=False, indent=2))
        return 0

    if args.post is not None:
        return post_from_file(args.post)

    dry_run = is_truthy(os.getenv("DRY_RUN"))
    slack_token = os.getenv("SLACK_BOT_TOKEN", "").strip()
    if not dry_run and not slack_token:
        raise RuntimeError("Required environment variable is missing: SLACK_BOT_TOKEN")

    channel_id = os.getenv("SLACK_CHANNEL_ID", DEFAULT_CHANNEL_ID)
    owner_id = os.getenv("SLACK_OWNER_USER_ID", DEFAULT_OWNER_ID)

    config = load_config()
    state = load_state()

    applied: list[str] = []
    config_changed = False
    if slack_token:
        applied, config_changed = read_new_directives(
            slack_token, channel_id, owner_id, state, config
        )

    provider, model, reasoning_effort = resolve_llm_settings(config)
    print(f"Using LLM provider={provider}, model={model}, dry_run={dry_run}")

    digest = generate_digest(
        config=config,
        state=state,
        applied=applied,
        provider=provider,
        model=model,
        reasoning_effort=reasoning_effort,
    )

    if dry_run:
        print("=== DRY RUN DIGEST ===")
        print(digest)
        print("=== END DRY RUN DIGEST ===")
        return 0

    post_digest(slack_token, channel_id, digest)
    update_recent_urls(state, digest)
    if state["deep_dive_queue"]:
        state["deep_dive_queue"].pop(0)
    save_state(state)
    if config_changed:
        save_config(config)
    print("Digest posted successfully.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # GitHub Actions should surface a concise failure.
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
