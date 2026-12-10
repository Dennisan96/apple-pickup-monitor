"""Offline tests with synthetic products, stores, and delivery settings."""
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from io import StringIO
import json
import os
from pathlib import Path
import smtplib
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import stock_monitor as monitor


PART = "EXAMPLELL/A"
SECOND = "OTHERLL/A"
URL = "https://www.apple.com/shop/product/" + PART
NAME = "Example Phone 256GB"
ZIP = "10001"


def page(*parts):
    document = {"@type": "Product", "name": NAME,
                "offers": [{"sku": part + "+unlocked"} for part in parts]}
    return '<script type="application/ld+json">' + json.dumps({"@graph": [document]}) + '</script>'


def pickup(status="available", part=PART):
    info = {"pickupDisplay": status, "partNumber": part, "pickupSearchQuote": "Check store",
            "messageTypes": {"regular": {"storePickupProductTitle": NAME}}}
    store = {"storeNumber": "RTEST", "storeName": "Example Store",
             "partsAvailability": {part: info}}
    return {"head": {"status": "200"}, "body": {"location": ZIP, "stores": [store]}}


class MonitorTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for context in (patch.object(monitor, "ROOT", self.root), patch.dict(os.environ, {}, clear=True)):
            context.start()
            self.addCleanup(context.stop)
        self.args = ["--zip", ZIP, "--product", PART]

    def test_url_resolution_requires_one_variant_across_all_documents(self):
        self.assertEqual(monitor.resolve_product(page(PART), URL), monitor.Product(PART, NAME, URL))
        for html in ("", page("invalid"), page(PART, SECOND), page(PART) + page(SECOND)):
            with self.subTest(html=html), self.assertRaises(monitor.CheckError):
                monitor.resolve_product(html, URL)

    def test_rejects_non_store_urls_and_tracking_parameters(self):
        for spec in ("http://www.apple.com/shop/product/X", "https://example.org/shop/product/X",
                     URL + "?ref=sample", URL + "/../other", "bad part"):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                monitor.product_spec(spec)

    def test_settings_precedence_and_leading_zero_zip(self):
        (self.root / ".env").write_text(
            "PICKUP_ZIP='01234'\nPICKUP_PRODUCTS=" + URL + "," + SECOND +
            "\nPICKUP_INTERVAL=90\nPICKUP_STORES=rtest\n")
        os.environ["PICKUP_INTERVAL"] = "120"
        args = monitor.parse_args([])
        self.assertEqual((args.zip, args.products, args.interval, args.stores),
                         ("01234", [URL, SECOND], 120, {"RTEST"}))
        args = monitor.parse_args(self.args + ["--interval", "180", "--stores", ""])
        self.assertEqual((args.zip, args.products, args.interval, args.stores), (ZIP, [PART], 180, set()))

    def test_invalid_settings_exit_before_network(self):
        for args in ([], ["--zip", ZIP], self.args + ["--interval", "nan"],
                     self.args + ["--interval", "29"], self.args + ["--zip", "1234"]):
            with self.subTest(args=args), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as exc:
                monitor.main(args)
            self.assertEqual(exc.exception.code, 2)

    def test_default_checks_once_batches_variants_and_writes_nothing(self):
        data = pickup()
        parts = data["body"]["stores"][0]["partsAvailability"]
        parts[SECOND] = {"pickupDisplay": "unavailable"}
        args = self.args + ["--product", URL, "--product", SECOND.lower(), "--stores", "rtest"]
        with patch.object(monitor, "fetch", side_effect=[page(PART), json.dumps(data)]) as fetch, \
                self.assertLogs("stock", level="INFO") as logs:
            self.assertEqual(monitor.main(args), 0)
        self.assertEqual(fetch.call_count, 2)
        params = parse_qs(urlsplit(fetch.call_args.args[0]).query)
        self.assertEqual((params["parts.0"], params["parts.1"]), ([PART], [SECOND]))
        self.assertNotIn("parts.2", params)
        self.assertIn(" | AVAILABLE | ", logs.output[0])
        self.assertIn(NAME, logs.output[0])
        self.assertIn(" | unavailable | ", logs.output[1])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_partial_product_failure_reports_valid_results_and_exits_nonzero(self):
        with patch.object(monitor, "fetch", side_effect=["", json.dumps(pickup())]), \
                self.assertLogs("stock", level="INFO") as logs:
            self.assertEqual(monitor.main(self.args + ["--product", URL]), 1)
        self.assertIn("AVAILABLE", logs.output[0])

    def test_wrong_zip_missing_store_or_unknown_status_fails(self):
        wrong_zip = pickup()
        wrong_zip["body"]["location"] = "00000"
        for data, extra in [(wrong_zip, []), (pickup(), ["--stores", "RMISSING"]),
                            (pickup("unknown"), []), ({}, [])]:
            with self.subTest(data=data), patch.object(monitor, "fetch", return_value=json.dumps(data)), \
                    self.assertLogs("stock", level="ERROR"):
                self.assertEqual(monitor.main(self.args + extra), 1)

    def test_mismatched_title_or_part_fails_closed(self):
        data = pickup()
        with self.assertRaises(monitor.CheckError):
            monitor.parse_stores(data, PART, "Different Product")
        data["body"]["stores"][0]["partsAvailability"][PART]["partNumber"] = SECOND
        with self.assertRaises(monitor.CheckError):
            monitor.parse_stores(data, PART)

    def test_shipping_text_cannot_trigger_pickup(self):
        data = pickup("unavailable")
        data["body"]["stores"][0]["partsAvailability"][PART]["pickupSearchQuote"] = "Available for shipping"
        self.assertFalse(monitor.parse_stores(data, PART)["RTEST"]["available"])

    def test_alerts_survive_restart_and_repeat_only_after_restock(self):
        path = self.root / "state.json"
        product = monitor.get_product(PART)
        calls = []
        def notify(*message):
            calls.append(message)

        for status in ("available", "available", "unavailable", "available"):
            state = monitor.load_stock_state(path)
            monitor.report_product(pickup(status), product, set(), notify, state, path)
        self.assertEqual(len(calls), 2)
        self.assertIn(NAME, calls[0][0])
        self.assertIn(URL, calls[0][1])

    def test_failed_delivery_preserves_state_for_retry(self):
        def fail(*message):
            raise monitor.CheckError("Delivery failed")

        state = {PART: {"ROTHER": True}}
        with self.assertRaises(monitor.CheckError):
            monitor.report_product(pickup(), monitor.get_product(PART), set(), fail, state, None)
        self.assertEqual(state, {PART: {"ROTHER": True}})
        monitor.report_product(pickup(), monitor.get_product(PART), set(), monitor.log_alert, state, None)
        self.assertEqual(state[PART], {"ROTHER": True, "RTEST": True})

    def test_legacy_and_invalid_state(self):
        path = self.root / "state.json"
        path.write_text(json.dumps({"part": PART, "stores": {"RTEST": True}}))
        self.assertEqual(monitor.load_stock_state(path), {PART: {"RTEST": True}})
        path.write_text('{"parts": {"sku": {"store": "false"}}}')
        with self.assertRaises(ValueError):
            monitor.load_stock_state(path)

    def test_retry_after_seconds_and_http_date(self):
        self.assertEqual(monitor.retry_after_seconds("120"), 120)
        later = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=120))
        self.assertTrue(118 <= monitor.retry_after_seconds(later) <= 120)
        self.assertEqual(monitor.retry_after_seconds("invalid"), 0)

    def test_watch_honors_rate_limit_and_uses_selected_log_directory(self):
        args = self.args + ["--log-only", "--data-dir", str(self.root)]
        with patch.object(monitor, "fetch", side_effect=monitor.CheckError("Slow down", 1200)), \
                patch.object(monitor.time, "sleep", side_effect=KeyboardInterrupt) as sleep, \
                self.assertRaises(KeyboardInterrupt):
            monitor.main(args)
        self.assertGreaterEqual(sleep.call_args.args[0], 1200)
        self.assertEqual([p.name for p in self.root.iterdir()], [f"monitor-{ZIP}.log"])

    def test_slack_test_and_rate_limit_redaction(self):
        webhook = "https://hooks.slack.com/services/" + "/".join(["example"] * 3)
        os.environ["SLACK_WEBHOOK_URL"] = webhook
        with patch("urllib.request.build_opener") as build:
            post = build.return_value.open
            response = post.return_value.__enter__.return_value
            response.status, response.read.return_value = 200, b"ok"
            self.assertEqual(monitor.main(["--test-slack"]), 0)
            request = post.call_args.args[0]
            self.assertEqual(request.get_method(), "POST")
            self.assertIn("TEST", json.loads(request.data)["text"])
            post.side_effect = HTTPError(webhook, 429, "Slow down", {"Retry-After": "90"}, None)
            with self.assertRaises(monitor.CheckError) as caught:
                monitor.send_slack("Test", "Example")
        self.assertEqual(caught.exception.retry_after, 90)
        self.assertNotIn(webhook, str(caught.exception))

    def test_email_uses_starttls_and_redacts_server_errors(self):
        os.environ.update(SMTP_HOST="smtp.example.org", SMTP_USER="sender@example.org",
                          SMTP_PASSWORD="dummy", SMTP_PORT="587", ALERT_TO="recipient@example.org")
        with patch.object(smtplib, "SMTP") as client:
            smtp = client.return_value.__enter__.return_value
            smtp.login.side_effect = smtplib.SMTPAuthenticationError(535, b"private server reply")
            with self.assertRaises(monitor.CheckError) as caught:
                monitor.main(["--test-email"])
            smtp.starttls.assert_called_once()
            smtp.send_message.assert_not_called()
            self.assertNotIn("private server reply", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
