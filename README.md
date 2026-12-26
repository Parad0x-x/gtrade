# gtrade

A small local engine that watches a spot crypto portfolio and proposes hedges when it falls or gets too volatile.
Real trades are off until you turn them on. Until then every hedge is a message with the exact order, and you decide.
Built to be run by Grok Bot on its own computer (see `GROK_BOT_PROMPT.md`), but it is plain Python and runs anywhere.

The app is called gtrade. The code, this folder and the source commands keep the working name, `hedge_desk`.

## How a poll works

Each poll moves left to right through seats. Any seat can stop it, and every stop is logged with a reason.
Missing data is always a stop, never a pass.

1. **WATCHER** reads `portfolio.csv` and 31 daily closes per coin (Binance, falling back to Coinbase).
2. **MEASURE** computes value, 30d beta to BTC, drawdown from the rolling 30d peak and 7d annualized vol.
3. **TRIGGER** fires on drawdown over `DRAWDOWN_TRIGGER_PCT` or vol over `VOL_TRIGGER_PCT`; otherwise logs "calm".
4. **HEDGER** sizes the hedge: `HEDGE_RATIO` x beta-weighted book, as a BTC or ETH perp short, or a rotation into USDC.
5. **RISK** caps it at `MAX_HEDGE_PCT` of the book, refuses when short funding costs more than `MAX_FUNDING_APR`,
   allows one open hedge at a time and `DAILY_MAX_PROPOSALS` a day, and proposes the unwind once drawdown recovers below `UNWIND_PCT`.
6. **PUSH** sends the proposal to Telegram (or prints it). PAPER messages start with `PAPER · `.

PAPER mode books simulated hedges in SQLite so the report shows hedged vs unhedged equity.
LIVE mode needs 72 hours of continuous PAPER coverage in the db and you typing `LIVE ON` at the prompt. LIVE mode in the terminal sends
proposals only; real orders come only through the page, see Real trades on Coinbase.

In `settings.grok.txt`, `MIN_HOLD_H 24` blocks a model's early PAPER close unless the sold coins fall more than 2.4%
or rise at least 2.4% (`HOLD_STOP_PCT`). Neither move forces a close. The profit threshold uses twice `PAPER_FEE_PCT`,
with 1.2% per side when it is zero. `OWN_RECORD 1` shows Grok its lifetime results and last 10 closed hedges with
estimated fees listed separately. All three settings default to zero, and the PAPER book still records gross results here.

## Install on Windows without Python or Node.js

`installer/dist/gtrade-Setup.exe` installs the app for one Windows login, with no administrator rights. It opens in the browser, keeps
running next to the clock, and starts with Windows if the box is left ticked. 64-bit Windows 10 or 11 only. Version 0.1.0, a test build.

- **Inside:** the app, Python 3.14.11 and Node.js 26.15.0, both official downloads. They are private to the app and change nothing else on the PC.
- **Not inside:** the Grok Bot link. The simple rules decide, which is free and sends nobody's balances to an AI service.
- **Program:** `%LOCALAPPDATA%\Programs\gtrade`. **Data:** `%LOCALAPPDATA%\gtrade` (paper books, trades, the encrypted connection and `desk.log`).
  Updating means running a newer Setup. Updates and uninstall keep the data, unless the person ticks the box to delete it.
- **Port:** the first free one from 8050 up, so it can run beside a desk started from source on 8040.
- **Uninstall:** Windows Settings, Apps, gtrade.
- **Not signed.** Windows will show "Windows protected your PC" (More info, Run anyway). A PC with Smart App Control on may block it
  with no way past. Signing costs money and has not been bought.
- The program folder's `settings.txt` is replaced by updates. Until Coinbase is connected the page shows made-up sample coins.

Build and test (needs this repo, Windows and internet; the test also needs Python):

```
powershell -ExecutionPolicy Bypass -File installer\build.ps1
python installer\e2e.py
```

No build tool was added. `build.ps1` uses PowerShell and the C# compiler that come with Windows, and stops if a download does not match
its pinned hash. `e2e.py` installs into a throwaway profile on this PC with Python and Node.js off PATH and a fake Coinbase. It is not a
second-PC test; for that see `docs/SECOND_PC_TEST.md`.

