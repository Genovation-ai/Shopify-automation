"""Shopify transport used only after Review validation. No requests on import."""
import os
import requests

from review_guard import EXPECTED_STORE, UpdateRejected

QUERY = """query ReviewVariant($id: ID!) {
  productVariant(id: $id) {
    id price product { id title status }
    selectedOptions { name value }
  }
}"""
PRODUCT_QUERY = """query ReviewProductGrades($id: ID!, $after: String) {
  product(id: $id) {
    id title status
    variants(first: 250, after: $after) {
      nodes { id price selectedOptions { name value } }
      pageInfo { hasNextPage endCursor }
    }
  }
}"""
MUTATION = """mutation ApplyReviewedPrices($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
  productVariantsBulkUpdate(productId: $productId, variants: $variants, allowPartialUpdates: false) {
    productVariants { id price }
    userErrors { field message }
  }
}"""


class ShopifyReviewClient:
    def __init__(self):
        domain = os.getenv("SHOPIFY_STORE_DOMAIN", "").strip()
        if domain != EXPECTED_STORE:
            raise ValueError("Unexpected Shopify store. No updates started.")
        self.domain = domain

    def api(self, query, variables):
        from shopify_auth import get_access_token
        response = requests.post(
            f"https://{self.domain}/admin/api/2026-10/graphql.json",
            headers={"X-Shopify-Access-Token": get_access_token()},
            json={"query": query, "variables": variables},
            timeout=30, allow_redirects=False,
        )
        if response.status_code != 200:
            raise ValueError(f"Shopify HTTP {response.status_code}; check current prices before retrying.")
        result = response.json()
        if not isinstance(result, dict) or result.get("errors") or not isinstance(result.get("data"), dict):
            raise ValueError("Shopify returned a GraphQL error or missing confirmation.")
        return result["data"]

    def check_store(self):
        data = self.api("query ReviewCurrency { shop { currencyCode } }", {})
        if data.get("shop", {}).get("currencyCode") != "CAD":
            raise ValueError("Shopify currency is not CAD.")

    def read_variant(self, vid):
        return self.api(QUERY, {"id": vid}).get("productVariant")

    def read_product_variants(self, product_id):
        variants = []
        cursor = None
        seen = set()
        identity = None
        for _ in range(10):
            product = self.api(PRODUCT_QUERY, {"id": product_id, "after": cursor}).get("product")
            if not isinstance(product, dict):
                raise ValueError("Shopify product is missing.")
            current = {k: product[k] for k in ("id", "title", "status")}
            if identity is not None and current != identity:
                raise ValueError("Product identity changed during pagination.")
            identity = current
            connection = product["variants"]
            nodes = connection["nodes"]
            if not isinstance(nodes, list):
                raise ValueError("Invalid product variant page.")
            for variant in nodes:
                if variant["id"] in seen:
                    raise ValueError("Duplicate Shopify variant page.")
                seen.add(variant["id"])
            variants.extend(nodes)
            info = connection["pageInfo"]
            if info["hasNextPage"] is False:
                return dict(identity, variants=variants)
            if info["hasNextPage"] is not True or not nodes or not info["endCursor"] or info["endCursor"] == cursor:
                raise ValueError("Incomplete Shopify variant pagination.")
            cursor = info["endCursor"]
        raise ValueError("Product pagination limit reached; no update started.")

    def update_variants(self, product_id, proposals):
        payload = self.api(MUTATION, dict(productId=product_id, variants=[
            {"id": p["variant_id"], "price": p["proposed_price_cad"]} for p in proposals
        ])).get("productVariantsBulkUpdate")
        if not isinstance(payload, dict) or not isinstance(payload.get("userErrors"), list):
            raise ValueError("Shopify returned no complete mutation confirmation.")
        if payload["userErrors"]:
            raise UpdateRejected("Shopify rejected the product update: " + str(payload["userErrors"]))
        return payload.get("productVariants")
