"""Data-provider configuration stays isolated between callers."""

import copy
import threading
import unittest

import pytest

import tradingagents.dataflows.config as config_module
from tradingagents.dataflows.config import get_config, run_config, set_config
from tradingagents.dataflows.defaults import DATAFLOW_DEFAULTS


@pytest.mark.unit
class DataflowsConfigIsolationTests(unittest.TestCase):
    def setUp(self):
        config_module._config = copy.deepcopy(DATAFLOW_DEFAULTS)

    def test_get_config_returns_deep_copy(self):
        cfg = get_config()
        cfg["data_vendors"]["core_stock_apis"] = "alpha_vantage"
        self.assertEqual(get_config()["data_vendors"]["core_stock_apis"], "yfinance")

    def test_set_config_does_not_alias_caller_nested_dicts(self):
        custom = {"data_vendors": {"core_stock_apis": "alpha_vantage"}}
        set_config(custom)
        custom["data_vendors"]["core_stock_apis"] = "yfinance"
        self.assertEqual(get_config()["data_vendors"]["core_stock_apis"], "alpha_vantage")

    def test_partial_nested_update_preserves_existing_defaults(self):
        set_config({"data_vendors": {"core_stock_apis": "alpha_vantage"}})
        fresh = get_config()
        self.assertEqual(fresh["data_vendors"]["core_stock_apis"], "alpha_vantage")
        self.assertEqual(fresh["data_vendors"]["technical_indicators"], "yfinance")

    def test_nested_dict_updates_merge_one_level_deep(self):
        set_config({"tool_vendors": {"get_stock_data": "alpha_vantage"}})
        set_config({"tool_vendors": {"get_news": "yfinance"}})
        self.assertEqual(get_config()["tool_vendors"], {
            "get_stock_data": "alpha_vantage", "get_news": "yfinance",
        })

    def test_scoped_config_is_isolated_across_threads(self):
        barrier = threading.Barrier(2)
        seen = {}

        def worker(name, vendor):
            with run_config({"data_vendors": {"fundamental_data": vendor}}):
                barrier.wait()
                seen[name] = get_config()["data_vendors"]["fundamental_data"]

        threads = [threading.Thread(target=worker, args=("a", "alpha_vantage")),
                   threading.Thread(target=worker, args=("b", "yfinance"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(seen, {"a": "alpha_vantage", "b": "yfinance"})

    def test_scoped_config_falls_back_to_new_defaults(self):
        config = copy.deepcopy(DATAFLOW_DEFAULTS)
        del config["news_article_limit"]
        with run_config(config):
            self.assertEqual(get_config()["news_article_limit"], DATAFLOW_DEFAULTS["news_article_limit"])
