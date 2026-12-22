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
MAX_LOTS = int(os.getenv("MAX_LOTS", "120"))
MAX_PAGES = int(os.getenv("MAX_PAGES", "3"))
CW_SORT = os.getenv("CW_SORT", "").strip()
PAGE_DELAY_SEC = float(os.getenv("PAGE_DELAY_SEC", "2.5"))
HEADLESS = os.getenv("PLAYWRIGHT_HEADLESS", "true").lower() != "false"
SKIP_ENO = os.getenv("SKIP_ENO", "1").lower() in ("1", "true", "yes")


def build_catawiki_page_url(base_url: str, page_num: int, sort: str = "") -> str:
    sep = "&" if "?" in base_url else "?"
    url = f"{base_url}{sep}page={page_num}"
    if sort:
        url += f"&sort={sort}"
    return url


def parse_closing_hint_seconds(raw_text: str) -> int | None:
    """Converte un countdown testuale (es. '2h 15m', '1d 4h', '1g 3h', '45m') in secondi residui."""
    if not raw_text:
        return None

    text = raw_text.strip().lower()

    # Se è una data ISO (es. attributo datetime di <time>)
    if re.match(r"^\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}", text):
        try:
            iso = raw_text.strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            delta = int((dt - datetime.now(timezone.utc)).total_seconds())
            return max(0, delta)
        except Exception:
            pass

    total = 0
    matched = False

    m_days = re.search(r"(\d+)\s*(?:d|g|day|days|giorno|giorni)\b", text)
    if m_days:
        total += int(m_days.group(1)) * 86400
        matched = True

    m_hours = re.search(r"(\d+)\s*(?:h|hr|hrs|ora|ore)\b", text)
    if m_hours:
        total += int(m_hours.group(1)) * 3600
        matched = True

    m_mins = re.search(r"(\d+)\s*(?:m|min|mins|minuto|minuti)\b", text)
    if m_mins:
        total += int(m_mins.group(1)) * 60
        matched = True

    m_secs = re.search(r"(\d+)\s*(?:s|sec|secs|secondo|secondi)\b", text)
    if m_secs:
        total += int(m_secs.group(1))
        matched = True

    if matched:
        return total

    # Formato HH:MM:SS o MM:SS
    m_clock = re.search(r"\b(\d{1,2}):(\d{2})(?::(\d{2}))?\b", text)
    if m_clock:
        if m_clock.group(3) is not None:
            return int(m_clock.group(1)) * 3600 + int(m_clock.group(2)) * 60 + int(m_clock.group(3))
        return int(m_clock.group(1)) * 60 + int(m_clock.group(2))

    return None


async def fetch_catawiki_lots(
    url: str = CATAWIKI_URL,
    limit: int = MAX_LOTS,
    max_pages: int = MAX_PAGES,
) -> list[dict[str, Any]]:
    lots: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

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

        cookie_handled = False

        for page_num in range(1, max_pages + 1):
            page_url = build_catawiki_page_url(url, page_num, CW_SORT)
            resp = await page.goto(page_url, wait_until="networkidle", timeout=60000)
            status = resp.status if resp else None
            print(f"[CW] page={page_num} status={status} title={await page.title()!r}")

            if not cookie_handled:
                cookie_handled = True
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
                print(
                    f"[DEBUG] page={page_num} nessun a[href*='/l/'] trovato. "
                    f"Title={await page.title()!r} URL={page.url}"
                )

            # Scroll leggero per idratare le card lazy-loaded
            for _ in range(4):
                await page.mouse.wheel(0, 1400)
                await page.wait_for_timeout(900)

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

                        const timeEl = card.querySelector(
                            'time, [datetime], [data-testid*="countdown"], [data-testid*="closing"]'
                        );
                        let timeText = (timeEl?.getAttribute('datetime') || timeEl?.innerText || '').trim();

                        if (!timeText) {
                            const matchLine = lines.find(l =>
                                /\\b\\d+\\s*(d|g|h|m|min|ore|giorn|day)\\b/i.test(l) ||
                                /\\b\\d{1,2}:\\d{2}(:\\d{2})?\\b/.test(l)
                            );
                            timeText = matchLine || '';
                        }

                        out.push({
                            url: fullUrl,
                            title,
                            raw_text: text.slice(0, 700),
                            time_text: timeText,
                        });
                    }
                    return out;
                }"""
            )

            added_this_page = 0
            for idx, card in enumerate(raw_cards, start=1):
                url_str = card["url"]
                m_id = re.search(r"/l/(\d+)", url_str)
                lot_id = m_id.group(1) if m_id else f"cw_p{page_num}_{idx}"
                if lot_id in seen_ids:
                    continue
                seen_ids.add(lot_id)

                title = " ".join(card["title"].split())
                vintage = extract_vintage(title)
                bottle_ml = extract_bottle_ml(title)

                bid_matches = re.findall(
                    r"(?:€|EUR)\s*([0-9][0-9.,\s]*)|([0-9][0-9.,\s]*)\s*(?:€|EUR)",
                    card["raw_text"],
                )
                parsed_bids = [
                    val
                    for left, right in bid_matches
                    if (val := parse_price_eur(left or right)) is not None and 5.0 <= val <= 50000.0
                ]
                current_bid = parsed_bids[-1] if parsed_bids else None

                ends_raw = (card.get("time_text") or "").strip() or None
                ends_ts = parse_closing_hint_seconds(ends_raw or "")

                lots.append(
                    {
                        "id": lot_id,
                        "title": title,
                        "vintage": vintage,
                        "bottle_ml": bottle_ml,
                        "current_bid_eur": current_bid,
                        "ends_raw": ends_raw,
                        "ends_ts": ends_ts,
                        "url": url_str,
                    }
                )
                added_this_page += 1
                if len(lots) >= limit:
                    break

            print(
                f"[CW] page={page_num} raw={len(raw_cards)} "
                f"nuovi={added_this_page} totale={len(lots)}"
            )
            if added_this_page == 0 or len(lots) >= limit:
                break

            if page_num < max_pages:
                await page.wait_for_timeout(int(PAGE_DELAY_SEC * 1000))

        await browser.close()

    return lots


def evaluate_lots(
    lots: list[dict[str, Any]], db_path: Path
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    deals: list[dict[str, Any]] = []
    needs_review: list[dict[str, Any]] = []

    for lot in lots:
        title = lot["title"]
        vintage = lot["vintage"]
        bottle_ml = lot["bottle_ml"]
        current_bid = lot["current_bid_eur"]
        wine_key = make_wine_key(title, vintage, bottle_ml)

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

    write_json_atomic(DATA_JSON_PATH, payload)
    exported = export_catawiki_files(payload, EXPORT_JSON_PATH, EXPORT_CSV_PATH)
    print(
        f"[OK] Lotti={len(lots)} | deals={len(deals)} | needs_review={len(needs_review)} | "
        f"export={len(exported)} -> {EXPORT_CSV_PATH}, {EXPORT_JSON_PATH}"
    )


if __name__ == "__main__":
    asyncio.run(main())
