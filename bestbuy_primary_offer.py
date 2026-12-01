"""Read a primary Best Buy offer only when independent page data agree."""
import json
import re
from decimal import Decimal, InvalidOperation

from bs4 import BeautifulSoup
from bestbuy_support import canonical_url, seller_from_header, web_code


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Missing primary offer identity.")
    return " ".join(value.split()).casefold()


def extract_embedded_primary_offer(html, url, title, seller_text):
    soup = BeautifulSoup(html, "lxml")
    states = []
    for script in soup.find_all("script"):
        content = script.string or script.get_text()
        match = re.match(r"\s*window\.__INITIAL_STATE__\s*=\s*", content)
        if match:
            try:
                state, _ = json.JSONDecoder().raw_decode(content[match.end():])
            except ValueError:
                raise ValueError("Invalid primary product state.") from None
            states.append(state)
    if len(states) != 1:
        raise ValueError("A unique primary product state is required for embedded pricing.")

    nodes = soup.select('script#product-json-ld[type="application/ld+json"]')
    if len(nodes) != 1:
        raise ValueError("A unique primary structured offer is required.")

    try:
        structured = json.loads(nodes[0].string or nodes[0].get_text())
        product_state = states[0]["product"]
        product = product_state["product"]
        availability = product_state["availability"]
        sku = web_code(url)
        if str(product["sku"]) != sku or str(structured["sku"]) != sku:
            raise ValueError("Embedded offer SKU does not match the primary listing.")
        if structured.get("@type") != "Product":
            raise ValueError("Structured data is not a primary Product.")
        if _text(product["name"]) != _text(title) or _text(structured["name"]) != _text(title):
            raise ValueError("Embedded offer titles do not match the primary listing.")

        offer = structured["offers"]
        if not isinstance(offer, dict) or offer.get("@type") != "Offer":
            raise ValueError("A single primary offer is required; aggregate offers are rejected.")
        if canonical_url(offer["url"]) != canonical_url(url):
            raise ValueError("Structured offer points to a different product URL.")
        if offer.get("priceCurrency") != "CAD":
            raise ValueError("Primary offer currency is not CAD.")

        price = Decimal(str(offer["price"]))
        state_price = Decimal(str(product["priceWithEhf"]))
        if (not price.is_finite() or not state_price.is_finite()
                or price <= 0 or price != state_price
                or price != price.quantize(Decimal("0.01"))):
            raise ValueError("Primary price sources are invalid or disagree.")

        summaries = soup.select('[data-automation="layout-product-summary"]')
        details = soup.select('[data-automation="layout-product-offer-details"]')
        if len(summaries) != 1 or len(details) != 1:
            raise ValueError("Primary product boundaries are missing or ambiguous.")
        seller_node = summaries[0].select_one(
            '[data-testid="SoldByBestBuyOrMarketplaceSellerTestId"]'
        )
        if seller_node is None:
            raise ValueError("Primary seller header is missing.")
        seller = seller_from_header(seller_node.get_text("\n", strip=True))
        if (_text(seller) != _text(seller_from_header(seller_text))
                or _text(seller) != _text(product["seller"]["name"])):
            raise ValueError("Primary seller sources disagree.")

        cart_skus = details[0].select(
            'form[data-testid="add-to-cart-form"] input[name="sku"]'
        )
        if not cart_skus or {str(node.get("value", "")) for node in cart_skus} != {sku}:
            raise ValueError("Primary cart form does not confirm the product SKU.")
        shipping = availability["shipping"]
        if (str(availability["sku"]) != sku or shipping.get("purchasable") is not True
                or shipping.get("status") not in {"InStock", "InStockOnlineOnly"}):
            raise ValueError("Primary embedded availability is not confirmed in stock.")

        return {
            "sku": sku,
            "source_url": canonical_url(url),
            "seller": seller,
            "price_cad": f"{price:.2f}",
            "currency": "CAD",
            "evidence_source": "matched_primary_state_and_structured_offer",
        }
    except (KeyError, TypeError, AttributeError, InvalidOperation):
        raise ValueError("Primary embedded offer data is incomplete or invalid.") from None
