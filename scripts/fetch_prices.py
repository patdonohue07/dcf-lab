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
import math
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
HVER = 1             # bump when the stored history fields change (1: split events), so every history is refetched once
MV_DAYS = 400        # a market value older than this says too little about today's share count
LAST = {'status': 'ok'}   # how the latest request ended: 'ok', 'notfound' or 'error' (refusals and network trouble)


def get(url, tries=3):
    LAST['status'] = 'error'
    for k in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
                out = json.loads(r.read())
            LAST['status'] = 'ok'
            return out
        except urllib.error.HTTPError as e:
            if e.code == 404:
                LAST['status'] = 'notfound'
                return None
            if k < tries - 1:
                time.sleep((6 if e.code == 429 else 1) * (k + 1))
        except Exception:  # noqa: BLE001  (timeouts, resets, bad JSON: retry)
            if k < tries - 1:
                time.sleep(1 + k)
    return None


def num(x):
    """x if it is a finite number (not a bool), else None."""
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) else None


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
    """The latest weekday whose 4:15 PM ET close has passed. On a market holiday this is the holiday itself, so main()
    checks it against SPY's newest bar (the market's real last close) before using it."""
    now = now or datetime.now(ET)
    d = now.date()
    if now.weekday() >= 5 or (now.hour, now.minute) < (16, 15):
        d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.isoformat()


def spark(symbols):
    """Latest price and its time for up to 20 symbols, from Yahoo's spark endpoint. Never raises: a reply of any other
    shape just gives fewer prices."""
    j = get(f'{BASE}/v7/finance/spark?symbols={",".join(symbols)}&range=1d&interval=1d')
    res = j.get('spark') if isinstance(j, dict) else None
    res = res.get('result') if isinstance(res, dict) else None
    out = {}
    for x in res if isinstance(res, list) else []:
        try:
            m = x['response'][0]['meta']
            p = num(m.get('regularMarketPrice'))
            if p and p > 0 and isinstance(x.get('symbol'), str):
                out[x['symbol']] = (p, num(m.get('regularMarketTime')))
        except Exception:  # noqa: BLE001  (any odd row is skipped)
            pass
    return out


