# version: 2026-12-11 | 8579975b
"""
check_photo.py -- score one eBay photo against a TCGPlayer card, to tune the photo check.

    python3 check_photo.py 629068 187423138523            # TCGPlayer product id + eBay item number
    python3 check_photo.py 629068 https://i.ebayimg.com/images/g/XXXX/s-l500.jpg   # or a photo URL

With an item number it needs EBAY_CLIENT_ID / EBAY_CLIENT_SECRET set (it asks eBay
for the listing's first photo). With a photo URL it needs nothing: on eBay,
right-click the first photo -> "Copy image address".
"""
import sys

import ebay

if ebay.cv2 is None:
    sys.exit("OpenCV isn't installed here: pip install opencv-python-headless numpy")
if len(sys.argv) != 3:
    sys.exit(__doc__)

product_id, target = int(sys.argv[1]), sys.argv[2].strip()
if target.startswith("http"):
    url = target
else:
    item = ebay._api_get(ebay.ITEM_URL + "get_item_by_legacy_id", {"legacy_item_id": target})
    url = (item.get("image") or {}).get("imageUrl")
    print("item:", item.get("title"))
    if not url:
        sys.exit("eBay returned no image for that item")
print("photo:", url)

ref = ebay._reference_features(product_id)
print("artwork keypoints in the TCGPlayer scan:", 0 if ref[0] is None else len(ref[0]))
for u in ebay._large_image_urls(url):
    try:
        img = ebay._fetch_gray(u, 900)
    except Exception as e:
        print(f"could not fetch {u}: {e}")
        continue
    inliers = ebay._count_inliers(ref, img)
    print(f"{u}\n  size {img.shape[1]}x{img.shape[0]}  matches: {inliers}")
    verdict = ("unknown (kept: photo too small or too little detail)" if inliers is None else
               "DIFFERENT card (would be excluded)" if inliers <= ebay.IMAGE_MISMATCH_MAX else "kept")
    print(f"  threshold {ebay.IMAGE_MISMATCH_MAX} -> {verdict}")
    break
