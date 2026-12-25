import json
import unittest
from unittest.mock import patch
from urllib.error import URLError

import generate_nasdaq_fund_table as generator
import validate_refresh_outputs as validator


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
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2, 4, 8])
            self.assertTrue(all(f"FCODE={CODE}" in c.args[0] for c in fetch.call_args_list))
            self.assertTrue(all(c.kwargs == {"attempts": 1} for c in fetch.call_args_list))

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
