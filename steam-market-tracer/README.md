Claude AI Chat: https://claude.ai/share/7342d28f-f647-47bd-994d-8d2e4c423244

# Steam Market tracker

One Python file that watches Steam Community Market prices, alerts you when they cross your targets, tracks what you own, and keeps the history. Python 3.9 or newer, nothing to install. It is read-only: it never logs in, never uses cookies or your account, and never buys or sells anything.

## What you get

- **Price tracking.** Lowest listing, 24-hour median and volume for every watched item, stored in SQLite (`market.db`).
- **Alerts.** Buy and sell targets, percentage moves, dips and spikes against a recent average, order-book flip margins, and take-profit and stop-loss levels on what you hold. Pushed to Discord, Slack, Telegram, ntfy, email or any webhook.
- **Holdings.** Record purchases and sales; see profit or loss after Steam's fees, your break-even listing price and realised profit.
- **Order book.** Best buy and sell orders, the spread, and what a flip would actually keep after fees.
- **Dashboard.** `report.html` with sparklines, holdings, inventory value and recent alerts. It reloads itself every five minutes.
- **Inventory value.** Prices a public inventory at the lowest listing, saves snapshots, and shows what changed since the last one.
- **Daily digest, movers and fee calculator.**

## Quick start

```
python steam_market.py add "https://steamcommunity.com/market/listings/730/Fracture%20Case" --buy-below 0.60
python steam_market.py add 440 "Mann Co. Supply Crate Key" --sell-above 2.50 --move-pct 8 --dip-pct 6
python steam_market.py hold add fracture --qty 100 --cost 0.55 --take-profit 20 --stop-loss 15
python steam_market.py check --report
python steam_market.py watch --every 30 --report
```

`add` looks the item up once, so a misspelt name is caught straight away. Pasting the listing URL is the easiest way to get the name exactly right. You can also copy `watchlist.example.json` to `watchlist.json` and edit it by hand.

Everything the tool creates (`watchlist.json`, `market.db`, `report.html`, `prices.csv`, `market.lock`) lives next to the script, so the working directory doesn't matter.

**Upgrading from the first version:** your existing `watchlist.json` and `market.db` keep working. New tables and settings are added automatically.

## Commands

| Command | What it does |
|---|---|
| `add <url or appid + name>` | Add an item or update its settings (see the table below) |
| `remove <name>` | Drop an item (its history stays in the database) |
| `status` | Latest price, 24-hour change, targets and, where recorded, bid, ask and spread |
| `check [--report] [--no-notify] [--force]` | One pass: fetch what is due, store it, send alerts |
| `watch [--every MIN] [--report]` | Repeat `check` until you stop it (default every 30 minutes) |
| `history <name> [--days N]` | Min, max, average, sparkline and recent readings |
| `movers [--days N] [--top N]` | Biggest price moves among everything you track, from stored history |
| `hold add / sell / list / remove` | Holdings and profit or loss (see below) |
| `book <name>` | Order book for one item, right now |
| `digest [--days N] [--no-notify]` | Summary of holdings, inventory, movers and alerts, pushed to your channels |
| `alerts [--days N]` | Alerts that fired recently |
| `inventory <steamid64> [--appid 730] [--watch-top N]` | Value a public inventory, save a snapshot, show what changed |
| `report [--days N] [--out FILE]` | Write the HTML dashboard |
| `export [--days N] [--out FILE]` | Stored prices as CSV (opens correctly in Excel) |
| `prune [--keep-days N]` | Thin history older than N days (default 90) to one reading per item per day |
| `fees <price>` or `fees --receive <amount>` | Steam fee maths in either direction |

App ids: 730 CS2, 440 TF2, 570 Dota 2, 753 Steam items (cards, backgrounds), 252490 Rust.

## Settings

Top level of `watchlist.json`:

