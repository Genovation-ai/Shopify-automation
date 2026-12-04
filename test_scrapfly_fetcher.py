"""Offline fetch/candidate tests. Never load .env or use real requests/Shopify."""
import ast
from contextlib import redirect_stdout
from datetime import datetime
from decimal import Decimal
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import types
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
PRODUCT = 'https://www.bestbuy.ca/en-ca/product/fixture-phone/17079223'
SEARCH = 'https://www.bestbuy.ca/en-ca/search?search=fixture'
HTML = '''<!doctype html><html><head><title>Best Buy Canada</title></head><body>
<section data-automation="layout-product-summary"><h1>Fixture phone</h1></section>
<section data-automation="layout-product-offer-details">Fresh product fixture</section>
</body></html>'''
SEARCH_HTML = '<html><head><title>Search | Best Buy Canada</title></head><body>Fixture search</body></html>'


def module_from_file(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


with tempfile.TemporaryDirectory() as tmp:
    data_dir = Path(tmp)
    class RequestException(Exception):
        pass
    class Timeout(RequestException):
        pass
    class ConnectionError(RequestException):
        pass
    fake_requests = types.ModuleType('requests')
    fake_requests.RequestException = RequestException
    fake_requests.Timeout = Timeout
    fake_requests.ConnectionError = ConnectionError
    fake_dotenv = types.ModuleType('dotenv')
    fake_dotenv.load_dotenv = lambda *args, **kwargs: None
    runtime = types.ModuleType('runtime_paths')
    runtime.get_data_dir = lambda: data_dir
    helper = module_from_file('fetch_response_offline', ROOT / 'fetch_response.py')
    with patch.dict(sys.modules, {'requests': fake_requests, 'dotenv': fake_dotenv,
                                  'runtime_paths': runtime, 'fetch_response': helper}):
        fetcher = module_from_file('fetcher_offline', ROOT / 'fetcher.py')
        fetcher.SCRAPER_API_KEY = 'OFFLINE_FAKE_SECRET_123'
        fetcher.SCRAPER_ZONE = 'offline-fixture'
        fetcher.SCRAPER_PROVIDER = 'brightdata'
        class Response:
            def __init__(self, text=HTML, status=200, payload=None, headers=None):
                self.text = text
                self.status_code = status
                self.headers = headers or {'content-type': 'text/html; charset=utf-8'}
                self.payload = payload
            def json(self):
                if isinstance(self.payload, Exception):
                    raise self.payload
                return self.payload
        queue = []
        calls = []
        def send(*args, **kwargs):
            calls.append((args, kwargs))
            if not queue:
                raise AssertionError('Unexpected request beyond the bounded fixture queue')
            result = queue.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        fake_requests.post = send
        fake_requests.get = send
        def run(responses, url=PRODUCT, fail=False, retries=2):
            queue[:] = responses
            calls.clear()
            output = io.StringIO()
            with patch.object(fetcher.time, 'sleep', lambda _: None), redirect_stdout(output):
                try:
                    value = fetcher.fetch_html(url, retries=retries)
                except ValueError as error:
                    if not fail:
                        raise
                    assert 'OFFLINE_FAKE_SECRET_123' not in str(error)
                    return None, output.getvalue(), str(error)
            if fail:
                raise AssertionError('Unusable response was accepted')
            return value, output.getvalue(), ''

        value, _, _ = run([Response()])
        assert value == HTML and len(calls) == 1
        print('PASS: a valid product page is returned without an extra request.')
        body = 'not an HTML page'.ljust(77, '.')
        value, output, _ = run([Response(body), Response()])
        assert value == HTML and len(calls) == 2 and '"body_bytes": 77' in output
        print('PASS: a 77-byte HTTP 200 non-page response is retried and can recover.')
        for bad in (Response('{"error":"OFFLINE_FAKE_SECRET_123 quota"}', headers={'content-type':'application/json'}),
                    Response('<html><head><title>Access Denied</title></head><body>Denied</body></html>'),
                    Response('<html><head><title>Best Buy</title></head><body>Loading</body></html>'),
                    Response(headers={'x-brd-error-code':'OFFLINE_FAKE_SECRET_123'})):
            _, output, _ = run([bad, bad], fail=True)
            assert len(calls) == 2 and 'OFFLINE_FAKE_SECRET_123' not in output
        print('PASS: JSON errors, challenge pages, missing product sections and provider error headers fail closed after two attempts.')
        run([Response(SEARCH_HTML)], url=SEARCH)
        run([Response('<html><body>Unknown page</body></html>')]*2, url=SEARCH, fail=True)
        print('PASS: identifiable search pages reach matching; unknown search pages remain fetch errors.')
        for error in (Timeout('URL?key=OFFLINE_FAKE_SECRET_123'), ConnectionError('Bearer OFFLINE_FAKE_SECRET_123')):
            value, output, _ = run([error, Response()])
            assert value == HTML and len(calls) == 2 and 'OFFLINE_FAKE_SECRET_123' not in output
        print('PASS: timeout and connection failures retry without exposing request credentials.')
        for status in (400, 401, 402, 403, 404, 422):
            run([Response('OFFLINE_FAKE_SECRET_123', status=status)], fail=True)
            assert len(calls) == 1
        run([Response(status=503), Response()])
        assert len(calls) == 2
        print('PASS: configuration/authentication HTTP errors stop promptly; temporary HTTP 503 can recover.')
        fetcher.SCRAPER_PROVIDER = 'scrapfly'
        good = Response('{}', payload={'result':{'status_code':200,'content':HTML}}, headers={'content-type':'application/json'})
        value, _, _ = run([good])
        assert value == HTML
        bad = Response('{}', payload={'result':{'status_code':503,'content':HTML}})
        run([bad, bad], fail=True)
        bad = Response('{}', payload={'result':{'content':'{"error":"not HTML"}'}})
        run([bad, bad], fail=True)
        run([Response('{}', payload=ValueError('bad envelope'))]*2, fail=True)
        print('PASS: Scrapfly target status and content are validated inside its JSON envelope.')
        fetcher.SCRAPER_PROVIDER = 'unsupported'
        run([], fail=True)
        assert not calls
        fetcher.SCRAPER_PROVIDER = 'brightdata'
        for retries in (0, -1, 4, True):
            run([], fail=True, retries=retries)
            assert not calls
        print('PASS: unsupported providers and invalid retry budgets cannot send requests.')
        diagnostics = list((data_dir/'logs').glob('fetch_failure_*.json'))
        assert diagnostics
        for path in diagnostics:
            raw = path.read_text()
            record = json.loads(raw)
            assert 'OFFLINE_FAKE_SECRET_123' not in raw
            assert not {'body','headers','url','request_headers','body_preview'}.intersection(record)
        print('PASS: failure diagnostics contain fixed metadata, not body snippets, URLs or credentials.')

        fetcher.SCRAPER_PROVIDER = 'scrapfly'
        for url in (PRODUCT, 'https://www.amazon.ca/dp/B08PP5MSVB',
                    'https://www.amazon.ca/s?k=iphone',
                    'https://www.bestbuy.ca/en-ca/searching',
                    'https://www.bestbuy.ca.example/en-ca/search'):
            run([good], url=url)
            args, kwargs = calls[0]
            assert args == ('https://api.scrapfly.io/scrape',)
            params = kwargs['params']
            assert params['country'] == 'ca' and params['unblocker'] == 'true'
            assert params['render_js'] == 'true' and params['cache'] == 'false'
            assert params['proxy_pool'] == 'public_datacenter_pool'
            assert 'wait_for_selector' not in params and 'asp' not in params
            assert kwargs['timeout'] == 155
        print('PASS: Scrapfly uses Canada, Unblocker, JavaScript and uncached requests; product/Amazon pages have no Best Buy selector.')
        for url in (SEARCH, 'https://bestbuy.ca/en-ca/search/?search=fixture'):
            run([good], url=url)
            assert calls[0][1]['params']['wait_for_selector'] == 'a[href*="/en-ca/product/"]'
        print('PASS: only the exact Best Buy Canada search route waits for product links.')
        with patch.object(fetcher.time, 'sleep', lambda _: None):
            queue[:] = [good]
            calls.clear()
            fetcher.fetch_html(PRODUCT, timeout=40, retries=1)
            assert calls[0][1]['timeout'] == 40
        fetcher.SCRAPER_PROVIDER = 'brightdata'
        run([Response()])
        assert calls[0][0] == ('https://api.brightdata.com/request',)
        assert calls[0][1]['timeout'] == 90
        assert calls[0][1]['json'] == dict(zone='offline-fixture', url=PRODUCT, format='raw', country='ca')
        print('PASS: explicit timeout overrides remain supported and Bright Data requests retain their original settings.')
        fetcher.SCRAPER_PROVIDER = 'scrapfly'
        run([Response('selector error contains OFFLINE_FAKE_SECRET_123', status=422)], url=SEARCH, fail=True)
        assert len(calls) == 1
        run([Response('{}', payload={'result':{'status_code':200, 'content':HTML, 'error':{'message':'OFFLINE_FAKE_SECRET_123'}}})]*2, fail=True)
        assert len(calls) == 2
        print('PASS: selector failure and provider errors never become successful HTML; attempts remain bounded.')

print('ALL TESTS OFFLINE: no .env, credentials, scraper requests, pricing jobs or Shopify access were used.')
