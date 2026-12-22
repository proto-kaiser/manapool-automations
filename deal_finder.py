"""
ManaPool Deal Finder
--------------------
Runs on a schedule. Scans ManaPool's public singles price export for cards
whose cheapest listing is significantly below market value, confirms each one
against recent ManaPool sales, and reports new deals in the container logs and
(optionally) a Discord channel. Uses only public endpoints — no API key needed.

Optionally watches a buy list (BUY_LIST_FILE) for cards listed far enough below
market. By default each match is posted to Discord to check out by card; with
DEAL_AUTOBUY=true it is bought automatically with ManaPool store credit.

Environment variables (set in Portainer):
  DEAL_CHECK_INTERVAL    — seconds between checks (default: 900). The export
                           refreshes about every 30 minutes; unchanged exports
                           are skipped via ETag.
  DEAL_MIN_DISCOUNT_PCT  — minimum % below market price (and below the median
                           recent sale) to count as a deal (default: 30)
  DEAL_MIN_MARKET_PRICE  — ignore cards whose market price is under this many
                           dollars (default: 5)
  DEAL_CONDITION         — NM (Near Mint only) or LP (Lightly Played or
                           better) (default: NM)
  DEAL_INCLUDE_FOILS     — also check foil and etched foil prices (default: true)
  DEAL_MIN_RECENT_SALES  — recent sales needed to confirm a deal; cards with
                           fewer are skipped. 0 disables the check (default: 3)
  DEAL_SALES_WINDOW_DAYS — only count sales from the last N days (default: 90)
  DEAL_CHECK_LATEST_SALE — warn in the alert when a deal isn't the minimum
                           discount below the latest day's sales, as its price
                           may be falling (buy list matches are skipped
                           instead). Works even with DEAL_MIN_RECENT_SALES=0
                           (default: true)
  DEAL_MAX_ALERTS        — maximum new deals to report per check; the rest are
                           reported on the next check. 0 for no limit
                           (default: 50)
  DEAL_REALERT_DROP_PCT  — a card already alerted is only alerted again once its
                           price drops at least this % below the last alerted
                           price, so sellers undercutting each other by a cent
                           don't re-alert (default: 15)
  DEAL_CHECK_TCGPLAYER   — cross-reference against TCGPlayer prices via Scryfall
                           to validate deals (default: true). Set to false to skip.
                           Etched foils are always priced against TCGPlayer, since
                           ManaPool has no etched foil market price.
  DISCORD_WEBHOOK_URL    — Discord webhook to post new deals to (optional)

Buy list (all optional; see README for the file format):
  BUY_LIST_FILE          — JSON buy list (default: /data/buy_list.json). Re-read
                           every check, so edits apply without a restart.
  DEAL_AUTOBUY           — true to buy matches with store credit (the only
                           payment method the API allows); otherwise they are
                           posted, with an estimated total, for you to check
                           out by card (default: false)
  DISCORD_BUY_MENTION    — who to ping for buy list matches: a Discord user ID,
                           or e.g. @here or <@&role id> (optional)
  DEAL_AUTOBUY_MAX_ORDER — (DEAL_AUTOBUY only) most dollars one order may cost, tax included.
                           0 for no limit (default: 25)
  DEAL_AUTOBUY_MAX_DAILY — (DEAL_AUTOBUY only) most dollars to spend in any 24 hours. 0 for no
                           limit (default: 100)
  DEAL_BUY_MAX_LOOKUPS   — most buy list matches to price per check; the
                           optimizer is rate limited, so the rest wait for the
                           next check (default: 5)
  MANAPOOL_EMAIL         — your ManaPool email (needed to buy or estimate)
  MANAPOOL_API_KEY       — your ManaPool API access token
  BUYER_NAME, BUYER_ADDRESS_LINE1, BUYER_ADDRESS_LINE2 (optional), BUYER_CITY,
  BUYER_STATE, BUYER_POSTAL_CODE, BUYER_COUNTRY (US or CA, default US)
                         — shipping and billing address (DEAL_AUTOBUY only)
"""

# pylint: disable=duplicate-code,too-many-lines

import csv
import io
import json
import os
import statistics
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

# ─── CONFIGURATION ────────────────────────────────────────────────────────────

def env_flag(name: str, default: str) -> bool:
    """Read a true/false environment variable."""
    return (os.environ.get(name) or default).strip().lower() in ("1", "true", "yes", "on")


def env_cents(name: str, default: str) -> int:
    """Read a dollar amount environment variable, in cents."""
    return round(float(os.environ.get(name) or default) * 100)


CHECK_INTERVAL = int(os.environ.get("DEAL_CHECK_INTERVAL") or "900")
MIN_DISCOUNT_PCT = float(os.environ.get("DEAL_MIN_DISCOUNT_PCT") or "30")
MIN_MARKET_CENTS = env_cents("DEAL_MIN_MARKET_PRICE", "5")
CONDITION = (os.environ.get("DEAL_CONDITION") or "NM").strip().upper()
INCLUDE_FOILS = env_flag("DEAL_INCLUDE_FOILS", "true")
MIN_RECENT_SALES = int(os.environ.get("DEAL_MIN_RECENT_SALES") or "3")
SALES_WINDOW_DAYS = int(os.environ.get("DEAL_SALES_WINDOW_DAYS") or "90")
CHECK_LATEST_SALE = env_flag("DEAL_CHECK_LATEST_SALE", "true")
MAX_ALERTS = int(os.environ.get("DEAL_MAX_ALERTS") or "50")
REALERT_DROP_PCT = float(os.environ.get("DEAL_REALERT_DROP_PCT") or "15")
CHECK_TCGPLAYER = env_flag("DEAL_CHECK_TCGPLAYER", "true")
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
DISCORD_BUY_MENTION = os.environ.get("DISCORD_BUY_MENTION", "").strip()

BUY_LIST_FILE = os.environ.get("BUY_LIST_FILE") or "/data/buy_list.json"
AUTOBUY = env_flag("DEAL_AUTOBUY", "false")
AUTOBUY_MAX_ORDER_CENTS = env_cents("DEAL_AUTOBUY_MAX_ORDER", "25")
AUTOBUY_MAX_DAILY_CENTS = env_cents("DEAL_AUTOBUY_MAX_DAILY", "100")
BUY_MAX_LOOKUPS = int(os.environ.get("DEAL_BUY_MAX_LOOKUPS") or "5")
API_EMAIL = os.environ.get("MANAPOOL_EMAIL", "").strip()
API_KEY = os.environ.get("MANAPOOL_API_KEY", "").strip()
SHIPPING_ADDRESS = {
    "name": os.environ.get("BUYER_NAME", "").strip(),
    "line1": os.environ.get("BUYER_ADDRESS_LINE1", "").strip(),
    "line2": os.environ.get("BUYER_ADDRESS_LINE2", "").strip() or None,
    "city": os.environ.get("BUYER_CITY", "").strip(),
    "state": os.environ.get("BUYER_STATE", "").strip().upper(),
    "postal_code": os.environ.get("BUYER_POSTAL_CODE", "").strip(),
    "country": (os.environ.get("BUYER_COUNTRY") or "US").strip().upper(),
}