| Key | Default | Meaning |
|---|---|---|
| `currency` | 1 | Steam currency code: 1 USD, 2 GBP, 3 EUR, 5 RUB, 7 BRL, 8 JPY, 11 MYR, 13 SGD, 20 CAD, 21 AUD, 23 CNY (the full list is `CURRENCIES` in the script). Changing it starts a new price series. |
| `delay_seconds` | 3.5 | Pause between requests. Anything under 3 is raised to 3. |
| `alert_cooldown_hours` | 12 | How often a still-true alert is repeated |
| `move_window_hours` | 24 | Window used by `move_pct` |
| `avg_days` | 7 | History behind the average used by `dip_pct` and `spike_pct` |
| `min_samples` | 6 | Readings needed inside that window before dip and spike alerts can fire |
| `min_volume` | 0 | Ignore alerts for items that trade fewer than this many per 24 hours |
| `refresh_minutes` | 0 | Fetch each item at most this often. 0 means on every pass. |

Per item, `appid` and `name` are required and everything else is optional. Every top-level value above except `currency`, `delay_seconds` and `alert_cooldown_hours` can be overridden per item.

| Key | Alert | Fires when |
|---|---|---|
| `buy_below` | BUY | the lowest listing is at or below this price |
| `sell_above` | SELL | the lowest listing is at or above this price |
| `move_pct` | MOVE | the price moved this many percent against the earliest reading in the window |
| `dip_pct` | DIP | the price is this many percent under its `avg_days` average |
| `spike_pct` | SPIKE | the price is this many percent over that average |
| `margin_pct` | FLIP | buying at the best bid and selling at the best ask would net this many percent after fees. Turns on order-book polling. |

Also per item: `orders` (record the order book on every check without a margin alert), `nameid` (see Order book), `min_volume`, `move_window_hours`, `avg_days`, `refresh_minutes`.

Each alert fires when its condition becomes true, repeats every `alert_cooldown_hours` while it stays true, and re-arms as soon as it stops being true. `alerts` lists what fired. Thin markets produce noisy lowest prices, so set `min_volume` on anything that doesn't trade much.

## Holdings and profit or loss

```
hold add <listing URL | appid "exact name" | tracked name> --qty 100 --cost 0.55 [--take-profit 20] [--stop-loss 15]
hold sell fracture --qty 40 --listed 0.88          # or --received 0.74, or neither to use the latest stored price
hold list
hold remove fracture                               # forget a holding without recording a sale
```

Each purchase is a lot, and the average cost is taken across lots. `hold list` shows what the position is worth after Steam's fees, the profit or loss against what you paid, and the **break-even listing price**: the lowest price you can list at and still get your average cost back after fees. `hold sell` uses the oldest lots first and logs the realised profit.

`--take-profit` and `--stop-loss` work on the after-fees figure, so a stop-loss at 15 means 15% down after Steam's cut, not on the headline price. `check` prices held items even if they aren't on the watchlist. Valuation is at the lowest listing, so a large stack is optimistic: you cannot sell all of it at that price.

## Order book and flip margin

`book redline` prints the best buy order, the best sell order, the spread, and a flip: place a buy order one tick above the best bid, list one tick under the best ask, and keep what is left after fees. A flip only pays if your buy order fills, which can take a long time or never happen, and most items have no positive margin after a 15% cut. The ones that do tend to be thin.

Order-book data costs extra requests. Steam only shows the item id the endpoint needs inside the listing page, so the first lookup for an item fetches that page (and caches the id), and after that each check costs one more request per item. Turn it on only for items you care about (`orders` or `margin_pct`). If the id can't be found, copy the number from the page source (`Market_LoadOrderSpread( 12345 )`) into the item as `nameid`.

These endpoints are undocumented and are the least battle-tested part of the tool, so run `book <item>` once and compare it with the listing page before trusting alerts built on it. Order books whose prices are wildly off the lowest listing are ignored.

Flip and break-even maths assume a currency with two decimals. For JPY, KRW, VND, IDR, CLP and COP the percentages are close but not exact.

## Alert channels

Alerts always print to the console. To push them elsewhere, create a `.env` file next to the script (and keep it out of version control). Any subset works.

