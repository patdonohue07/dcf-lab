# DCF Lab

A page for the industrials sleeve, built for teammates who have never done quant work. It has three tabs:

- **Odds**: drop in each analyst's DCF (Excel or CSV). The page reruns it 5,000 times with its guesses nudged within the
  analyst's own bear-to-bull range and shows how often the stock comes out worth more than today's live price, and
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
  required return) against the company's last three years of revenue and cash-flow growth, and how bumpy the stock has been.

DCF files are read only in the visitor's browser; nothing is uploaded. The numbers read from them and the holdings are
saved only in the visitor's own browser.

## How the prices stay fresh

`.github/workflows/prices.yml` runs `scripts/fetch_prices.py` on GitHub every 30 minutes on weekdays (about 8 AM to 5:30 PM ET
in winter, an hour later in summer). Each run fetches current prices for every ticker in `tickers.txt` from Yahoo Finance and,
once per trading day after the close, two years of daily adjusted closes; once a week it also fetches each company's reported
free cash flow, revenue, debt, cash, shares and interest, plus the 10-year Treasury yield every run. It then republishes the site to GitHub Pages. No
computer needs to be on. A push to `main` or **Actions → prices → Run workflow** publishes right away.

## Covering another stock

Add its Yahoo symbol to `tickers.txt` (class shares use a dash, as in `BRK-B`) and commit. The next run fetches it. The list is the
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
