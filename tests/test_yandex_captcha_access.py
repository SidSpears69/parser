"""Integration of optional CAPTCHA solving with browser navigation."""

from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from web_parser.browser_access import (
    BrowserAccessCancelled, BrowserPageAccess, YandexCaptchaDenied,
)
from web_parser.browser_discovery import BrowserInstallation
from web_parser.captcha_service import CaptchaServiceCancelled, CaptchaServiceError


URL = "https://market.yandex.ru/search?text=rope"


class YandexCaptchaAccessTests(unittest.TestCase):
    def setUp(self):
        self.page = Mock()
        self.page.url = URL
        self.page.content.return_value = "<html>results</html>"
        self.page.evaluate.return_value = False
        self.page.goto.return_value = Mock(status=200, ok=True)
        self.access = BrowserPageAccess(
            BrowserInstallation("Google Chrome", Path(__file__)), 0,
            attempts=3, sleep=Mock(), captcha_api_key="test-key",
        )
        self.access._page = self.page

    @patch("web_parser.browser_access.page.solve_yandex_captcha")
    def test_success_uses_current_results_without_a_second_navigation(self, solver):
        self.page.goto.return_value = Mock(status=429, ok=False)
        self.page.evaluate.side_effect = [True, False, "results"]

        def solve(*_args, **_kwargs):
            callback = self.page.on.call_args.args[1]
            request = Mock(frame=self.page.main_frame)
            request.is_navigation_request.return_value = True
            callback(Mock(status=200, request=request, url=URL))
            return True

        solver.side_effect = solve
        result = self.access.fetch(URL)
        self.assertEqual((result.status, result.attempts), (200, 1))
        self.assertEqual(result.html, "<html>results</html>")
        self.page.goto.assert_called_once()
        solver.assert_called_once()

    def test_solved_empty_results_are_used_without_reload(self):
        self.page.evaluate.side_effect = [True, False, "empty"]
        with patch("web_parser.browser_access.page.solve_yandex_captcha", return_value=True):
            result = self.access.fetch(URL)
        self.assertEqual((result.status, result.attempts), (200, 1))
        self.page.goto.assert_called_once()

    @patch("web_parser.browser_access.page.solve_yandex_captcha")
    def test_success_after_navigation_timeout_leaves_status_unknown(self, solver):
        def navigate(*_args, **_kwargs):
            self.page.url = "https://yandex.ru/showcaptcha"
            raise PlaywrightTimeoutError("timeout")

        def solve(*_args, **_kwargs):
            self.page.url = URL
            return True

        self.page.goto.side_effect = navigate
        solver.side_effect = solve
        self.page.evaluate.side_effect = [False, "results"]
        result = self.access.fetch(URL)
        self.assertEqual((result.status, result.attempts), (0, 1))
        self.page.goto.assert_called_once()

    @patch("web_parser.browser_access.page.solve_yandex_captcha")
    def test_no_key_preserves_navigation_retries(self, solver):
        self.access._captcha_api_key = ""
        self.page.evaluate.side_effect = [True, False, False]
        self.page.wait_for_function.return_value.json_value.return_value = {
            "state": "results", "html": self.page.content.return_value,
        }
        result = self.access.fetch(URL)
        self.assertEqual((result.status, result.attempts), (200, 2))
        self.assertEqual(self.page.goto.call_count, 2)
        solver.assert_not_called()

    @patch("web_parser.browser_access.page.solve_yandex_captcha")
    def test_no_key_stops_after_the_existing_retry_budget(self, solver):
        self.access._captcha_api_key = ""
        self.page.evaluate.return_value = True
        with self.assertRaises(YandexCaptchaDenied) as caught:
            self.access.fetch(URL)
        self.assertEqual(caught.exception.attempts, 3)
        self.assertEqual(self.page.goto.call_count, 3)
        solver.assert_not_called()

    @patch("web_parser.browser_access.page.solve_yandex_captcha", return_value=True)
    def test_second_challenge_is_not_solved_repeatedly(self, solver):
        self.page.evaluate.return_value = True
        with self.assertRaises(YandexCaptchaDenied):
            self.access.fetch(URL)
        solver.assert_called_once()
        self.assertEqual(self.page.goto.call_count, 3)

    @patch("web_parser.browser_access.page.solve_yandex_captcha", side_effect=CaptchaServiceError("ошибка сервиса"))
    def test_service_error_remains_a_captcha_failure(self, solver):
        self.page.evaluate.return_value = True
        with self.assertRaisesRegex(YandexCaptchaDenied, "ошибка сервиса"):
            self.access.fetch(URL)
        self.assertEqual(self.page.goto.call_count, 3)
        solver.assert_called_once()

    def test_cancel_stops_the_walk(self):
        self.page.evaluate.return_value = True
        with (
            patch("web_parser.browser_access.page.solve_yandex_captcha", side_effect=CaptchaServiceCancelled()),
            self.assertRaises(BrowserAccessCancelled),
        ):
            self.access.fetch(URL)

    @patch("web_parser.browser_access.page.solve_yandex_captcha", return_value=True)
    def test_late_challenge_uses_current_results_without_reload(self, solver):
        self.access._last_yandex_url = URL
        self.page.evaluate.side_effect = [True, False, "results"]
        self.assertTrue(self.access.check_yandex_captcha())
        self.page.goto.assert_not_called()
        solver.assert_called_once()

    def test_late_unconfirmed_solution_hands_reload_to_caller(self):
        self.access._last_yandex_url = URL
        self.page.evaluate.side_effect = [True, False, None]
        with (
            patch("web_parser.browser_access.page.solve_yandex_captcha", return_value=True),
            self.assertRaises(YandexCaptchaDenied) as caught,
        ):
            self.access.check_yandex_captcha()
        self.assertTrue(caught.exception.solved)
        self.page.goto.assert_not_called()

    def test_results_from_different_search_do_not_count_as_success(self):
        self.page.evaluate.return_value = True
        self.page.url = "https://market.yandex.ru/search?text=other"
        with (
            patch("web_parser.browser_access.page.solve_yandex_captcha", return_value=True),
            self.assertRaises(YandexCaptchaDenied),
        ):
            self.access.fetch(URL)
        self.assertEqual(self.page.goto.call_count, 3)

    def test_results_missing_requested_filter_do_not_count_as_success(self):
        self.page.evaluate.return_value = True
        self.page.url = URL
        with (
            patch("web_parser.browser_access.page.solve_yandex_captcha", return_value=True),
            self.assertRaises(YandexCaptchaDenied),
        ):
            self.access.fetch(URL + "&sort=price")
        self.assertEqual(self.page.goto.call_count, 3)


if __name__ == "__main__":
    unittest.main()
