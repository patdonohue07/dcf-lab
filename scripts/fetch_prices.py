#!/usr/bin/env python3
"""Fetch Yahoo Finance data for the DCF Lab site (standard library only).

Each run, most important first:
1. Current prices for every ticker in tickers.txt (batches of 20) and the 10-year Treasury yield.
2. Two years of daily adjusted closes for each ticker whose cached history doesn't yet include the latest close (after
   4:15 PM ET), kept in <cache>/<TICKER>.json.
3. Reported financials (free cash flow, revenue, debt, cash, shares, interest, market value) for each ticker not yet
   refreshed this week, kept in <fcache>/<TICKER>.json.
Steps 2 and 3 stop at a time budget, or after a run of failures (Yahoo throttling), and carry on where they left off on the
next run, so a slow day never blocks the price update. Everything is then written to <out>/data/.

    python3 -I scripts/fetch_prices.py --tickers tickers.txt --cache cache/hist --fcache cache/fund --out site
    python3 -I scripts/fetch_prices.py --print-close        # the trading day whose close the history should include
"""
import argparse
import json
import os
import shutil
import statistics
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

UA = {'User-Agent': 'research-client/1.0'}
ET = ZoneInfo('America/New_York')
BASE = 'https://query1.finance.yahoo.com'
BUDGET = 12 * 60     # seconds for steps 2 and 3 together; the workflow allows 20 minutes for the whole job
STREAK = 25          # this many failures in a row means Yahoo is refusing requests: stop and retry next run
FVER = 2             # bump when FTYPES or the stored fields change, so every ticker's financials are refetched


def get(url, tries=3):
    for k in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            time.sleep((6 if e.code == 429 else 1) * (k + 1))
        except Exception:  # noqa: BLE001  (timeouts, resets, bad JSON: retry)
            time.sleep(1 + k)
    return None


