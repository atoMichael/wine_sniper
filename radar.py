import json
import os
import re
from datetime import datetime, timezone
from urllib.parse import quote_plus
import httpx
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
}

CACHE_FILE = "cache_prezzi.json"
OUT_FILE = "data.json"
MIN_MARGIN_EUR = 15.0
CATAWIKI_URL = "https://www.catawiki.com/it/c/443-vini"


def load_json(path, default):
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def parse_price(text: str):
    if not text:
        return None
    cleaned = text.replace(".", "").replace(",", ".")
    m = re.search(r"(\d+(?:\.\d{1,2})?)", cleaned)
    return float(m.group(1)) if m else None


def clean_wine_query(title: str) -> str:
    q = title
    q = re.sub(r"(?i)spedizione gratuita", "", q)
    q = re.sub(r"(?i)\b\d+\s*x\b", "", q)
    q = re.sub(r"(?i)\b\d+\s*(?:bottigli[ae]|magnum|cl|ml|l)\b", "", q)
    q = re.sub(r"\(.*?\)", "", q)
    q = q.replace("-", " ").replace(",", " ")
    q = " ".join(q.split())
    return " ".join(q.split()[:5])


def get_market_price(wine_name: str, cache: dict, client: httpx.Client):
    query = clean_wine_query(wine_name)
    key = query.strip().lower()
    if not key:
        return None

    if key in cache and cache[key].get("min_price") is not None:
        return cache[key]["min_price"]

    url = f"https://www.enosearcher.it/catalogue/search/?search={quote_plus(query)}"
    try:
        r = client.get(url, timeout=12.0)
        print(f"[ENO] {r.status_code} -> {query}")
        if r.status_code != 200:
            return None
        soup = BeautifulSoup(r.text, "html.parser")
        prices = []
        for m in re.findall(r"(\d{1,4}[.,]\d{2})\s*€", soup.get_text(" ")):
            val = parse_price(m)
            if val and 15.0 <= val <= 15000.0:
                prices.append(val)
        if prices:
            min_p = min(prices)
            cache[key] = {
                "min_price": min_p,
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }
            return min_p
    except Exception as e:
        print(f"[ENO ERR] {e}")
    return None


def fetch_catawiki_wines_playwright() -> list:
    lots = []
    seen_urls = set()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(locale="it-IT")
        page = context.new_page()
        try:
            resp = page.goto(CATAWIKI_URL, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(4000)
            status = resp.status if resp else None
            print(f"[CW] status={status} title={page.title()!r}")
            if status != 200:
                return []

            anchors = page.locator('a[href*="/it/l/"]')
            count = anchors.count()
            print(f"[CW] link trovati={count}")

            for i in range(count):
                a = anchors.nth(i)
                href = a.get_attribute("href") or ""
                if not href:
                    continue
                full_url = href if href.startswith("http") else f"https://www.catawiki.com{href}"
                if full_url in seen_urls:
                    continue

                text = " ".join((a.inner_text() or "").split())
                bid = parse_price(text)
                if bid and len(text) > 10:
                    seen_urls.add(full_url)
                    title = re.sub(r"€\s*\d+.*", "", text).strip()[:80]
                    lots.append({
                        "title": title,
                        "current_bid": bid,
                        "shipping": 18.0,
                        "bottles": 1,
                        "url": full_url,
                    })
        except Exception as e:
            print(f"[CW ERR] {e}")
        finally:
            browser.close()

    return lots


def main():
    cache = load_json(CACHE_FILE, {})
    existing_out = load_json(OUT_FILE, {"updated_at": "", "count": 0, "deals": []})
    deals = []
    matched_count = 0

    raw_lots = fetch_catawiki_wines_playwright()
    raw_count = len(raw_lots)

    if raw_count == 0:
        print("[GUARD] raw_count=0: mantengo data.json invariato.")
        return

    with httpx.Client(headers=HEADERS, follow_redirects=True) as client:
        for lot in raw_lots[:25]:
            market_price = get_market_price(lot["title"], cache, client)
            if not market_price:
                continue
            matched_count += 1

            total_cw = (lot["current_bid"] * 1.09) + lot["shipping"]
            market_total = market_price * lot["bottles"]
            margin_eur = round(market_total - total_cw, 2)
            margin_pct = round((margin_eur / market_total) * 100, 1) if market_total > 0 else 0

            if margin_eur >= MIN_MARGIN_EUR:
                deals.append({
                    **lot,
                    "enosearcher_min": market_price,
                    "total_catawiki": round(total_cw, 2),
                    "margin_eur": margin_eur,
                    "margin_pct": margin_pct,
                    "max_bid": round(max(0, (market_total - lot["shipping"]) / 1.09), 2),
                })

    deals.sort(key=lambda x: x["margin_eur"], reverse=True)
    save_json(CACHE_FILE, cache)
    save_json(OUT_FILE, {
        "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "count": len(deals),
        "raw_count": raw_count,
        "matched_count": matched_count,
        "deals": deals if deals else existing_out.get("deals", []),
    })
    print(f"[SUMMARY] raw={raw_count} matched={matched_count} deals={len(deals)}")


if __name__ == "__main__":
    main()