API_BASE = "https://manapool.com/api/v1"
SCRYFALL_BASE = "https://api.scryfall.com"
HTTP_HEADERS = {"User-Agent": "manapool-automations-deal-finder/1.0"}
STATE_FILE = "/data/deal_alerts.json"  # persisted via Docker volume
BUY_STATE_FILE = "/data/buy_list_state.json"  # buy attempts and purchases made
STATE_TTL_SECONDS = 7 * 24 * 3600  # forget alerted deals not seen for a week
PRODUCT_LOOKUP_BATCH = 100  # max IDs per /products/singles request
SCRYFALL_BATCH = 75  # max cards per Scryfall /cards/collection request
SCRYFALL_REQUEST_GAP = 0.5  # seconds between Scryfall requests (it asks for a gap)
DISCORD_MAX_EMBEDS = 10  # max embeds per Discord message

# Export price column, sale conditions that count, and display label per condition.
CONDITION_RULES = {
    "NM": ("price_cents_nm", {"NM"}, "NM"),
    "LP": ("price_cents_lp_plus", {"NM", "LP"}, "LP+"),
}
if CONDITION not in CONDITION_RULES:
    raise SystemExit(f"DEAL_CONDITION must be NM or LP (got {CONDITION!r})")
CONDITION_LABEL = CONDITION_RULES[CONDITION][2]
BUY_DEFAULT_CONDITION = "LP"  # buy list cards accept Lightly Played or better

# Finishes a buy list entry's "finish" setting accepts.
BUY_FINISHES = {"any": {"NF", "FO", "EF"}, "nonfoil": {"NF"}, "foil": {"FO", "EF"}}

# (finish_id, export price column suffix, export market price column)
FINISHES = [("NF", "", "price_market")]
if INCLUDE_FOILS:
    FINISHES.append(("FO", "_foil", "price_market_foil"))

# Scryfall price (TCGPlayer market) per finish: non-foil, foil, etched foil.
SCRYFALL_PRICE_KEYS = {"NF": "usd", "FO": "usd_foil", "EF": "usd_etched"}

# Display names for special foil promo types that aren't simply "<name>foil".
SPECIAL_FOIL_NAMES = {
    "chocobotrackfoil": "Chocobo Track Foil",
    "doublerainbow": "Double Rainbow Foil",
    "firstplacefoil": "First Place Foil",
    "gilded": "Gilded Foil",
    "invisibleink": "Invisible Ink Foil",
    "neonink": "Neon Ink Foil",
    "oilslick": "Oil Slick Foil",
    "stepandcompleat": "Step-and-Compleat Foil",
    "textured": "Textured Foil",
}

# ─── HELPERS ──────────────────────────────────────────────────────────────────


def log(msg: str):
    """Print a timestamped log message."""
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def dollars(cents: float) -> str:
    """Format a cent amount as dollars, e.g. 1384 -> $13.84."""
    return f"${cents / 100:,.2f}"


def to_cents(value) -> int | None:
    """Parse a price cell from the CSV export into cents (None when blank)."""
    try:
        return round(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def discount_pct(price: float, reference: float) -> float:
    """Return how far price sits below a reference price, as a percentage."""
    return (1 - price / reference) * 100


def deal_key(deal: dict) -> str:
    """Identify a deal by card, finish and price (used for buy attempts)."""
    return f"{deal['card_id']}:{deal['finish_id']}:{deal['price_cents']}"


def alert_key(deal: dict) -> str:
    """Identify a deal for alerting by card, finish and condition, ignoring price."""
    return f"{deal['card_id']}:{deal['finish_id']}:{deal['condition']}"


def should_realert(deal: dict, alerted: dict) -> bool:
    """True when the price has dropped far enough below the last alerted price."""
    return discount_pct(deal["price_cents"], alerted["price"]) >= REALERT_DROP_PCT


def finish_label(deal: dict) -> str:
    """Return the deal's finish for display, e.g. 'Foil', 'Etched Foil' or 'Surge Foil'."""
    if deal["finish_id"] != "FO":
        return {"NF": "", "EF": "Etched Foil"}[deal["finish_id"]]
    for promo in deal["promo_types"].split():
        if promo in SPECIAL_FOIL_NAMES:
            return SPECIAL_FOIL_NAMES[promo]
        if promo.endswith("foil"):
            return f"{promo.removesuffix('foil').title()} Foil"
    return "Foil"


def card_label(deal: dict) -> str:
    """Return e.g. 'Sol Ring [CMM #410] NM Foil'."""
    condition = CONDITION_RULES[deal["condition"]][2]
    label = f"{deal['name']} [{deal['set_code']} #{deal['number']}] {condition}"
    finish = finish_label(deal)
    return f"{label} {finish}" if finish else label


def write_json(path: str, data, indent: int | None = None):
    """Write JSON to a temporary file, then swap it into place.

    The swap is atomic, so a crash or restart mid-write leaves the previous
    file intact instead of a half-written one that would be ignored as
    unreadable (losing alerted deals or, worse, the purchases the daily
    spending limit counts).
    """
    target = Path(path)
    tmp = target.with_name(target.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=indent)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)


