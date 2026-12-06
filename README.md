# DCF Lab

A page for the industrials sleeve, built for teammates who have never done quant work. It has three tabs:

- **Odds**: drop in each analyst's DCF (Excel or CSV). The page reruns it 5,000 times with its guesses nudged up and down,
  mostly within the analyst's own bear-to-bull range, and shows how often the stock comes out worth more than today's live price, and
  what growth today's price assumes. A reality check under each stock compares the DCF's inputs with what the company has
  reported (shares, net debt, free cash flow, past growth) and with a market-based discount rate, flags the ones to question,
  and fixes stale share counts and net debt in one click. The numbers read from each DCF are kept in the visitor's browser,
  and "Copy a link to these results" shares them (not the file) with the group.
- **Allocation**: type what the group holds or plans to buy. Using live prices and two years of daily price moves, it shows
  where the money is, what the mix would have done over the last two years against the S&P 500 and industrials, which stocks
  move together, how much of the group's ups and downs each stock causes, and a steadier split in which every stock carries
  the same share of the swings. "Paste a list" takes a whole list of holdings at once, the ticker box suggests
  company names, and "Copy a link to this plan" shares the holdings in one link.
- **Market check**: no DCF needed. For any stock it shows the last 12 months' free cash flow as a share of its market value
  against the sector median, the yearly cash-flow growth today's price needs for 10 years (a reverse DCF at a market-based
  required return) against the company's revenue and cash-flow growth over up to the last three years, and how bumpy the stock has been.

DCF files are read only in the visitor's browser; nothing is uploaded. The numbers read from them and the holdings are
saved only in the visitor's own browser.

## How the prices stay fresh

`.github/workflows/prices.yml` runs `scripts/fetch_prices.py` on GitHub about every 30 minutes on weekdays (at :17 and :47 past
the hour, about 8 AM to 5:45 PM ET in winter, an hour later in summer). GitHub's scheduler sometimes skips runs, so every tab
shows when its prices are from and warns when they are more than an hour and a half old during the trading day.

Each run first fetches current prices for every ticker in `tickers.txt` from Yahoo Finance, and the 10-year Treasury yield. Then,
within a 12-minute budget, it brings each stock's two years of daily adjusted closes up to the latest close (after 4:15 PM ET)
and refreshes each company's reported free cash flow, revenue, debt, cash, shares, interest and market value once a week.
Anything left over carries on in the next run, so a slow or throttled day never holds up the prices. It then republishes the
site to GitHub Pages. No computer needs to be on. A push to `main` or **Actions → prices → Run workflow** publishes right away.

The job also cleans up a few things in Yahoo's data:
- Financials reported in other currencies are converted to dollars at the current exchange rate.
- A share count that doesn't fit Yahoo's own market value (a split, new shares, or Berkshire's Class A units) is rebuilt from
  that market value.
- Yahoo sometimes sends no market value (on Dec 6, 2026 it sent none to GitHub's server). The last one is then kept for up
  to four months. Without any, the page says when a value comes from the reported share count, leaves out a count that
  can't be right, and doesn't offer that count as a one-click fix. `quotes.json` → `mv` counts how many arrived.
- Zero-volume placeholder days, and the thin first days of a new listing, are left out of the price history.
- A sudden much shorter history (a stock that stopped trading) doesn't replace the cached one.

## Covering another stock

Add its Yahoo symbol to `tickers.txt` (class shares use a dash, as in `BRK-B`) and its sector to `sectors.json` (for example
`"XYZ":{"sector":"Industrials"}`), then commit. The next run fetches it. The list is the
Russell 1000 (the iShares Russell 1000 ETF's holdings, Dec 2, 2026, plus S&P 500 members), a few extra defense and industrial
names, and the SPY and XLI funds used as benchmarks. Refresh it about once a year after Russell's June reconstitution.

## Setup (once)

1. Create an empty public repository named `dcf-lab` on GitHub and push this folder to it.
2. In the repository: **Settings → Pages → Build and deployment → Source: GitHub Actions**.
3. Open **Actions → prices** and run it once, or wait for the next scheduled run. The page then lives at
   `https://<your-user>.github.io/dcf-lab/`.

GitHub pauses scheduled workflows after 60 days without activity in a public repository, so `.github/workflows/keepalive.yml`
commits the date to `.github/keepalive` on the 1st of each month. If prices ever stop updating, open **Actions → prices** and
press **Enable workflow** or **Run workflow**. (Pull before pushing from a computer: those monthly commits land on `main`.)

## Files

- `index.html`: the page (plain HTML and JavaScript; the Excel reader loads from cdnjs).
- `scripts/fetch_prices.py`: the price job (Python standard library only).
- `tickers.txt`: the tickers the job covers. `sectors.json`: names and industries (S&P 500) or sectors (the rest of the Russell 1000).
- Prices come from Yahoo Finance and are for research and discussion only, not investment advice.
