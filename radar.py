import json
import os
import re
from datetime import datetime, timezone
from urllib.parse import quote_plus
import httpx
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
}

CACHE_FILE = "cache_prezzi.json"
OUT_FILE = "data.json"
MIN_MARGIN_EUR = 15.0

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

def get_market_price(wine_name: str, cache: dict, client: httpx.Client):
    key = wine_name.strip().lower()
    if key in cache and cache[key].get("min_price") is not None:
        return cache[key]["min_price"]

    url = f"https://www.enosearcher.it/ricerca?q={quote_plus(wine_name)}"
    try:
        r = client.get(url, timeout=12.0)
        print(f"[ENO] {r.status_code} -> {wine_name[:40]}")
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
            cache[key] = {"min_price": min_p, "checked_at": datetime.now(timezone.utc).isoformat()}
            return min_p
    except Exception as e:
        print(f"[ENO ERR] {e}")
    return None

def fetch_catawiki_italian_wines(client: httpx.Client) -> list:
    url = "https://www.catawiki.com/it/c/465-vini-italiani"
    lots = []
    try:
        r = client.get(url, timeout=15.0)
        print(f"[CW] status={r.status_code} len={len(r.text)} final_url={r.url}")
        if r.status_code != 200:
            return []
        soup = BeautifulSoup(r.text, "html.parser")
        links = soup.select('a[href*="/it/l/"]')
        print(f"[CW] link trovati={len(links)}")
        for a in links:
            href = a["href"]
            full_url = href if href.startswith("http") else f"https://www.catawiki.com{href}"
            text = a.get_text(" ", strip=True)
            bid = parse_price(text)
            if bid and len(text) > 10:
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
    return lots

def main():
    cache = load_json(CACHE_FILE, {})
    deals = []
    raw_count = 0
    matched_count = 0

    with httpx.Client(headers=HEADERS, follow_redirects=True) as client:
        raw_lots = fetch_catawiki_italian_wines(client)
        raw_count = len(raw_lots)
        for lot in raw_lots[:25]:  # Limite prudente per non sforare i tempi del job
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
        "deals": deals
    })
    print(f"[SUMMARY] raw={raw_count} matched={matched_count} deals={len(deals)}")

if __name__ == "__main__":
    main()
