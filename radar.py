from __future__ import annotations
import asyncio
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from playwright.async_api import async_playwright

from export_utils import (
    export_catawiki_files,
    extract_bottle_ml,
    extract_vintage,
    init_sqlite_db,
    lookup_sqlite_price,
    make_wine_key,
    parse_price_eur,
    write_json_atomic,
)

CATAWIKI_URL = os.getenv(
    "CATAWIKI_URL",
    "https://www.catawiki.com/en/c/443-wine",
)
DB_PATH = Path(os.getenv("WINE_DB_PATH", "wine_prices.sqlite"))
DATA_JSON_PATH = Path(os.getenv("DATA_JSON_PATH", "data.json"))
EXPORT_JSON_PATH = Path(os.getenv("EXPORT_JSON_PATH", "catawiki_export.json"))
EXPORT_CSV_PATH = Path(os.getenv("EXPORT_CSV_PATH", "catawiki_export.csv"))

CATAWIKI_FEE_RATE = float(os.getenv("CATAWIKI_FEE_RATE", "0.09"))
MIN_MARGIN_PCT = float(os.getenv("MIN_MARGIN_PCT", "25.0"))
MAX_LOTS = int(os.getenv("MAX_LOTS", "60"))
HEADLESS = os.getenv("PLAYWRIGHT_HEADLESS", "true").lower() != "false"
SKIP_ENO = os.getenv("SKIP_ENO", "1").lower() in ("1", "true", "yes")


async def fetch_catawiki_lots(url: str = CATAWIKI_URL, limit: int = MAX_LOTS) -> list[dict[str, Any]]:
    lots: list[dict[str, Any]] = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=HEADLESS,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        context = await browser.new_context(
            locale="it-IT",
            viewport={"width": 1366, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/128.0.0.0 Safari/537.36"
            ),
        )
        page = await context.new_page()
        await page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )

        resp = await page.goto(url, wait_until="networkidle", timeout=60000)
        status = resp.status if resp else None
        print(f"[CW] status={status} title={await page.title()!r}")

        # Prova a chiudere eventuale banner cookie
        for label in ("Accept", "Accept all", "I agree", "Accetta", "Accetta tutto"):
            try:
                btn = page.get_by_role("button", name=label).first
                if await btn.is_visible(timeout=1500):
                    await btn.click()
                    await page.wait_for_timeout(1000)
                    break
            except Exception:
                pass

        try:
            await page.wait_for_selector('a[href*="/l/"]', timeout=15000)
        except Exception:
            print(f"[DEBUG] Nessun a[href*='/l/'] trovato. Title={await page.title()!r} URL={page.url}")

        # Scroll leggero per idratare le card lazy-loaded
        for _ in range(4):
            await page.mouse.wheel(0, 1400)
            await page.wait_for_timeout(1200)

        raw_cards = await page.evaluate(
            """() => {
                const anchors = Array.from(document.querySelectorAll('a[href*="/l/"]'));
                const seen = new Set();
                const out = [];
                for (const a of anchors) {
                    const href = a.getAttribute('href') || '';
                    if (!href.includes('/l/')) continue;
                    const fullUrl = href.startsWith('http') ? href : 'https://www.catawiki.com' + href;
                    if (seen.has(fullUrl)) continue;
                    seen.add(fullUrl);

                    const card = a.closest('article, li, [data-testid*="lot"], div') || a;
                    const text = (card.innerText || a.innerText || '').trim();
                    const lines = text.split('\\n').map(s => s.trim()).filter(Boolean);
                    const title = lines[0] || a.getAttribute('title') || '';
                    if (title.length < 4) continue;

                    out.push({
                        url: fullUrl,
                        title,
                        raw_text: text.slice(0, 600),
                    });
                }
                return out;
            }"""
        )
        print(f"[CW] link trovati={len(raw_cards)}")
        await browser.close()

    for idx, card in enumerate(raw_cards[:limit], start=1):
        url_str = card["url"]
        m_id = re.search(r"/l/(\d+)", url_str)
        lot_id = m_id.group(1) if m_id else f"cw_{idx}"

        title = " ".join(card["title"].split())
        vintage = extract_vintage(title)
        bottle_ml = extract_bottle_ml(title)

        bid_matches = re.findall(
            r"(?:€|EUR)\s*([0-9][0-9.,\s]*)|([0-9][0-9.,\s]*)\s*(?:€|EUR)",
            card["raw_text"],
        )
        parsed_bids = [
            val for left, right in bid_matches
            if (val := parse_price_eur(left or right)) is not None and 5.0 <= val <= 50000.0
        ]
        current_bid = parsed_bids[-1] if parsed_bids else None

        lots.append(
            {
                "id": lot_id,
                "title": title,
                "vintage": vintage,
                "bottle_ml": bottle_ml,
                "current_bid_eur": current_bid,
                "url": url_str,
            }
        )

    return lots


