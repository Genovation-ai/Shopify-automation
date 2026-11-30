import os
import re
import threading
import time

import requests


_lock = threading.Lock()
_cached_credentials = None
_cached_token = None
_refresh_at = 0.0


def get_access_token():
    global _cached_credentials, _cached_token, _refresh_at

    domain = os.getenv("SHOPIFY_STORE_DOMAIN", "").strip()
    client_id = os.getenv("SHOPIFY_CLIENT_ID", "").strip()
    client_secret = os.getenv("SHOPIFY_CLIENT_SECRET", "").strip()

    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*\.myshopify\.com", domain):
        raise ValueError("Invalid SHOPIFY_STORE_DOMAIN.")

    if not client_id or not client_secret:
        raise ValueError("Shopify client credentials are missing.")

    credentials = (domain, client_id, client_secret)

    with _lock:
        if (
            credentials == _cached_credentials
            and _cached_token
            and time.monotonic() < _refresh_at
        ):
            return _cached_token

        started = time.monotonic()
        try:
            response = requests.post(
                f"https://{domain}/admin/oauth/access_token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
                timeout=30,
                allow_redirects=False,
            )
        except requests.RequestException:
            raise RuntimeError("Shopify token request failed.") from None

        if response.status_code != 200:
            raise RuntimeError(
                f"Shopify authentication failed: HTTP {response.status_code}."
            )

        try:
            result = response.json()
            token = result["access_token"]
            lifetime = result["expires_in"]
        except (ValueError, KeyError, TypeError):
            raise RuntimeError("Invalid Shopify token response.") from None

        if not isinstance(token, str) or not token.strip():
            raise RuntimeError("Shopify returned an empty access token.")

        if type(lifetime) is not int or lifetime <= 60:
            raise RuntimeError("Shopify returned an invalid token lifetime.")

        _cached_credentials = credentials
        _cached_token = token
        _refresh_at = started + lifetime - 60
        return token