```
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...
TELEGRAM_BOT_TOKEN=123456:ABC...
TELEGRAM_CHAT_ID=123456789
NTFY_TOPIC=pick-a-long-random-topic-name
WEBHOOK_URL=https://example.com/hook          # receives JSON: {"title", "text", "lines"}
SMTP_HOST=smtp.example.com
SMTP_PORT=587                                 # 587 uses STARTTLS, 465 uses SSL
SMTP_USER=you@example.com
SMTP_PASSWORD=app-password
MAIL_FROM=you@example.com                     # optional, defaults to SMTP_USER
MAIL_TO=you@example.com
```

A broken channel is logged and never stops a pass. Each alert includes the listing link, so acting on it is one click.

## Scheduling

Either use `watch`, or run `check` from a scheduler. Don't do both.

Because `check` only fetches items that are due (see `refresh_minutes`), you can run it often and let each item set its own pace. For example, set `"refresh_minutes": 60` at the top level and `10` on the few items you are actively trading, then run `check` every 10 minutes. `--force` ignores the schedule.

Linux or macOS (`crontab -e`):

```
*/10 * * * * /usr/bin/python3 /path/to/steam_market.py check --report >> /path/to/tracker.log 2>&1
0 8 * * *    /usr/bin/python3 /path/to/steam_market.py digest >> /path/to/tracker.log 2>&1
```

Windows Task Scheduler:

```
schtasks /Create /SC MINUTE /MO 10 /TN "SteamMarketTracker" /TR "python C:\path\to\steam_market.py check --report"
schtasks /Create /SC DAILY /ST 08:00 /TN "SteamMarketDigest" /TR "python C:\path\to\steam_market.py digest"
```

Runs that talk to Steam (`check`, each `watch` pass, `inventory`, `book`) take turns using a lock file next to the database. A cron job that starts while another run is still going logs "Skipping this run" and exits cleanly instead of doubling the request rate. A lock left behind by a crash is cleaned up automatically (as soon as its process is gone on Linux and macOS, after two hours on Windows).

## Rate limits and limits of the tool

- Steam rate-limits its market endpoints per IP address, and about 15 to 20 requests a minute is the commonly reported safe pace. The tracker waits 3.5 seconds between requests. On an HTTP 429 it pauses (60 seconds, then 120), and if Steam is still refusing it ends the pass and picks up next time. A 30-item watchlist takes roughly two minutes per pass.
- The limit is shared with everything else on your connection: browser extensions that query the market, other scripts, other people on the same network. If you see 429s, lengthen the intervals or shorten the list.
- `inventory` prices up to 60 new items per run (`--max-fetch`) and reuses prices for three hours (`--max-age`), so a large inventory fills in over a few runs. A snapshot is only saved once every item has a price, so the history never contains partial totals.
- Values are the lowest current listing. Steam and the game publisher usually take about 15% of a sale, so use `fees` and the holdings figures for what you would actually receive.
- These are Steam's undocumented web endpoints and they can change. If prices stop parsing, look at `Steam.fetch_price` and `parse_price` first.
- Buying, listing and trading through your logged-in session is deliberately not included. It needs your session cookies, which are as sensitive as your password, and automating it is the kind of activity that can get a market account restricted.

## Housekeeping

- `prune --keep-days 90` keeps full detail for 90 days and one reading per item per day before that. At one reading an hour for 100 items the database grows by about 115 MB a year (measured), so it is worth running now and then on a big list. A 20-item list grows by about a fifth of that.
- `export` writes prices to CSV; the dashboard and `status` only read the database, so they are always safe to run.

## Troubleshooting

- **"Steam has no market data"**: the name must match the listing exactly, including the wear in brackets and `StatTrak™`. Paste the listing URL instead.
- **`book` says it couldn't find the order-book id**: set `nameid` on the item (see Order book).
- **Inventory is private**: set both your profile and your inventory to Public in Steam's privacy settings, and use the 17-digit SteamID64 (it is in your profile URL if the URL looks like `steamcommunity.com/profiles/7656...`).
- **"another run is in progress"**: a `check`, `watch` pass, `inventory` or `book` is already running. Wait for it, or delete `market.lock` if you are sure nothing is.
- **`CERTIFICATE_VERIFY_FAILED` on macOS**: run `Install Certificates.command` from your Python folder.
- **Dates and times** in the console are your local time; the CSV export is UTC.
