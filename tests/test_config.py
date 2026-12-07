"""Configuration file checks: python -m unittest tests.test_config -v."""

import json
import os
from pathlib import Path
import tempfile
from typing import cast
import unittest
from unittest import mock

from web_parser import config


def sample_sites() -> dict[str, dict]:
    return {
        site: {
            "site": site,
            "source_url": f"https://{site}/products.json",
            "token": f"secret-token-{index}-пароль",
            "source_schedule_enabled": index % 2 == 0,
            "source_schedule_time": f"1{index}:15",
            "source_schedule_interval": index + 2,
            "source_schedule_unit": config.INTERVAL_UNITS[3 - index],
            "browser": config.BROWSERS[index],
            "pause_seconds": index + 1,
            "ftp": {
                "host": f"ftp.{site}", "port": 2100 + index,
                "username": f"user-{index}", "password": f"secret-ftp-{index}-пароль",
                "remote_path": f"/site-{index}/",
            },
            "schedule": {
                "enabled": index % 2 == 0, "start_time": f"0{index}:30",
                "interval": index + 1, "unit": config.INTERVAL_UNITS[index],
            },
        }
        for index, site in enumerate(config.SITES)
    }


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "config.json"

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_round_trip_encrypts_each_sites_secrets(self):
        original = sample_sites()
        config.save(self.path, original)
        saved = self.path.read_text(encoding="utf-8")
        self.assertEqual(config.load(self.path), original)
        self.assertEqual(json.loads(saved)["version"], config.VERSION)
        for settings in original.values():
            self.assertNotIn(settings["token"], saved)
            self.assertNotIn(settings["ftp"]["password"], saved)
        self.assertEqual(original, sample_sites(), "Export must not change the caller's data")

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_shared_proxy_round_trip_encrypts_password(self):
        sites = sample_sites()
        proxy = {
            "enabled": True, "server": "http://ru-proxy.example:8080",
            "username": "proxy-user", "password": "proxy-secret-пароль",
        }
        config.save(self.path, sites, proxy)
        saved = self.path.read_text(encoding="utf-8")
        loaded = config.load_document(self.path)
        self.assertEqual(loaded.sites, sites)
        self.assertEqual(loaded.proxy, proxy)
        self.assertNotIn(proxy["password"], saved)
        self.assertEqual(config.playwright_proxy(loaded.proxy), {
            "server": proxy["server"], "username": proxy["username"],
            "password": proxy["password"],
        })

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_three_proxy_slots_round_trip_and_encrypt_all_passwords(self):
        slots = list(config.default_proxy_pool())
        slots[0] = {"server": "socks5://one.example:1080", "username": "one", "password": "first-secret"}
        slots[2] = {"server": "http://three.example:8080", "username": "three", "password": "third-secret"}
        config.save(self.path, sample_sites(), slots)
        saved = self.path.read_text(encoding="utf-8")
        self.assertNotIn("first-secret", saved)
        self.assertNotIn("third-secret", saved)
        self.assertEqual(config.load_document(self.path).proxy_pool, tuple(slots))

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_version_one_proxy_is_imported_into_first_slot(self):
        legacy = {
            "enabled": True, "server": "socks5://old.example:1080",
            "username": "old-user", "password": "old-secret",
        }
        config.save(self.path, sample_sites(), legacy)
        document = json.loads(self.path.read_text(encoding="utf-8"))
        first = document.pop("proxies")[0]
        document["version"] = 1
        document["proxy"] = {"enabled": True, **first}
        self.path.write_text(json.dumps(document), encoding="utf-8")
        loaded = config.load_document(self.path)
        self.assertEqual(loaded.proxy_pool[0], {
            "server": legacy["server"], "username": legacy["username"], "password": legacy["password"],
        })
        self.assertEqual(loaded.proxy_pool[1:], config.default_proxy_pool()[1:])

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_old_config_defaults_to_no_proxy(self):
        config.save(self.path, sample_sites())
        loaded = config.load_document(self.path)
        self.assertEqual(loaded.proxy, config.default_proxy())
        self.assertIsNone(config.playwright_proxy(loaded.proxy))
        self.assertEqual(loaded.captcha_api_key, "")

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_captcha_key_round_trip_uses_encrypted_storage(self):
        key = "captcha-api-secret-ключ"
        config.save(self.path, sample_sites(), captcha_api_key=key)
        saved = self.path.read_text(encoding="utf-8")
        self.assertNotIn(key, saved)
        self.assertEqual(config.load_document(self.path).captcha_api_key, key)
        self.assertEqual(set(json.loads(saved)["captcha_api_key"]), {"dpapi"})

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_plaintext_or_corrupt_captcha_key_rejects_complete_import(self):
        config.save(self.path, sample_sites(), captcha_api_key="secret")
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        for invalid in ("plaintext", {"dpapi": "not base64!"}):
            with self.subTest(invalid=invalid):
                saved["captcha_api_key"] = invalid
                self.path.write_text(json.dumps(saved), encoding="utf-8")
                with self.assertRaises(config.ConfigError):
                    config.load_document(self.path)

    def test_invalid_captcha_key_leaves_existing_file_unchanged(self):
        self.path.write_text("existing configuration", encoding="utf-8")
        with self.assertRaisesRegex(config.ConfigError, "API-ключ"):
            config.save(self.path, sample_sites(), captcha_api_key=cast(str, 123))
        self.assertEqual(self.path.read_text(encoding="utf-8"), "existing configuration")

    def test_invalid_enabled_proxy_does_not_change_file(self):
        self.path.write_text("existing configuration", encoding="utf-8")
        for server, username, password in (
            ("", "", ""),
            ("http://user:password@proxy.example:8080", "", ""),
            ("http://proxy.example:8080/path", "", ""),
            ("http://proxy.example:8080", "user", ""),
            ("socks5://proxy.example:1080", "u" * 256, "password"),
        ):
            with self.subTest(server=server, username=username):
                proxy = {"enabled": True, "server": server, "username": username, "password": password}
                with self.assertRaises(config.ConfigError):
                    config.save(self.path, sample_sites(), proxy)
                self.assertEqual(self.path.read_text(encoding="utf-8"), "existing configuration")

    def test_authenticated_socks5_proxy_is_supported(self):
        proxy = {
            "enabled": True, "server": "socks5://ru-proxy.example:63397",
            "username": "proxy-user", "password": "proxy-password",
        }
        self.assertEqual(config.validate_proxy(proxy), proxy)
        self.assertEqual(config.playwright_proxy(proxy), {
            "server": proxy["server"], "username": proxy["username"],
            "password": proxy["password"],
        })

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_corrupt_later_site_rejects_complete_import(self):
        config.save(self.path, sample_sites())
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        last = config.SITES[-1]
        saved["sites"][last]["ftp"]["password"] = {"dpapi": "not base64!"}
        self.path.write_text(json.dumps(saved), encoding="utf-8")
        with self.assertRaises(config.ConfigError):
            config.load(self.path)

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_plaintext_secret_is_rejected(self):
        config.save(self.path, sample_sites())
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        saved["sites"][config.SITES[0]]["token"] = "plaintext"
        self.path.write_text(json.dumps(saved), encoding="utf-8")
        with self.assertRaises(config.ConfigError):
            config.load(self.path)

    def test_invalid_settings_leave_existing_file_unchanged(self):
        self.path.write_text("existing configuration", encoding="utf-8")
        sites = sample_sites()
        sites[config.SITES[0]]["ftp"]["port"] = True
        with self.assertRaises(config.ConfigError):
            config.save(self.path, sites)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "existing configuration")

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_old_config_without_source_schedule_loads_with_disabled_default(self):
        config.save(self.path, sample_sites())
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        for settings in saved["sites"].values():
            del settings["source_schedule_enabled"]
            del settings["source_schedule_time"]
            del settings["source_schedule_interval"]
            del settings["source_schedule_unit"]
        self.path.write_text(json.dumps(saved), encoding="utf-8")
        loaded = config.load(self.path)
        self.assertTrue(all(not settings["source_schedule_enabled"] for settings in loaded.values()))
        self.assertTrue(all(
            settings["source_schedule_time"] == settings["schedule"]["start_time"]
            for settings in loaded.values()
        ))
        self.assertTrue(all(
            settings["source_schedule_interval"] == settings["schedule"]["interval"]
            and settings["source_schedule_unit"] == settings["schedule"]["unit"]
            for settings in loaded.values()
        ))

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_existing_source_schedule_uses_saved_analysis_period_when_missing(self):
        original = sample_sites()
        config.save(self.path, original)
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        for settings in saved["sites"].values():
            del settings["source_schedule_time"]
            del settings["source_schedule_interval"]
            del settings["source_schedule_unit"]
        self.path.write_text(json.dumps(saved), encoding="utf-8")

        loaded = config.load(self.path)
        self.assertEqual(
            loaded[config.SITES[0]]["source_schedule_time"],
            original[config.SITES[0]]["schedule"]["start_time"],
        )
        self.assertTrue(loaded[config.SITES[0]]["source_schedule_enabled"])
        self.assertEqual(
            loaded[config.SITES[0]]["source_schedule_interval"],
            original[config.SITES[0]]["schedule"]["interval"],
        )
        self.assertEqual(
            loaded[config.SITES[0]]["source_schedule_unit"],
            original[config.SITES[0]]["schedule"]["unit"],
        )

    def test_invalid_source_schedule_value_is_rejected(self):
        sites = sample_sites()
        sites[config.SITES[0]]["source_schedule_enabled"] = "yes"
        with self.assertRaisesRegex(config.ConfigError, "расписания источника"):
            config.save(self.path, sites)

    def test_invalid_source_schedule_time_is_rejected(self):
        sites = sample_sites()
        sites[config.SITES[0]]["source_schedule_time"] = "25:10"
        with self.assertRaisesRegex(config.ConfigError, "время загрузки JSON"):
            config.save(self.path, sites)

    def test_invalid_source_schedule_period_is_rejected(self):
        sites = sample_sites()
        site = config.SITES[0]
        sites[site]["source_schedule_interval"] = 0
        with self.assertRaisesRegex(config.ConfigError, "интервал загрузки JSON"):
            config.save(self.path, sites)
        sites[site]["source_schedule_interval"] = 2
        sites[site]["source_schedule_unit"] = "minutes"
        with self.assertRaisesRegex(config.ConfigError, "единица интервала загрузки JSON"):
            config.save(self.path, sites)

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_failed_replace_preserves_old_file_and_cleans_temp(self):
        self.path.write_text("existing configuration", encoding="utf-8")
        with mock.patch("web_parser.config.os.replace", side_effect=OSError("disk error")):
            with self.assertRaises(config.ConfigError):
                config.save(self.path, sample_sites())
        self.assertEqual(self.path.read_text(encoding="utf-8"), "existing configuration")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_invalid_file_version_rejected(self):
        self.path.write_text('{"version": 999, "sites": {}}', encoding="utf-8")
        with self.assertRaises(config.ConfigError):
            config.load(self.path)


if __name__ == "__main__":
    unittest.main()
