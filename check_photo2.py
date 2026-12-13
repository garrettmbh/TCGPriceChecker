# version: 2026-12-11 | 5bfde8f5
import ebay, pprint
q = "Team Rocket's Crobat ex 127/098"
d = ebay.get_lowest_listings(q, "jp", None, {"product_id": 629068})
print(ebay.image_check_status())
nm = d["by_condition"]["Near Mint"]
print("NM winner:", nm["item_id"], nm["lowest_total"], nm["seller_country"])
for a in d["image_audit"]:
    print(a["condition"], a["verdict"], a["inliers"], a["listing"]["item_id"],
          a["listing"]["lowest_total"], a.get("reason"))