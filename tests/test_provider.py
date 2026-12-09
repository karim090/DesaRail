"""Tests of provider.py. Run: python3 tests/test_provider.py"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # -I runs leave it out
from words import V, tr  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "actions", "provider"))
import provider  # noqa: E402

BOTH = {"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"}


class Choose(unittest.TestCase):
    def test_nothing_configured_has_no_provider(self):
        # Without any credential the run must not start silently with a broken one.
        name, notes = provider.choose({}, set())
        self.assertIsNone(name)
        self.assertTrue(any("ANTHROPIC_API_KEY" in n for n in notes), notes)
        self.assertTrue(any("CLAUDE_CODE_OAUTH_TOKEN" in n for n in notes), notes)

    def test_default_order_skips_a_metered_key_without_cap(self):
        # An API key alone never spends until someone sets a monthly cap.
        self.assertEqual(provider.choose({}, BOTH)[0], tr("oauth"))
        env = {"RAIL_MONTHLY_CAP_USD_ANTHROPIC": "20"}
        self.assertEqual(provider.choose(env, BOTH)[0], "anthropic")

    def test_the_queue_label_decides(self):
        env = {"RAIL_PROVIDERS": tr("oauth,my-proxy"), "RAIL_MONTHLY_CAP_USD_MY_PROXY": "10",
               "RAIL_PROVIDER_MY_PROXY_URL": "https://proxy.example"}
        secrets = {"RAIL_KEY_MY_PROXY", "CLAUDE_CODE_OAUTH_TOKEN"}
        self.assertEqual(provider.choose(env, secrets, "my-proxy")[0], "my-proxy")

    def test_label_without_secret_falls_back_to_the_first_available(self):
        env = {"RAIL_PROVIDERS": tr("oauth,my-proxy"), "RAIL_MONTHLY_CAP_USD_MY_PROXY": "10",
               "RAIL_PROVIDER_MY_PROXY_URL": "https://proxy.example"}
        name, notes = provider.choose(env, {"CLAUDE_CODE_OAUTH_TOKEN"}, "my-proxy")
        self.assertEqual(name, tr("oauth"))
        self.assertTrue(any("my-proxy" in n for n in notes))

    def test_comment_without_label_uses_the_first_with_secret(self):
        env = {"RAIL_PROVIDERS": "my-proxy,anthropic", "RAIL_MONTHLY_CAP_USD_ANTHROPIC": "10"}
        self.assertEqual(provider.choose(env, {"ANTHROPIC_API_KEY"})[0], "anthropic")

    def test_none_available(self):
        self.assertIsNone(provider.choose({"RAIL_PROVIDERS": "anthropic"}, set())[0])


class Credential(unittest.TestCase):
    def test_oauth_is_the_oauth_token_without_url(self):
        self.assertEqual(provider.credential(tr("oauth"), {}, {"CLAUDE_CODE_OAUTH_TOKEN": "t"}),
                         ("t", "", "", "CLAUDE_CODE_OAUTH_TOKEN"))

    def test_custom_provider_uses_its_url_and_key(self):
        env = {"RAIL_PROVIDER_MY_PROXY_URL": "https://proxy.example/anthropic"}
        self.assertEqual(provider.credential("my-proxy", env, {"RAIL_KEY_MY_PROXY": "k1"}),
                         ("", "k1", "https://proxy.example/anthropic", "RAIL_KEY_MY_PROXY"))

    def test_the_variable_overrides_a_built_in_url(self):
        env = {"RAIL_PROVIDER_ANTHROPIC_URL": "https://other/anthropic"}
        self.assertEqual(provider.credential("anthropic", env, {"ANTHROPIC_API_KEY": "k"})[2:],
                         ("https://other/anthropic", "ANTHROPIC_API_KEY"))

    def test_anthropic_new_key_wins_over_the_standard_name(self):
        v = {"RAIL_KEY_ANTHROPIC": "k1", "ANTHROPIC_API_KEY": "k2"}
        self.assertEqual(provider.credential("anthropic", {}, v),
                         ("", "k1", "https://api.anthropic.com", "RAIL_KEY_ANTHROPIC"))


class Model(unittest.TestCase):
    def test_the_provider_model_wins_over_the_queue(self):
        env = {"RAIL_PROVIDER_MY_PROXY_MODEL": "proxy-fast", "RAIL_MODEL": "general"}
        self.assertEqual(provider.model_of("my-proxy", env, "queue-model"), "proxy-fast")

    def test_empty_falls_back_to_the_queue_then_rail_model(self):
        env = {"RAIL_PROVIDER_MY_PROXY_MODEL": " ", "RAIL_MODEL": "general"}
        self.assertEqual(provider.model_of("my-proxy", env, "queue-model"), "queue-model")
        self.assertEqual(provider.model_of("my-proxy", env, ""), "general")
        self.assertEqual(provider.model_of("my-proxy", {}, ""), "")


if __name__ == "__main__":
    unittest.main()
