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
  DEAL_MAX_ALERTS        — maximum new deals to report per check; the rest are
                           reported on the next check. 0 for no limit
                           (default: 50)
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
MAX_ALERTS = int(os.environ.get("DEAL_MAX_ALERTS") or "50")
CHECK_TCGPLAYER = env_flag("DEAL_CHECK_TCGPLAYER", "true")
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
DISCORD_BUY_MENTION = os.environ.get("DISCORD_BUY_MENTION", "").strip()

BUY_LIST_FILE = os.environ.get("BUY_LIST_FILE") or "/data/buy_list.json"
AUTOBUY = env_flag("DEAL_AUTOBUY", "false")
AUTOBUY_MAX_ORDER_CENTS = env_cents("DEAL_AUTOBUY_MAX_ORDER", "25")
AUTOBUY_MAX_DAILY_CENTS = env_cents("DEAL_AUTOBUY_MAX_DAILY", "100")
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
    """Identify a deal by card, finish and price so each listing alerts once."""
    return f"{deal['card_id']}:{deal['finish_id']}:{deal['price_cents']}"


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


def load_state() -> dict:
    """Load {deal key: last-seen epoch seconds} for deals already alerted."""
    path = Path(STATE_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError as e:
            log(f"⚠ Ignoring unreadable {STATE_FILE}: {e}")
    return {}


def save_state(state: dict):
    """Persist alerted deals, forgetting any not seen within the TTL."""
    cutoff = time.time() - STATE_TTL_SECONDS
    for key in [k for k, last_seen in state.items() if last_seen < cutoff]:
        del state[key]
    Path(STATE_FILE).write_text(json.dumps(state), encoding="utf-8")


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


def recent_sale_prices(product: dict, deal: dict, since: str) -> list:
    """Return sale prices for the deal's finish and condition(s) since a YYYY-MM-DD date."""
    conditions = CONDITION_RULES[deal["condition"]][1]
    return [
        sale["price"]
        for variant in product.get("variants", [])
        if variant.get("finish_id") == deal["finish_id"]
        and variant.get("condition_id") in conditions
        for sale in variant.get("recent_sales", [])
        if sale.get("price") and sale.get("created_at", "")[:10] >= since
    ]


def confirm_with_sales(candidates: list) -> list:
    """Keep candidates that are also far enough below their median recent sale.

    This filters out cards whose market price is stale, e.g. after a price drop.
    """
    since = (datetime.now(timezone.utc) - timedelta(days=SALES_WINDOW_DAYS)).strftime(
        "%Y-%m-%d"
    )
    products = fetch_products(sorted({deal["card_id"] for deal in candidates}))
    confirmed = []
    for deal in candidates:
        sales = recent_sale_prices(products.get(deal["card_id"], {}), deal, since)
        if len(sales) < MIN_RECENT_SALES:
            continue
        median = statistics.median(sales)
        if discount_pct(deal["price_cents"], median) >= deal["min_pct"]:
            confirmed.append(
                {**deal, "sales_count": len(sales), "sales_median_cents": median}
            )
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
    validated = []
    for deal in deals:
        etched = deal["finish_id"] == "EF"
        if not CHECK_TCGPLAYER and not etched:
            validated.append(deal)
            continue
        tcgplayer_cents = fetch_tcgplayer_price(deal)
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


def fetch_tcgplayer_price(deal: dict) -> int | None:
    """Fetch TCGPlayer's market price (in cents) for the deal's card and finish.

    Looks up the exact printing on Scryfall and only trusts its price if it
    comes from the TCGPlayer product ManaPool prices the card against.
    TCGPlayer lists each special foil (surge, galaxy, ...) as its own product,
    so this keeps the foil type matched. Returns None if not found or on error.
    """
    try:
        # The set/number fallback is for cards without a Scryfall ID.
        card_path = (
            deal["scryfall_id"] or f"{deal['set_code'].lower()}/{deal['number']}"
        )
        resp = requests.get(
            f"{SCRYFALL_BASE}/cards/{card_path}",
            headers=HTTP_HEADERS,
            timeout=10,
        )
        resp.raise_for_status()
        card = resp.json()
        product_id = deal["tcgplayer_product_id"]
        if product_id and str(card.get("tcgplayer_id")) != product_id:
            return None
        price_str = card.get("prices", {}).get(SCRYFALL_PRICE_KEYS[deal["finish_id"]])
        if price_str:
            return round(float(price_str) * 100)
    except (requests.exceptions.RequestException, ValueError, KeyError):
        pass
    return None


# ─── BUY LIST ─────────────────────────────────────────────────────────────────


class BuyError(Exception):
    """A ManaPool buyer API call failed."""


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
        for key in ("market_cents", "sales_median_cents", "tcgplayer_cents")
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
    }


