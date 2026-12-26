import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import bot
import llm_client
import rss_fetcher

JST = timezone(timedelta(hours=9))


class BotTests(unittest.TestCase):
    def test_parse_directives_filters_other_users_and_preserves_order(self):
        messages = [
            {"user": "OWNER", "ts": "2.0", "text": "深掘り: USD"},
            {"user": "OTHER", "ts": "1.5", "text": "除外: Blender"},
            {"user": "OWNER", "ts": "1.0", "text": "方針：Houdiniを優先"},
        ]
        self.assertEqual(
            bot.parse_directives(messages, "OWNER"),
            [
                ("方針", "Houdiniを優先", "1.0"),
                ("深掘り", "USD", "2.0"),
            ],
        )

    def test_apply_directives_updates_x_accounts_sites_and_model(self):
        state = bot.load_state(Path("/nonexistent/state.json"))
        config = bot.default_config()
        messages = [
            {
                "user": "OWNER",
                "ts": "10.0",
                "text": "\n".join(
                    [
                        "X追加: @Blender Blender公式",
                        "X追加: https://x.com/sidefx Houdini公式",
                        "サイト追加: CGChannel | <https://www.cgchannel.com/|cgchannel.com> | <https://www.cgchannel.com/feed/> | VFXニュース",
                        "モデル: gemini-2.5-pro",
                        "方針: リアルタイム技術重視",
                    ]
                ),
            },
            {
                "user": "OWNER",
                "ts": "20.0",
                "text": "\n".join(
                    [
                        "X削除: @sidefx",
                        "モデル: anthropic/claude-sonnet-4-6",
                    ]
                ),
            },
        ]
        directives = bot.parse_directives(messages, "OWNER")
        applied, changed = bot.apply_directives(directives, state, config)

        self.assertTrue(changed)
        self.assertEqual(config["x_accounts"], [{"handle": "Blender", "note": "Blender公式"}])
        self.assertEqual(len(config["sites"]), 1)
        self.assertEqual(config["sites"][0]["name"], "CGChannel")
        self.assertEqual(config["sites"][0]["url"], "https://www.cgchannel.com/")
        self.assertEqual(config["sites"][0]["rss"], "https://www.cgchannel.com/feed/")
        self.assertEqual(config["llm"]["provider"], "anthropic")
        self.assertEqual(config["llm"]["model"], "claude-sonnet-4-6")
        self.assertEqual(state["guidance"], ["リアルタイム技術重視"])
        self.assertEqual(state["last_slack_ts"], "20.0")
        self.assertTrue(any("モデル変更: anthropic/claude-sonnet-4-6" in item for item in applied))

    def test_apply_directives_deletes_site_and_guidance(self):
        state = bot.load_state(Path("/nonexistent/state.json"))
        state["guidance"] = ["Houdini優先", "論文少なめ"]
        config = bot.default_config()
        config["sites"] = [
            {"name": "80 Level", "url": "https://80.lv/", "rss": "", "note": ""},
            {"name": "CGChannel", "url": "https://www.cgchannel.com/", "rss": "", "note": ""},
        ]
        directives = [
            ("サイト削除", "80.lv", "3.0"),
            ("方針削除", "論文", "4.0"),
        ]
        _, changed = bot.apply_directives(directives, state, config)
        self.assertTrue(changed)
        self.assertEqual([s["name"] for s in config["sites"]], ["CGChannel"])
        self.assertEqual(state["guidance"], ["Houdini優先"])

    def test_extract_output_text(self):
        response = {
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "digest"}],
                }
            ]
        }
        self.assertEqual(bot.extract_output_text(response), "digest")

    def test_state_and_config_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            state = bot.load_state(state_path)
            state["guidance"].append("一次情報優先")
            bot.save_state(state, state_path)
            self.assertEqual(bot.load_state(state_path)["guidance"], ["一次情報優先"])

            config_path = Path(directory) / "sources.json"
            config = bot.load_config(config_path)
            config["x_accounts"].append({"handle": "Blender", "note": ""})
            bot.save_config(config, config_path)
            self.assertEqual(
                bot.load_config(config_path)["x_accounts"],
                [{"handle": "Blender", "note": ""}],
            )

    def test_default_repo_config_loads_cleanly(self):
        repo_config = Path(__file__).resolve().parent.parent / "config" / "sources.json"
        config = bot.load_config(repo_config)
        self.assertIn(config["llm"]["provider"], (*llm_client.SUPPORTED_PROVIDERS, "antigravity"))
        self.assertTrue(config["llm"]["model"])
        self.assertGreater(len(config["x_accounts"]), 0)
        handles = [item["handle"].lower() for item in config["x_accounts"]]
        self.assertEqual(len(handles), len(set(handles)))
        self.assertGreater(len(config["sites"]), 0)

    def test_resolve_llm_settings_with_overrides(self):
        config = bot.default_config()
        config["llm"] = {"provider": "openai", "model": "gpt-5.6-luna", "reasoning_effort": "medium"}

        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                bot.resolve_llm_settings(config),
                ("openai", "gpt-5.6-luna", "medium"),
            )

        with mock.patch.dict(
            os.environ,
            {"OVERRIDE_LLM_MODEL": "gemini-2.5-pro"},
            clear=True,
        ):
            self.assertEqual(
                bot.resolve_llm_settings(config),
                ("gemini", "gemini-2.5-pro", "medium"),
            )

        with mock.patch.dict(
            os.environ,
            {"OVERRIDE_LLM_PROVIDER": "anthropic"},
            clear=True,
        ):
            self.assertEqual(
                bot.resolve_llm_settings(config),
                ("anthropic", llm_client.DEFAULT_MODELS["anthropic"], "medium"),
            )


