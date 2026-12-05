"""Unblocked Canadian HTML fetcher (Bright Data / Scrapfly / Scrape.do / Playwright fallback)
plus persistent ASIN/Web-Code URL cache.
"""
import json
import os
import random
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from runtime_paths import get_data_dir

import requests
from dotenv import load_dotenv

folder = Path(__file__).resolve().parent
load_dotenv(folder / ".env")

SCRAPER_PROVIDER = os.getenv("SCRAPER_PROVIDER", "brightdata").strip().lower()
SCRAPER_API_KEY = os.getenv("SCRAPER_API_KEY", "").strip()
SCRAPER_ZONE = os.getenv("SCRAPER_ZONE", "web_unlocker1").strip()

CACHE_PATH = get_data_dir() / "verified_mappings.json"


def load_url_cache():
    if not CACHE_PATH.exists():
        return {}
    try:
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_url_cache(cache):
    tmp = CACHE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(CACHE_PATH)


def record_verified_mapping(variant_id, store, url, product_title):
    cache = load_url_cache()
    cache[variant_id] = {
        "store": store,
        "url": url,
        "product_title": product_title,
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    save_url_cache(cache)


def invalidate_mapping(variant_id):
    cache = load_url_cache()
    if variant_id in cache:
        del cache[variant_id]
        save_url_cache(cache)


def _fetch_diagnostic(metadata, reason, attempt, retries):
    """Small failure records; exclude URLs, body snippets, raw headers and credentials."""
    from uuid import uuid4
    record = dict(metadata, reason=reason, attempt=attempt, attempt_limit=retries,
                  checked_at=datetime.now().astimezone().isoformat(timespec="seconds"))
    # Defense in depth if a provider unexpectedly echoes a configured key in a field.
    text = json.dumps(record, sort_keys=True)
    for secret in (SCRAPER_API_KEY, os.getenv("AMAZON_SCRAPER_API_KEY", "").strip(),
                   os.getenv("BESTBUY_SCRAPER_API_KEY", "").strip()):
        if secret:
            text = text.replace(secret, "[REDACTED]")
    print(f"[FETCH FAILURE] {text}", flush=True)
    try:
        directory = get_data_dir() / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / ("fetch_failure_" + uuid4().hex + ".json")
        path.write_text(text + "\n", encoding="utf-8")
    except OSError:
        # An unwritable diagnostic folder must not turn a failed fetch into success.
        print("[FETCH DIAGNOSTIC] Could not save failure metadata.", flush=True)



def _provider_for_url(url):
    """An explicit store override requires its own key; never reuse another provider's key."""
    host = (urlsplit(url).hostname or "").lower()
    prefix = ("AMAZON" if host in {"amazon.ca", "www.amazon.ca"}
              else "BESTBUY" if host in {"bestbuy.ca", "www.bestbuy.ca"} else None)
    if prefix:
        provider = os.getenv(prefix + "_SCRAPER_PROVIDER", "").strip().lower()
        key = os.getenv(prefix + "_SCRAPER_API_KEY", "").strip()
        if provider or key:
            if provider not in {"brightdata", "scrapfly", "scrapedo"}:
                raise ValueError(prefix + " scraper provider must be brightdata, scrapfly or scrapedo.")
            if not key:
                raise ValueError(prefix + " scraper API key is missing; no fallback was attempted.")
            return provider, key
    if SCRAPER_API_KEY and SCRAPER_PROVIDER not in {"brightdata", "scrapfly", "scrapedo"}:
        raise ValueError("Unsupported scraper provider; use brightdata, scrapfly or scrapedo.")
    return (SCRAPER_PROVIDER, SCRAPER_API_KEY) if SCRAPER_API_KEY else ("playwright", "")


def fetch_html(url, timeout=None, retries=2):
    """Fetch and validate page shape; offer identity, stock and price checks remain downstream."""
    from fetch_response import FetchFailure, response_metadata, validate_html
    if type(retries) is not int or not 1 <= retries <= 3:
        raise ValueError("Fetch attempts must be an integer between 1 and 3.")
    provider, api_key = _provider_for_url(url)
    time.sleep(random.uniform(1.0, 2.5))
    if timeout is None:
        timeout = 155 if provider == "scrapfly" else 90
    for attempt in range(1, retries + 1):
        metadata = response_metadata("", url, provider)
        try:
            if api_key:
                if provider == "scrapfly":
                    params = {"key": api_key, "url": url, "country": "ca",
                              "unblocker": "true", "render_js": "true",
                              "proxy_pool": "public_datacenter_pool", "cache": "false"}
                    target_url = urlsplit(url)
                    if (target_url.hostname in {"bestbuy.ca", "www.bestbuy.ca"}
                            and target_url.path.rstrip("/") == "/en-ca/search"):
                        # Product links must render before discovery examines the page.
                        # Missing selectors/errors remain failures, never a NO_MATCH.
                        params["wait_for_selector"] = 'a[href*="/en-ca/product/"]'
                    resp = requests.get(
                        "https://api.scrapfly.io/scrape",
                        params=params,
                        timeout=timeout,
                    )
                elif provider == "scrapedo":
                    # Match the tested Canada/datacenter/non-rendered HTML request.
                    # No automatic paid Super or JavaScript escalation.
                    resp = requests.get(
                        "https://api.scrape.do/",
                        params={"token": api_key, "url": url, "geoCode": "ca",
                                "super": "false", "render": "false"},
                        timeout=timeout,
                        allow_redirects=False,
                    )
                else:
                    resp = requests.post(
                        "https://api.brightdata.com/request",
                        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                        json={"zone": SCRAPER_ZONE, "url": url, "format": "raw", "country": "ca"},
                        timeout=timeout,
                    )
                metadata = response_metadata(resp.text, url, provider, resp.headers, resp.status_code)
                if resp.status_code != 200:
                    raise FetchFailure(f"Scraper HTTP {resp.status_code}.", retryable=resp.status_code not in {400, 401, 402, 403, 404, 422})
                if provider == "scrapfly":
                    try:
                        payload = resp.json()
                        result = payload.get("result") if isinstance(payload, dict) else None
                        if not isinstance(result, dict):
                            raise ValueError()
                        status = result.get("status_code")
                        headers = result.get("response_headers") or {}
                        html = result.get("content", "")
                        if not isinstance(headers, dict):
                            headers = {}
                        metadata = response_metadata(html, url, provider, headers, status)
                        if payload.get("error") or result.get("error") or (status is not None and status != 200):
                            raise FetchFailure("Scrapfly reported a failed target response.")
                    except (ValueError, TypeError, AttributeError) as error:
                        if isinstance(error, FetchFailure):
                            raise
                        raise FetchFailure("Scrapfly response envelope is invalid.") from None
                else:
                    html = resp.text
            else:
                from playwright.sync_api import sync_playwright, Error as PlaywrightError
                try:
                    with sync_playwright() as p:
                        browser = p.chromium.launch(headless=True)
                        try:
                            context = browser.new_context(
                                locale="en-CA", timezone_id="America/Vancouver",
                                user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                                            "Chrome/130.0.0.0 Safari/537.36"),
                            )
                            page = context.new_page()
                            response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
                            page.wait_for_timeout(2500)
                            html = page.content()
                            status = response.status if response is not None else None
                            metadata = response_metadata(html, url, provider, status=status)
                            if status is not None and status >= 400:
                                raise FetchFailure(f"Local page HTTP {status}.")
                        finally:
                            browser.close()
                except PlaywrightError:
                    raise FetchFailure("Local browser request failed.") from None
            return validate_html(html, url, metadata)
        except requests.RequestException as error:
            # Provider request URLs may contain API keys; never expose raw exceptions.
            last_error = "Scraper connection/transport failure (" + type(error).__name__ + ")."
            _fetch_diagnostic(metadata, last_error, attempt, retries)
        except FetchFailure as error:
            last_error = str(error)
            _fetch_diagnostic(metadata, last_error, attempt, retries)
            if not error.retryable:
                raise ValueError("Fetch stopped: " + last_error) from None
        if attempt < retries:
            time.sleep(3 * attempt)
    raise ValueError(f"Fetch failed after {retries} attempts: {last_error}")