def load_state() -> dict:
    """Load {alert key: {"seen": epoch seconds, "price": cents}} for alerted deals.

    "price" is the price last alerted. Older files keyed by card:finish:price
    are converted, keeping the lowest price alerted per card and finish.
    """
    path = Path(STATE_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        log(f"⚠ Ignoring unreadable {STATE_FILE}: {e}")
        return {}
    state = {}
    for key, value in raw.items():
        if isinstance(value, dict):
            state[key] = value
            continue
        card_id, finish_id, price = key.rsplit(":", 2)
        new_key = f"{card_id}:{finish_id}:{CONDITION}"
        old = state.get(new_key)
        if not old or int(price) < old["price"]:
            state[new_key] = {"seen": max(value, old["seen"] if old else 0), "price": int(price)}
    return state


def save_state(state: dict):
    """Persist alerted deals, forgetting any not seen within the TTL."""
    cutoff = time.time() - STATE_TTL_SECONDS
    for key in [k for k, alerted in state.items() if alerted["seen"] < cutoff]:
        del state[key]
    write_json(STATE_FILE, state)


# ─── DEAL DETECTION ───────────────────────────────────────────────────────────


def below_market(row: dict, buy_list: dict) -> list:
    """Return a candidate deal for each finish priced far enough below market.

    Cards on the buy list use their entry's condition, ignore the minimum
    market price, and only need to be below the lower of the two discounts.
    """
    deals = []
    for finish_id, suffix, market_column in FINISHES:
        entry = buy_entry_for(row.get("name", ""), finish_id, buy_list)
        condition = entry["condition"] if entry else CONDITION
        price_column = CONDITION_RULES[condition][0]
        price = to_cents(row.get(price_column + suffix))
        market = to_cents(row.get(market_column))
        if not price or not market:
            continue
        # The export's foil prices include etched foils, but there is no etched
        # market price, so the cheapest foil being etched must be priced separately.
        etched = finish_id == "FO" and price == to_cents(
            row.get(price_column + "_etched")
        )
        if not entry and market < MIN_MARKET_CENTS:
            continue
        min_pct = (
            min(MIN_DISCOUNT_PCT, entry["min_discount_pct"]) if entry else MIN_DISCOUNT_PCT
        )
        if discount_pct(price, market) >= min_pct:
            deals.append(
                {
                    "card_id": row.get("card_id", ""),
                    "name": row.get("name", "?"),
                    "set_code": row.get("set_code", ""),
                    "number": row.get("number", ""),
                    "scryfall_id": row.get("scryfall_id", ""),
                    "tcgplayer_product_id": row.get("tcgplayer_product_id", ""),
                    "promo_types": row.get("promo_types", ""),
                    "url": row.get("url", ""),
                    "finish_id": "EF" if etched else finish_id,
                    "price_cents": price,
                    "market_cents": market,
                    "condition": condition,
                    "min_pct": min_pct,
                    "buy_entry": entry,
                }
            )
    return deals


def scan_export(etag: str | None, buy_list: dict) -> tuple[list | None, str | None]:
    """Stream the public singles price export and return below-market candidates.

    Returns (None, etag) when the export hasn't changed since the last scan.
    """
    headers = {**HTTP_HEADERS, "Accept": "text/csv"}
    if etag:
        headers["If-None-Match"] = etag
    with requests.get(
        f"{API_BASE}/prices/singles", headers=headers, stream=True, timeout=60
    ) as resp:
        if resp.status_code == 304:
            return None, etag
        resp.raise_for_status()
        # Parse the ~70 MB export as it streams instead of holding it in memory.
        # urllib3 must not auto-close the stream for TextIOWrapper to read it.
        resp.raw.decode_content = True
        resp.raw.auto_close = False
        rows = csv.DictReader(
            io.TextIOWrapper(resp.raw, encoding="utf-8-sig", newline="")  # type: ignore[arg-type]
        )
        candidates, total = [], 0
        for row in rows:
            total += 1
            candidates.extend(below_market(row, buy_list))
        log(
            f"  Scanned {total:,} cards "
            f"(prices as of {resp.headers.get('X-Data-As-Of', 'unknown')})"
        )
        log(
            f"  {len(candidates)} listing(s) at least {MIN_DISCOUNT_PCT:g}% below market"
        )
        return candidates, resp.headers.get("ETag")


def fetch_products(card_ids: list) -> dict:
    """Look up English variants and recent sales for each card, keyed by card ID."""
    products = {}
    for start in range(0, len(card_ids), PRODUCT_LOOKUP_BATCH):
        resp = requests.get(
            f"{API_BASE}/products/singles",
            headers=HTTP_HEADERS,
            params={"mtgjson_uuids": card_ids[start : start + PRODUCT_LOOKUP_BATCH]},
            timeout=60,
        )
        resp.raise_for_status()
        for product in resp.json().get("data", []):
            products[product.get("card_id")] = product
    return products


def recent_sales(product: dict, deal: dict, since: str) -> list:
    """Return (YYYY-MM-DD, price) for each sale of the deal's finish and condition(s)
    since a YYYY-MM-DD date."""
    conditions = CONDITION_RULES[deal["condition"]][1]
    return [
        (sale.get("created_at", "")[:10], sale["price"])
        for variant in product.get("variants", [])
        if variant.get("finish_id") == deal["finish_id"]
        and variant.get("condition_id") in conditions
        for sale in variant.get("recent_sales", [])
        if sale.get("price") and sale.get("created_at", "")[:10] >= since
    ]


def latest_sale(sales: list) -> tuple[str, float]:
    """Return the latest day with sales and the median price sold that day.

    Sales only carry a date, so the order of one day's sales is unknown.
    """
    day = max(sold_on for sold_on, _ in sales)
    return day, statistics.median(price for sold_on, price in sales if sold_on == day)


def confirm_with_sales(candidates: list) -> list:
    """Keep candidates that are also far enough below their recent sales.

    With DEAL_MIN_RECENT_SALES, a deal needs that many sales in the window and
    must be far enough below their median: this filters out cards whose market
    price is stale.

    With DEAL_CHECK_LATEST_SALE, a deal that isn't far enough below the latest
    day's sales is marked price_falling: a median lags behind a falling price,
    while the latest sale shows it straight away. Those are still alerted, with
    a warning, since a copy of a mistakenly priced listing selling looks the
    same; buy list matches are skipped instead, as they may be bought unchecked.
    """
    since = (datetime.now(timezone.utc) - timedelta(days=SALES_WINDOW_DAYS)).strftime(
        "%Y-%m-%d"
    )
    products = fetch_products(sorted({deal["card_id"] for deal in candidates}))
    confirmed = []
    for deal in candidates:
        sales = recent_sales(products.get(deal["card_id"], {}), deal, since)
        checked = dict(deal)
        if MIN_RECENT_SALES > 0:
            if len(sales) < MIN_RECENT_SALES:
                continue
            checked["sales_count"] = len(sales)
            checked["sales_median_cents"] = statistics.median(p for _, p in sales)
            if discount_pct(deal["price_cents"], checked["sales_median_cents"]) < deal["min_pct"]:
                continue
        if CHECK_LATEST_SALE and sales:
            checked["latest_sale_day"], checked["latest_sale_cents"] = latest_sale(sales)
            checked["price_falling"] = (
                discount_pct(deal["price_cents"], checked["latest_sale_cents"])
                < deal["min_pct"]
            )
            if checked["price_falling"] and deal["buy_entry"]:
                continue
        confirmed.append(checked)
    return confirmed


def validate_with_tcgplayer(deals: list) -> list:
    """Cross-reference deals against TCGPlayer (via Scryfall).

    Keeps deals that are also far enough below TCGPlayer's price for the same
    card, finish and foil type; deals without one are skipped (conservative).
    ManaPool has no etched foil market price (its foil market is the regular
    foil's when a card has both), so etched foils are always checked and
    TCGPlayer's etched price becomes their market price. Other deals are only
    checked when CHECK_TCGPLAYER is on.
    """
    cards = fetch_scryfall_cards(
        [deal for deal in deals if CHECK_TCGPLAYER or deal["finish_id"] == "EF"]
    )
    validated = []
    for deal in deals:
        etched = deal["finish_id"] == "EF"
        if not CHECK_TCGPLAYER and not etched:
            validated.append(deal)
            continue
        tcgplayer_cents = tcgplayer_price(deal, cards)
        if not tcgplayer_cents:
            continue
        checked = {
            **deal,
            ("market_cents" if etched else "tcgplayer_cents"): tcgplayer_cents,
        }
        if (
            checked["market_cents"] >= MIN_MARKET_CENTS or deal["buy_entry"]
        ) and discount_pct(deal["price_cents"], tcgplayer_cents) >= deal["min_pct"]:
            validated.append(checked)
    return validated


def scryfall_key(deal: dict):
    """Return how a deal's printing is identified on Scryfall: its Scryfall ID,
    or (set code, collector number) for cards without one."""
    return deal["scryfall_id"] or (deal["set_code"].lower(), deal["number"])


def fetch_scryfall_cards(deals: list) -> dict:
    """Look up the deals' printings on Scryfall in batches, keyed by scryfall_key.

    A failed batch is logged and its deals are left out, so they are skipped.
    """
    identifiers = []
    for key in dict.fromkeys(scryfall_key(deal) for deal in deals):
        if isinstance(key, str):
            identifiers.append({"id": key})
        # Scryfall rejects a whole batch over one collector number outside 1-10
        # characters (ManaPool has some, e.g. on double-faced tokens); no card
        # on Scryfall has one, so leave those out.
        elif 1 <= len(key[1]) <= 10:
            identifiers.append({"set": key[0], "collector_number": key[1]})
    cards = {}
    for start in range(0, len(identifiers), SCRYFALL_BATCH):
        if start:
            time.sleep(SCRYFALL_REQUEST_GAP)
        batch = identifiers[start : start + SCRYFALL_BATCH]
        try:
            resp = requests.post(
                f"{SCRYFALL_BASE}/cards/collection",
                headers={**HTTP_HEADERS, "Accept": "application/json"},
                json={"identifiers": batch},
                timeout=30,
            )
            resp.raise_for_status()
            found = resp.json().get("data", [])
        except (requests.exceptions.RequestException, ValueError) as e:
            log(f"  ⚠ Scryfall lookup failed for {len(batch)} card(s), skipping them: {e}")
            continue
        for card in found:
            cards[card.get("id")] = card
            cards[(card.get("set", ""), card.get("collector_number", ""))] = card
    return cards


def tcgplayer_price(deal: dict, cards: dict) -> int | None:
    """Return TCGPlayer's market price (in cents) for the deal's card and finish.

    Only trusts the Scryfall price if it comes from the TCGPlayer product
    ManaPool prices the card against. TCGPlayer lists each special foil (surge,
    galaxy, ...) as its own product, so this keeps the foil type matched.
    Returns None if the card or its price wasn't found.
    """
    card = cards.get(scryfall_key(deal))
    if not card:
        return None
    product_id = deal["tcgplayer_product_id"]
    if product_id and str(card.get("tcgplayer_id")) != product_id:
        return None
    try:
        return round(float(card["prices"][SCRYFALL_PRICE_KEYS[deal["finish_id"]]]) * 100)
    except (KeyError, TypeError, ValueError):
        return None


# ─── BUY LIST ─────────────────────────────────────────────────────────────────


class BuyError(Exception):
    """A ManaPool buyer API call failed."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code

    @property
    def transient(self) -> bool:
        """True when the call may work later: rate limited or a server error."""
        return self.status_code is not None and (
            self.status_code == 429 or self.status_code >= 500
        )


BUY_NOW = "BUY NOW by card"  # status prefix for a match to check out yourself
CARD_BUYER_FEE_PCT = 4.2  # ManaPool's buyer fee on singles paid by card


def normalize_name(name: str) -> str:
    """Normalize a card name for matching, ignoring case and spacing."""
    return " ".join(name.split()).casefold()


def parse_buy_entry(entry) -> dict:
    """Validate one buy list entry and fill in its defaults."""
    if not isinstance(entry, dict) or not str(entry.get("name") or "").strip():
        raise ValueError("needs a name")
    finish = str(entry.get("finish") or "any").strip().lower()
    if finish not in BUY_FINISHES:
        raise ValueError("finish must be any, nonfoil or foil")
    condition = str(entry.get("condition") or BUY_DEFAULT_CONDITION).strip().upper()
    if condition not in CONDITION_RULES:
        raise ValueError("condition must be NM or LP")
    quantity = int(entry.get("quantity", 1))
    if quantity < 1:
        raise ValueError("quantity must be at least 1")
    max_price = entry.get("max_price")
    return {
        "name": " ".join(str(entry["name"]).split()),
        "min_discount_pct": float(entry.get("min_discount_pct", MIN_DISCOUNT_PCT)),
        "quantity": quantity,
        "max_price_cents": None if max_price is None else round(float(max_price) * 100),
        "finishes": BUY_FINISHES[finish],
        "condition": condition,
    }


def load_buy_list() -> dict:
    """Read the buy list file, keyed by normalized card name ({} if there is none)."""
    path = Path(BUY_LIST_FILE)
    if not path.exists():
        return {}
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        log(f"⚠ Ignoring unreadable {BUY_LIST_FILE}: {e}")
        return {}
    if not isinstance(entries, list):
        log(f"⚠ Ignoring {BUY_LIST_FILE}: it must be a JSON list of cards")
        return {}
    buy_list = {}
    for entry in entries:
        try:
            parsed = parse_buy_entry(entry)
        except (TypeError, ValueError) as e:
            log(f"⚠ Skipping buy list entry {entry!r}: {e}")
            continue
        buy_list[normalize_name(parsed["name"])] = parsed
    return buy_list


def buy_entry_for(name: str, finish_id: str, buy_list: dict) -> dict | None:
    """Return the buy list entry for a card name and finish, if there is one.

    Matches every printing of the card, by its full name or its front face's.
    """
    entry = buy_list.get(normalize_name(name)) or buy_list.get(
        normalize_name(name.split(" // ")[0])
    )
    return entry if entry and finish_id in entry["finishes"] else None


def reference_cents(deal: dict) -> float:
    """Return the lowest price a deal was checked against, the strictest one."""
    return min(
        deal[key]
        for key in (
            "market_cents",
            "sales_median_cents",
            "latest_sale_cents",
            "tcgplayer_cents",
        )
        if key in deal
    )


def load_buy_state() -> dict:
    """Load buy attempts ({key: epoch seconds}) and purchases made."""
    path = Path(BUY_STATE_FILE)
    state = {}
    if path.exists():
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as e:
            log(f"⚠ Ignoring unreadable {BUY_STATE_FILE}: {e}")
    return {
        "attempted": state.get("attempted", {}),
        "purchases": state.get("purchases", []),
        # Cheapest shipping seen from one seller, to skip hopeless matches
        # without calling the rate-limited optimizer.
        "min_shipping_cents": state.get("min_shipping_cents"),
        # Tried deals that only failed on shipping, to retry in a bundle.
        "shipping_short": state.get("shipping_short", {}),
    }


def save_buy_state(state: dict):
    """Persist buy state, forgetting attempts at deals not seen within the TTL."""
    cutoff = time.time() - STATE_TTL_SECONDS
    for name in ("attempted", "shipping_short"):
        state[name] = {key: seen for key, seen in state[name].items() if seen >= cutoff}
    write_json(BUY_STATE_FILE, state, indent=1)


def buyer_api(method: str, path: str, **kwargs) -> dict:
    """Call an authenticated ManaPool buyer endpoint and return its JSON."""
    headers = {
        **HTTP_HEADERS,
        "Accept": "application/json",
        "X-ManaPool-Email": API_EMAIL,
        "X-ManaPool-Access-Token": API_KEY,
    }
    resp = requests.request(
        method, f"{API_BASE}{path}", headers=headers, timeout=60, **kwargs
    )
    if not resp.ok:
        raise BuyError(
            f"{path} returned {resp.status_code}: {resp.text[:200]}", resp.status_code
        )
    # The optimizer can stream NDJSON, one increasingly optimized cart per line;
    # the last line is the best one.
    lines = [line for line in resp.text.splitlines() if line.strip()]
    if not lines:
        raise BuyError(f"{path} returned an empty response")
    return json.loads(lines[-1])


def optimize_cart(items: list) -> dict:
    """Ask the optimizer for the cheapest listings of each deal's exact printing.

    items is a list of (deal, quantity). With several items the optimizer
    groups them by seller where that saves shipping.
    """
    cart = [
        {
            "type": "mtg_single",
            "name": deal["name"],
            "card_id": deal["card_id"],
            "mtgjson_id": deal["card_id"],
            "language_ids": ["EN"],
            "finish_ids": [deal["finish_id"]],
            "condition_ids": sorted(CONDITION_RULES[deal["condition"]][1]),
            "quantity_requested": quantity,
        }
        for deal, quantity in items
    ]
    return buyer_api(
        "POST",
        "/buyer/optimizer",
        json={
            "cart": cart,
            "model": "lowest_price",
            "destination_country": SHIPPING_ADDRESS["country"],
        },
    )


def fetch_listings(inventory_ids: list) -> dict:
    """Look up listings by inventory ID, keyed by ID."""
    resp = requests.get(
        f"{API_BASE}/inventory/listings",
        headers=HTTP_HEADERS,
        params={"id": inventory_ids},
        timeout=60,
    )
    resp.raise_for_status()
    return {item["id"]: item for item in resp.json().get("inventory_items", [])}


def listing_matches(listing: dict | None, deal: dict, ceiling: float) -> bool:
    """Check a listing is the deal's printing, finish and condition, within budget."""
    if not listing:
        return False
    single = (listing.get("product") or {}).get("single") or {}
    return (
        single.get("mtgjson_id") == deal["card_id"]
        and single.get("finish_id") == deal["finish_id"]
        and single.get("language_id") == "EN"
        and single.get("condition_id") in CONDITION_RULES[deal["condition"]][1]
        and listing.get("price_cents", ceiling + 1) <= ceiling
    )


def spending_problem(cost_cents: int, total_cents: int, purchases: list) -> str | None:
    """Return why an order is over the spending limits or credit, or None.

    cost_cents is what the cards cost delivered (no tax); total_cents is the charge.
    """
    if AUTOBUY_MAX_ORDER_CENTS and total_cents > AUTOBUY_MAX_ORDER_CENTS:
        return (
            f"order total {dollars(total_cents)} is over "
            f"DEAL_AUTOBUY_MAX_ORDER ({dollars(AUTOBUY_MAX_ORDER_CENTS)})"
        )
    day_ago = time.time() - 24 * 3600
    spent = sum(p["total_cents"] for p in purchases if p["at"] >= day_ago)
    if AUTOBUY_MAX_DAILY_CENTS and spent + total_cents > AUTOBUY_MAX_DAILY_CENTS:
        return (
            f"would bring 24-hour spending to {dollars(spent + total_cents)}, "
            f"over DEAL_AUTOBUY_MAX_DAILY ({dollars(AUTOBUY_MAX_DAILY_CENTS)})"
        )
    credit = buyer_api("GET", "/buyer/credit").get("user_credit_cents", 0)
    if credit < total_cents:
        return (
            f"store credit {dollars(credit)} is less than the order total "
            f"{dollars(total_cents)} (cards {dollars(cost_cents)})"
        )
    return None


def copies_bought(entry: dict, purchases: list) -> int:
    """Count copies of a buy list card already bought."""
    key = normalize_name(entry["name"])
    return sum(p["copies"] for p in purchases if p["name"] == key)


def copies_wanted(deal: dict, state: dict) -> int:
    """Copies of the deal's card still to buy."""
    entry = deal["buy_entry"]
    return entry["quantity"] - copies_bought(entry, state["purchases"])


def buy_ceiling(deal: dict) -> float:
    """Return the most to pay per copy, delivered: the entry's discount off the
    lowest reference price, and no more than its max_price."""
    entry = deal["buy_entry"]
    ceiling = reference_cents(deal) * (1 - entry["min_discount_pct"] / 100)
    if entry["max_price_cents"] is not None:
        ceiling = min(ceiling, entry["max_price_cents"])
    return ceiling


def card_price(deal: dict) -> float:
    """What one copy costs before shipping, paid the way this mode pays.

    The export's price includes the card buyer fee; store credit pays none.
    """
    if AUTOBUY:
        return deal["price_cents"] / (1 + CARD_BUYER_FEE_PCT / 100)
    return deal["price_cents"]


def buy_blocker(deal: dict, state: dict) -> str | None:
    """Return why a buy list deal can't be bought at all, or None. Needs no API call."""
    entry = deal["buy_entry"]
    if copies_wanted(deal, state) < 1:
        return f"already bought {entry['quantity']}"
    if not (API_EMAIL and API_KEY):
        return "MANAPOOL_EMAIL and MANAPOOL_API_KEY are needed to check shipping"
    if AUTOBUY and not all(v for k, v in SHIPPING_ADDRESS.items() if k != "line2"):
        return "set the BUYER_* shipping address to buy"
    if card_price(deal) > buy_ceiling(deal):
        return f"{dollars(card_price(deal))} is over the {dollars(buy_ceiling(deal))} limit"
    return None


def could_pass_alone(deal: dict, state: dict) -> bool:
    """False when even the cheapest shipping seen puts the deal over its limit."""
    floor = state["min_shipping_cents"]
    if floor is None:
        return True
    per_copy = card_price(deal) + floor / copies_wanted(deal, state)
    return per_copy <= buy_ceiling(deal)


def price_cart(items: list, state: dict) -> dict:
    """Optimize a cart of buy list deals and work out what it would cost.

    Returns the order lines, the deals they cover (with copies and their share
    of the subtotal), the estimated delivered cost (no tax), the combined
    limit and the number of sellers. Records the cheapest shipping seen.
    """
    cart = optimize_cart(items)
    totals = cart.get("totals", {})
    sellers = totals.get("seller_count") or 1
    shipping = totals.get("shipping_cents", 0)
    if cart.get("cart"):
        known = state["min_shipping_cents"]
        state["min_shipping_cents"] = min(
            shipping / sellers, known if known is not None else shipping / sellers
        )
    lines, covered = match_lines(cart.get("cart", []), [deal for deal, _ in items])
    subtotal = sum(c["cents"] for c in covered)
    fee = 0 if AUTOBUY else round(subtotal * CARD_BUYER_FEE_PCT / 100)
    return {
        "lines": lines,
        "covered": covered,
        "cost": subtotal + fee + shipping,
        "ceiling": sum(buy_ceiling(c["deal"]) * c["copies"] for c in covered),
        "sellers": sellers,
    }


def match_lines(cart_lines: list, deals: list) -> tuple[list, list]:
    """Keep the optimizer's lines whose listing is one of the deals, within its limit.

    Returns (order lines, [{deal, copies, cents}] for each deal covered).
    """
    listings = fetch_listings([line["inventory_id"] for line in cart_lines])
    by_card = {(deal["card_id"], deal["finish_id"]): deal for deal in deals}
    lines, covered = [], {}
    for line in cart_lines:
        listing = listings.get(line["inventory_id"]) or {}
        single = (listing.get("product") or {}).get("single") or {}
        deal = by_card.get((single.get("mtgjson_id"), single.get("finish_id")))
        if not deal or not listing_matches(listing, deal, buy_ceiling(deal)):
            continue
        quantity = line["quantity_selected"]
        lines.append({"inventory_id": line["inventory_id"], "quantity_selected": quantity})
        entry = covered.setdefault(deal_key(deal), {"deal": deal, "copies": 0, "cents": 0})
        entry["copies"] += quantity
        entry["cents"] += listing["price_cents"] * quantity
    return lines, list(covered.values())


def cart_problem(priced: dict) -> str | None:
    """Return why a priced cart doesn't meet its limit, or None."""
    if not priced["lines"]:
        return "no listing left within the limit"
    if priced["cost"] > priced["ceiling"]:
        return (
            f"{dollars(priced['cost'])} with shipping is over "
            f"the {dollars(priced['ceiling'])} limit"
        )
    return None


def place_order(priced: dict, purchases: list) -> tuple[str | None, dict]:
    """Create a pending order and buy it with store credit if it is within limits.

    Returns (why it wasn't bought or None, the order's final state).
    """
    address = {k: v for k, v in SHIPPING_ADDRESS.items() if k not in ("name", "line2")}
    order = buyer_api(
        "POST",
        "/buyer/orders/pending-orders",
        json={"line_items": priced["lines"], "shipping_address": address},
    )
    totals = order["totals"]
    cost = (
        totals["subtotal_cents"]
        + totals["shipping_cents"]
        + totals.get("gathered_fee_cents", 0)
    )
    problem = cart_problem({**priced, "cost": cost}) or spending_problem(
        cost, totals["total_cents"], purchases
    )
    if problem:
        return problem, order
    return None, buyer_api(
        "POST",
        f"/buyer/orders/pending-orders/{order['id']}/purchase",
        json={
            "payment_method": "user_credit",
            "billing_address": SHIPPING_ADDRESS,
            "shipping_address": SHIPPING_ADDRESS,
        },
    )


def act_on_cart(priced: dict, state: dict) -> str | None:
    """Buy a priced cart (DEAL_AUTOBUY) or describe it for a card checkout.

    Sets buy_status on each deal it covers. Returns why it wasn't bought, or None.
    """
    covered = priced["covered"]
    copies = sum(c["copies"] for c in covered)
    names = ", ".join(c["deal"]["name"] for c in covered)
    bundle = f" together from one seller: {names}" if len(covered) > 1 else ""
    if not AUTOBUY:
        status = (
            f"{BUY_NOW}: {copies} for about {dollars(priced['cost'])} + tax, "
            f"shipping and buyer fee included{bundle}"
        )
    else:
        problem, order = place_order(priced, state["purchases"])
        if problem:
            return problem
        total = order["totals"]["total_cents"]
        order_id = (order.get("order") or {}).get("id", order["id"])
        subtotal = sum(c["cents"] for c in covered) or 1
        for c in covered:
            state["purchases"].append(
                {
                    "name": normalize_name(c["deal"]["buy_entry"]["name"]),
                    "card": card_label(c["deal"]),
                    "copies": c["copies"],
                    "total_cents": round(total * c["cents"] / subtotal),
                    "order_id": order_id,
                    "at": time.time(),
                }
            )
        status = f"BOUGHT {copies} for {dollars(total)} (order {order_id}){bundle}"
    for c in covered:
        c["deal"]["buy_status"] = status
    return None


class BuyLookupLimit(Exception):
    """This check's optimizer lookups are used up, or the optimizer is rate limited."""


class BuyRun:
    """One check's pass over the buy list matches."""

    def __init__(self):
        self.state = load_buy_state()
        self.mode = "live" if AUTOBUY else "dry"  # "dry" is notify-only mode
        self.lookups = 0
        self.tried = []

    def key(self, deal: dict) -> str:
        """Identify a deal for remembering that it was tried."""
        return f"{self.mode}:{deal_key(deal)}"

    def price(self, items: list) -> dict:
        """Price a cart, counting the lookup; raises BuyLookupLimit when out."""
        if self.lookups >= BUY_MAX_LOOKUPS:
            raise BuyLookupLimit
        self.lookups += 1
        try:
            return price_cart(items, self.state)
        except BuyError as e:
            if e.transient:
                log(f"  ⚠ Optimizer unavailable ({e}) — will retry next check")
                self.lookups = BUY_MAX_LOOKUPS
                raise BuyLookupLimit from e
            raise

    def finish(self, deal: dict, outcome: str, short_on_shipping: bool = False):
        """Remember a deal was tried and log the outcome (or its buy_status)."""
        key = self.key(deal)
        self.state["attempted"][key] = time.time()
        shipping = self.state.setdefault("shipping_short", {})
        if short_on_shipping:
            shipping[key] = time.time()
        else:
            shipping.pop(key, None)
        save_buy_state(self.state)  # save after each so a crash can't buy twice
        log(f"  🛒 {card_label(deal)}: {deal.get('buy_status') or outcome}")
        if deal.get("buy_status"):
            self.tried.append(deal)

    def set_aside(self, deal: dict):
        """Remember a deal as over its limit alone, to try in bundles.

        Recorded straight away rather than when the bundle search ends: that
        search can be cut short by the lookup limit, and a deal not recorded
        would be priced again on every check, using up the lookups each time.
        """
        key = self.key(deal)
        now = time.time()
        self.state["attempted"][key] = now
        self.state.setdefault("shipping_short", {})[key] = now
        log(f"  🛒 {card_label(deal)}: over the limit alone with shipping — trying bundles")

    def try_alone(self, deal: dict) -> bool:
        """Price and act on one deal. Returns True if it only failed on shipping."""
        try:
            priced = self.price([(deal, copies_wanted(deal, self.state))])
            problem = cart_problem(priced)
            if problem and priced["lines"]:
                return True
            problem = problem or act_on_cart(priced, self.state)
        except (BuyError, requests.exceptions.RequestException, KeyError, ValueError) as e:
            problem = f"failed: {e}"
        self.finish(deal, f"skipped: {problem}" if problem else "")
        return False

    def try_bundle(self, pool: list):
        """Look for a single-seller cart of pooled deals that meets its limit.

        Drops the deal with the least room under its limit until one works or
        fewer than two are left. Deals left over are remembered as short on
        shipping, to retry when a new match joins the pool.
        """
        for deal in [d for d in pool if buy_blocker(d, self.state)]:
            self.finish(deal, f"skipped: {buy_blocker(deal, self.state)}")
            pool.remove(deal)
        items = list(pool)
        while len(items) > 1:
            try:
                priced = self.price([(d, copies_wanted(d, self.state)) for d in items])
                if (
                    priced["sellers"] == 1
                    and len(priced["covered"]) > 1
                    and not cart_problem(priced)
                ):
                    problem = act_on_cart(priced, self.state)
                    for c in priced["covered"]:
                        self.finish(c["deal"], f"skipped: {problem}")
                        pool.remove(c["deal"])
                    break
            except (BuyError, requests.exceptions.RequestException, KeyError, ValueError) as e:
                log(f"  ⚠ Bundle check failed: {e}")
                break
            items.remove(min(items, key=lambda d: buy_ceiling(d) - card_price(d)))
        for deal in pool:
            self.finish(deal, "skipped: over the limit with shipping, alone or bundled", True)

    def run(self, deals: list) -> int:
        """Try the buy list matches. Returns how many wait for the next check."""
        attempted = self.state["attempted"]
        shipping_short = self.state.setdefault("shipping_short", {})
        new, pool = [], []
        for deal in deals:
            if not deal["buy_entry"] or discount_pct(
                deal["price_cents"], reference_cents(deal)
            ) < deal["buy_entry"]["min_discount_pct"]:
                continue
            key = self.key(deal)
            if key in attempted:
                attempted[key] = time.time()  # still listed: keep remembering it
                if key in shipping_short and not buy_blocker(deal, self.state):
                    pool.append(deal)  # may still bundle with a new match
                continue
            problem = buy_blocker(deal, self.state)
            if problem:
                self.finish(deal, f"skipped: {problem}")
            else:
                new.append(deal)
        new.sort(key=reference_cents, reverse=True)  # most valuable first
        waiting = 0
        try:
            for deal in new:
                problem = buy_blocker(deal, self.state)  # an earlier buy may fill it
                if problem:
                    self.finish(deal, f"skipped: {problem}")
                elif not could_pass_alone(deal, self.state) or self.try_alone(deal):
                    self.set_aside(deal)
                    pool.append(deal)
            # A bundle is only worth searching for when a new match joins the pool.
            if any(deal in new for deal in pool):
                self.try_bundle(pool)
        except BuyLookupLimit:
            waiting = sum(self.key(d) not in attempted for d in new)
        save_buy_state(self.state)
        if waiting:
            log(f"  {waiting} buy list match(es) waiting for the next check (optimizer limit)")
        return waiting


def process_buy_list(deals: list) -> tuple[list, int]:
    """Try each new buy list match, alone or bundled with others from one seller.

    Returns (the deals to post, with buy_status set; how many matches wait for
    the next check because the optimizer limit was reached).
    """
    run = BuyRun()
    waiting = run.run(deals)
    return run.tried, waiting


# ─── ALERTS ───────────────────────────────────────────────────────────────────


def describe(deal: dict) -> str:
    """Return a one-line summary of a deal for the logs."""
    text = (
        f"{discount_pct(deal['price_cents'], deal['market_cents']):.0f}% below market: "
        f"{card_label(deal)} — {dollars(deal['price_cents'])} "
        f"vs {dollars(deal['market_cents'])}"
    )
    if "sales_count" in deal:
        text += (
            f" (median of {deal['sales_count']} recent sales: "
            f"{dollars(deal['sales_median_cents'])})"
        )
    if "latest_sale_cents" in deal:
        text += (
            f" (latest sale {deal['latest_sale_day']}: "
            f"{dollars(deal['latest_sale_cents'])})"
        )
        if deal["price_falling"]:
            text += " ⚠ price may be falling"
    if "tcgplayer_cents" in deal:
        text += (
            f" — {discount_pct(deal['price_cents'], deal['tcgplayer_cents']):.0f}% below TCGPlayer "
            f"{dollars(deal['tcgplayer_cents'])}"
        )
    if "buy_status" in deal:
        text += f" — buy list: {deal['buy_status']}"
    return f"{text}  {deal['url']}"


def discord_embed(deal: dict) -> dict:
    """Build the Discord embed for one deal."""
    lines = [
        f"**{dollars(deal['price_cents'])}** — "
        f"**{discount_pct(deal['price_cents'], deal['market_cents']):.0f}% below** "
        f"market {dollars(deal['market_cents'])}"
    ]
    if "sales_count" in deal:
        lines.append(
            f"Median of {deal['sales_count']} recent sales: "
            f"{dollars(deal['sales_median_cents'])}"
        )
    if "latest_sale_cents" in deal:
        latest = (
            f"Latest sale ({deal['latest_sale_day']}): "
            f"{dollars(deal['latest_sale_cents'])}"
        )
        lines.append(
            f"⚠ **{latest} — price may be falling**" if deal["price_falling"] else latest
        )
    if "tcgplayer_cents" in deal:
        discount = discount_pct(deal["price_cents"], deal["tcgplayer_cents"])
        lines.append(
            f"**{discount:.0f}% below** TCGPlayer: {dollars(deal['tcgplayer_cents'])}"
        )
    if "buy_status" in deal:
        lines.append(f"🛒 Buy list: **{deal['buy_status']}**")
    colors = {"bought": 0xF1C40F, "buy_now": 0x9B59B6}
    # Orange for a possibly falling price, green for other deals.
    default = 0xE67E22 if deal.get("price_falling") else 0x2ECC71
    color = colors.get(buy_action(deal) or "", default)
    return {
        "title": card_label(deal)[:256],
        "url": deal["url"],
        "description": "\n".join(lines)[:4096],
        "color": color,
    }


def buy_action(deal: dict) -> str | None:
    """Return 'bought' or 'buy_now' for buy list results worth posting."""
    status = deal.get("buy_status", "")
    if status.startswith("BOUGHT"):
        return "bought"
    if status.startswith(BUY_NOW):
        return "buy_now"
    return None


def is_urgent(deal: dict) -> bool:
    """True for buy list results to ping about: a match to buy, or a purchase."""
    return buy_action(deal) in ("bought", "buy_now")


def discord_mention() -> str:
    """Return DISCORD_BUY_MENTION as Discord markup: a bare number is a user ID."""
    return f"<@{DISCORD_BUY_MENTION}>" if DISCORD_BUY_MENTION.isdigit() else DISCORD_BUY_MENTION


def post_discord_message(payload: dict) -> bool:
    """POST one webhook message, waiting out rate limits. Returns True on success."""
    for _ in range(3):
        try:
            resp = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=15)
        except requests.exceptions.RequestException as e:
            # Only the type is logged: the message would include the secret webhook URL.
            log(f"  ✗ Discord post failed: {type(e).__name__}")
            return False
        if resp.status_code != 429:
            if not resp.ok:
                log(
                    f"  ✗ Discord rejected the post ({resp.status_code}): {resp.text[:300]}"
                )
            return resp.ok
        time.sleep(min(float(resp.headers.get("Retry-After") or 1), 60))
    log("  ✗ Discord is still rate limiting — will retry next check")
    return False