def evaluate_lots(lots: list[dict[str, Any]], db_path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    deals: list[dict[str, Any]] = []
    needs_review: list[dict[str, Any]] = []

    for lot in lots:
        title = lot["title"]
        vintage = lot["vintage"]
        bottle_ml = lot["bottle_ml"]
        current_bid = lot["current_bid_eur"]
        wine_key = make_wine_key(title, vintage, bottle_ml)

        # Anchor locale SQLite (opzionale: se non c'è, il lotto viene comunque salvato)
        anchor = lookup_sqlite_price(db_path, wine_key)
        market_price: float | None = None
        price_source = "none"
        confidence = "unmatched"

        if anchor is not None:
            market_price, price_source, _ = anchor
            confidence = "high" if vintage else "medium"

        max_bid_eur: float | None = None
        margin_pct: float | None = None
        bucket = "needs_review"

        if market_price is not None and market_price > 0:
            max_bid_eur = round(
                market_price / (1.0 + CATAWIKI_FEE_RATE) * (1.0 - MIN_MARGIN_PCT / 100.0),
                2,
            )
            if current_bid is not None and current_bid > 0:
                effective_cost = current_bid * (1.0 + CATAWIKI_FEE_RATE)
                margin_pct = round(((market_price - effective_cost) / market_price) * 100.0, 2)
                if confidence == "high" and margin_pct >= MIN_MARGIN_PCT:
                    bucket = "deals"

        enriched = {
            **lot,
            "wine_key": wine_key,
            "market_price_eur": market_price,
            "price_source": price_source,
            "confidence": confidence,
            "max_bid_eur": max_bid_eur,
            "margin_pct": margin_pct,
            "bucket": bucket,
        }

        if bucket == "deals":
            deals.append(enriched)
        else:
            needs_review.append(enriched)

    deals.sort(key=lambda x: x.get("margin_pct") or -999, reverse=True)
    return deals, needs_review


async def main() -> None:
    init_sqlite_db(DB_PATH)
    lots = await fetch_catawiki_lots()

    if SKIP_ENO:
        print("[ENO] Disattivato (SKIP_ENO=1): salvo direttamente i lotti Catawiki.")

    deals, needs_review = evaluate_lots(lots, DB_PATH)

    # Guard-rail: non sovrascrivere data.json se lo scraping fallisce del tutto
    if not lots and DATA_JSON_PATH.exists():
        print("[WARN] 0 lotti estratti da Catawiki: mantengo data.json esistente.")
        return

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": CATAWIKI_URL,
        "fee_rate": CATAWIKI_FEE_RATE,
        "min_margin_pct": MIN_MARGIN_PCT,
        "counts": {
            "total": len(lots),
            "deals": len(deals),
            "needs_review": len(needs_review),
        },
        "deals": deals,
        "needs_review": needs_review,
    }

    # Salvataggio garantito subito dopo la raccolta da Catawiki
    write_json_atomic(DATA_JSON_PATH, payload)
    exported = export_catawiki_files(payload, EXPORT_JSON_PATH, EXPORT_CSV_PATH)
    print(
        f"[OK] Lotti={len(lots)} | deals={len(deals)} | needs_review={len(needs_review)} | "
        f"export={len(exported)} -> {EXPORT_CSV_PATH}, {EXPORT_JSON_PATH}"
    )


if __name__ == "__main__":
    asyncio.run(main())
