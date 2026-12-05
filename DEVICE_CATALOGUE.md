# Devices preview workflow

The Devices tab adds the 40 existing products from the supplied UPC sheet and Shopify export. It does not create products or change inventory.

1. Keep the existing automation schedule paused while budgets and device coverage are reviewed.
2. Open Devices and click **Refresh device catalogue from Shopify**. This makes read-only Shopify queries, not competitor requests. It matches the allowlist by handle plus barcode, obtains current IDs, prices and inventory, and checks active status and condition metadata. The new reader uses the 2026-10 `barcodes` connection.
3. Review HOLD reasons. Ten items had zero prices and three had zero inventory in the supplied export; those counts overlap. Nest Audio has a known Refurbished/new condition conflict and stays held until its target entry and Shopify details are reviewed. Products with no condition in the title must have matching current Google Shopping condition metadata (`mm-google-shopping.condition`); missing metadata stays held.
4. Select one to three ready devices. Explicitly acknowledge scraper-credit usage and click **Run selected device preview** once. This re-reads Shopify, then checks Amazon.ca through the existing Amazon provider override and BestBuy.ca through the existing Best Buy/default provider. It uses one product-name-and-condition search and at most one product page per store (four fetch calls per device, at most eight HTTP attempts with the current two-attempt fetcher). No automatic provider escalation is added.
5. Inspect the saved result and offer evidence. A proposal requires two verified same-condition offers and is CAD $3 below the lower price. A missing store or missing/ambiguous UPC, title/configuration, currency, price, seller or availability produces HOLD. Open Box is not inferred from Used Like New. Generic Refurbished is the broad declared category for these non-iPhone targets; it is not assigned an iPhone condition grade or grade ladder.

The new strict verifiers have been exercised with offline HTML fixtures, not live pages for these 40 devices. Amazon or Best Buy may omit an explicit primary UPC or CAD marker, or use different markup; those pages will stay held until evidence can be reviewed. Search uses the product name and condition to find candidates and still requires an exact UPC on the product page. Saved preview checks include the public search and candidate product URLs. Search considers only the first candidate to bound the pilot's cost and does not establish the lowest offer across every seller or search result. The proposal is the lower of the two verified primary offers checked.

Device previews are stored separately in `DATA_DIR/device_previews/`. They cannot be applied through the existing iPhone Review controls. There is no device Shopify writer, live-apply button or scheduler integration in this stage. Catalogue checks run on demand; there are no automatic scraper calls on page load or status refresh.

Existing iPhone catalogue sync, pricing rules, scheduler and application guard are unchanged. Both workflows share the existing run lock to prevent concurrent work. A separate background-process status file prevents duplicate device launches and records completion/failure. Restarted or interrupted jobs are not silently relaunched.

## Offline checks

Run `python3 test_device_preview.py` using the project's Python environment (Beautiful Soup and lxml are already listed in requirements). The tests use fake Shopify data and HTML only. They do not load credentials, call providers or write Shopify data.

The installer also verifies reviewed source hashes, checks syntax, runs the device tests in a temporary folder, backs up the original dashboard, and refuses to overwrite pre-existing new files. It does not edit Railway variables, settings, existing catalogue files, URL mappings or prices.

Evidence format compatibility: Amazon expanded primary detail tables and ASIN-bound buybox CAD/amount fields are recognized. Best Buy scalar and flat-list GTIN fields retain exact matching. Conflicting or missing UPC, condition, currency or offer evidence still holds the device; discovery and request budgets are unchanged. A US model with a different UPC is not substituted for a Canadian target.
