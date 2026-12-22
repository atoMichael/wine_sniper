from __future__ import annotations
import csv
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

EXPORT_FIELDS = [
    "id",
    "title",
    "vintage",
    "bottle_ml",
    "current_bid_eur",
    "market_price_eur",
    "price_source",
    "confidence",
    "max_bid_eur",
    "margin_pct",
    "bucket",
    "url",
]


def norm_text(value: str | None) -> str:
    text = (value or "").lower()
    text = re.sub(r"[^a-z0-9àèéìòù\s]", " ", text)
    return " ".join(text.split())


def extract_vintage(title: str) -> str:
    matches = re.findall(r"\b(19[5-9]\d|20[0-2]\d)\b", title or "")
    return matches[-1] if matches else ""


def extract_bottle_ml(title: str) -> int:
    t = (title or "").lower()
    if re.search(r"\b(jeroboam|3\s*l|3000\s*ml)\b", t):
        return 3000
    if re.search(r"\b(magnum|1\.5\s*l|1,5\s*l|1500\s*ml)\b", t):
        return 1500
    if re.search(r"\b(half|mezza|0\.375\s*l|375\s*ml)\b", t):
        return 375
    m = re.search(r"\b(\d{3,4})\s*ml\b", t)
    if m:
        return int(m.group(1))
    return 750


def parse_price_eur(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return round(val, 2) if val > 0 else None

    s = str(raw).strip().replace("€", "").replace("EUR", "").replace("\u00a0", " ")
    m = re.search(r"(\d[\d\s.,]*)", s)
    if not m:
        return None

    token = m.group(1).replace(" ", "")
    if "," in token and "." in token:
        if token.rfind(",") > token.rfind("."):
            token = token.replace(".", "").replace(",", ".")
        else:
            token = token.replace(",", "")
    elif "," in token:
        parts = token.split(",")
        token = "".join(parts[:-1]) + "." + parts[-1] if len(parts[-1]) <= 2 else token.replace(",", "")

    try:
        val = float(token)
        return round(val, 2) if val > 0 else None
    except ValueError:
        return None


def make_wine_key(title: str, vintage: str = "", bottle_ml: int = 750) -> str:
    cleaned = re.sub(r"\b(19[5-9]\d|20[0-2]\d)\b", " ", title or "")
    cleaned = re.sub(r"\b(magnum|jeroboam|bottle|bottiglie|lotto|cassa|owc|box|ml|cl|l)\b", " ", cleaned.lower())
    return f"{norm_text(cleaned)}|{vintage.strip()}|{int(bottle_ml)}"


def init_sqlite_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS prices (
                key TEXT PRIMARY KEY,
                wine_name TEXT NOT NULL,
                vintage TEXT NOT NULL DEFAULT '',
                bottle_ml INTEGER NOT NULL DEFAULT 750,
                market_price_eur REAL NOT NULL,
                source TEXT NOT NULL DEFAULT 'sqlite_anchor',
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


def lookup_sqlite_price(db_path: Path, key: str) -> tuple[float, str, str] | None:
    if not db_path.exists():
        return None
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT market_price_eur, source, updated_at FROM prices WHERE key = ?",
            (key,),
        ).fetchone()
    if not row:
        return None
    return float(row[0]), str(row[1]), str(row[2])


def upsert_sqlite_price(
    db_path: Path,
    key: str,
    wine_name: str,
    vintage: str,
    bottle_ml: int,
    market_price_eur: float,
    source: str = "manual_verified",
) -> None:
    init_sqlite_db(db_path)
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO prices (key, wine_name, vintage, bottle_ml, market_price_eur, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                market_price_eur = excluded.market_price_eur,
                source = excluded.source,
                updated_at = excluded.updated_at
            """,
            (key, wine_name, vintage, int(bottle_ml), float(market_price_eur), source, now),
        )
        conn.commit()


def flatten_lots(payload: dict[str, Any]) -> list[dict[str, Any]]:
    combined: list[dict[str, Any]] = []
    for bucket in ("deals", "needs_review", "watchlist", "lots"):
        items = payload.get(bucket)
        if isinstance(items, list):
            for item in items:
                row = dict(item)
                row.setdefault("bucket", bucket)
                combined.append(row)

    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in combined:
        key = str(row.get("id") or row.get("url") or row.get("title") or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        deduped.append({field: row.get(field, "" if field != "bottle_ml" else 750) for field in EXPORT_FIELDS})
    return deduped


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(path)


def export_catawiki_files(payload: dict[str, Any], out_json: Path, out_csv: Path) -> list[dict[str, Any]]:
    rows = flatten_lots(payload)
    write_json_atomic(out_json, rows)

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    tmp_csv = out_csv.with_suffix(".csv.tmp")
    with tmp_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=EXPORT_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    tmp_csv.replace(out_csv)
    return rows