class LLMClientTests(unittest.TestCase):
    def test_parse_model_spec(self):
        self.assertEqual(llm_client.parse_model_spec("gemini-2.5-pro"), ("gemini", "gemini-2.5-pro"))
        self.assertEqual(
            llm_client.parse_model_spec("claude-sonnet-4-6"),
            ("anthropic", "claude-sonnet-4-6"),
        )
        self.assertEqual(
            llm_client.parse_model_spec("openai/gpt-5.6-luna"),
            ("openai", "gpt-5.6-luna"),
        )

    def test_generate_with_gemini_payload_and_extract(self):
        fake_response = {
            "candidates": [
                {"content": {"parts": [{"text": "Gemini digest"}]}}
            ]
        }
        with mock.patch("llm_client.http_json", return_value=fake_response) as mocked:
            result = llm_client.generate_text(
                "hello",
                provider="gemini",
                model="gemini-2.5-pro",
                api_key="test-key",
            )
        self.assertEqual(result, "Gemini digest")
        url = mocked.call_args.args[0]
        self.assertIn("gemini-2.5-pro:generateContent", url)
        self.assertEqual(mocked.call_args.kwargs["headers"]["x-goog-api-key"], "test-key")
        self.assertEqual(mocked.call_args.kwargs["payload"]["tools"], [{"google_search": {}}])

    def test_generate_with_anthropic_payload_and_extract(self):
        fake_response = {
            "content": [
                {"type": "server_tool_use", "name": "web_search"},
                {"type": "text", "text": "Anthropic digest"},
            ]
        }
        with mock.patch("llm_client.http_json", return_value=fake_response) as mocked:
            result = llm_client.generate_text(
                "hello",
                provider="anthropic",
                model="claude-sonnet-4-6",
                api_key="test-key",
            )
        self.assertEqual(result, "Anthropic digest")
        self.assertEqual(mocked.call_args.kwargs["headers"]["x-api-key"], "test-key")
        self.assertEqual(mocked.call_args.kwargs["payload"]["tools"][0]["type"], "web_search_20250305")


class RSSFetcherTests(unittest.TestCase):
    def test_parse_rss2_and_atom_feeds(self):
        rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Blender 5.1 Released</title>
            <link>https://code.blender.org/2026/12/blender-5-1/</link>
            <pubDate>Mon, 21 Dec 2026 10:00:00 +0000</pubDate>
            <description><![CDATA[<p>New Cycles <b>updates</b>.</p>]]></description>
          </item>
        </channel></rss>"""
        entries = rss_fetcher.parse_feed_xml(rss_xml, source_name="Blender")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["title"], "Blender 5.1 Released")
        self.assertEqual(entries[0]["summary"], "New Cycles updates.")

        atom_xml = """<?xml version="1.0" encoding="utf-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <title>Vulkan 1.4 Spec</title>
            <link href="https://www.khronos.org/blog/vulkan-1-4" rel="alternate" />
            <published>2026-12-20T08:00:00Z</published>
            <summary>Shader improvements.</summary>
          </entry>
        </feed>"""
        atom_entries = rss_fetcher.parse_feed_xml(atom_xml, source_name="Khronos")
        self.assertEqual(len(atom_entries), 1)
        self.assertEqual(atom_entries[0]["url"], "https://www.khronos.org/blog/vulkan-1-4")

    def test_fetch_recent_rss_items_filters_old_and_excluded_and_skips_errors(self):
        now = datetime(2026, 12, 22, 7, 0, tzinfo=JST)
        rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Fresh News</title>
            <link>https://example.com/fresh</link>
            <pubDate>Mon, 21 Dec 2026 10:00:00 +0000</pubDate>
          </item>
          <item>
            <title>Already Posted</title>
            <link>https://example.com/seen</link>
            <pubDate>Mon, 21 Dec 2026 09:00:00 +0000</pubDate>
          </item>
          <item>
            <title>Old News</title>
            <link>https://example.com/old</link>
            <pubDate>Mon, 01 Dec 2026 10:00:00 +0000</pubDate>
          </item>
        </channel></rss>"""

        def fake_fetch(url: str, timeout: int = 20) -> str:
            if "broken" in url:
                raise RuntimeError("network error")
            return rss_xml

        sites = [
            {"name": "Broken", "url": "https://broken.example/", "rss": "https://broken.example/feed"},
            {"name": "Good", "url": "https://example.com/", "rss": "https://example.com/feed"},
        ]
        with mock.patch("rss_fetcher.fetch_feed_xml", side_effect=fake_fetch):
            items = rss_fetcher.fetch_recent_rss_items(
                sites,
                now=now,
                lookback_days=7,
                exclude_urls={"https://example.com/seen"},
            )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Fresh News")


if __name__ == "__main__":
    unittest.main()
