"""
ManaPool Deal Finder
--------------------
Runs on a schedule. Scans ManaPool's public singles price export for cards
whose cheapest listing is significantly below market value, confirms each one
against recent ManaPool sales, and reports new deals in the container logs and
(optionally) a Discord channel. Uses only public endpoints — no API key needed.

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
"""

# pylint: disable=duplicate-code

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

CHECK_INTERVAL = int(os.environ.get("DEAL_CHECK_INTERVAL") or "900")
MIN_DISCOUNT_PCT = float(os.environ.get("DEAL_MIN_DISCOUNT_PCT") or "30")
MIN_MARKET_CENTS = round(float(os.environ.get("DEAL_MIN_MARKET_PRICE") or "5") * 100)
CONDITION = (os.environ.get("DEAL_CONDITION") or "NM").strip().upper()
INCLUDE_FOILS = (os.environ.get("DEAL_INCLUDE_FOILS") or "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
MIN_RECENT_SALES = int(os.environ.get("DEAL_MIN_RECENT_SALES") or "3")
SALES_WINDOW_DAYS = int(os.environ.get("DEAL_SALES_WINDOW_DAYS") or "90")
MAX_ALERTS = int(os.environ.get("DEAL_MAX_ALERTS") or "50")
CHECK_TCGPLAYER = (os.environ.get("DEAL_CHECK_TCGPLAYER") or "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

API_BASE = "https://manapool.com/api/v1"
SCRYFALL_BASE = "https://api.scryfall.com"
HTTP_HEADERS = {"User-Agent": "manapool-automations-deal-finder/1.0"}
STATE_FILE = "/data/deal_alerts.json"  # persisted via Docker volume
STATE_TTL_SECONDS = 7 * 24 * 3600  # forget alerted deals not seen for a week
PRODUCT_LOOKUP_BATCH = 100  # max IDs per /products/singles request
DISCORD_MAX_EMBEDS = 10  # max embeds per Discord message

# Export price column, sale conditions that count, and display label per DEAL_CONDITION.
CONDITION_RULES = {
    "NM": ("price_cents_nm", {"NM"}, "NM"),
    "LP": ("price_cents_lp_plus", {"NM", "LP"}, "LP+"),
}
if CONDITION not in CONDITION_RULES:
    raise SystemExit(f"DEAL_CONDITION must be NM or LP (got {CONDITION!r})")
PRICE_COLUMN, SALE_CONDITIONS, CONDITION_LABEL = CONDITION_RULES[CONDITION]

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
    label = f"{deal['name']} [{deal['set_code']} #{deal['number']}] {CONDITION_LABEL}"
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


def below_market(row: dict) -> list:
    """Return a candidate deal for each finish priced far enough below market."""
    deals = []
    for finish_id, suffix, market_column in FINISHES:
        price = to_cents(row.get(PRICE_COLUMN + suffix))
        market = to_cents(row.get(market_column))
        if not price or not market or market < MIN_MARKET_CENTS:
            continue
        # The export's foil prices include etched foils, but there is no etched
        # market price, so the cheapest foil being etched must be priced separately.
        etched = finish_id == "FO" and price == to_cents(
            row.get(PRICE_COLUMN + "_etched")
        )
        if discount_pct(price, market) >= MIN_DISCOUNT_PCT:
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
                }
            )
    return deals


def scan_export(etag: str | None) -> tuple[list | None, str | None]:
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
            candidates.extend(below_market(row))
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


def recent_sale_prices(product: dict, finish_id: str, since: str) -> list:
    """Return sale prices for the deal's finish and condition(s) since a YYYY-MM-DD date."""
    return [
        sale["price"]
        for variant in product.get("variants", [])
        if variant.get("finish_id") == finish_id
        and variant.get("condition_id") in SALE_CONDITIONS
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
        sales = recent_sale_prices(
            products.get(deal["card_id"], {}), deal["finish_id"], since
        )
        if len(sales) < MIN_RECENT_SALES:
            continue
        median = statistics.median(sales)
        if discount_pct(deal["price_cents"], median) >= MIN_DISCOUNT_PCT:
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
            checked["market_cents"] >= MIN_MARKET_CENTS
            and discount_pct(deal["price_cents"], tcgplayer_cents) >= MIN_DISCOUNT_PCT
        ):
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
    return {
        "title": card_label(deal)[:256],
        "url": deal["url"],
        "description": "\n".join(lines),
        "color": 0x2ECC71,
    }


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


def post_to_discord(deals: list) -> int:
    """Post deals to Discord in batches. Returns how many were delivered."""
    for start in range(0, len(deals), DISCORD_MAX_EMBEDS):
        if start:
            time.sleep(2)  # stay under Discord's webhook rate limit
        batch = deals[start : start + DISCORD_MAX_EMBEDS]
        payload = {
            "username": "ManaPool Deals",
            "embeds": [discord_embed(deal) for deal in batch],
        }
        if not post_discord_message(payload):
            return start
    log(f"  ✓ Posted {len(deals)} deal(s) to Discord")
    return len(deals)


def send_alerts(deals: list, state: dict) -> bool:
    """Report new deals and remember the delivered ones. Returns True if all were sent."""
    log(f"  Found {len(deals)} new deal(s)!")
    for deal in deals:
        log(f"    ★ {describe(deal)}")
    delivered = post_to_discord(deals) if DISCORD_WEBHOOK_URL else len(deals)
    now = time.time()
    for deal in deals[:delivered]:
        state[deal_key(deal)] = now
    return delivered == len(deals)


# ─── MAIN LOOP ────────────────────────────────────────────────────────────────


def check_for_deals(etag: str | None, state: dict) -> str | None:
    """Run one deal check.

    Returns the ETag to revalidate the export with next time, or None to force a
    full rescan (used when some deals still need to be alerted).
    """
    log("Checking for deals...")
    deals, new_etag = scan_export(etag)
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

    now = time.time()
    new_deals = []
    for deal in deals:
        if deal_key(deal) in state:
            state[deal_key(deal)] = now  # still listed: keep remembering it
        else:
            new_deals.append(deal)
    new_deals.sort(
        key=lambda d: discount_pct(d["price_cents"], d["market_cents"]), reverse=True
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
