# version: 2026-12-11 | b4c4adc4
"""
check_listing.py -- find out why one eBay listing isn't showing up as the
cheapest in the app's eBay tab.

Put this file next to ebay.py and tcg_scraper.py, then:

    export EBAY_CLIENT_ID='...'
    export EBAY_CLIENT_SECRET='...'
    python3 check_listing.py 187950848427
    python3 check_listing.py 187950848427 --printing "Reverse Holofoil"
    python3 check_listing.py 187950848427 --query "Suicune 14/64"   # also checks the search results

Options:
    --printing   exact TCGPlayer printing name (default: none)
    --language   en or jp (default: en)
    --query      the exact query shown on the eBay tab; if given, the script also
                 checks which Card Condition search (if any) returns the item
"""
import argparse
import sys

import ebay
import tcg_scraper


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("item_number", help="eBay item number (legacy id), e.g. 187950848427")
    ap.add_argument("--printing", default=None)
    ap.add_argument("--language", default="en")
    ap.add_argument("--query", default=None)
    args = ap.parse_args()

    if not ebay.is_configured():
        sys.exit("Set EBAY_CLIENT_ID and EBAY_CLIENT_SECRET first.")

    language = tcg_scraper.resolve_language(args.language)
    printing = args.printing

    # --- 1. the raw item, run through the same filters as _item_to_listing ----------
    item = ebay._api_get(ebay.ITEM_URL + "get_item_by_legacy_id",
                         {"legacy_item_id": args.item_number})
    title = item.get("title") or ""
    short_desc = item.get("shortDescription") or ""

    print("=== Raw item ===")
    print("title:            ", title)
    print("shortDescription: ", short_desc[:300])
    print("conditionId:      ", item.get("conditionId"), "(2750 = graded, dropped)")
    print("condition:        ", item.get("condition"))
    print("location:         ", item.get("itemLocation"))
    print("price:            ", item.get("price"))
    print("shippingOptions:  ", item.get("shippingOptions"))

    print("\n=== Filter checks ===")
    print("graded:                 ", str(item.get("conditionId")) == ebay.GRADED_CONDITION_ID)
    print("fan-made/proxy/custom:  ", bool(ebay.EXCLUDED_TITLE_PATTERN.search(title)))
    print("printing matches title: ", ebay._printing_matches_title(title, printing))
    pattern = tcg_scraper.foreign_language_pattern(language)
    hit = pattern.search(f"{title} {short_desc}")
    print("language regex hit:     ", hit.group(0) if hit else None,
          "(title + shortDescription)")
    hit_title = pattern.search(title)
    print("  ...in title only:     ", hit_title.group(0) if hit_title else None)

    listing = ebay._item_to_listing(item, language, printing)
    print("\n=== _item_to_listing result ===")
    if listing is None:
        print("None -> a filter above dropped it.")
    else:
        for k in ("lowest_total", "price", "shipping", "shipping_known", "seller_country"):
            print(f"{k}: {listing[k]}")
        if not listing["shipping_known"]:
            print("shipping_known is False: it would be priced at $0 shipping first, and only"
                  f" the cheapest {ebay.MAX_SHIPPING_LOOKUPS} per condition get a getItem lookup.")
            print("getItem shipping lookup:", ebay._item_shipping_usd(listing.get("item_id")))

    # --- 2. optionally: does the search return it, and under which condition? -------
    if args.query:
        print("\n=== Search check ===")
        base = {
            "q": args.query,
            "category_ids": ebay.CCG_CATEGORY_ID,
            "filter": f"buyingOptions:{{FIXED_PRICE|BEST_OFFER}},deliveryCountry:{ebay._delivery_country()}",
            "aspect_filter": f"categoryId:{ebay.CCG_CATEGORY_ID},{ebay._language_aspect(language)}",
            "sort": "price",
        }
        found = False
        for entry in ebay._card_condition_values(base):
            try:
                items = ebay._search_condition_value(base, entry, language)
            except ebay.EbayError as e:
                print(f"{entry['value']}: search failed ({e})")
                continue
            ids = [str(i.get("itemId", "")) for i in items]
            # Browse API item ids look like "v1|187950848427|0", so compare the middle part.
            pos = next((n for n, i in enumerate(ids) if args.item_number in i.split("|")), None)
            bucket = ebay.condition_bucket(entry["value"])
            print(f"{entry['value']!r} -> row '{bucket}': {len(items)} results"
                  + (f", item is #{pos + 1}" if pos is not None else ""))
            if pos is not None:
                found = True
                s = items[pos]
                print("   search-result price:   ", s.get("price"))
                print("   search-result shipping:", s.get("shippingOptions"))
                print("   _item_to_listing:      ", "dropped" if ebay._item_to_listing(s, language, printing) is None else "kept")
        if not found:
            print("Item was not in any Card Condition search (wrong query, filtered out by eBay's"
                  " Language/delivery filters, or beyond the top"
                  f" {ebay.PER_CONDITION_LIMIT} by price).")


if __name__ == "__main__":
    main()