def save_buy_state(state: dict):
    """Persist buy state, forgetting attempts at deals not seen within the TTL."""
    cutoff = time.time() - STATE_TTL_SECONDS
    state["attempted"] = {
        key: seen for key, seen in state["attempted"].items() if seen >= cutoff
    }
    Path(BUY_STATE_FILE).write_text(json.dumps(state, indent=1), encoding="utf-8")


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
        raise BuyError(f"{path} returned {resp.status_code}: {resp.text[:200]}")
    # The optimizer can stream NDJSON, one increasingly optimized cart per line;
    # the last line is the best one.
    lines = [line for line in resp.text.splitlines() if line.strip()]
    if not lines:
        raise BuyError(f"{path} returned an empty response")
    return json.loads(lines[-1])


def optimize_cart(deal: dict, quantity: int) -> dict:
    """Ask the optimizer for the cheapest listings of the deal's exact printing."""
    item = {
        "type": "mtg_single",
        "name": deal["name"],
        "card_id": deal["card_id"],
        "mtgjson_id": deal["card_id"],
        "language_ids": ["EN"],
        "finish_ids": [deal["finish_id"]],
        "condition_ids": sorted(CONDITION_RULES[deal["condition"]][1]),
        "quantity_requested": quantity,
    }
    return buyer_api(
        "POST",
        "/buyer/optimizer",
        json={
            "cart": [item],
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


def price_problem(cost_cents: int, copies: int, ceiling: float) -> str | None:
    """Return why the delivered price per copy is too high, or None if it isn't."""
    per_copy = cost_cents / copies
    if per_copy > ceiling:
        return (
            f"skipped: {dollars(per_copy)} a copy with shipping is over "
            f"the {dollars(ceiling)} limit"
        )
    return None


def spending_problem(
    cost_cents: int, total_cents: int, copies: int, ceiling: float, purchases: list
) -> str | None:
    """Return why an order shouldn't be bought, or None if it is within every limit.

    cost_cents is what the cards cost delivered (no tax); total_cents is the charge.
    """
    problem = price_problem(cost_cents, copies, ceiling)
    if problem:
        return problem
    if AUTOBUY_MAX_ORDER_CENTS and total_cents > AUTOBUY_MAX_ORDER_CENTS:
        return (
            f"skipped: order total {dollars(total_cents)} is over "
            f"DEAL_AUTOBUY_MAX_ORDER ({dollars(AUTOBUY_MAX_ORDER_CENTS)})"
        )
    day_ago = time.time() - 24 * 3600
    spent = sum(p["total_cents"] for p in purchases if p["at"] >= day_ago)
    if AUTOBUY_MAX_DAILY_CENTS and spent + total_cents > AUTOBUY_MAX_DAILY_CENTS:
        return (
            f"skipped: would bring 24-hour spending to {dollars(spent + total_cents)}, "
            f"over DEAL_AUTOBUY_MAX_DAILY ({dollars(AUTOBUY_MAX_DAILY_CENTS)})"
        )
    credit = buyer_api("GET", "/buyer/credit").get("user_credit_cents", 0)
    if credit < total_cents:
        return (
            f"skipped: store credit {dollars(credit)} is less than "
            f"the order total {dollars(total_cents)}"
        )
    return None


def buy_blocker(entry: dict, purchases: list) -> str | None:
    """Return why a buy list entry can't be bought right now, or None."""
    bought = copies_bought(entry, purchases)
    if bought >= entry["quantity"]:
        return f"skipped: already bought {bought} of {entry['quantity']}"
    if not (API_EMAIL and API_KEY):
        if AUTOBUY:
            return "skipped: MANAPOOL_EMAIL and MANAPOOL_API_KEY are needed to buy"
        return (
            f"{BUY_NOW} — price not checked (set MANAPOOL_EMAIL and "
            "MANAPOOL_API_KEY for a delivered-price check)"
        )
    if AUTOBUY and not all(v for k, v in SHIPPING_ADDRESS.items() if k != "line2"):
        return "skipped: set the BUYER_* shipping address to buy"
    return None


def copies_bought(entry: dict, purchases: list) -> int:
    """Count copies of a buy list card already bought."""
    key = normalize_name(entry["name"])
    return sum(p["copies"] for p in purchases if p["name"] == key)


def choose_listings(deal: dict, quantity: int, ceiling: float) -> tuple[list, int]:
    """Pick the cheapest matching listings at or under the ceiling price.

    Returns the order lines and an estimated delivered cost (no tax). Without
    DEAL_AUTOBUY you check out by card, so the estimate includes the buyer fee.
    """
    cart = optimize_cart(deal, quantity)
    lines = cart.get("cart", [])
    listings = fetch_listings([line["inventory_id"] for line in lines])
    chosen = [
        {"inventory_id": line["inventory_id"], "quantity_selected": line["quantity_selected"]}
        for line in lines
        if listing_matches(listings.get(line["inventory_id"]), deal, ceiling)
    ]
    subtotal = sum(
        listings[line["inventory_id"]]["price_cents"] * line["quantity_selected"]
        for line in chosen
    )
    fee = 0 if AUTOBUY else round(subtotal * CARD_BUYER_FEE_PCT / 100)
    return chosen, subtotal + fee + cart.get("totals", {}).get("shipping_cents", 0)


def place_order(lines: list, ceiling: float, purchases: list) -> tuple[str | None, dict]:
    """Create a pending order and buy it with store credit if it is within limits.

    Returns (why it wasn't bought or None, the order's final state).
    """
    copies = sum(line["quantity_selected"] for line in lines)
    address = {k: v for k, v in SHIPPING_ADDRESS.items() if k not in ("name", "line2")}
    order = buyer_api(
        "POST",
        "/buyer/orders/pending-orders",
        json={"line_items": lines, "shipping_address": address},
    )
    totals = order["totals"]
    cost = (
        totals["subtotal_cents"]
        + totals["shipping_cents"]
        + totals.get("gathered_fee_cents", 0)
    )
    problem = spending_problem(cost, totals["total_cents"], copies, ceiling, purchases)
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


def attempt_buy(deal: dict, purchases: list) -> tuple[str, dict | None]:
    """Buy a buy list deal, or without DEAL_AUTOBUY price it for a card checkout.

    Returns a status for the alert and, when copies were (or would be) bought,
    the purchase record.
    """
    entry = deal["buy_entry"]
    blocker = buy_blocker(entry, purchases)
    if blocker:
        return blocker, None
    ceiling = reference_cents(deal) * (1 - entry["min_discount_pct"] / 100)
    if entry["max_price_cents"] is not None:
        ceiling = min(ceiling, entry["max_price_cents"])
    lines, estimate = choose_listings(
        deal, entry["quantity"] - copies_bought(entry, purchases), ceiling
    )
    if not lines:
        return f"skipped: no listing left at or under {dollars(ceiling)}", None
    record = {
        "name": normalize_name(entry["name"]),
        "card": card_label(deal),
        "copies": sum(line["quantity_selected"] for line in lines),
        "total_cents": estimate,
        "at": time.time(),
    }

    if not AUTOBUY:
        problem = price_problem(estimate, record["copies"], ceiling)
        if problem:
            return problem, None
        status = (
            f"{BUY_NOW}: {record['copies']} for about {dollars(estimate)} + tax, "
            "shipping and buyer fee included"
        )
        return status, record

    problem, order = place_order(lines, ceiling, purchases)
    if problem:
        return problem, None
    record["total_cents"] = order["totals"]["total_cents"]
    record["order_id"] = (order.get("order") or {}).get("id", order["id"])
    status = (
        f"BOUGHT {record['copies']} for {dollars(record['total_cents'])} "
        f"(order {record['order_id']})"
    )
    return status, record


def process_buy_list(deals: list) -> list:
    """Try each buy list deal not tried before. Returns those tried, with buy_status set."""
    state = load_buy_state()
    mode = "live" if AUTOBUY else "dry"  # "dry" is notify-only mode
    tried = []
    deals = sorted(
        deals, key=lambda d: discount_pct(d["price_cents"], reference_cents(d)), reverse=True
    )
    for deal in deals:
        entry = deal["buy_entry"]
        if not entry or discount_pct(
            deal["price_cents"], reference_cents(deal)
        ) < entry["min_discount_pct"]:
            continue
        key = f"{mode}:{deal_key(deal)}"
        if key in state["attempted"]:
            state["attempted"][key] = time.time()  # still listed: keep remembering it
            continue
        try:
            status, record = attempt_buy(deal, state["purchases"])
        except (requests.exceptions.RequestException, BuyError, KeyError, ValueError) as e:
            status, record = f"failed: {e}", None
        if record and AUTOBUY:
            state["purchases"].append(record)
        state["attempted"][key] = time.time()
        save_buy_state(state)  # save after each try so a crash can't buy twice
        deal["buy_status"] = status
        log(f"  🛒 {card_label(deal)}: {status}")
        tried.append(deal)
    save_buy_state(state)
    return tried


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
    if "tcgplayer_cents" in deal:
        discount = discount_pct(deal["price_cents"], deal["tcgplayer_cents"])
        lines.append(
            f"**{discount:.0f}% below** TCGPlayer: {dollars(deal['tcgplayer_cents'])}"
        )
    if "buy_status" in deal:
        lines.append(f"🛒 Buy list: **{deal['buy_status']}**")
    color = {"bought": 0xF1C40F, "buy_now": 0x9B59B6}.get(buy_action(deal), 0x2ECC71)
    return {
        "title": card_label(deal)[:256],
        "url": deal["url"],
        "description": "\n".join(lines)[:4096],
        "color": color,
    }


def buy_action(deal: dict) -> str | None:
    """Return 'bought' or 'buy_now' for buy list results that need attention."""
    status = deal.get("buy_status", "")
    if status.startswith("BOUGHT"):
        return "bought"
    if status.startswith(BUY_NOW):
        return "buy_now"
    return None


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
    urgent = [deal for deal in deals if buy_action(deal)]
    others = [deal for deal in deals if not buy_action(deal)]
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
        state[deal_key(deal)] = now
    return len(delivered) == len(deals)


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
    if deals and MIN_RECENT_SALES > 0:
        deals = confirm_with_sales(deals)
        log(f"  {len(deals)} confirmed by recent sales")
    # Validate against TCGPlayer if enabled (etched foils always), regardless of sales check
    if deals:
        deals = validate_with_tcgplayer(deals)
        if CHECK_TCGPLAYER:
            log(f"  {len(deals)} validated against TCGPlayer")
    tried = process_buy_list(deals) if deals and buy_list else []

    now = time.time()
    new_deals = []
    for deal in deals:
        if deal_key(deal) in state:
            state[deal_key(deal)] = now  # still listed: keep remembering it
        else:
            new_deals.append(deal)
    # Buy list results are always reported, even for deals alerted before.
    new_deals += [d for d in tried if all(d is not n for n in new_deals)]
    new_deals.sort(
        key=lambda d: (
            "buy_status" in d,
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
    log(f"  Cards    : {CONDITION_LABEL}, {finishes}")
    log(f"  Sales    : {sales_rule}")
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
