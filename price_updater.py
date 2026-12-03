"""
ManaPool Price Updater
----------------------
Runs on a schedule. Calls the ManaPool bulk price API to update all singles
inventory using the market_low_percentage strategy.

Environment variables (set in Portainer):
  MANAPOOL_API_KEY     — your ManaPool API key
  MANAPOOL_EMAIL       — your ManaPool email
  PRICE_UPDATE_INTERVAL — seconds between updates (default: 3600 = 1 hour)
  PRICE_MODIFIER       — percentage modifier relative to market low (default: -1)
  MIN_CONFIDENCE       — minimum market confidence 0-1. 0 turns the check off,
                         so cards with no confidence data are repriced too
                         (default: 0)
  MIN_OTHER_LISTINGS   — skip cards with fewer than this many competing
                         listings, so a card nobody else sells keeps its price
                         instead of being repriced off its own price every
                         run. 0 turns the check off (default: 1)
  ROUND_TO             — round to nearest cents value (default: 1)
  MAX_CHANGE_PCT       — skip items whose price would move more than this many
                         percent in either direction (default: 15). The legacy
                         name MAX_REDUCTION_PCT is still accepted.
"""

# pylint: disable=duplicate-code

import os
import time
from datetime import datetime

import requests

# ─── CONFIGURATION ────────────────────────────────────────────────────────────

API_KEY = os.environ.get("MANAPOOL_API_KEY", "")
API_EMAIL = os.environ.get("MANAPOOL_EMAIL", "")
API_BASE = "https://manapool.com/api/v1"

UPDATE_INTERVAL = int(os.environ.get("PRICE_UPDATE_INTERVAL", "14400"))
PRICE_MODIFIER = float(os.environ.get("PRICE_MODIFIER", "-1"))
MIN_CONFIDENCE = float(os.environ.get("MIN_CONFIDENCE", "0"))
MIN_OTHER_LISTINGS = int(os.environ.get("MIN_OTHER_LISTINGS", "1"))
ROUND_TO = int(os.environ.get("ROUND_TO", "1"))
# The API's maxAllowedChange is an integer percentage and applies to both
# increases and decreases.
MAX_CHANGE_PCT = int(
    float(
        os.environ.get("MAX_CHANGE_PCT") or os.environ.get("MAX_REDUCTION_PCT") or "15"
    )
)

# ─── HELPERS ──────────────────────────────────────────────────────────────────


def log(msg: str):
    """Print a timestamped log message."""
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def api_headers() -> dict:
    """Return the authentication headers for ManaPool API requests."""
    return {
        "X-ManaPool-Email": API_EMAIL,
        "X-ManaPool-Access-Token": API_KEY,
        "Content-Type": "application/json",
    }


def build_payload() -> dict:
    """Build the bulk price request payload from the configured settings."""
    pricing = {
        "strategy": "market_low_percentage",
        "modifier": PRICE_MODIFIER,
        "roundTo": ROUND_TO,
        "maxAllowedChange": MAX_CHANGE_PCT,
    }
    # With minConfidence set, the API skips every card that has no confidence
    # data, so it is left out entirely when the check is off.
    if MIN_CONFIDENCE > 0:
        pricing["minConfidence"] = MIN_CONFIDENCE
    if MIN_OTHER_LISTINGS > 0:
        pricing["minOtherListings"] = MIN_OTHER_LISTINGS
    return {
        "filters": {
            "productFilters": {"productType": "mtg_single"},
            "inventoryFilters": {"minQuantity": 1},
        },
        "pricing": pricing,
        "excludeLetterShippingDisabledSellers": False,
    }


# Preview counts to log, in order. Other skip reasons are logged when nonzero.
PREVIEW_COUNTS = [
    ("Total items", "totalItems"),
    ("Would update", "successfulItems"),
    ("No change", "skippedNoChange"),
    ("At minimum", "skippedAtMinimum"),
    ("Below minimum", "skippedReducedToMinimum"),
    ("No market data", "skippedNoMarketData"),
    ("Few competitors", "skippedInsufficientOtherListings"),
    ("No confidence", "skippedNoConfidenceData"),
    ("Low confidence", "skippedBelowMinConfidence"),
    ("Zero price", "skippedZeroPrice"),
    ("Exceeds thresh", "skippedExceedsThreshold"),
]


def log_counts(counts: dict):
    """Log the preview counts, plus any skip reason missing from PREVIEW_COUNTS."""
    for label, key in PREVIEW_COUNTS:
        log(f"    {label:<16}: {counts.get(key, '?')}")
    # skippedItems is the total of all skip reasons, not a reason itself.
    shown = {key for _, key in PREVIEW_COUNTS} | {"skippedItems"}
    for key, value in counts.items():
        if key.startswith("skipped") and key not in shown and value:
            log(f"    {key:<16}: {value}")