def post_to_discord(deals: list, content: str = "") -> int:
    """Post deals to Discord in batches. Returns how many were delivered."""
    for start in range(0, len(deals), DISCORD_MAX_EMBEDS):
        if start:
            time.sleep(2)  # stay under Discord's webhook rate limit
        batch = deals[start : start + DISCORD_MAX_EMBEDS]
        payload = {
            "username": "ManaPool Deals",
            "embeds": [discord_embed(deal) for deal in batch],
        }
        if content:
            payload["content"] = content
            payload["allowed_mentions"] = {"parse": ["users", "roles", "everyone"]}
        if not post_discord_message(payload):
            return start
    log(f"  ✓ Posted {len(deals)} deal(s) to Discord")
    return len(deals)


def post_alerts_to_discord(deals: list) -> list:
    """Post buy list results first, in their own message, then the other deals.

    Returns the deals delivered.
    """
    urgent = [deal for deal in deals if is_urgent(deal)]
    others = [deal for deal in deals if not is_urgent(deal)]
    delivered = []
    if urgent:
        actions = {buy_action(deal) for deal in urgent}
        content = " ".join(
            part
            for part in (
                discord_mention(),
                "🛒 **Buy list match** — check out by card on ManaPool"
                if "buy_now" in actions
                else "",
                "🛒 **Bought from your buy list**" if "bought" in actions else "",
            )
            if part
        )
        delivered = urgent[: post_to_discord(urgent, content)]
        if len(delivered) < len(urgent):
            return delivered
        time.sleep(2)
    return delivered + others[: post_to_discord(others)] if others else delivered


