# ManaPool Automations — Portainer Setup Guide

This stack runs four services on your TrueNAS server via Portainer:

- **manapool-cups** — Network print server (CUPS) that receives print jobs from the
  printer container and sends them to your physical printer.
- **manapool-printer** — Polls the ManaPool API for new orders and prints a
  packing slip for each one via CUPS.
- **manapool-pricer** — Reprices all singles in your inventory every 4 hours
  using the market low percentage strategy.
- **manapool-deals** — Scans the ManaPool marketplace for singles listed well
  below market value and posts new deals to the logs and (optionally) Discord.

No inbound webhooks, no open ports, no tunnel — the automation services only
make outbound API calls.

---

## Files — copy all to your server

Put these in a directory on your server (e.g. a TrueNAS configs dataset).
Update the absolute paths in `docker-compose.yml` to match your chosen location:

```
/mnt/tank/configs/manapool-automations/
  ├── Dockerfile            # Image for manapool-printer (Python + Playwright + CUPS)
  ├── Dockerfile.pricer     # Image for manapool-pricer  (Python + requests)
  ├── Dockerfile.deals      # Image for manapool-deals   (Python + requests)
  ├── docker-compose.yml
  ├── cupsd.conf            # Custom CUPS config (allows unauthenticated printing)
  ├── requirements.txt
  ├── print_server.py
  ├── packing_slip.html
  ├── price_updater.py
  └── deal_finder.py
```

---

## Step 1 — Build the images

SSH into your server and build the images:

```bash
cd /mnt/tank/configs/manapool-automations
sudo docker build -t manapool-printer .
sudo docker build -t manapool-pricer -f Dockerfile.pricer .
sudo docker build -t manapool-deals -f Dockerfile.deals .
```

---

## Step 2 — Deploy the stack in Portainer

1. Log into Portainer
2. Select your Docker environment
3. Go to **Stacks → Add stack**
4. Name it `manapool-automations`
5. Select **Web editor**
6. Paste the contents of `docker-compose.yml` into the editor
7. Scroll down to **Environment variables** and add:

| Variable                | Value                                   |
| ----------------------- | --------------------------------------- |
| `MANAPOOL_API_KEY`      | Your ManaPool API access token          |
| `MANAPOOL_EMAIL`        | Your ManaPool account email             |
| `PRINTER_NAME`          | Your CUPS printer name                  |
| `POLL_INTERVAL`         | `3600` (seconds between order checks)   |
| `SELLER_NAME`           | Your store name (shown on packing slip) |
| `PRICE_UPDATE_INTERVAL` | `14400` (seconds between reprices)      |
| `PRICE_MODIFIER`        | `-1` (% relative to market low)         |
| `MIN_CONFIDENCE`        | `0` (0-1, minimum market confidence; `0` = off) |
| `MIN_OTHER_LISTINGS`    | `1` (skip cards with fewer competing listings, so a card only you sell keeps its price; `0` = off) |
| `MAX_CHANGE_PCT`        | `15` (max % price move per card, up or down; `MAX_REDUCTION_PCT` still works) |
| `TZ`                    | `America/New_York` (container timezone) |

   **manapool-deals** needs no ManaPool API key (unless you use the buy list,
   below), and all of its settings are
   optional (defaults shown below). Add `DISCORD_WEBHOOK_URL` to get alerts in
   Discord; without it, deals only appear in the container logs.

   A card counts as a deal when its cheapest English listing (in the chosen
   condition) is at least `DEAL_MIN_DISCOUNT_PCT` below both ManaPool's market
   price and the median of its recent ManaPool sales. The sales check filters
   out cards whose market price is stale. A deal that isn't also that far
   below the latest day's sales is still posted, in orange with a "price may
   be falling" warning: a median lags behind a crashing price, but the latest
   sale shows it straight away. (It is only a warning because a copy of a
   mistakenly priced listing selling looks the same. Buy list matches are
   skipped instead.) Each card is reported once, and again only if its price
   drops another `DEAL_REALERT_DROP_PCT`.

   Prices are only compared within the same finish and foil type. Special
   foils (surge, galaxy, etc.) are separate cards on ManaPool, and TCGPlayer
   prices are only used when they come from the same TCGPlayer product.
   ManaPool has no market price for etched foils, so etched listings are
   priced against TCGPlayer's etched price (via Scryfall) instead.

