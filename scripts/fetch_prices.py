#!/usr/bin/env python3
"""Fetch Yahoo Finance prices for the DCF Lab site (standard library only).

Every run: current prices for every ticker in tickers.txt (batches of 20) and the 10-year Treasury yield, written to
<out>/data/quotes.json with sector medians of free-cash-flow yield.
Once a week: reported financials per ticker (free cash flow, revenue, debt, cash, shares, interest) to <out>/data/fund/<TICKER>.json.
Once per trading day (after the 4:15 PM ET close, or when the cache is missing): two years of daily adjusted closes
per ticker, kept in <cache>/<TICKER>.json and copied to <out>/data/hist/<TICKER>.json.

    python3 -I scripts/fetch_prices.py --tickers tickers.txt --cache cache/hist --fcache cache/fund --out site
    python3 -I scripts/fetch_prices.py --print-close        # the trading day whose close the history should include
"""
import argparse
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

UA = {'User-Agent': 'research-client/1.0'}
ET = ZoneInfo('America/New_York')
BASE = 'https://query1.finance.yahoo.com'


def get(url, tries=3):
    for k in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            time.sleep((6 if e.code == 429 else 1) * (k + 1))
        except Exception:  # noqa: BLE001  (timeouts, resets: retry)
            time.sleep(1 + k)
    return None


def last_close(now=None):
    """The latest weekday whose 4:15 PM ET close has passed (holidays just repeat the previous close)."""
    now = now or datetime.now(ET)
    d = now.date()
    if now.weekday() >= 5 or (now.hour, now.minute) < (16, 15):
        d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.isoformat()


def history(t):
    j = get(f'{BASE}/v8/finance/chart/{t}?range=2y&interval=1d&events=div%2Csplits')
    try:
        r = j['chart']['result'][0]
        ts, adj = r['timestamp'], r['indicators']['adjclose'][0]['adjclose']
    except (TypeError, KeyError, IndexError):
        return None
    rows = [(datetime.fromtimestamp(x, ET).date().isoformat(), round(c, 4)) for x, c in zip(ts, adj) if c is not None and c > 0]
    if rows and rows[-1][0] > last_close():          # today's bar before the 4:15 PM ET close is not a close yet
        rows.pop()
    meta = r.get('meta', {})
    return {'t': t, 'name': meta.get('longName') or meta.get('shortName') or t, 'cur': meta.get('currency'),
            'd': [d for d, _ in rows], 'c': [c for _, c in rows]}


FTYPES = ['annualFreeCashFlow', 'trailingFreeCashFlow', 'annualTotalRevenue', 'quarterlyTotalDebt', 'annualTotalDebt',
          'quarterlyCashCashEquivalentsAndShortTermInvestments', 'annualCashCashEquivalentsAndShortTermInvestments',
          'quarterlyOrdinarySharesNumber', 'annualDilutedAverageShares', 'trailingInterestExpense', 'annualInterestExpense']


