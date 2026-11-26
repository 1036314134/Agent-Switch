import unittest
from pathlib import Path

from agent_switch import antigravity_config as config


class NativeConfigTests(unittest.TestCase):
    def test_jsonc_keeps_comment_markers_and_escaped_quotes_inside_strings(self):
        raw = br'''{
          // valid native comments
          "gateway": {"url": "https://service.example/api",},
          "text": "literal /* keep */ // and \"quoted\"",
          /* multiline
             comment */
          "nested": [1, {"path": "C:\\folder\\file",},],
        }'''
        parsed = config.parse_config(raw)
        self.assertEqual(parsed["gateway"]["url"], "https://service.example/api")
        self.assertEqual(parsed["text"], 'literal /* keep */ // and "quoted"')
        self.assertEqual(parsed["nested"][1]["path"], r"C:\folder\file")
        self.assertTrue(config.gateway_enabled(parsed))
        self.assertFalse(config.gateway_enabled({"gateway": {"enabled": False, "url": "https://example"}}))

    def test_invalid_jsonc_and_nonfinite_values_are_rejected(self):
        for raw in (b'{/* unfinished', b'{"n": NaN}', b'{"gateway":{"enabled":1}}', b'{"n":1,"n":2}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                config.parse_config(raw)

    def test_version_paths_follow_native_migration_boundary(self):
        self.assertEqual(config.config_path(Path("home"), "2.15.0"), Path("home/.antigravity/settings.json"))
        self.assertEqual(config.config_path(Path("home"), "2.29.9"), Path("home/.antigravity/settings.json"))
        self.assertEqual(config.config_path(Path("home"), "2.30.0"), Path("home/.gemini/config/config.json"))
        for version in (None, "unknown", "2.14.9"):
            with self.assertRaises(ValueError):
                config.config_path(Path("home"), version)

    def test_render_uses_standard_json_and_preserves_crlf(self):
        raw = config.render_config({"theme": "中文"}, b"\xef\xbb\xbf{}\r\n")
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"\r\n", raw)
        self.assertEqual(config.parse_config(raw), {"theme": "中文"})

    def test_gateway_does_not_restore_external_catalog_as_google_defaults(self):
        previous = {"gateway": {"url": "https://external.example"}, "models": {"defaultModelId": "external", "listSource": "https://external.example/models"}}
        self.assertEqual(config.model_defaults(previous), {})
        self.assertEqual(config.official_config(previous, {}), {})


if __name__ == "__main__":
    unittest.main()