| Variable                 | Value                                                                  |
| ------------------------ | ---------------------------------------------------------------------- |
| `DISCORD_WEBHOOK_URL`    | Your Discord webhook URL (blank = logs only)                           |
| `DEAL_CHECK_INTERVAL`    | `900` (seconds between checks; prices refresh about every 30 minutes)  |
| `DEAL_MIN_DISCOUNT_PCT`  | `30` (% below market and recent sales to count as a deal)              |
| `DEAL_MIN_MARKET_PRICE`  | `5` (dollars; ignore cards with a lower market price)                  |
| `DEAL_CONDITION`         | `NM` (Near Mint only), or `LP` for Lightly Played or better            |
| `DEAL_INCLUDE_FOILS`     | `true` (also check foil and etched foil prices)                        |
| `DEAL_MIN_RECENT_SALES`  | `3` (sales needed to confirm a deal; `0` turns the check off)          |
| `DEAL_SALES_WINDOW_DAYS` | `90` (only count sales from the last N days)                           |
| `DEAL_CHECK_LATEST_SALE` | `true` (warn when a deal isn't also below the latest day's sales, as its price may be falling; works even with `DEAL_MIN_RECENT_SALES=0`) |
| `DEAL_MAX_ALERTS`        | `50` (max new deals per check, rest come next check; `0` = no limit)   |
| `DEAL_REALERT_DROP_PCT`  | `15` (re-alert a card only after its price drops this % below the last alert) |

   To create a Discord webhook, open **Server Settings → Integrations →
   Webhooks → New Webhook** in Discord, pick a channel, and click
   **Copy Webhook URL**. Treat the URL like a password.

   **Buy list (optional).** manapool-deals can also watch for specific cards
   and ping you when one is listed far enough below market. Put a buy list at
   `data/buy_list.json` (the `/data` volume), for example:

   ```json
   [
     { "name": "Urborg, Tomb of Yawgmoth", "min_discount_pct": 50 },
     { "name": "Sol Ring", "min_discount_pct": 40, "quantity": 4,
       "max_price": 3, "finish": "nonfoil", "condition": "NM" }
   ]
   ```

   | Field              | Meaning                                                                 |
   | ------------------ | ----------------------------------------------------------------------- |
   | `name`             | Card name (required). Every printing of the card counts.               |
   | `min_discount_pct` | % below market, recent sales and TCGPlayer to match (default `DEAL_MIN_DISCOUNT_PCT`) |
   | `quantity`         | Copies wanted; only used for automatic buying, which stops once reached (default `1`) |
   | `max_price`        | Most dollars to pay per copy, shipping included (optional)             |
   | `finish`           | `any`, `nonfoil` or `foil` (foil includes etched) (default `any`)      |
   | `condition`        | `LP` (Lightly Played or better, so NM or LP) or `NM` (default `LP`)    |

   The file is re-read on every check, so edits apply without a restart.
   Buy list cards ignore `DEAL_MIN_MARKET_PRICE` and `DEAL_CONDITION`. Foil
   entries need `DEAL_INCLUDE_FOILS=true`.

   When a card matches, the optimizer finds the cheapest English listings of
   that printing. It only counts if the price **with shipping and the 4.2%
   buyer fee** is still `min_discount_pct` below the lowest of market, recent
   sales and TCGPlayer (and under `max_price`). Cards that only fail because
   of shipping are tried **together**: if one seller has several of your
   matches and the order as a whole meets every card's limit, they're posted
   as one bundle to buy together. A match is posted to Discord in its own
   purple **BUY NOW by card** message, pinging `DISCORD_BUY_MENTION`, with
   the estimated total. Open the link and check out by card on ManaPool.

   Buy list cards that don't meet their limit are **never posted**, only
   noted in the container logs. Each listing is checked once. The optimizer
   is rate limited, so at most `DEAL_BUY_MAX_LOOKUPS` matches are priced per
   check and the rest wait for the next one; matches that obviously can't
   cover shipping are skipped without using a lookup. Keep an entry on the
   list until you've bought what you want, then remove it.

   **Automatic buying (store credit only).** The ManaPool API can only pay
   with store credit, not a card. With `DEAL_AUTOBUY=true`, matches are bought
   automatically with your credit balance (no buyer fee), within the spending
   limits below, and posted in gold. Purchases are recorded in
   `data/buy_list_state.json`.