The installer uses Python 3.14 because 3.13 no longer gets Windows builds with security fixes. The source still runs on 3.13.

## The app

```
python -m hedge_desk app                                  # http://localhost:8040, polls every POLL_S
python -m hedge_desk app --settings settings.small.txt    # small books (under ~$100): hedge into USDC
```

One page: live prices, book value, drawdown and volatility against their triggers, hedged vs unhedged equity,
the latest poll's path through the checks, the open hedge, holdings and the activity log. Poll now runs a poll on demand.
Run the app instead of `run`, not both. LIVE polls stay in the terminal, because LIVE ON is typed, never clicked.

It listens on localhost only. `--host 0.0.0.0` opens it to your network (e.g. your phone on the same Wi-Fi) with
no login, so use that only on a network you trust.

To open it from your own other devices, use Tailscale Serve. The desk stays on localhost, and only devices signed in to your
Tailscale network can reach it. Anyone on that network can use the whole page, including Connections and trades. Add
`"remote_host": "<pc>.<tailnet>.ts.net"` to `connections.json`, restart the desk, then run
`tailscale serve --bg --http=80 8040` and open `http://<pc>.<tailnet>.ts.net` (or the short `http://<pc>`). Tailscale encrypts the traffic. To turn it off: `tailscale serve reset`. Never use `tailscale funnel`, which is public.

### Connect your own accounts

Anyone can run the desk on their own Windows PC with their own accounts. Needs Python 3.13 and Node.js 22 or newer. Start the
app and open Connections at the top of the page.

- **Coinbase, view only to start.** The user creates their own API key (View permission, ECDSA) and picks the file in the page. Coinbase
  itself reports what the key may do: if it can trade or transfer, or that cannot be confirmed, it is refused, and this is
  checked again at every poll. The key is encrypted with Windows
  DPAPI for that Windows login in `connections.json` (gitignored), and is never logged, shown again or sent anywhere else.
  Cash, dust under $1 and coins without a month of prices are left out; staked coins may not appear. Holdings are read every
  poll, so a deposit, trade or reward starts a new baseline.
- **Grok Bot: not available.** Its rules appear to ban the scripted window control a link would need, so it is left out of the public repo and the installer.
- Each combination of holdings source and engine keeps its own paper book file, and so does each Coinbase portfolio.

Routes, on this PC only: POST `/api/connect/coinbase`, `/coinbase/off`, `/trading`, `/auto`, `/grok/bots`, `/grok`, `/grok/off`, and
`/api/trade/review`, `/api/trade/approve`.

### Real trades on Coinbase (off by default)

Turning it on needs 72 hours of PAPER coverage on that person's own Coinbase book, `LIVE ON` typed in the page, and a second key
from the same portfolio with View and Trade but not Transfer. To turn it off, disconnect Coinbase.

**Approve each one (the default once trading is on).** Review trade asks Coinbase for the exact price and fee and sends nothing;
Approve and send works once, within 2 minutes, and only while the desk still holds that hedge. This also works in automatic mode.

**Automatic (Trade automatically, confirmed in the page).** After each poll with good data the desk copies a hedge it opened in the last 15
minutes, once, and buys back when that same hedge closes. Older hedges are never copied. Problems show on the page and go to
Telegram if it is set up. The desk must be running to buy back: if the PC is off or asleep, the real hedge stays open.

While trading is on, a red banner says real money is on, with Stop automatic trading when that mode is on, and the desk keeps Windows
from sleeping (the screen may still turn off). Shutting the PC down or quitting gtrade still leaves a real hedge open.

Limits in `trade.py`, with the order size and type checked again in `coinbase.mjs`:

- Only sells coins already held for USDC and buys the same coins back with that money. Scan picks are off while trading is on.
- At most $10 open, one hedge at a time, scaled down from the paper size. Parts under $1.10 are skipped.
- 4 trades a day, with one always kept for buying back. After a $2 loss, fees included, no new trades. Buying back by hand is
  never blocked by a limit; automatic mode stops at 4 and tries again the next day (UTC).