def run_preview() -> bool:
    """Run a preview to show skip-reason breakdown before the real update.

    Returns True if the update should proceed, False if there's nothing to do.
    """
    payload = build_payload()
    try:
        resp = requests.post(
            f"{API_BASE}/inventory/bulk-price/preview",
            headers=api_headers(),
            json=payload,
            timeout=60,
        )
        resp.raise_for_status()
        data = resp.json()
        stats = data.get("statistics", {})
        counts = stats.get("counts", {})
        metrics = stats.get("metrics", {})

        log("  ── Preview ──")
        log_counts(counts)

        avg_old = metrics.get("avgOldPriceCents")
        avg_new = metrics.get("avgNewPriceCents")
        value_change = metrics.get("totalValueChangeCents")
        log(
            f"    Avg old price   : {avg_old:.1f}¢"
            if avg_old
            else "    Avg old price   : ?"
        )
        log(
            f"    Avg new price   : {avg_new:.1f}¢"
            if avg_new
            else "    Avg new price   : ?"
        )
        log(
            f"    Value change    : {value_change}¢"
            if value_change is not None
            else "    Value change    : ?"
        )
        if data.get("warning"):
            log(f"    ⚠ {data['warning']}")

        successful = counts.get("successfulItems", 0)
        if successful == 0:
            log("  ⏭ Nothing to update")
            return False

        return True
    except requests.exceptions.RequestException as e:
        log(f"  ✗ Preview failed: {e}")
        return True


def update_prices() -> str | None:
    """Submit a bulk price update job. Returns the job ID or None."""
    payload = build_payload()

    try:
        resp = requests.post(
            f"{API_BASE}/inventory/bulk-price",
            headers=api_headers(),
            json=payload,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        job_id = data.get("jobId", "unknown")
        log(f"  ✓ Bulk price job created: {job_id}")
        log(f"    {data.get('message', '')}")
        return job_id
    except requests.exceptions.HTTPError as e:
        log(f"  ✗ API error: {e}")
        if e.response is not None:
            log(f"    {e.response.text[:500]}")
        return None
    except requests.exceptions.RequestException as e:
        log(f"  ✗ Failed: {e}")
        return None


def poll_job(job_id: str):
    """Poll the job until it completes or times out."""
    for _ in range(60):  # up to 5 minutes (60 × 5s)
        time.sleep(5)
        try:
            resp = requests.get(
                f"{API_BASE}/inventory/bulk-price/jobs/{job_id}",
                headers=api_headers(),
                timeout=15,
            )
            resp.raise_for_status()
            job = resp.json().get("job", {})
            status = job.get("status", "unknown")
            processed = job.get("processed_items", 0)
            total = job.get("total_items", "?")
            successful = job.get("successful_items", 0)
            skipped = job.get("skipped_items", 0)
            failed = job.get("failed_items", 0)

            if status in ("completed", "failed"):
                log(
                    f"  Job {status}: {successful} updated, "
                    f"{skipped} skipped, {failed} failed (of {total})"
                )
                return
            log(f"  Job {status}: {processed}/{total} processed...")
        except requests.exceptions.RequestException as e:
            log(f"  ✗ Poll error: {e}")

    log("  Job still running after 5 minutes — will check next cycle")


# ─── MAIN LOOP ────────────────────────────────────────────────────────────────


def main():
    """Run the price-update loop on the configured interval."""
    log("=" * 50)
    log("  ManaPool Price Updater")
    log("  Strategy : market_low_percentage")
    log(f"  Modifier : {PRICE_MODIFIER}%")
    log(f"  Max chg  : {MAX_CHANGE_PCT}%")
    log(f"  Min conf : {MIN_CONFIDENCE if MIN_CONFIDENCE > 0 else 'off'}")
    log(
        f"  Min other: {MIN_OTHER_LISTINGS} competing listing(s)"
        if MIN_OTHER_LISTINGS > 0
        else "  Min other: off"
    )
    log(f"  Round to : {ROUND_TO}¢")
    log(f"  Interval : every {UPDATE_INTERVAL}s")
    log("=" * 50)

    while True:
        log("Starting price update...")
        should_proceed = run_preview()
        if not should_proceed:
            log(f"Next update in {UPDATE_INTERVAL}s")
            time.sleep(UPDATE_INTERVAL)
            continue
        job_id = update_prices()
        if job_id:
            poll_job(job_id)
        log(f"Next update in {UPDATE_INTERVAL}s")
        time.sleep(UPDATE_INTERVAL)


if __name__ == "__main__":
    main()
