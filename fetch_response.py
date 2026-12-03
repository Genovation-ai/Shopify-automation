"""Recognize unusable fetch responses without accepting an offer or logging credentials."""
from html.parser import HTMLParser
import re
from urllib.parse import urlsplit


class FetchFailure(ValueError):
    def __init__(self, reason, retryable=True):
        super().__init__(reason)
        self.retryable = retryable


class PageShape(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags = set()
        self.markers = set()
        self.title_parts = []
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)
        if tag == 'title':
            self.in_title = True
        for key, value in attrs:
            if key == 'data-automation':
                self.markers.add(value)

    def handle_endtag(self, tag):
        if tag == 'title':
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data)


def response_metadata(html, url, provider, headers=None, status=None):
    """Only fixed metadata and known indicators; never response bodies or request headers."""
    headers = {str(key).lower(): str(value) for key, value in (headers or {}).items()}
    body = html if isinstance(html, str) else ''
    stripped = body.lstrip('\ufeff \r\n\t')
    kind = 'json' if stripped.startswith(('{', '[')) else 'html' if '<html' in body.lower() else 'text'
    mime = headers.get('content-type', '').split(';', 1)[0].strip().lower()
    if not re.fullmatch(r'[a-z0-9.+-]+/[a-z0-9.+-]+', mime):
        mime = 'unknown'
    # Header values and body snippets can echo API keys, so neither is retained.
    error_headers = [name for name in ('x-brd-error-code', 'x-luminati-error-code', 'x-brd-error', 'x-luminati-error') if headers.get(name)]
    lower = body[:8192].lower()
    markers = [label for label, phrase in (
        ('access_denied', 'access denied'), ('captcha', 'captcha'),
        ('rate_limit', 'rate limit'), ('unauthorized', 'unauthorized'),
        ('quota', 'quota'), ('bandwidth', 'bandwidth'),
        ('zone', 'zone'), ('policy', 'policy'), ('unavailable', 'unavailable'),
    ) if phrase in lower]
    parts = urlsplit(url)
    return dict(provider=provider, target_host=parts.hostname or '',
                # No URL query, user info, response payload, cookies, or raw headers.
                target_kind='product' if '/product/' in parts.path else 'search' if '/search' in parts.path else 'page',
                http_status=status, content_type=mime, body_bytes=len(body.encode('utf-8')),
                body_kind=kind, provider_error_headers=error_headers, indicators=markers)


def validate_html(html, url, metadata):
    if metadata['provider_error_headers']:
        raise FetchFailure('Provider returned an error header.')
    if not isinstance(html, str) or not html.strip():
        raise FetchFailure('Provider returned an empty response.')
    if metadata['body_kind'] == 'json':
        raise FetchFailure('Expected an HTML page; provider returned JSON.')
    page = PageShape()
    try:
        page.feed(html)
        page.close()
    except Exception:
        raise FetchFailure('Response could not be parsed as HTML.') from None
    if not {'html', 'body'}.issubset(page.tags):
        raise FetchFailure('Response is not a complete HTML document.')
    title = ' '.join(page.title_parts).strip()
    if re.search(r'access denied|robot check|captcha|just a moment|verify (?:that )?you are human|request rejected|temporarily unavailable', title, re.I):
        raise FetchFailure('Response is an error or challenge page.')
    host = (urlsplit(url).hostname or '').lower()
    if host in {'bestbuy.ca', 'www.bestbuy.ca'}:
        path = urlsplit(url).path
        if path.startswith('/en-ca/product/'):
            if not {'layout-product-summary', 'layout-product-offer-details'}.issubset(page.markers):
                raise FetchFailure('Best Buy response lacks its primary product sections.')
        elif path.startswith('/en-ca/search') and not re.search(r'best\s*buy', title, re.I):
            raise FetchFailure('Search response is not an identifiable Best Buy page.')
    return html
