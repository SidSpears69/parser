"""FTP export handoff and status on a site tab."""

from pathlib import Path
from unittest.mock import patch

from web_parser.browser_access import BrowserFetchFailed, PageSnapshot
from web_parser.ftp_export import FTPExportError, FTPExportResult
from web_parser.images import ImageBatch, ImageFailure, ImageStore, SavedImage
from web_parser.product_links import ProductLinks
from web_parser.ui import SITES
from web_parser.wildberries import WildberriesError

from .base import UiTestCase


class FTPPageTests(UiTestCase):
    def setUp(self):
        super().setUp()
        self.page = self.window.pages[SITES[0]]
        self._load_links(self.page, [ProductLinks(
            "1473", "https://ozon.example/search", "https://wb.example/search",
            "https://market.example/search",
        )])
        self.page.ftp_host.setText("ftp.example.org")
        self.page.ftp_user.setText("publisher")
        self.page.ftp_password.setText("secret-ftp-password")
        self.page.remote_path.setText("/exports")

    def _walk(self, exporter=None, *, failed_urls: tuple[str, ...] = ()):
        class FakeAccess:
            def __init__(self, *_args, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            @staticmethod
            def fetch(url, **_kwargs):
                if url in failed_urls:
                    raise BrowserFetchFailed("Не удалось загрузить страницу.")
                return PageSnapshot(url, url, 200, "<html>Товар</html>", 1)

            @staticmethod
            def fetch_wildberries_json(url):
                if url in failed_urls:
                    raise BrowserFetchFailed("Не удалось загрузить страницу Wildberries.")
                return {"products": []}

        with (
            patch("web_parser.ui.workers.BrowserPageAccess", FakeAccess),
            patch("web_parser.ui.workers.export_run", side_effect=exporter) as upload,
        ):
            self.page.start_button.click()
            self._wait_for_walk(self.page)
        return upload

    def _assert_ftp_skipped(self, upload) -> None:
        upload.assert_not_called()
        for text in (self.page.ftp_status.text(), self.page.log.editor.toPlainText()):
            self.assertIn("Выгрузка пропущена", text)
            self.assertIn("Предыдущие данные на сервере сохранены", text)

    def test_successful_upload_receives_current_results_and_is_shown(self):
        upload = self._walk(lambda *_args, **_kwargs: FTPExportResult(
            "/exports/processed_products.json", 2, 1,
        ))
        self.assertEqual(upload.call_count, 1)
        args = upload.call_args.args
        self.assertEqual(args[0], SITES[0])
        self.assertEqual(args[2]["Ozon"]["1473"], self.page.ozon_results["1473"])
        self.assertEqual(args[3], self.page.saved_images)
        self.assertEqual(args[4]["password"], "secret-ftp-password")
        self.assertIn("2 фото и JSON выгружены", self.page.run_status.text())
        self.assertIn(
            "/exports/processed_products.json",
            self.page.ftp_status.text().replace("\u200b", ""),
        )

    def test_partial_publication_distinguishes_photo_timeout_from_failed_upload(self):
        self._walk(lambda *_args, **_kwargs: FTPExportResult(
            "/exports/processed_products.json", 2, 2, preserved_products=1,
            photo_errors=("Фото №5: превышено время ожидания. Попыток: 2.",),
        ))
        self.assertIn("FTP: частичная выгрузка выполнена. Фото №5", self.page.log.editor.toPlainText())
        self.assertIn("Обновлено: 1 ID. Сохранено прежних: 1", self.page.ftp_status.text())

    def test_failed_upload_is_logged_without_exposing_password(self):
        self._walk(lambda *_args, **_kwargs: (_ for _ in ()).throw(
            FTPExportError("FTP отклонил запись файла."),
        ))
        self.assertIn("FTP: ошибка выгрузки", self.page.run_status.text())
        self.assertIn("FTP отклонил запись файла", self.page.log.editor.toPlainText())
        self.assertNotIn("secret-ftp-password", self.page.log.editor.toPlainText())

    def test_all_pages_unavailable_keeps_previous_publication(self):
        links = self.page.product_links[0]
        with patch(
            "web_parser.ui.workers.WildberriesClient.fetch",
            side_effect=WildberriesError("Не удалось получить данные Wildberries."),
        ):
            upload = self._walk(failed_urls=(links.ozon_url, links.wildberries_url, links.yandex_market_url))
        self.assertIn("Загружено: 0; ошибок: 3", self.page.run_status.text())
        log = self.page.log.editor.toPlainText()
        self.assertIn("Не удалось загрузить страницу Wildberries.", log)
        self.assertIn("Резервный HTTP-запрос: Не удалось получить данные Wildberries.", log)
        self._assert_ftp_skipped(upload)

    def test_partial_export_preserves_only_the_product_with_a_page_or_photo_failure(self):
        failed_product, = self.page.product_links
        self._load_links(self.page, [failed_product, ProductLinks(
            "1474", "https://ozon.example/1474", "https://wb.example/1474", "https://market.example/1474",
        )])
        empty = ImageBatch((), ())
        incomplete = ImageBatch((), (ImageFailure(1, "https://images.example/product.jpg", "Сбой загрузки"),))

        def image_failure(_site, product_id, marketplace, _products, _url):
            return incomplete if (product_id, marketplace) == (failed_product.product_id, "Ozon") else empty

        for failed_urls, save_products in (((failed_product.ozon_url,), lambda *_args: empty), ((), image_failure)):
            with (
                self.subTest(failed_urls=failed_urls),
                patch("web_parser.ui.workers.ImageStore.save_products", side_effect=save_products),
            ):
                upload = self._walk(
                    lambda *_args, **_kwargs: FTPExportResult("/exports/processed_products.json", 0, 2, 1),
                    failed_urls=failed_urls,
                )
                upload.assert_called_once()
                self.assertEqual(
                    upload.call_args.kwargs["preserve_product_ids"], frozenset({failed_product.product_id}),
                )
                self.assertIn("Обновлено: 1 ID. Сохранено прежних: 1", self.page.ftp_status.text())

    def test_missing_photo_keeps_previous_publication_after_successful_pages(self):
        self.window.proxy_editor.slots[0][0].setText("http://proxy.example:8080")
        incomplete = ImageBatch((), (ImageFailure(
            1, "https://avatars.mds.yandex.net/get-mpic/123/photo/orig",
            "Превышено время ожидания.", network_error=True,
        ),))
        empty = ImageBatch((), ())
        with patch("web_parser.ui.workers.ImageStore", autospec=ImageStore) as store_class:
            store = store_class.return_value
            store.save_products.side_effect = (empty, empty, incomplete)
            store.retry_network_failures.return_value = incomplete
            upload = self._walk()
        store.retry_network_failures.assert_called_once()
        self.assertIn("Загружено: 3; ошибок: 0", self.page.run_status.text())
        self.assertIn("ошибок фото: 1", self.page.run_status.text())
        self.assertIn(
            "Яндекс Маркет: Фото №1: Маршрут: прокси №1 (HTTP). Превышено время ожидания.",
            self.page.log.editor.toPlainText(),
        )
        self._assert_ftp_skipped(upload)

    def test_ftp_receives_photos_recovered_by_deferred_retries(self):
        self.window.proxy_editor.slots[0][0].setText("http://proxy.example:8080")
        wb_url = "https://basket-39.wbbasket.ru/vol1/part100/100000/images/big/1.webp"
        yandex_url = "https://avatars.mds.yandex.net/get-mpic/123/photo/orig"
        wb_batch = ImageBatch((), (ImageFailure(1, wb_url, "HTTP 404", missing_cdn_file=True),))
        yandex_batch = ImageBatch((), (ImageFailure(
            1, yandex_url, "Сетевой сбой", network_error=True, timed_out_without_response=True,
        ),))
        wb_photo = SavedImage("1473", "Wildberries", 1, wb_url, Path("photo.webp"), 10)
        yandex_photo = SavedImage("1473", "Яндекс Маркет", 1, yandex_url, Path("photo.jpg"), 10)
        with patch("web_parser.ui.workers.ImageStore", autospec=ImageStore) as store_class:
            store = store_class.return_value
            store.save_products.side_effect = (ImageBatch((), ()), wb_batch, yandex_batch)
            store.retry_network_failures.side_effect = (
                ImageBatch((wb_photo,), ()), ImageBatch((yandex_photo,), ()),
            )
            upload = self._walk(lambda *_args, **_kwargs: FTPExportResult("/exports/processed_products.json", 2, 1))

        calls = store.retry_network_failures.call_args_list
        self.assertEqual([attempt.args for attempt in calls], [
            (SITES[0], "1473", "Wildberries", wb_batch, "https://wb.example/search"),
            (SITES[0], "1473", "Яндекс Маркет", yandex_batch, "https://market.example/search"),
        ])
        self.assertTrue(all(callable(attempt.kwargs["direct_request_provider"]) for attempt in calls))
        upload.assert_called_once()
        self.assertEqual(upload.call_args.args[3][("1473", "Wildberries")], (wb_photo,))
        self.assertEqual(upload.call_args.args[3][("1473", "Яндекс Маркет")], (yandex_photo,))
        self.assertNotIn("Сетевой сбой", self.page.log.editor.toPlainText())
        self.assertNotIn("HTTP 404", self.page.log.editor.toPlainText())