def fundamentals(t):
    """Reported financials from Yahoo's fundamentals timeseries: [date, value] pairs, newest last."""
    j = get(f'{BASE}/ws/fundamentals-timeseries/v1/finance/timeseries/{t}?symbol={t}&type={",".join(FTYPES)}'
            f'&period1=1420070400&period2={int(time.time()) + 86400}')
    try:
        res = j['timeseries']['result']
    except (TypeError, KeyError):
        return None
    got = {}
    for r in res:
        k = (r.get('meta') or {}).get('type', [None])[0]
        pts = [(v['asOfDate'], v['reportedValue']['raw']) for v in (r.get(k) or []) if v and v.get('reportedValue')]
        if k and pts:
            got[k] = sorted(pts)
    last = lambda *ks: next((got[k][-1] for k in ks if got.get(k)), None)
    out = {'t': t, 'fcf': got.get('annualFreeCashFlow', []), 'fcfTTM': last('trailingFreeCashFlow', 'annualFreeCashFlow'),
           'rev': got.get('annualTotalRevenue', []), 'debt': last('quarterlyTotalDebt', 'annualTotalDebt'),
           'cash': last('quarterlyCashCashEquivalentsAndShortTermInvestments', 'annualCashCashEquivalentsAndShortTermInvestments'),
           'shares': last('quarterlyOrdinarySharesNumber', 'annualDilutedAverageShares'),
           'int': last('trailingInterestExpense', 'annualInterestExpense')}
    return out if out['fcfTTM'] or out['fcf'] else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--tickers', default='tickers.txt')
    ap.add_argument('--cache', default='cache/hist')
    ap.add_argument('--out', default='site')
    ap.add_argument('--fcache', default='cache/fund')
    ap.add_argument('--sectors', default='sectors.json')
    ap.add_argument('--print-close', action='store_true')
    a = ap.parse_args()
    if a.print_close:
        print(last_close())
        return
    tickers = []
    for ln in open(a.tickers):
        s = ln.split('#')[0].strip().upper()
        if s and s not in tickers:
            tickers.append(s)
    os.makedirs(a.cache, exist_ok=True)
    os.makedirs(f'{a.out}/data/hist', exist_ok=True)
    lc, stamp = last_close(), os.path.join(a.cache, '_built.txt')
    fresh = os.path.exists(stamp) and open(stamp).read().strip() == lc
    got = failed = 0
    # Full refetch once per trading day; in between, only tickers added since (no cached history yet).
    todo = tickers if not fresh else [t for t in tickers if not os.path.exists(os.path.join(a.cache, f'{t}.json'))]
    if todo:
        for t in todo:
            h = history(t)
            if h is None:
                failed += 1
                continue
            json.dump(h, open(os.path.join(a.cache, f'{t}.json'), 'w'), separators=(',', ':'))
            got += 1
            time.sleep(0.15)
        # Mark the day done only if nearly everything came back; otherwise the next run retries (Yahoo throttling).
        if not fresh and failed <= max(5, len(todo) // 20):
            open(stamp, 'w').write(lc)
        elif not fresh:
            print(f'history: {failed} of {len(todo)} failed; will retry next run')
        if got and os.environ.get('GITHUB_OUTPUT'):
            open(os.environ['GITHUB_OUTPUT'], 'a').write('changed=true\n')
    have, names = [], {}
    for t in tickers:
        src = os.path.join(a.cache, f'{t}.json')
        if os.path.exists(src):
            shutil.copyfile(src, f'{a.out}/data/hist/{t}.json')
            have.append(t)
            try:
                names[t] = json.load(open(src)).get('name') or t
            except (OSError, ValueError):
                names[t] = t
    # Reported financials: full refresh once a week (they change quarterly), plus any ticker that has none yet.
    os.makedirs(a.fcache, exist_ok=True)
    os.makedirs(f'{a.out}/data/fund', exist_ok=True)
    wk, fstamp = '%d-W%02d' % datetime.now(ET).isocalendar()[:2], os.path.join(a.fcache, '_built.txt')
    ffresh = os.path.exists(fstamp) and open(fstamp).read().strip() == wk
    ftodo = tickers if not ffresh else [t for t in tickers if not os.path.exists(os.path.join(a.fcache, f'{t}.json'))]
    fgot = ffail = 0
    for t in ftodo:
        f = fundamentals(t)
        if f is None:
            ffail += 1
            continue
        json.dump(f, open(os.path.join(a.fcache, f'{t}.json'), 'w'), separators=(',', ':'))
        fgot += 1
        time.sleep(0.1)
    if ftodo and not ffresh and ffail <= max(25, len(ftodo) // 10):
        open(fstamp, 'w').write(wk)
    if fgot and os.environ.get('GITHUB_OUTPUT'):
        open(os.environ['GITHUB_OUTPUT'], 'a').write('changed=true\n')
    fund = {}
    for t in tickers:
        src = os.path.join(a.fcache, f'{t}.json')
        if os.path.exists(src):
            shutil.copyfile(src, f'{a.out}/data/fund/{t}.json')
            try:
                fund[t] = json.load(open(src))
            except (OSError, ValueError):
                pass
    px, tm = {}, {}
    for i in range(0, len(tickers), 20):
        j = get(f'{BASE}/v7/finance/spark?symbols={",".join(tickers[i:i + 20])}&range=1d&interval=1d') or {}
        for x in (j.get('spark') or {}).get('result') or []:
            try:
                m = x['response'][0]['meta']
                if m.get('regularMarketPrice'):
                    px[x['symbol']], tm[x['symbol']] = m['regularMarketPrice'], m.get('regularMarketTime')
            except (KeyError, IndexError, TypeError):
                pass
        time.sleep(0.3)
    rf = None
    j = get(f'{BASE}/v7/finance/spark?symbols=%5ETNX&range=1d&interval=1d') or {}
    try:
        rf = round(j['spark']['result'][0]['response'][0]['meta']['regularMarketPrice'] / 100, 5)
    except (KeyError, IndexError, TypeError):
        pass
    # Sector medians of free-cash-flow yield (last 12 months' free cash flow / market value) for context on the page.
    try:
        sect = json.load(open(a.sectors))
    except (OSError, ValueError):
        sect = {}
    ys = {}
    for t, f in fund.items():
        sec, cap = (sect.get(t) or {}).get('sector'), (px.get(t) or 0) * ((f.get('shares') or [0, 0])[1] or 0)
        if sec and cap > 0 and f.get('fcfTTM'):
            ys.setdefault(sec, []).append(f['fcfTTM'][1] / cap)
    med = {k: [round(sorted(v)[len(v) // 2], 5), len(v)] for k, v in ys.items() if len(v) >= 5}
    now = datetime.now(timezone.utc)
    json.dump({'at': now.strftime('%Y-%m-%dT%H:%M:%SZ'), 'last_close': lc, 'px': px, 't': tm, 'hist': have, 'names': names, 'fund': sorted(fund), 'fweek': wk, 'rf': rf, 'sect': med},
              open(f'{a.out}/data/quotes.json', 'w'), separators=(',', ':'))
    print(f'dcflab {{"tickers": {len(tickers)}, "history": "{f"fetched {got}, failed {failed}" if todo else "cached"}", '
          f'"with_history": {len(have)}, "fundamentals": "{f"fetched {fgot}, failed {ffail}" if ftodo else "cached"}", '
          f'"with_fundamentals": {len(fund)}, "quotes": {len(px)}, "rf": {rf}, "last_close": "{lc}"}}')
    if len(px) < len(tickers) // 2:
        sys.exit('too few quotes; Yahoo may be refusing requests')


if __name__ == '__main__':
    main()