| Variable                 | Value                                                                  |
| ------------------------ | ---------------------------------------------------------------------- |
| `MANAPOOL_API_KEY`, `MANAPOOL_EMAIL` | Needed to price matches (same as above)                    |
| `DISCORD_BUY_MENTION`    | Who to ping for buy list matches: your Discord user ID (a number), or `@here`, or `<@&ROLE_ID>` (blank = no ping) |
| `DEAL_AUTOBUY`           | `false` (post matches to buy by card). `true` buys with store credit   |
| `DEAL_BUY_MAX_LOOKUPS`   | `5` (most optimizer lookups per check; the optimizer is rate limited)  |
| `DEAL_AUTOBUY_MAX_ORDER` | `25` (autobuy only: most dollars one order may cost, tax included; `0` = no limit) |
| `DEAL_AUTOBUY_MAX_DAILY` | `100` (autobuy only: most dollars spent in any 24 hours; `0` = no limit) |
| `BUYER_NAME`, `BUYER_ADDRESS_LINE1`, `BUYER_ADDRESS_LINE2`, `BUYER_CITY`, `BUYER_STATE`, `BUYER_POSTAL_CODE`, `BUYER_COUNTRY` | Autobuy only: shipping and billing address (country `US` or `CA`; line 2 optional) |

   To find your Discord user ID, turn on **User Settings → Advanced →
   Developer Mode**, then right-click your name and choose **Copy User ID**.

8. Click **Deploy the stack**

---

## Step 3 — Add your network printer to the CUPS container

Once the stack is running, open the CUPS web interface at:

```
http://YOUR-SERVER-IP:631
```

The custom `cupsd.conf` disables authentication for printing and disables HTTPS
redirects, so the web UI should be accessible without SSL.

**Add the printer via CLI (recommended):**

```bash
docker exec manapool-cups lpadmin -p <printer_name> -E -v socket://PRINTER-IP:9100 -m raw
docker exec manapool-cups lpoptions -d <printer_name>
```

Replace `PRINTER-IP` with your printer's IP and `<printer_name>` with your
desired printer name (must match the `PRINTER_NAME` env var).

**Or via the web UI:**

1. Go to **Administration → Add Printer**
2. Select **AppSocket/HP JetDirect** and enter `socket://PRINTER-IP:9100`
3. Name it to match your `PRINTER_NAME` env var

> **Note:** If CUPS sub-pages don't load, the `cups_config` volume may have
> stale data. Delete the volume in Portainer and redeploy the stack.

---

## Step 4 — Verify it's working

### Printer container

In Portainer, open the **manapool-printer** container logs.
You should see it checking for orders every 3600 seconds:

```
[2026-05-15 10:00:00] ManaPool Auto-Print — polling mode
[2026-05-15 10:00:00]   Printer : <printer_name>
[2026-05-15 10:00:00]   Interval: every 3600s
[2026-05-15 10:00:00] Loaded 0 previously printed order(s)
[2026-05-15 10:00:00] Checking for new orders...
[2026-05-15 10:00:01] No new orders.
```

When an order comes in:

```
[2026-05-15 10:01:00] Checking for new orders...
[2026-05-15 10:01:00] Found 1 new order(s)!
[2026-05-15 10:01:00]   Fetching detail for order abc-123...
[2026-05-15 10:01:02]   ✓ Printed order abc-123
```

### Pricer container

Open the **manapool-pricer** container logs:

```
[2026-05-15 17:28:50] ==================================================
[2026-05-15 17:28:50]   ManaPool Price Updater
[2026-05-15 17:28:50]   Strategy : market_low_percentage
[2026-05-15 17:28:50]   Modifier : -1.0%
[2026-05-15 17:28:50]   Max chg  : 15%
[2026-05-15 17:28:50]   Min conf : off
[2026-05-15 17:28:50]   Min other: 1 competing listing(s)
[2026-05-15 17:28:50]   Round to : 1¢
[2026-05-15 17:28:50]   Interval : every 14400s
[2026-05-15 17:28:50] ==================================================
[2026-05-15 17:28:50] Starting price update...
[2026-05-15 17:28:50]   ── Preview ──
[2026-05-15 17:28:50]     Total items     : 1939
[2026-05-15 17:28:50]     Would update    : 8
...
[2026-05-15 17:28:56]   Job completed: 8 updated, 1931 skipped, 0 failed
```

