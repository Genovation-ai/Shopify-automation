"""Offline routing, credential isolation and current iPhone 14 SIM regression checks.
Run: python3 test_split_scrapers.py. No .env, real HTTP or Shopify imports.
"""
import ast
from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent
AMAZON = 'https://www.amazon.ca/dp/B09LNW3CY2'
SEARCH = 'https://www.amazon.ca/s?k=renewed+iPhone+13'
BESTBUY = 'https://www.bestbuy.ca/en-ca/search?search=iphone'
HTML = '<html><head><title>Amazon.ca: fixture</title></head><body><span id="productTitle">Fixture</span></body></html>'
BB_HTML = '<html><head><title>Best Buy Canada</title></head><body>Search fixture</body></html>'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.requests = types.ModuleType('requests')
        class RequestException(Exception):
            pass
        self.requests.RequestException = RequestException
        self.requests.get = Mock()
        self.requests.post = Mock()
        dotenv = types.ModuleType('dotenv')
        dotenv.load_dotenv = Mock()
        runtime = types.ModuleType('runtime_paths')
        runtime.get_data_dir = lambda: Path(self.tmp.name)
        helper = load('fetch_response_split_test', ROOT / 'fetch_response.py')
        self.modules = patch.dict(sys.modules, {'requests': self.requests, 'dotenv': dotenv,
                                  'runtime_paths': runtime, 'fetch_response': helper})
        self.modules.start()
        self.addCleanup(self.modules.stop)
        self.fetcher = load('fetcher_split_test', ROOT / 'fetcher.py')
        self.fetcher.SCRAPER_PROVIDER = 'scrapfly'
        self.fetcher.SCRAPER_API_KEY = 'FAKE_SHARED_SCRAPFLY'
        self.sleep = patch.object(self.fetcher.time, 'sleep', lambda _: None)
        self.sleep.start()
        self.addCleanup(self.sleep.stop)
        os.environ.update(AMAZON_SCRAPER_PROVIDER='scrapedo', AMAZON_SCRAPER_API_KEY='FAKE_AMAZON_SCRAPEDO')

    def response(self, text=HTML, status=200, payload=None, headers=None):
        return types.SimpleNamespace(text=text, status_code=status,
                headers=headers or {'content-type': 'text/html'}, json=lambda: payload)

    def test_amazon_product_and_search_use_own_key_and_tested_settings(self):
        for url in (AMAZON, SEARCH):
            self.requests.get.return_value = self.response()
            self.assertEqual(self.fetcher.fetch_html(url), HTML)
            args, kwargs = self.requests.get.call_args
            self.assertEqual(args, ('https://api.scrape.do/',))
            self.assertEqual(kwargs, dict(params=dict(token='FAKE_AMAZON_SCRAPEDO', url=url,
                geoCode='ca', super='false', render='false'), timeout=90, allow_redirects=False))
        self.requests.post.assert_not_called()

    def test_bestbuy_legacy_scrapfly_settings_and_key_are_preserved(self):
        self.requests.get.return_value = self.response('{}', payload={'result': {'status_code':200,'content':BB_HTML}})
        self.assertEqual(self.fetcher.fetch_html(BESTBUY), BB_HTML)
        args, kwargs = self.requests.get.call_args
        self.assertEqual(args, ('https://api.scrapfly.io/scrape',))
        self.assertEqual(kwargs['params']['key'], 'FAKE_SHARED_SCRAPFLY')
        self.assertEqual(kwargs['params']['country'], 'ca')
        self.assertEqual(kwargs['params']['render_js'], 'true')
        self.assertEqual(kwargs['params']['unblocker'], 'true')
        self.assertEqual(kwargs['params']['cache'], 'false')
        self.assertEqual(kwargs['params']['wait_for_selector'], 'a[href*="/en-ca/product/"]')
        self.assertEqual(kwargs['timeout'],155)

    def test_explicit_bestbuy_key_and_exact_hostname_routing(self):
        os.environ.update(BESTBUY_SCRAPER_PROVIDER='brightdata', BESTBUY_SCRAPER_API_KEY='FAKE_BESTBUY_BRIGHTDATA')
        self.requests.post.return_value = self.response(BB_HTML)
        self.fetcher.fetch_html(BESTBUY)
        self.assertEqual(self.requests.post.call_args.kwargs['headers']['Authorization'], 'Bearer FAKE_BESTBUY_BRIGHTDATA')
        for url in ('https://amazon.ca.evil.test/dp/x','https://notamazon.ca/dp/x','https://example.com/?url=https://amazon.ca'):
            self.assertEqual(self.fetcher._provider_for_url(url),('scrapfly','FAKE_SHARED_SCRAPFLY'))
        self.assertEqual(self.fetcher._provider_for_url('https://AMAZON.CA/s?k=x')[0],'scrapedo')

    def test_missing_or_invalid_override_never_uses_other_key_or_browser(self):
        for provider,key in [('scrapedo',''),('typo','FAKE_KEY'),('','FAKE_KEY')]:
            os.environ.update(AMAZON_SCRAPER_PROVIDER=provider, AMAZON_SCRAPER_API_KEY=key)
            with self.assertRaises(ValueError): self.fetcher.fetch_html(AMAZON)
        self.requests.get.assert_not_called()
        self.requests.post.assert_not_called()

    def test_no_override_retains_global_provider_and_key(self):
        os.environ.clear()
        self.assertEqual(self.fetcher._provider_for_url(AMAZON),('scrapfly','FAKE_SHARED_SCRAPFLY'))
        self.fetcher.SCRAPER_API_KEY=''
        self.assertEqual(self.fetcher._provider_for_url(AMAZON),('playwright',''))

    def test_provider_errors_and_challenge_pages_fail_after_bounded_attempts(self):
        bads = [self.response('{"ErrorType":"ROTATION_FAILED"}',502),
                self.response('{"ErrorType":"ROTATION_FAILED"}'),
                self.response('<html><head><title>Robot Check</title></head><body>x</body></html>'),
                self.response('timeout'), self.response('',200)]
        for bad in bads:
            self.requests.get.reset_mock()
            self.requests.get.side_effect = [bad,bad]
            with redirect_stdout(io.StringIO()), self.assertRaises(ValueError):self.fetcher.fetch_html(AMAZON)
            self.assertEqual(self.requests.get.call_count,2)
        self.requests.post.assert_not_called()

    def test_auth_quota_and_validation_errors_stop_without_retry(self):
        for code in (400,401,402,403,404,422):
            self.requests.get.reset_mock()
            self.requests.get.return_value=self.response('error',code)
            with redirect_stdout(io.StringIO()), self.assertRaises(ValueError):self.fetcher.fetch_html(AMAZON)
            self.assertEqual(self.requests.get.call_count,1)

    def test_transport_recovery_custom_timeout_and_credential_redaction(self):
        self.requests.get.side_effect=[self.requests.RequestException('token=FAKE_AMAZON_SCRAPEDO'),self.response()]
        out=io.StringIO()
        with redirect_stdout(out):self.assertEqual(self.fetcher.fetch_html(AMAZON,timeout=40),HTML)
        self.assertEqual(self.requests.get.call_count,2)
        self.assertEqual(self.requests.get.call_args.kwargs['timeout'],40)
        self.assertNotIn('FAKE_AMAZON_SCRAPEDO',out.getvalue())
        for path in (Path(self.tmp.name)/'logs').glob('*.json'):
            text=path.read_text()
            self.assertNotIn('FAKE_AMAZON_SCRAPEDO',text)
            self.assertNotIn('FAKE_SHARED_SCRAPFLY',text)
            self.assertNotIn('url',json.loads(text))

    def test_invalid_attempt_budget_cannot_send_a_request(self):
        for count in (0,4,True,'2'):
            with self.assertRaises(ValueError):self.fetcher.fetch_html(AMAZON,retries=count)
        self.requests.get.assert_not_called()


class ExistingSimRuleTests(unittest.TestCase):
    def test_current_iphone14_rule_rejects_missing_and_esim_only_evidence(self):
        tree=ast.parse((ROOT/'amazon_auto.py').read_text())
        nodes=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in {'normalize','confirm_iphone14_sim'}]
        scope={'re':re}
        exec(compile(ast.Module(body=nodes,type_ignores=[]),'offline_sim','exec'),scope)
        check=scope['confirm_iphone14_sim']
        for evidence in ([],['SIM card size eSIM'],['eSIM only'],['nano-SIM and eSIM','no physical SIM']):
            with self.assertRaises(ValueError):check('Apple iPhone 14',evidence)
        check('Apple iPhone 14',['SIM configuration: nano-SIM and eSIM'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
