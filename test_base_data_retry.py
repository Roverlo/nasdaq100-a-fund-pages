import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import generate_nasdaq_fund_table as generator
import validate_refresh_outputs as validator
import refresh_all


CODE = "161130"
VALID_BASE = json.dumps({"Datas": {
    "SHORTNAME": "测试基金", "SGZT": "开放申购", "ENDNAV": "100000000",
}})

class BaseDataRetryTests(unittest.TestCase):
    def test_normal_fetch_has_no_retry(self):
        with patch.object(generator, "fetch_text", return_value=VALID_BASE) as fetch, \
             patch.object(generator.time, "sleep") as sleep:
            self.assertEqual(generator.fetch_base_data(CODE)["SHORTNAME"], "测试基金")
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(fetch.call_args.kwargs, {"attempts": 1})
            sleep.assert_not_called()

    def test_recovers_after_network_and_invalid_responses(self):
        invalid = [URLError("test"), "not JSON", json.dumps({"Datas": {}}),
                   json.dumps({"Datas": {"SHORTNAME": "测试基金"}})]
        with patch.object(generator, "fetch_text", side_effect=invalid + [VALID_BASE]) as fetch, \
             patch.object(generator.time, "sleep") as sleep:
            self.assertEqual(generator.fetch_base_data(CODE)["SGZT"], "开放申购")
            self.assertEqual(fetch.call_count, 5)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [5, 15, 30, 60])
            self.assertTrue(all(f"FCODE={CODE}" in c.args[0] for c in fetch.call_args_list))
            self.assertTrue(all(c.kwargs == {"attempts": 1} for c in fetch.call_args_list))

    def test_throttling_honors_retry_after(self):
        error = HTTPError("https://example.test/private", 429, "Too Many Requests", {"Retry-After": "45"}, None)
        stderr = io.StringIO()
        with patch.object(generator, "fetch_text", side_effect=[error, VALID_BASE]) as fetch, \
             patch.object(generator.time, "sleep") as sleep, redirect_stderr(stderr):
            self.assertEqual(generator.fetch_base_data(CODE)["SHORTNAME"], "测试基金")
            self.assertEqual(fetch.call_count, 2)
            sleep.assert_called_once_with(45)
        self.assertIn("HTTP 429", stderr.getvalue())
        self.assertNotIn("private", stderr.getvalue())

    def test_retry_after_http_date(self):
        retry_date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=90), usegmt=True)
        error = HTTPError("", 503, "Unavailable", {"Retry-After": retry_date}, None)
        self.assertTrue(88 <= generator.retry_after_seconds(error) <= 90)

    def test_transient_503_waits_then_recovers(self):
        error = HTTPError("", 503, "Unavailable", {}, None)
        with patch.object(generator, "fetch_text", side_effect=[error, VALID_BASE]) as fetch, \
             patch.object(generator.time, "sleep") as sleep:
            self.assertEqual(generator.fetch_base_data(CODE)["SHORTNAME"], "测试基金")
            self.assertEqual(fetch.call_count, 2)
            sleep.assert_called_once_with(5)

    def test_denied_auth_or_excessive_retry_after_stops_without_retry(self):
        for status, headers in [(401, {}), (403, {}), (429, {"Retry-After": "3600"}),
                                (503, {"Retry-After": "121"})]:
            with self.subTest(status=status), \
                 patch.object(generator, "fetch_text", side_effect=HTTPError("", status, "test", headers, None)) as fetch, \
                 patch.object(generator.time, "sleep") as sleep:
                with self.assertRaisesRegex(generator.BaseSourceUnavailable, f"HTTP {status}"):
                    generator.fetch_base_data(CODE)
                fetch.assert_called_once()
                sleep.assert_not_called()

    def test_permanent_404_not_retried(self):
        with patch.object(generator, "fetch_text", side_effect=HTTPError("", 404, "test", {}, None)) as fetch, \
             patch.object(generator.time, "sleep") as sleep:
            with self.assertRaises(HTTPError):
                generator.fetch_base_data(CODE)
            fetch.assert_called_once()
            sleep.assert_not_called()

    def test_exhausted_rate_limit_stops_refresh(self):
        error = HTTPError("", 429, "test", {}, None)
        with patch.object(generator, "fetch_text", side_effect=error) as fetch, \
             patch.object(generator.time, "sleep") as sleep:
            with self.assertRaisesRegex(generator.BaseSourceUnavailable, "budget exhausted"):
                generator.fetch_base_data(CODE)
            self.assertEqual(fetch.call_count, 5)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [30, 30, 30, 60])

    def test_denial_preserves_previous_outputs_and_stops_remaining_requests(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            old_outputs = {"nasdaq_fund_snapshot.json": "{}", "纳指基金支付宝对比表.html": "old html",
                           generator.TRACKING_FILENAME: "old tracking"}
            for name, content in old_outputs.items():
                (root / name).write_text(content, encoding="utf-8")
            with patch.object(generator.sys, "argv", ["generator", "--output-dir", str(root)]), \
                 patch.object(generator, "fetch_text", side_effect=HTTPError("", 403, "test", {}, None)) as fetch, \
                 patch.object(generator.time, "sleep") as sleep:
                self.assertEqual(generator.run(), generator.BASE_SOURCE_UNAVAILABLE_EXIT)
                fetch.assert_called_once()
                sleep.assert_not_called()
            for name, content in old_outputs.items():
                self.assertEqual((root / name).read_text(encoding="utf-8"), content)

    def test_incomplete_collection_preserves_all_previous_outputs(self):
        with patch.object(generator, "fetch_text", return_value=VALID_BASE), \
             patch.object(generator, "extract_tracking_data", return_value={"tracking_error": 0.1}):
            complete = generator.fetch_fund(CODE, {})
        from dataclasses import replace
        pool = [replace(complete, code=code, source_notes=([] if code == CODE else complete.source_notes))
                for code in generator.FUND_CODES]
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            old_outputs = {"nasdaq_fund_snapshot.json": "{}", "纳指基金支付宝对比表.html": "old html",
                           generator.TRACKING_FILENAME: "old tracking"}
            for name, content in old_outputs.items():
                (root / name).write_text(content, encoding="utf-8")
            with patch.object(generator.sys, "argv", ["generator", "--output-dir", str(root)]), \
                 patch.object(generator, "fetch_fund", side_effect=pool) as fetch:
                self.assertEqual(generator.run(), generator.BASE_SOURCE_UNAVAILABLE_EXIT)
                self.assertEqual(fetch.call_count, len(generator.FUND_CODES))
            for name, content in old_outputs.items():
                self.assertEqual((root / name).read_text(encoding="utf-8"), content)

    def test_pipeline_does_not_restart_generator_after_source_exit(self):
        failure = subprocess.CalledProcessError(generator.BASE_SOURCE_UNAVAILABLE_EXIT, ["generator"])
        with patch.object(refresh_all.subprocess, "run", side_effect=failure) as run, \
             patch.object(refresh_all.py_compile, "compile"), patch.object(refresh_all.time, "sleep") as sleep:
            with self.assertRaises(subprocess.CalledProcessError):
                refresh_all.main()
            run.assert_called_once()
            sleep.assert_not_called()

    def test_recovered_fund_counts_as_success_without_refetching_other_sources(self):
        with patch.object(generator, "fetch_text",
                          side_effect=["{}", VALID_BASE, "", ""]) as requests, \
             patch.object(generator.time, "sleep"), \
             patch.object(generator, "extract_tracking_data", return_value={"tracking_error": 0.1}):
            fund = generator.fetch_fund(CODE, {})
        self.assertEqual(requests.call_count, 4)
        self.assertTrue(all("FundBaseTypeInformation" in c.args[0]
                            for c in requests.call_args_list[:2]))
        health = generator.build_source_health([fund])
        self.assertEqual(health["checks"]["base_data"]["success_count"], 1)
        self.assertEqual(health["checks"]["base_data"]["failed_codes"], [])

    def test_persistent_failure_keeps_fallback_unpublishable(self):
        def fetch(url, **kwargs):
            if "FundBaseTypeInformation" in url:
                self.assertIn(f"FCODE={CODE}", url)
                return '{"Datas": []}'
            return ""
        with patch.object(generator, "fetch_text", side_effect=fetch) as requests, \
             patch.object(generator.time, "sleep"), \
             patch.object(generator, "extract_tracking_data", return_value={"tracking_error": 0.1}):
            fund = generator.fetch_fund(CODE, {})
        self.assertEqual(sum("FundBaseTypeInformation" in c.args[0] for c in requests.call_args_list), 5)
        self.assertEqual(requests.call_count, 7)  # fees and tracking are each fetched once
        health = generator.build_source_health([fund])
        self.assertEqual(health["checks"]["base_data"]["failed_codes"], [CODE])
        self.assertEqual(health["checks"]["base_data"]["success_count"], 0)
        from dataclasses import replace
        good_notes = [
            "基础行情/限额/规模: 东方财富移动接口",
            "费率/赎回: 天天基金基金费率页",
            "跟踪误差: 天天基金特色数据页",
        ]
        pool = [fund if code == CODE else replace(fund, code=code, source_notes=good_notes)
                for code in generator.FUND_CODES]
        snapshot = {
            "funds": [{"code": item.code} for item in pool],
            "scoring_model": {"weights": {rule["key"]: rule["weight"] for rule in generator.SCORING_RULES}},
            "source_health": generator.build_source_health(pool),
        }
        with self.assertRaisesRegex(AssertionError, r"base_data expected 17/17, got 16/17"):
            validator.validate_snapshot(snapshot)


if __name__ == "__main__":
    unittest.main()