def load(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def save(path, obj):
    with open(path, 'w') as fh:
        json.dump(obj, fh, separators=(',', ':'))


def last_close(now=None):
    """The latest weekday whose 4:15 PM ET close has passed (holidays just repeat the previous close)."""
    now = now or datetime.now(ET)
    d = now.date()
    if now.weekday() >= 5 or (now.hour, now.minute) < (16, 15):
        d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.isoformat()


def spark(symbols):
    """Latest price and its time for up to 20 symbols, from Yahoo's spark endpoint."""
    j = get(f'{BASE}/v7/finance/spark?symbols={",".join(symbols)}&range=1d&interval=1d') or {}
    out = {}
    for x in (j.get('spark') or {}).get('result') or []:
        try:
            m = x['response'][0]['meta']
            if isinstance(m.get('regularMarketPrice'), (int, float)) and m['regularMarketPrice'] > 0:
                out[x['symbol']] = (m['regularMarketPrice'], m.get('regularMarketTime'))
        except (KeyError, IndexError, TypeError):
            pass
    return out


def history(t):
    j = get(f'{BASE}/v8/finance/chart/{t}?range=2y&interval=1d&events=div%2Csplits')
    try:
        r = j['chart']['result'][0]
        ts, adj = r['timestamp'], r['indicators']['adjclose'][0]['adjclose']
        vol = ((r['indicators'].get('quote') or [{}])[0].get('volume') or [None] * len(ts))
        # Zero-volume bars are Yahoo placeholders (one made a fake -68% day for MFP), so they are dropped.
        rows = [(datetime.fromtimestamp(x, ET).date().isoformat(), round(c, 4), v) for x, c, v in zip(ts, adj, vol)
                if isinstance(c, (int, float)) and c > 0 and v != 0]
    except (TypeError, KeyError, IndexError, ValueError, OverflowError):
        return None
    # A new listing's first days can trade a sliver of its normal volume at odd prices (when-issued trading):
    # drop leading days under 2% of the stock's median daily volume.
    vs = sorted(v for _, _, v in rows if isinstance(v, (int, float)))
    if vs:
        med, k = vs[len(vs) // 2], 0
        while k < min(30, len(rows) - 1) and isinstance(rows[k][2], (int, float)) and rows[k][2] < 0.02 * med:
            k += 1
        rows = rows[k:]
    rows = [(d, c) for d, c, _ in rows]
    if rows and rows[-1][0] > last_close():          # today's bar before the 4:15 PM ET close is not a close yet
        rows.pop()
    if not rows:
        return None
    meta = r.get('meta') or {}
    return {'t': t, 'name': meta.get('longName') or meta.get('shortName') or t, 'cur': meta.get('currency'),
            'd': [d for d, _ in rows], 'c': [c for _, c in rows]}


FTYPES = ['annualFreeCashFlow', 'trailingFreeCashFlow', 'annualTotalRevenue', 'quarterlyTotalDebt', 'annualTotalDebt',
          'quarterlyCashCashEquivalentsAndShortTermInvestments', 'annualCashCashEquivalentsAndShortTermInvestments',
          'quarterlyOrdinarySharesNumber', 'annualDilutedAverageShares', 'trailingInterestExpense', 'annualInterestExpense',
          'trailingMarketCap']
MONEY = ['fcf', 'fcfTTM', 'rev', 'debt', 'cash', 'int']      # points carry a third item when not in US dollars
NOCUR = ('quarterlyOrdinarySharesNumber', 'annualDilutedAverageShares', 'trailingMarketCap')   # counts, or already in USD


MC = {'tries': 5, 'retried': 0}   # retries of the market value on its own when Yahoo leaves it out (see fundamentals)


def timeseries(t, types):
    """Yahoo's fundamentals timeseries for t: {type: [(date, value[, currency]), ...] oldest first}, and the types it
    answered for (with or without data points). None if the reply is unusable."""
    j = get(f'{BASE}/ws/fundamentals-timeseries/v1/finance/timeseries/{t}?symbol={t}&type={",".join(types)}'
            f'&period1=1420070400&period2={int(time.time()) + 86400}')
    got, seen = {}, set()
    try:
        for r in (j['timeseries']['result'] or []):
            k = ((r.get('meta') or {}).get('type') or [None])[0]
            if not k:
                continue
            seen.add(k)
            pts = []
            for v in r.get(k) or []:
                raw = ((v or {}).get('reportedValue') or {}).get('raw')
                if v and v.get('asOfDate') and isinstance(raw, (int, float)):
                    c = v.get('currencyCode') or 'USD'
                    pts.append((v['asOfDate'], raw) if c == 'USD' or k in NOCUR else (v['asOfDate'], raw, c))
            if pts:
                got[k] = sorted(pts)
    except (TypeError, KeyError, AttributeError):
        return None
    return got, seen


def fundamentals(t):
    """Reported financials from Yahoo's fundamentals timeseries: [date, value] pairs, newest last."""
    res = timeseries(t, FTYPES)
    if res is None:
        return None
    got, seen = res
    if not (got.get('annualFreeCashFlow') or got.get('trailingFreeCashFlow')):
        return None                                # no financials at all (SPY and XLI are funds)
    if not got.get('trailingMarketCap') and MC['tries'] > 0:
        # On Dec 6, 2026 Yahoo left the market value out of every reply to GitHub's server (but not to a Mac).
        # Ask for it on its own; after five misses in a row, stop asking for the rest of this run.
        again = timeseries(t, ['trailingMarketCap'])
        if again and again[0].get('trailingMarketCap'):
            got['trailingMarketCap'], MC['tries'] = again[0]['trailingMarketCap'], 5
            MC['retried'] += 1
        else:
            MC['tries'] -= 1
            if again:
                seen |= again[1]
    # The newest point across the series given (a quarterly series can stop while the annual one goes on)
    last = lambda *ks: max((list(got[k][-1]) for k in ks if got.get(k)), key=lambda p: p[0], default=None)
    ttm, ann = last('trailingFreeCashFlow'), last('annualFreeCashFlow')
    out = {'t': t, 'fcf': [list(p) for p in got.get('annualFreeCashFlow', [])], 'fcfTTM': ttm if ttm and (not ann or ttm[0] >= ann[0]) else ann,
           'rev': [list(p) for p in got.get('annualTotalRevenue', [])], 'debt': last('quarterlyTotalDebt', 'annualTotalDebt'),
           'cash': last('quarterlyCashCashEquivalentsAndShortTermInvestments', 'annualCashCashEquivalentsAndShortTermInvestments'),
           'shares': last('quarterlyOrdinarySharesNumber', 'annualDilutedAverageShares'),
           'int': last('trailingInterestExpense', 'annualInterestExpense'), 'mcap': last('trailingMarketCap')}
    if out['fcfTTM'] and out['fcfTTM'] is ann:
        out['ttmAnnual'] = True                    # no trailing-12-month figure: this is the last fiscal year's
    if not out['mcap']:                            # for the run summary: did Yahoo answer for it at all?
        out['noMcap'] = 'empty' if 'trailingMarketCap' in seen else 'absent'
    return out if out['fcfTTM'] or out['fcf'] else None


def treasury(path):
    """The 10-year Treasury yield as a decimal, kept only if sane; otherwise the last good one and its date."""
    q = spark(['%5ETNX']).get('^TNX')
    today = datetime.now(ET).date().isoformat()
    if q and 0.5 <= q[0] <= 15:                    # Yahoo quotes ^TNX in percent
        rf = round(q[0] / 100, 5)
        save(path, {'rf': rf, 'at': today})
        return rf, today
    old = load(path) or {}
    return old.get('rf'), old.get('at')


def refresh(todo, fetch, keep, deadline, label):
    """Fetch each ticker in todo until the deadline or a run of failures; keep(t, data) stores it. Returns counts."""
    got = failed = streak = 0
    for i, t in enumerate(todo):
        if time.monotonic() > deadline or streak >= STREAK:
            print(f'{label}: stopped with {len(todo) - i} left ({"time budget" if streak < STREAK else "Yahoo refusing"}); '
                  'the next run carries on')
            return got, failed, len(todo) - i
        try:
            data = fetch(t)
        except Exception as e:  # noqa: BLE001  (one odd reply must not stop the run)
            print(f'{label}: {t}: {type(e).__name__}')
            data = None
        if data is None:
            failed += 1
            streak += 1
            continue
        streak = 0
        keep(t, data)
        got += 1
        time.sleep(0.12)
    return got, failed, 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--tickers', default='tickers.txt')
    ap.add_argument('--cache', default='cache/hist')
    ap.add_argument('--fcache', default='cache/fund')
    ap.add_argument('--out', default='site')
    ap.add_argument('--sectors', default='sectors.json')
    ap.add_argument('--budget', type=float, default=BUDGET, help='seconds for history and financials (default 720)')
    ap.add_argument('--print-close', action='store_true')
    a = ap.parse_args()
    if a.print_close:
        print(last_close())
        return
    deadline = time.monotonic() + a.budget
    tickers = []
    for ln in open(a.tickers):
        s = ln.split('#')[0].strip().upper()
        if s and s not in tickers:
            tickers.append(s)
    for d in (a.cache, a.fcache, f'{a.out}/data/hist', f'{a.out}/data/fund'):
        os.makedirs(d, exist_ok=True)
    changed = []

    def mark():
        if not changed:
            changed.append(1)
            if os.environ.get('GITHUB_OUTPUT'):
                with open(os.environ['GITHUB_OUTPUT'], 'a') as fh:
                    fh.write('changed=true\n')

    # 1. Prices and the 10-year yield first: they matter most and take about a minute.
    px, tm = {}, {}
    for i in range(0, len(tickers), 20):
        for s, (p, t) in spark(tickers[i:i + 20]).items():
            px[s], tm[s] = p, t
        time.sleep(0.3)
    rf, rf_at = treasury(os.path.join(a.fcache, '_rf.json'))

    # 2. History, for tickers whose cached copy doesn't include the latest close yet (missing ones first).
    lc = last_close()
    hp = lambda t: os.path.join(a.cache, f'{t}.json')
    cached = {t: load(hp(t)) for t in tickers}
    htodo = [t for t in tickers if not cached[t]] + [t for t in tickers if cached[t] and cached[t].get('asof') != lc]

    def keep_hist(t, h):
        old = cached.get(t)
        if old and len(old.get('d') or []) >= 60 and len(h['d']) < len(old['d']) // 2:
            print(f'history: {t}: Yahoo sent {len(h["d"])} days against {len(old["d"])} cached; kept the cached ones')
            h = old                                # a sudden short reply (stopped trading, glitch) must not wipe the history
        h['asof'] = lc
        save(hp(t), h)
        cached[t] = h
        mark()
    hgot, hfail, hleft = refresh(htodo, history, keep_hist, deadline, 'history')

    # 3. Reported financials: refreshed weekly (they change quarterly), missing ones first.
    wk = '%d-W%02d-v%d' % (*datetime.now(ET).isocalendar()[:2], FVER)
    fp = lambda t: os.path.join(a.fcache, f'{t}.json')
    fcached = {t: load(fp(t)) for t in tickers}
    ftodo = [t for t in tickers if not fcached[t]] + [t for t in tickers if fcached[t] and fcached[t].get('wk') != wk]

    def keep_fund(t, f):
        f['wk'] = wk
        old = fcached.get(t) or {}
        if not f.get('mcap') and old.get('mcap'):
            # Yahoo sent no market value this time: keep the last one for up to about four months (it is scaled to
            # today's price when published, so only share issues and buybacks since then make it drift).
            try:
                age = (datetime.now(ET).date() - datetime.fromisoformat(old['mcap'][0]).date()).days
            except (TypeError, ValueError, IndexError):
                age = None
            if age is not None and age <= 120:
                f['mcap'], f['mcapKept'] = old['mcap'], True
        save(fp(t), f)
        fcached[t] = f
        mark()
    fgot, ffail, fleft = refresh(ftodo, fundamentals, keep_fund, deadline, 'financials')

    # Publish the histories.
    have, names, closes = [], {}, {}
    for t in tickers:
        h = cached.get(t)
        if h and h.get('d'):
            shutil.copyfile(hp(t), f'{a.out}/data/hist/{t}.json')
            have.append(t)
            names[t], closes[t] = h.get('name') or t, (h['d'], h['c'])

    # Publish the financials, in US dollars, with the company's market value scaled to today's price.
    pts = lambda f: [p for k in MONEY for p in ((f.get(k) or []) if f.get(k) and isinstance(f[k][0], list) else [f.get(k)]) if p]
    curs = sorted({p[2] for f in fcached.values() if f for p in pts(f) if len(p) > 2})
    fx = {}
    for i in range(0, len(curs), 20):
        for s_, (p, _) in spark([f'{c}USD=X' for c in curs[i:i + 20]]).items():
            fx[s_[:3]] = p
    # Share classes of one company (HEI and HEI-A, FOX and FOXA) report the same company-wide count: keep it as it is.
    same = {}
    for t, f in fcached.items():
        if f and f.get('shares'):
            same.setdefault(tuple(f['shares']), []).append(t)
    pair = {t: g for g in same.values() if len(g) > 1 for t in g}
    fund, refit, nofx = {}, [], []
    for t in tickers:
        f = fcached.get(t)
        if not f:
            continue
        f = json.loads(json.dumps(f))
        need = {p[2] for p in pts(f) if len(p) > 2}
        if need - set(fx):
            nofx.append(t)                         # no exchange rate: leave it out rather than mix currencies
            continue
        for k in MONEY:
            v = f.get(k)
            if v and isinstance(v[0], list):
                f[k] = [[q[0], q[1] * fx[q[2]] if len(q) > 2 else q[1]] for q in v]
            elif v:
                f[k] = [v[0], v[1] * fx[v[2]] if len(v) > 2 else v[1]]
        if need:
            f['fx'] = {c: fx[c] for c in sorted(need)}
        sh, mc, (dd, cc), p = f.get('shares'), f.get('mcap'), closes.get(t, ([], [])), px.get(t)
        if mc and mc[1] and dd and p:
            k = max((i for i, d in enumerate(dd) if d <= mc[0]), default=None)
            c0 = cc[k] if k is not None else None
            if c0:
                f['cap'] = round(mc[1] * p / c0)   # the whole company, every share class, at today's price
                if sh and sh[1]:
                    f['sharesChecked'] = True      # the page may offer the reported count as a one-click fix
                # A count more than 20% off Yahoo's market value is stale (a split, or shares issued since the report)
                # or in other units (Berkshire's counts Class A shares): rebuild it in the quoted share class.
                if sh and sh[1] and t not in pair and not 1 / 1.2 <= mc[1] / (c0 * sh[1]) <= 1.2:
                    f['shares'], f['sharesFrom'] = [mc[0], round(mc[1] / c0)], 'mcap'
                    refit.append(t)
        if t in pair and sh and sh[1]:
            # A company with share classes is worth between (cheapest class x all shares) and (dearest class x all shares).
            # Yahoo's market value outside that range is wrong (it was for FOX), and without one the classes would each
            # show a different value for the same company, so use the middle of the range instead.
            vals = [px[m] * sh[1] for m in pair[t] if px.get(m)]
            if vals and not (f.get('cap') and min(vals) * 0.98 <= f['cap'] <= max(vals) * 1.02):
                f['cap'], f['capApprox'] = round(sum(vals) / len(vals)), True
        save(f'{a.out}/data/fund/{t}.json', f)
        fund[t] = f
    if refit:
        print('share counts rebuilt from market value:', ' '.join(refit))
    if nofx:
        print('left out, no exchange rate:', ' '.join(nofx))
    mv = {'have': sum(1 for f in fund.values() if f.get('mcap')), 'kept': sum(1 for f in fund.values() if f.get('mcapKept')),
          'retried': MC['retried'], 'absent': sum(1 for f in fund.values() if f.get('noMcap') == 'absent'),
          'empty': sum(1 for f in fund.values() if f.get('noMcap') == 'empty'), 'of': len(fund)}
    if fund and mv['have'] < len(fund) // 2:
        print(f'WARNING: Yahoo sent market values for only {mv["have"]} of {len(fund)} companies, so most share counts '
              f'were not checked: {json.dumps(mv)}')

    # Sector medians of free-cash-flow yield (last 12 months' free cash flow / market value) for context on the page.
    # Without a market value, price x reported shares stands in, unless the count can't be right: the company would be
    # worth under 2% of a year's revenue and also less than one year's free cash flow or a tenth of its cash (Berkshire's
    # counts Class A shares). Revenue alone isn't enough: Bullish books gross crypto sales and is worth about 1% of them.
    # The page applies the same test (shareCount in index.html).
    sect = load(a.sectors) or {}
    ys = {}
    for t, f in fund.items():
        sec = (sect.get(t) or {}).get('sector')
        cap = f.get('cap') or (px.get(t) or 0) * ((f.get('shares') or [0, 0])[1] or 0)
        rev = f['rev'][-1][1] if f.get('rev') else 0
        fcf, cash = ((f.get('fcfTTM') or [0, 0])[1] or 0), ((f.get('cash') or [0, 0])[1] or 0)
        if not f.get('cap') and 0 < cap < 0.02 * rev and (fcf > cap or cash > 10 * cap):
            continue
        if sec and cap > 0 and f.get('fcfTTM'):
            ys.setdefault(sec, []).append(f['fcfTTM'][1] / cap)
    med = {k: [round(statistics.median(v), 5), len(v)] for k, v in ys.items() if len(v) >= 5}
    now = datetime.now(timezone.utc)
    save(f'{a.out}/data/quotes.json', {'at': now.strftime('%Y-%m-%dT%H:%M:%SZ'), 'last_close': lc, 'px': px, 't': tm,
                                       'hist': have, 'names': names, 'fund': sorted(fund), 'fweek': wk, 'rf': rf,
                                       'rfAt': rf_at, 'sect': med, 'mv': mv})
    print('dcflab ' + json.dumps({'tickers': len(tickers), 'quotes': len(px), 'rf': rf, 'market_values': mv,
                                  'history': f'fetched {hgot}, failed {hfail}, left {hleft}', 'with_history': len(have),
                                  'financials': f'fetched {fgot}, failed {ffail}, left {fleft}', 'with_financials': len(fund),
                                  'last_close': lc}))
    if len(px) < len(tickers) // 2:
        sys.exit('too few quotes; Yahoo may be refusing requests')


if __name__ == '__main__':
    main()
