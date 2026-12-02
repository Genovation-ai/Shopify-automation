"""Conservative search discovery; candidate products still need full verification."""
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from bestbuy_support import canonical_url, title_check


def parse_search_candidates(html, target):
    soup = BeautifulSoup(html, "lxml")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    visible = " ".join(soup.get_text(" ", strip=True).split())
    print(f"[BESTBUY SEARCH PAGE] title={title[:180]!r}; bytes={len(html.encode('utf-8'))}", flush=True)
    if not re.search(r"best\s*buy", title, re.I):
        raise ValueError("Search response is not an identifiable Best Buy page.")
    if re.search(r"access denied|forbidden|captcha|just a moment|verify (?:you are|you're) human|robot check", title + " " + visible[:800], re.I):
        raise ValueError("Search page contains a block or verification challenge.")
    anchors = soup.select('a[href*="/en-ca/product/"]')
    print(f"[BESTBUY SEARCH LINKS] product links={len(anchors)}", flush=True)
    if not anchors:
        main = soup.find("main")
        text = " ".join(main.get_text(" ", strip=True).split()) if main else ""
        no_results = re.search(r"\b(?:no results (?:found|for)|0 results|we (?:couldn't|could not) find any results)\b", text, re.I)
        if no_results:
            print("[BESTBUY SEARCH EMPTY] Explicit no-results message found.", flush=True)
            return []
        raise ValueError("Search page has no product links or explicit no-results message; rendering or page layout may be incomplete.")

    urls = []
    seen = set()
    rejected = 0
    for anchor in anchors:
        try:
            url = canonical_url(urljoin("https://www.bestbuy.ca", anchor.get("href", "")))
        except ValueError:
            continue
        if url in urls:
            continue
        seen.add(url)
        texts = [anchor.get_text(" ", strip=True), anchor.get("aria-label", ""), anchor.get("title", "")]
        texts += [img.get("alt", "") for img in anchor.find_all("img")]
        # Expand only within a small container that references this one product.
        parent = anchor.parent
        for _ in range(4):
            if parent is None or parent.name in {"body", "html", "main"}:
                break
            products = set()
            for link in parent.select('a[href*="/en-ca/product/"]'):
                try:
                    products.add(canonical_url(urljoin("https://www.bestbuy.ca", link.get("href", ""))))
                except ValueError:
                    pass
            if products != {url}:
                break
            texts.append(parent.get_text(" ", strip=True))
            parent = parent.parent
        last_error = "Empty candidate title."
        accepted = False
        for text in dict.fromkeys(" ".join(t.split()) for t in texts if t):
            if len(text) > 1600:
                continue
            try:
                title_check(text, target)
            except ValueError as exc:
                last_error = str(exc)
            else:
                accepted = True
                break
        if accepted:
            urls.append(url)
            if len(urls) == 2:
                break
        else:
            rejected += 1
            if rejected <= 5:
                sample = next((text for text in texts if text.strip()), "")
                print(f"[BESTBUY SEARCH REJECT] {url} | {last_error} | text={sample[:220]!r}", flush=True)
    print(f"[BESTBUY SEARCH RESULT] unique products inspected={len(seen)}; eligible candidates={len(urls)}", flush=True)
    if not seen:
        raise ValueError("Search response contains no valid canonical Best Buy product links.")
    return urls