def send_alerts(deals: list, state: dict) -> bool:
    """Report new deals and remember the delivered ones. Returns True if all were sent."""
    log(f"  Found {len(deals)} new deal(s)!")
    for deal in deals:
        log(f"    ★ {describe(deal)}")
    delivered = post_alerts_to_discord(deals) if DISCORD_WEBHOOK_URL else deals
    now = time.time()
    for deal in delivered:
        state[alert_key(deal)] = {"seen": now, "price": deal["price_cents"]}
    return len(delivered) == len(deals)


def drop_alerted(deals: list, state: dict) -> list:
    """Drop candidates already alerted that haven't got far enough cheaper since.

    Runs before the sales and TCGPlayer lookups so repeats cost no requests.
    Buy list deals are kept: the buy list decides whether to post those.
    Marks already-alerted deals that are still listed below market as seen.
    """
    now = time.time()
    kept = []
    repeats = 0
    for deal in deals:
        alerted = None if deal["buy_entry"] else state.get(alert_key(deal))
        if alerted:
            alerted["seen"] = now  # still listed: keep remembering it
            if not should_realert(deal, alerted):
                repeats += 1
                continue
        kept.append(deal)
    if repeats:
        log(f"  {repeats} already alerted, skipped (not {REALERT_DROP_PCT:g}% cheaper since)")
    return kept