### Deals container

Open the **manapool-deals** container logs:

```
[2026-05-15 17:30:00] ==================================================
[2026-05-15 17:30:00]   ManaPool Deal Finder
[2026-05-15 17:30:00]   Discount : ≥30% below market
[2026-05-15 17:30:00]   Min mkt  : $5.00
[2026-05-15 17:30:00]   Cards    : NM, non-foil + foil
[2026-05-15 17:30:00]   Sales    : ≥3 in last 90 days
[2026-05-15 17:30:00]   Alerts   : Discord + logs
[2026-05-15 17:30:00]   Interval : every 900s
[2026-05-15 17:30:00] ==================================================
[2026-05-15 17:30:00] Loaded 0 previously alerted deal(s)
[2026-05-15 17:30:00] Checking for deals...
[2026-05-15 17:30:03]   Scanned 107,425 cards (prices as of 2026-05-15T21:00:48.752Z)
[2026-05-15 17:30:03]   294 listing(s) at least 30% below market
[2026-05-15 17:30:05]   54 confirmed by recent sales
[2026-05-15 17:30:05]   Found 50 new deal(s)!
[2026-05-15 17:30:05]     ★ 64% below market: Heroic Intervention [SLC #66] NM Foil — $12.35 vs $34.43 (median of 3 recent sales: $42.58)  https://manapool.com/card/slc/66/heroic-intervention
...
[2026-05-15 17:30:16]   ✓ Posted 50 deal(s) to Discord
```

Later checks only report deals that haven't been reported yet. Between price
refreshes, a check just logs `Price export unchanged since last check.`

---

## Updating the app

If you edit any Python or HTML files:

1. SCP the changed file(s) to `/mnt/tank/configs/manapool-automations/` on your server
2. SSH in and rebuild the affected image:
   ```bash
   # For print_server.py or packing_slip.html changes:
   sudo docker build -t manapool-printer .
   # For price_updater.py changes:
   sudo docker build -t manapool-pricer -f Dockerfile.pricer .
   # For deal_finder.py changes:
   sudo docker build -t manapool-deals -f Dockerfile.deals .
   ```
3. In Portainer: open the stack → click **Update the stack**
   - Leave **Re-pull image** **unchecked** (these are local images)

---

## Troubleshooting

| Symptom                                         | Fix                                                                                                   |
| ----------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| Container keeps restarting                      | Check logs in Portainer for Python errors                                                             |
| "lp: Unauthorized" in logs                      | Delete the `cups_config` volume and redeploy — the custom `cupsd.conf` needs a fresh volume           |
| "lp failed" in logs                             | Run `docker exec manapool-cups lpstat -a` — confirm printer name matches exactly                      |
| CUPS web UI sub-pages don't load                | Delete `cups_config` volume and redeploy; ensure `cupsd.conf` has `DefaultEncryption Never`           |
| Orders not being detected                       | Check API key and email are correct in Portainer env vars                                             |
| Already-printed orders reprinting after restart | The `/data` volume persists the seen list — check the bind mount exists                               |
| Failed orders not retrying                      | They will retry on the next poll cycle automatically                                                  |
| Pricer skipping all items                       | Check the preview's skip counts. `MIN_CONFIDENCE` above `0` skips cheap singles (no confidence data)  |
| Portainer 500 error on stack update             | Make sure **Re-pull image** is unchecked — these are locally-built images; remove `build:` directives |
| Deal finder posts nothing new                   | Only new deals are posted. For more, lower `DEAL_MIN_DISCOUNT_PCT` or `DEAL_MIN_RECENT_SALES`         |
| Discord deal alerts not arriving                | Check the deals logs for Discord errors and re-copy the webhook URL; unsent deals are retried         |
| Deals re-posted after a restart                 | Alerted deals are saved in `/data/deal_alerts.json` — check the bind mount exists                     |
