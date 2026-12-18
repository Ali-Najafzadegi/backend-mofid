"""Alias lock vs src/impersonate.rs / curl_cffi 0.15.0."""

from __future__ import annotations

import unittest

from impersonate_aliases import DEFAULT_CHROME, normalize_browser_type


class ImpersonateAliasTests(unittest.TestCase):
    def test_chrome_rolls_to_146(self) -> None:
        self.assertEqual(DEFAULT_CHROME, "chrome146")
        self.assertEqual(normalize_browser_type("chrome"), "chrome146")
        self.assertEqual(normalize_browser_type("chrome146"), "chrome146")


if __name__ == "__main__":
    unittest.main()