# ─── MAIN LOOP ────────────────────────────────────────────────────────────────


def check_for_deals(etag: str | None, state: dict) -> str | None:
    """Run one deal check.

    Returns the ETag to revalidate the export with next time, or None to force a
    full rescan (used when some deals still need to be alerted).
    """
    log("Checking for deals...")
    buy_list = load_buy_list()
    deals, new_etag = scan_export(etag, buy_list)
    if deals is None:
        log("  Price export unchanged since last check.")
        return etag
    deals = drop_alerted(deals, state)
    if deals and (MIN_RECENT_SALES > 0 or CHECK_LATEST_SALE):
        deals = confirm_with_sales(deals)
        falling = sum(bool(deal.get("price_falling")) for deal in deals)
        log(f"  {len(deals)} left after the recent sales check, {falling} possibly falling")
    # Validate against TCGPlayer if enabled (etched foils always), regardless of sales check
    if deals:
        deals = validate_with_tcgplayer(deals)
        if CHECK_TCGPLAYER:
            log(f"  {len(deals)} validated against TCGPlayer")
    tried, waiting = process_buy_list(deals) if deals and buy_list else ([], 0)
    if waiting:
        new_etag = None  # rescan next check even if the export hasn't changed

    new_deals = [deal for deal in deals if not deal["buy_entry"]]
    # Buy list cards are only posted when they meet their limit with shipping
    # (alone or bundled with others from one seller), even if posted before.
    new_deals += [d for d in tried if buy_action(d)]
    new_deals.sort(
        key=lambda d: (
            "buy_status" in d,
            not d.get("price_falling"),  # possibly falling prices last
            discount_pct(d["price_cents"], d["market_cents"]),
        ),
        reverse=True,
    )
    if 0 < MAX_ALERTS < len(new_deals):
        log(f"  {len(new_deals) - MAX_ALERTS} more new deal(s) held for the next check")
        new_deals = new_deals[:MAX_ALERTS]
        new_etag = None

    if not new_deals:
        log("  No new deals.")
    elif not send_alerts(new_deals, state):
        new_etag = None
    save_state(state)
    return new_etag