def history(t):
    """Two years of daily adjusted closes, plus the stock splits Yahoo lists, or None if the reply is unusable."""
    j = get(f'{BASE}/v8/finance/chart/{t}?range=2y&interval=1d&events=div%2Csplits')
    try:
        r = j['chart']['result'][0]
        ts, adj = r['timestamp'], r['indicators']['adjclose'][0]['adjclose']
        q = (r['indicators'].get('quote') or [{}])[0] or {}
        vol = q.get('volume') if q.get('volume') is not None else [None] * len(ts)
        if not (isinstance(ts, list) and isinstance(adj, list) and isinstance(vol, list)) or not len(ts) == len(adj) == len(vol):
            return None                            # misaligned lists would pair closes with the wrong days
        by_day = {}
        for x, c, v in zip(ts, adj, vol):
            c = num(c)
            # Zero-volume bars are Yahoo placeholders (one made a fake -68% day for MFP), so they are dropped.
            if num(x) is None or not c or c <= 0 or v == 0:
                continue
            by_day[datetime.fromtimestamp(x, ET).date().isoformat()] = (round(c, 4), num(v))   # one bar a day, the last
        rows = [(d,) + by_day[d] for d in sorted(by_day)]
    except Exception:  # noqa: BLE001  (any reply of another shape is unusable)
        return None
    splits = []
    try:                                           # a damaged split list must not cost the price history
        for k, e in ((r.get('events') or {}).get('splits') or {}).items():
            n, dn = num((e or {}).get('numerator')), num((e or {}).get('denominator'))
            if n and dn and n > 0 and dn > 0 and n != dn:
                splits.append([datetime.fromtimestamp(int(k), ET).date().isoformat(), n / dn])
    except Exception:  # noqa: BLE001
        splits = []
    # A new listing's first days can trade a sliver of its normal volume at odd prices (when-issued trading): drop
    # leading days under 2% of the stock's recent median daily volume (the last 20 days, so a listing only weeks old,
    # whose own median would still be a thin day, is caught too).
    vs = sorted(v for _, _, v in rows[-20:] if v is not None)
    if vs:
        med, k = vs[len(vs) // 2], 0
        while k < min(30, len(rows) - 1) and rows[k][2] is not None and rows[k][2] < 0.02 * med:
            k += 1
        rows = rows[k:]
    rows = [(d, c) for d, c, _ in rows]
    lc = last_close()
    while rows and rows[-1][0] > lc:                # today's bar before the 4:15 PM ET close is not a close yet
        rows.pop()
    if not rows:
        return None
    meta = r.get('meta') if isinstance(r.get('meta'), dict) else {}
    out = {'t': t, 'name': str(meta.get('longName') or meta.get('shortName') or t), 'cur': meta.get('currency'),
           'd': [d for d, _ in rows], 'c': [c for _, c in rows]}
    if splits:
        out['splits'] = sorted(splits)
    return out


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
            if not isinstance(k, str) or not k:
                continue
            seen.add(k)
            pts = {}                               # one point per date (the last one Yahoo lists)
            if not isinstance(r.get(k) or [], list):
                continue                           # a damaged series is skipped, not the whole company
            for v in r.get(k) or []:
                if not isinstance(v, dict) or not isinstance(v.get('asOfDate'), str):
                    continue                       # an odd point is skipped, not the whole company
                raw = num((v.get('reportedValue') or {}).get('raw') if isinstance(v.get('reportedValue'), dict) else None)
                if raw is not None:
                    c = v.get('currencyCode')
                    pts[v['asOfDate']] = (raw, c if isinstance(c, str) and c else None)
            # A point without a currency code takes its series' currency when every coded point has the same one and it
            # isn't USD (a euro reporter's point must not pass as dollars); otherwise, as in a series that switched from
            # euros to dollars (NIQ in 2025), it is taken as USD.
            codes = {c for _, c in pts.values() if c}
            dflt = next(iter(codes)) if len(codes) == 1 else 'USD'
            out = []
            for d in sorted(pts):
                raw, c = pts[d]
                c = c or dflt
                out.append((d, raw) if c == 'USD' or k in NOCUR else (d, raw, c))
            if out:
                got[k] = out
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
        elif again:                                # a reply without it counts as a miss; a failed request doesn't
            MC['tries'] -= 1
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
    old = load(path)
    old = old if isinstance(old, dict) else {}
    rf = num(old.get('rf'))
    return (rf, old.get('at')) if rf is not None and 0.005 <= rf <= 0.15 else (None, None)


def days_old(d):
    """Days from a YYYY-MM-DD date to today (ET), or None if it isn't one."""
    try:
        return (datetime.now(ET).date() - datetime.fromisoformat(str(d)[:10]).date()).days
    except (TypeError, ValueError):
        return None


def age(d):
    """days_old, with anything unreadable counted as very old."""
    n = days_old(d)
    return 10 ** 6 if n is None else n


def good_hist(h):
    """A cached history in the shape this job writes, else None (a damaged file is simply fetched again)."""
    if not isinstance(h, dict):
        return None
    d, c = h.get('d'), h.get('c')
    if not (isinstance(d, list) and isinstance(c, list) and d and len(d) == len(c)):
        return None
    if not all(isinstance(x, str) for x in d) or not all(num(x) and x > 0 for x in c):
        return None
    return h


def good_fund(f, t):
    """A cached financials file in the shape fundamentals() writes, else None (a damaged file is fetched again now)."""
    if not isinstance(f, dict) or f.get('t') != t:
        return None
    pt = lambda p: (isinstance(p, list) and len(p) in (2, 3) and isinstance(p[0], str) and num(p[1]) is not None
                    and (len(p) == 2 or isinstance(p[2], str)))
    for k in ('fcfTTM', 'debt', 'cash', 'int', 'shares', 'mcap'):
        if f.get(k) is not None and not pt(f[k]):
            return None
    for k in ('fcf', 'rev'):
        if f.get(k) is not None and not (isinstance(f[k], list) and all(pt(p) for p in f[k])):
            return None
    return f if f.get('fcfTTM') or f.get('fcf') else None


def tickers_from(path):
    """Ticker symbols, one a line (its first word; '#' starts a comment), upper-case with dots as dashes, no repeats."""
    out = []
    with open(path, encoding='utf-8-sig') as fh:
        for ln in fh:
            w = ln.split('#')[0].split()
            s = w[0].upper().replace('.', '-') if w else ''
            if s and s not in out:
                out.append(s)
    return out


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
            streak = streak + 1 if LAST['status'] == 'error' else 0   # a stock with no data isn't Yahoo refusing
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
    tickers = tickers_from(a.tickers)
    for d in (a.cache, a.fcache, f'{a.out}/data/hist', f'{a.out}/data/fund'):
        os.makedirs(d, exist_ok=True)
    changed = []
    today = datetime.now(ET).date().isoformat()

    def mark():
        if not changed:
            changed.append(1)
            if os.environ.get('GITHUB_OUTPUT'):
                with open(os.environ['GITHUB_OUTPUT'], 'a') as fh:
                    fh.write('changed=true\n')

    # 1. Prices and the 10-year yield first: they matter most and take about a minute. Three refused batches in a row
    #    mean Yahoo is refusing: stop, so an outage ends the run in about a minute, not at the workflow's 20-minute limit.
    px, tm, empty = {}, {}, 0
    want = set(tickers)
    for i in range(0, len(tickers), 20):
        got = spark(tickers[i:i + 20])
        for s_, (p, t_) in got.items():
            if s_ in want:
                px[s_], tm[s_] = p, t_
        empty = 0 if got else empty + 1
        if empty >= 3 or time.monotonic() > deadline:
            print(f'prices: stopped after {min(i + 20, len(tickers))} of {len(tickers)} '
                  f'({"Yahoo refusing" if empty >= 3 else "time budget"})')
            break
        time.sleep(0.3)
    fresh = len(px)
    # A price missing this run keeps its last good value and time, so the page shows how old it is instead of nothing.
    pxp = os.path.join(a.fcache, '_px.json')
    prev = load(pxp)
    prev = prev if isinstance(prev, dict) else {}
    kept = []
    for t in tickers:
        q = prev.get(t)
        if t not in px and isinstance(q, list) and len(q) == 2 and num(q[0]) and q[0] > 0 and num(q[1]) \
                and time.time() - q[1] < 30 * 86400:   # a price over a month old is dropped rather than shown
            px[t], tm[t] = q[0], num(q[1])
            kept.append(t)
    if fresh < len(tickers):
        none = [t for t in tickers if t not in px]
        print(f'prices: {fresh} of {len(tickers)} came back; the last price was kept for {len(kept)}'
              + (f'; no price at all for {len(none)}: {" ".join(none[:30])}' if none else ''))
    if fresh >= len(tickers) // 2:
        save(pxp, {t: [px[t], tm.get(t)] for t in px})
    rf, rf_at = treasury(os.path.join(a.fcache, '_rf.json'))

    # 2. History. The calendar's latest close (lc) isn't always the market's: a holiday has no bar, and Yahoo can post a
    #    day's bar a few minutes after the 4:17 PM run. SPY's newest bar says which close the market really has (eff);
    #    every history is refreshed once for that close, and quotes.json reports it.
    lc = last_close()
    hp = lambda t: os.path.join(a.cache, f'{t}.json')
    cached = {t: good_hist(load(hp(t))) for t in tickers}

    def keep_hist(t, h, day):
        old = cached.get(t)
        if old and len(old['d']) >= 60 and len(h['d']) < len(old['d']) // 2:
            print(f'history: {t}: Yahoo sent {len(h["d"])} days against {len(old["d"])} cached; kept the cached ones')
            h = old                                # a sudden short reply (stopped trading, glitch) must not wipe the history
        # The close this history was refreshed for: the market's, or the stock's own last bar if Yahoo hasn't posted
        # that day for it yet (then the next run tries again).
        h['asof'], h['sv'] = min(day, h['d'][-1]), HVER
        save(hp(t), h)
        cached[t] = h
        mark()

    newest = lambda t: cached[t]['d'][-1] if cached.get(t) else ''
    ref = 'SPY' if 'SPY' in want else None
    if ref and newest(ref) < lc:
        try:
            h = history(ref)
        except Exception as e:  # noqa: BLE001
            print(f'history: {ref}: {type(e).__name__}')
            h = None
        if h:
            keep_hist(ref, h, min(lc, h['d'][-1]))
    if ref and cached.get(ref):
        eff = min(lc, newest(ref))
    else:                                          # no SPY: the newest bar any cached stock has (else the calendar)
        eff = min(lc, max((newest(t) for t in tickers if cached.get(t)), default=lc))
    # Missing histories first, then those not refreshed for this close or written before HVER (one full pass).
    # (A stock whose bar for eff isn't out yet, or that stopped trading, keeps asof below eff and is tried each run.)
    htodo = [t for t in tickers if not cached[t]] + [t for t in tickers if cached[t] and (
        cached[t].get('asof') != eff or cached[t].get('sv') != HVER)]
    hgot, hfail, hleft = refresh(htodo, history, lambda t, h: keep_hist(t, h, eff), deadline, 'history')

    # 3. Reported financials: refreshed weekly (they change quarterly), missing ones first.
    wk = '%d-W%02d-v%d' % (*datetime.now(ET).isocalendar()[:2], FVER)
    fp = lambda t: os.path.join(a.fcache, f'{t}.json')
    fcached = {}
    for t in tickers:
        fcached[t] = good_fund(load(fp(t)), t)
    ftodo = [t for t in tickers if not fcached[t]] + [t for t in tickers if fcached[t] and fcached[t].get('wk') != wk]

    def keep_fund(t, f):
        f['wk'] = wk
        old = fcached.get(t) or {}
        om = old.get('mcap')
        if not f.get('mcap') and isinstance(om, list) and len(om) == 2:
            # Yahoo sent no market value this time: keep the last one for up to about four months (it is scaled to
            # today's price when published, so only share issues and buybacks since then make it drift).
            n = days_old(om[0])
            if n is not None and 0 <= n <= MV_DAYS:
                f['mcap'], f['mcapKept'] = om, True
                f.pop('noMcap', None)
        save(fp(t), f)
        fcached[t] = f
        mark()
    fgot, ffail, fleft = refresh(ftodo, fundamentals, keep_fund, deadline, 'financials')

    # Publish the histories.
    have, names, closes = [], {}, {}
    for t in tickers:
        h = cached.get(t)
        if h:
            shutil.copyfile(hp(t), f'{a.out}/data/hist/{t}.json')
            have.append(t)
            names[t], closes[t] = str(h.get('name') or t), (h['d'], h['c'])

    # Publish the financials, in US dollars, with the company's market value scaled to today's price.
    def pts(f):
        out = []
        for k in MONEY:
            v = f.get(k)
            if isinstance(v, list) and v:
                out += [p for p in (v if isinstance(v[0], list) else [v]) if isinstance(p, list)]
        return out
    curs = sorted({p[2] for f in fcached.values() if f for p in pts(f) if len(p) > 2 and isinstance(p[2], str)})
    fx = {}
    for i in range(0, len(curs), 20):
        for s_, (p, _) in spark([f'{c}USD=X' for c in curs[i:i + 20]]).items():
            fx[s_[:3]] = p
    # A rate that didn't come back keeps its last good value for up to 30 days, so the company isn't dropped.
    fxp = os.path.join(a.fcache, '_fx.json')
    fxold = load(fxp)
    fxold = {c: v for c, v in (fxold.items() if isinstance(fxold, dict) else [])
             if isinstance(v, list) and len(v) == 2 and num(v[0]) and v[0] > 0}
    fresh_fx = dict(fx)
    for c in curs:
        if c not in fx and c in fxold and 0 <= age(fxold[c][1]) <= 30:
            fx[c] = fxold[c][0]
            print(f'exchange rate: {c} kept from {fxold[c][1]}')
    if fresh_fx:
        save(fxp, dict(fxold, **{c: [r, today] for c, r in fresh_fx.items()}))
    # Share classes of one company (HEI and HEI-A, FOX and FOXA) report the same company-wide count and the same
    # financials. The same count alone isn't enough: Yahoo gave the spin-off Vylor its parent Corteva's count.
    same = {}
    for t, f in fcached.items():
        if f and f.get('shares'):
            same.setdefault(json.dumps([f.get('shares'), f.get('rev'), f.get('fcfTTM')], sort_keys=True), []).append(t)
    pair = {t: g for g in same.values() if len(g) > 1 for t in g}
    fund, refit, nofx, split, bad = {}, [], [], [], []
    for t in tickers:
        f = fcached.get(t)
        if not f:
            continue
        try:
            f = json.loads(json.dumps(f))
            need = {p[2] for p in pts(f) if len(p) > 2}
            if need - set(fx):
                nofx.append(t)                     # no exchange rate at all: leave it out rather than mix currencies
                continue
            for k in MONEY:
                v = f.get(k)
                if isinstance(v, list) and v and isinstance(v[0], list):
                    f[k] = [[q[0], q[1] * fx[q[2]] if len(q) > 2 else q[1]] for q in v]
                elif isinstance(v, list) and v:
                    f[k] = [v[0], v[1] * fx[v[2]] if len(v) > 2 else v[1]]
            if need:
                f['fx'] = {c: fx[c] for c in sorted(need)}
            # Reported counts aren't restated for a split after the report date (SNDK's Sep 30 count was from before its
            # 8-for-1 split on Nov 20, 2026), but the price history is: put the count in today's shares.
            sh = f.get('shares')
            if isinstance(sh, list) and len(sh) == 2 and num(sh[1]):
                # Only real splits have clean ratios (8-for-1, 3-for-2, 1-for-10). Yahoo also lists spin-offs as "splits"
                # with odd factors (Corteva 6.665 when Vylor was spun off), which change the price, not the share count.
                clean = lambda r_: any(abs(r_ * b - round(r_ * b)) < 1e-6 and round(r_ * b) > 0 for b in range(1, 11))
                after = [[d_, r_] for d_, r_ in (cached.get(t) or {}).get('splits') or []
                         if isinstance(d_, str) and num(r_) and r_ > 0 and clean(r_) and str(sh[0]) < d_ <= today]
                if after:
                    f['shares'] = [sh[0], round(sh[1] * math.prod(r_ for _, r_ in after))]
                    f['sharesSplit'] = after
                    split.append(t)
            sh, mc, (dd, cc), p = f.get('shares'), f.get('mcap'), closes.get(t, ([], [])), px.get(t)
            if mc and not 0 <= age(mc[0]) <= MV_DAYS:
                mc = None                          # too old to say much about today's share count
            if mc and num(mc[1]) and dd and p and t not in pair:
                k = max((i for i, d in enumerate(dd) if d <= mc[0]), default=None)
                c0 = cc[k] if k is not None else None
                if c0:
                    f['cap'] = round(mc[1] * p / c0)   # the whole company at today's price
                    if sh and num(sh[1]):
                        f['sharesChecked'] = True  # the page may offer the reported count as a one-click fix
                        # A count more than 20% off Yahoo's market value is stale (shares issued since the report) or
                        # in other units (Berkshire's counts Class A shares): rebuild it in the quoted share class.
                        if not 1 / 1.2 <= mc[1] / (c0 * sh[1]) <= 1.2:
                            f['shares'], f['sharesFrom'] = [mc[0], round(mc[1] / c0)], 'mcap'
                            refit.append(t)
            if t in pair and sh and num(sh[1]):
                # A company with share classes is worth between (cheapest class x all shares) and (dearest class x all
                # shares): every class shows the middle of that range, so one company has one value.
                vals = [px[m] * sh[1] for m in pair[t] if px.get(m)]
                if vals:
                    f['cap'], f['capApprox'] = round(sum(vals) / len(vals)), True
        except Exception as e:  # noqa: BLE001  (one damaged file must not stop the whole publish)
            bad.append(f'{t} ({type(e).__name__})')
            continue
        save(f'{a.out}/data/fund/{t}.json', f)
        fund[t] = f
    for label, lst in (('share counts rebuilt from market value', refit), ('share counts adjusted for splits', split),
                       ('left out, no exchange rate', nofx), ('left out, damaged financials file', bad)):
        if lst:
            print(f'{label}: {" ".join(lst)}')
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
    sect = load(a.sectors)
    sect = sect if isinstance(sect, dict) else {}
    ys = {}
    for t, f in fund.items():
        try:
            e = sect.get(t)
            sec = e.get('sector') if isinstance(e, dict) else None
            sh = (f.get('shares') or [0, 0])[1] or 0
            cap = f.get('cap') or (px.get(t) or 0) * (num(sh) or 0)
            rev = num(f['rev'][-1][1]) if f.get('rev') else None
            fcf, cash = num((f.get('fcfTTM') or [0, 0])[1]) or 0, num((f.get('cash') or [0, 0])[1]) or 0
            if not f.get('cap') and rev and 0 < cap < 0.02 * rev and (fcf > cap or cash > 10 * cap):
                continue
            if isinstance(sec, str) and cap > 0 and f.get('fcfTTM') and num(f['fcfTTM'][1]) is not None:
                ys.setdefault(sec, []).append(f['fcfTTM'][1] / cap)
        except Exception:  # noqa: BLE001  (one odd file is left out of the medians, not the run)
            continue
    med = {k: [round(statistics.median(v), 5), len(v)] for k, v in ys.items() if len(v) >= 5}
    now = datetime.now(timezone.utc)
    save(f'{a.out}/data/quotes.json', {'at': now.strftime('%Y-%m-%dT%H:%M:%SZ'), 'last_close': eff, 'px': px, 't': tm,
                                       'hist': have, 'names': names, 'fund': sorted(fund), 'fweek': wk, 'rf': rf,
                                       'rfAt': rf_at, 'sect': med, 'mv': mv})
    print('dcflab ' + json.dumps({'tickers': len(tickers), 'quotes': fresh, 'quotes_kept': len(kept), 'rf': rf,
                                  'market_values': mv, 'history': f'fetched {hgot}, failed {hfail}, left {hleft}',
                                  'with_history': len(have), 'financials': f'fetched {fgot}, failed {ffail}, left {fleft}',
                                  'with_financials': len(fund), 'last_close': eff, 'calendar_close': lc}))
    if fresh < len(tickers) // 2:
        sys.exit('too few quotes; Yahoo may be refusing requests')


if __name__ == '__main__':
    main()