- Orders are `sor_limit_ioc` at 1% from the shown price: they fill at once at that price or better, and the rest is cancelled.
- Each order is written to `trades.db` before it is sent. If the answer is lost, it is looked up, never sent again, and polls and new
  trades wait until it is known.

Fees are about 1% each way on small orders, so a $10 round trip costs roughly $0.20. The hedge has to save more than that.
Coinbase's side was tested with a stand-in, not with a real order.

### A local model as the engine (PAPER only, free)

`start-local.cmd` runs a test desk at http://localhost:8041 where a model on this PC makes the hedge call through
[Ollama](https://ollama.com), and a second one in the background that uses the simple rules, so the two can be compared.
Needs Ollama running and `ollama pull gemma3:12b` (8 GB). `GROK_BOT ollama:<model>` in `settings.local.txt` picks the model.

The model replaces the TRIGGER rule. It gets the numbers (holdings, prices, drawdown, vol, open hedge) every `GROK_EVERY_S`, and at
once when a trigger flips. It answers hedge, hold or close, with a size and a reason. Settings named `GROK_` apply to any model.

Every poll also scans all online Coinbase USD markets (about 400 coins, two free calls). Coins under $1M daily volume, dollar
pegs and coins you hold are dropped; the top 8 movers and top 8 by unusual volume, with full price history, go to the model. It may
leave the hedge money in USDC or split it across up to 3 of them. USDC lowers risk; another coin is a bet, not a hedge.

The code still prices the book, caps the size at `MAX_HEDGE_PCT`, allows one hedge at a time and
enforces `DAILY_MAX_PROPOSALS`. No answer, or one that is not the exact JSON asked for, changes nothing and is logged; it
never falls back to the rules. Every call is kept in the `calls` table. LIVE is refused with this engine.

- After three checks in a row without an answer, the page shows a red warning with the reason. The hedge stays as it is.
- Nothing is sent to an AI service, and the model cannot read news.
- It cannot connect accounts or trade. Its data is in `%USERPROFILE%\hedge-desk-local`, apart from the main desk.
- The model stays loaded between checks, because another app on this PC uses the same model all day.
- Compare: `python -m hedge_desk report --db "%USERPROFILE%\hedge-desk-local\local.db"`, then the same with `rules.db`.

### Constant trading test (PAPER only)

With the same Ollama model running, use `start-constant.cmd` in the private checkout and open http://localhost:8042.
The desk keeps its own book in `%USERPROFILE%\hedge-desk-constant` and cannot connect accounts or trade real money.
The launcher creates a missing portfolio of a few dollars split across ETH, LINK, UNI and AAVE.
It leaves an existing portfolio unchanged, including an earlier ETH-only one.

- `ALLOWED_COINS ETH,LINK,UNI,AAVE` limits holdings, model picks and coach training to those four coins.
  A foreign holding stops the poll and is named in the log. BTC is priced only for beta. Other desks omit this
  setting and keep the usual coach training list.
- `RULE_OPENS 1`: when the drawdown (over 5%) or volatility (over 50%) trigger fires and no hedge is open, the desk
  opens one itself, half the book capped at 40%, without asking the model. The model is asked only while a hedge is
  open, to close it. `MIN_HOLD_H 24` and `HOLD_STOP_PCT 2.4` refuse closes before 24 hours unless the hedge is in
  profit after fees or the price rose 2.4% against it, so it cannot reopen and pay fees every few minutes.
- Every two minutes the model can sell up to 40% into USDC, hold or buy back. `GROK_PICKS 0` prevents rotations
  into other coins. The 1,000 daily proposal limit covers all 720 scheduled checks.
- With `INTRADAY 1`, each check includes moves since the previous mark, over 15 minutes and over an hour when
  available. The model sees its last 10 closed hedges and lifetime closed count, wins, losses and net result.
  This history goes into the prompt. The coach still retrains daily.
- The overall score measures dollars gained or lost against holding. It deducts 1.2% per sale and buy-back,
  including the estimated cost to close an open hedge. Fees paid counts only completed transactions.
- The APAC score adds changes in that score across all sessions from 00:00 up to 09:00 UTC (6 PM to 3 AM CST).
  The later mark determines the session. Holdings must match, and gaps over five minutes are skipped.
  Each opening or closing proposal in the session counts as one APAC trade.

### The coach (reinforcement learning)

`coach.py` is a small Q-learning model in plain Python. It learns when holding a hedge paid off and sends Grok a suggestion with its
own record. It never opens, closes or sends anything; Grok still makes the call.

- **Learns from:** every daily close Coinbase has for 10 large coins (up to 10 years), plus the desk's own daily readings, each
  counted 5 times. Situation: distance below the 30d peak, 7d volatility, 7d and 30d trend, how many of its training coins
  rose over the week (breadth, from the last completed day), and whether a hedge is open.
- **Hedged by default:** it suggests no hedge only where at least 100 past days say that beat hedging by a clear margin.
  Anywhere else it suggests staying hedged. In tests this tied always hedging (about 0.1 to 0.2% a year better) with a much
  smaller worst fall than the earlier version (about 40% instead of 48%).
- **Reward:** the day's growth of the book with the hedge minus without it, after a 1.2% fee each way.
- **Tested** on each of the last 5 years after learning only from the years before. It passes only if it beats never hedging, the
  simple rules, and always hedging by at least 1% a year, so a tie is not a pass. Grok is told when it has not passed. Past results do not promise future ones, and the 10
  coins move together, so the tests are less independent than the day count suggests.
- The app retrains it once a day into `coach.json` (gitignored). A model over a week old is ignored.

```
python -m hedge_desk coach --settings settings.grok.txt --db grok.db    # train now and print the tests
```

### Vercel (private preview)

`api/index.py` serves the same API as one Vercel function (`/api/state`, `/api/poll`, `/api/flat/<id>`), and
`vercel.json` serves the page. There is no loop: opening the page polls once POLL_S has passed. It reads
`deploy/seed.db` (a copy of `grok.db`) and `deploy/portfolio.csv`, both gitignored, and writes to `/tmp`, which resets
on a cold start, so new polls there are not kept. It is not a 72h paper run. Grok Bot cannot be reached from there, so prices update but the hedge never changes, and there are no connections or real trades. Deploy with `vercel deploy` (preview
only, behind Vercel login). Never use `--prod` and never add a production alias, because on Hobby production
domains are public. `git.deploymentEnabled` is false because a push to `main` would otherwise deploy to production and
recreate that public domain. No env vars, no paid service.

## Setup

Python 3.13, standard library only, no install step.

```
copy portfolio.example.csv portfolio.csv   # then put your real holdings in it
python -m unittest                          # no external network
python -m hedge_desk once                   # one poll
python -m hedge_desk run                    # poll every POLL_S seconds
python -m hedge_desk report                 # last 24h: proposals, stops by reason, hedged vs unhedged PnL
python -m hedge_desk flat <id>              # LIVE only: you closed the hedge yourself, free the slot
```

`--db` (default `hedge.db`), `--portfolio` (default `portfolio.csv`) and `--settings` (default `settings.txt`) override paths. Settings live in `settings.txt`; restart after edits.

## License

MIT, see `LICENSE`. No warranty. This is not financial advice, and real trades can lose money.

## Env vars

| Name | Needed | What |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | optional | bot token from @BotFather; unset means print to stdout |
| `TELEGRAM_CHAT_ID` | optional | your chat id with that bot |

## Data sources (all free, public, rate limited, no keys)

- Prices: Binance spot klines, fallback Coinbase Exchange candles with today's price from the last Coinbase trade (refused if over 5 minutes old)
- Funding: Binance futures premiumIndex, fallback OKX public funding-rate
- Notifications: Telegram Bot API

Binance is geo-blocked in the US; the fallbacks cover that.

## Limits

- Beta and vol use 30 and 7 daily closes; a fresh portfolio has no peak history beyond those closes.
- Coins without a Binance USDT or Coinbase USD market get stopped as "no data".
- PAPER fills use the last price without slippage. Fees default to zero unless `PAPER_FEE_PCT` is set (0 to 5).