def main():
    """Run the deal-check loop on the configured interval."""
    finishes = "non-foil + foil" if INCLUDE_FOILS else "non-foil only"
    sales_rule = (
        f"≥{MIN_RECENT_SALES} in last {SALES_WINDOW_DAYS} days"
        if MIN_RECENT_SALES > 0
        else "not checked"
    )
    log("=" * 50)
    log("  ManaPool Deal Finder")
    log(f"  Discount : ≥{MIN_DISCOUNT_PCT:g}% below market")
    log(f"  Min mkt  : {dollars(MIN_MARKET_CENTS)}")
    log(f"  Re-alert : after a ≥{REALERT_DROP_PCT:g}% further price drop")
    log(f"  Cards    : {CONDITION_LABEL}, {finishes}")
    log(f"  Sales    : {sales_rule}")
    log(
        "  Latest   : "
        + (
            f"warn when not ≥{MIN_DISCOUNT_PCT:g}% below the latest day's sales"
            if CHECK_LATEST_SALE
            else "not checked"
        )
    )
    log(f"  Alerts   : {'Discord + logs' if DISCORD_WEBHOOK_URL else 'logs only'}")
    log(f"  Interval : every {CHECK_INTERVAL}s")
    buy_list = load_buy_list()
    if buy_list:
        caps = ", ".join(
            f"{label} {dollars(cents) if cents else 'no limit'}"
            for label, cents in (
                ("max order", AUTOBUY_MAX_ORDER_CENTS),
                ("max per 24h", AUTOBUY_MAX_DAILY_CENTS),
            )
        )
        log(f"  Buy list : {len(buy_list)} card(s) from {BUY_LIST_FILE}")
        if AUTOBUY:
            log(f"  Buying   : LIVE — real purchases with store credit ({caps})")
        else:
            log("  Buying   : notify only — you check out by card")
    else:
        log(f"  Buy list : none ({BUY_LIST_FILE} not found or empty)")
    log("=" * 50)

    state = load_state()
    log(f"Loaded {len(state)} previously alerted deal(s)")

    etag = None
    while True:
        try:
            etag = check_for_deals(etag, state)
        except Exception as e:  # pylint: disable=broad-exception-caught
            log(f"✗ Deal check failed: {e}")
            etag = None
        log(f"Next check in {CHECK_INTERVAL}s")
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
