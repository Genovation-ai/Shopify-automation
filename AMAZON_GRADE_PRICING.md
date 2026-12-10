# Amazon iPhone grade pricing

Only the existing iPhone workflow changes. The separate Devices workflow is paused and is not migrated.

- Match exact model, storage, colour, unlocked status, condition, seller, CAD item price and stock evidence. Preserve the iPhone 14 physical nano-SIM plus eSIM evidence rule.
- Shopify Excellent -> Amazon Refurbished - Excellent. Shopify Good -> Refurbished - Good. Shopify Fair -> Refurbished - Acceptable. Generic Used offers are excluded.
- Check Excellent first. Without a current-run verified exact-colour Excellent offer, keep the entire group unchanged (HOLD) and skip lower-grade searches.
- Excellent = verified offer minus the configured undercut.
- Good = verified Good offer minus undercut, capped at two configured grade steps below Excellent. Missing/unverified Good uses that two-step amount.
- Very Good = midpoint of Excellent and uncapped verified Good, capped at one grade step below Excellent. If Good is missing or capped, use one step below Excellent.
- Fair = verified Acceptable offer minus undercut, capped below Good. Missing/unverified Acceptable starts at three successive grade steps below Excellent, then respects the Good cap.
- Round each step to cents using decimal ROUND_HALF_UP. Thus with a low verified Good price, the final Fair fallback can be below the three-step Excellent amount.

Reports distinguish verified direct offers, capped verified offers, calculated fallbacks, calculated Very Good, already-correct prices and HOLD/price unchanged. A fallback has verified_count=0 for that target; it never masquerades as a verified lower-grade offer. The report reason records why the lower offer failed.

Preview and Apply independently use the same deterministic calculator and require all existing sibling grades. Guarded Apply retains identity, store/CAD, approval, pin, freshness, settings, exact amount/provenance, current-price and grade-gap checks. Product updates remain atomic with independent readback. A timeout/unconfirmed write must be inspected before another attempt. The legacy single-Amazon demo is disabled for new-policy previews.

Deployment procedure:
1. Install and run the offline tests; commit only the listed changed/new files.
2. Keep the daily schedule paused and deploy.
3. Click Sync Shopify Catalogue to regenerate source assignments. Earlier previews require a fresh run under the new policy.
4. Preview one exact model/storage/colour group. Verify Excellent, direct lower offers and fallback labels. Preview does not change prices.
5. Review the whole group before any live application. Expand scope only after the controlled pilot.

No existing mappings, provider keys/variables, schedule settings, pricing configuration, inventory or live prices are changed by installation. Existing verified Amazon URLs are candidates that must be fetched and checked again; they are not cached prices. The iPhone runner imports/calls no Best Buy scraper. Scrapfly can remain configured for other workflows; it is not needed by the new iPhone runner when Amazon is routed to Scrape.do.

Verification: 33 guarded workflow scenarios, 12 HTML parser tests and one catalogue-routing integration check. A previously saved real Amazon Excellent HTML response also replays successfully. Current live Good/Acceptable availability and provider coverage remain to be established in a controlled pilot; no claim of full catalogue coverage or one-request-per-group pricing is made.
