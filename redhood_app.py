"""
RedHood Systems - App
======================
One local application over the whole platform. It wraps the existing modules
rather than re-implementing them:

  OVERVIEW    live regime per symbol, portfolio heat, realised alpha, latest run
  REGIME      redhood_regime_detector v2 on live daily closes, with history
  KELLY       kelly_sizer: univariate / multivariate / fractional, regime-scaled,
              with tail_risk estimates and an optional tail budget
  NARRATIVES  the narrative blotter from redhood.db (grades, tickers, returns)
  PIPELINE    run redhood_aggregator.py / score_narratives.py from the browser
  TERMINAL    the RedHood Terminal in live mode (same page as docs/terminal.html)

Prices are fetched live from Yahoo Finance's chart endpoint (the same one the
aggregator uses for its SPY regime read) and cached in memory for five
minutes. When Yahoo cannot be reached the app falls back to the `prices`
table in redhood.db and says so on screen.

The server binds to 127.0.0.1 only, refuses requests addressed to any other
host name, and refuses cross-origin POSTs, so no other machine and no web
page you happen to have open can start a pipeline run.

Usage:
    python redhood_app.py                 # http://127.0.0.1:8800/, opens a browser
    python redhood_app.py --port 9000 --no-open
    python redhood_app.py --symbols SPY,NU,BTC
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import numpy as np
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import kelly_sizer
import redhood_terminal as T
from redhood_regime_detector import N_LEVELS, REGIME_DESCRIPTIONS, RegimeDetector

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:                                            # pragma: no cover
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, 'redhood.db')
APP_DIR = os.path.join(HERE, 'assets', 'app')
VERSION = '1.0'

DEFAULT_SYMBOLS = ['SPY', 'NU', 'BTC']
MARKET_SYMBOL = 'SPY'                    # the "market regime" the Kelly sizer scales by
SYMBOL_ALIASES = {'BTC': 'BTC-USD', 'ETH': 'ETH-USD', 'SOL': 'SOL-USD'}
SYMBOL_RE = re.compile(r'^[A-Za-z0-9.\-=^]{1,15}$')
MAX_SYMBOLS = 12
PRICE_TTL = 300                          # seconds a live fetch is reused
PRICE_RANGE = '2y'
HISTORY_POINTS = 250
DOCS_FILE_RE = re.compile(r'^[A-Za-z0-9_\-]+\.(html|svg)$')
LOCAL_HOSTS = {'127.0.0.1', 'localhost', '::1', 'testserver'}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _clean(obj):
    """Make a structure JSON-safe: NaN / inf -> None, numpy scalars -> Python."""
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, np.generic):
        obj = obj.item()
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        return None
    return obj


def parse_symbols(raw: str | None, default: list[str] | None = None) -> list[str]:
    """'spy, nu,BTC' -> ['SPY', 'NU', 'BTC'] (validated, de-duplicated, capped)."""
    if not raw or not raw.strip():
        return list(default if default is not None else DEFAULT_SYMBOLS)
    out: list[str] = []
    for part in raw.replace(';', ',').replace(' ', ',').split(','):
        s = part.strip().upper()
        if not s:
            continue
        if not SYMBOL_RE.match(s):
            raise HTTPException(400, f"not a valid symbol: {part.strip()[:20]!r}")
        if s not in out:
            out.append(s)
    if len(out) > MAX_SYMBOLS:
        raise HTTPException(400, f"at most {MAX_SYMBOLS} symbols per request")
    return out


def yahoo_symbol(symbol: str) -> str:
    return SYMBOL_ALIASES.get(symbol, symbol)


# ---------------------------------------------------------------------------
# prices: live (Yahoo chart endpoint) with a redhood.db fallback
# ---------------------------------------------------------------------------

def fetch_yahoo(symbol: str, range_: str = PRICE_RANGE, timeout: float = 8.0) -> dict:
    """Daily closes for one symbol. Raises on any network / format problem.

    Returns {'rows': [(iso_date, close), ...], 'last', 'prev', 'currency', 'name'}.
    Tests replace this function; nothing else in the app touches the network.
    """
    url = ('https://query1.finance.yahoo.com/v8/finance/chart/'
           f'{urllib.parse.quote(yahoo_symbol(symbol), safe="")}?interval=1d&range={range_}')
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=timeout) as r:   # noqa: S310 - fixed https host
        data = json.loads(r.read())
    result = data['chart']['result'][0]
    meta = result.get('meta') or {}
    offset = int(meta.get('gmtoffset') or 0)
    closes = result['indicators']['quote'][0]['close']
    stamps = result.get('timestamp') or []
    by_date: dict[str, float] = {}
    for t, c in zip(stamps, closes, strict=False):
        if c is None:
            continue
        day = datetime.fromtimestamp(int(t) + offset, tz=timezone.utc).date().isoformat()
        by_date[day] = float(c)                               # a live bar overwrites, never duplicates
    rows = sorted(by_date.items())
    if len(rows) < 2:
        raise ValueError(f"no usable history for {symbol}")
    return {'rows': rows,
            'last': meta.get('regularMarketPrice') or rows[-1][1],
            'prev': rows[-2][1],
            'currency': meta.get('currency'), 'name': meta.get('shortName') or meta.get('longName')}


def db_closes(db_path: str, symbol: str) -> list[tuple[str, float]]:
    """Cached daily closes for `symbol` from the prices table (may be empty)."""
    if not os.path.exists(db_path):
        return []
    names = {symbol, yahoo_symbol(symbol)}
    conn = T._connect(db_path)
    try:
        if not T._table_exists(conn, 'prices'):
            return []
        marks = ','.join('?' * len(names))
        rows = conn.execute(
            f"SELECT price_date, close FROM prices WHERE ticker IN ({marks}) "    # noqa: S608
            "AND close IS NOT NULL ORDER BY price_date", tuple(names)).fetchall()
        return [(r['price_date'][:10], float(r['close'])) for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


class PriceStore:
    """Live prices with a TTL cache and a database fallback."""

    def __init__(self, db_path: str, ttl: float = PRICE_TTL):
        self.db_path = db_path
        self.ttl = ttl
        self._cache: dict[str, dict] = {}
        self._lock = threading.Lock()

    def get(self, symbol: str, force: bool = False) -> dict:
        now = time.time()
        with self._lock:
            hit = self._cache.get(symbol)
        if hit and not force and now - hit['_t'] < self.ttl:
            return hit
        try:
            got = fetch_yahoo(symbol)
            entry = {'symbol': symbol, 'source': 'live', 'error': None,
                     'fetched_at': _now_iso(), '_t': now, **got}
        except Exception as e:                                # noqa: BLE001 - any failure -> fallback
            if hit and hit['source'] == 'live':
                # A stale live series beats an older database one.
                return {**hit, 'source': 'stale', 'error': f"{type(e).__name__}: {e}"[:160]}
            rows = db_closes(self.db_path, symbol)
            entry = {'symbol': symbol, 'source': 'db' if rows else 'none',
                     'error': f"{type(e).__name__}: {e}"[:160],
                     'fetched_at': _now_iso(), '_t': now - self.ttl + 30,    # retry live in 30s
                     'rows': rows, 'last': rows[-1][1] if rows else None,
                     'prev': rows[-2][1] if len(rows) > 1 else None,
                     'currency': None, 'name': None}
        with self._lock:
            self._cache[symbol] = entry
        return entry

    def get_many(self, symbols: list[str], force: bool = False) -> dict[str, dict]:
        if not symbols:
            return {}
        with ThreadPoolExecutor(max_workers=min(6, len(symbols))) as pool:
            return dict(zip(symbols, pool.map(lambda s: self.get(s, force), symbols), strict=True))


# ---------------------------------------------------------------------------
# regime
# ---------------------------------------------------------------------------

def compute_regime(rows: list[tuple[str, float]], base_temp: float = 0.15,
                   heat: float = 0.0, history: int = HISTORY_POINTS) -> dict | None:
    """Current regime state plus a rolling history for charting.

    Returns None when there are too few closes for a temperature (window + 1).
    """
    if len(rows) < 22:
        return None
    dates = [d for d, _ in rows]
    closes = np.array([c for _, c in rows], dtype=float)
    det = RegimeDetector(base_temp=base_temp, window=20, shape_window=60)
    det.set_current_heat(heat)

    start = max(21, len(closes) - history)
    hist = {'date': [], 'close': [], 'T': [], 'eta': [], 'eta_eq': [], 'D': [], 'label': [], 'mult': []}
    state = None
    for i in range(start, len(closes)):
        state = det.update(closes[:i + 1])
        hist['date'].append(dates[i])
        hist['close'].append(round(float(closes[i]), 4))
        hist['T'].append(state.temperature)
        hist['eta'].append(state.eta)
        hist['eta_eq'].append(state.eta_eq)
        hist['D'].append(state.kl_divergence)
        hist['label'].append(state.label.value)
        hist['mult'].append(state.signal_multiplier)

    now = state.to_dict()
    now['as_of'] = dates[-1]
    now['description'] = REGIME_DESCRIPTIONS[now['label']]
    now['hot'] = bool(state.hot)
    # How long the current label has held, in sessions.
    streak = 0
    for lb in reversed(hist['label']):
        if lb != now['label']:
            break
        streak += 1
    now['streak'] = streak
    return {'state': now, 'history': hist,
            'thresholds': {'base_temp': base_temp, 'eta_hi': state.entropy_hi / math.log(N_LEVELS),
                           'kl': state.kl_threshold}}


# ---------------------------------------------------------------------------
# database reads (all tolerant of a fresh clone with no redhood.db)
# ---------------------------------------------------------------------------

def db_summary(db_path: str, equity: float) -> dict:
    out = {'exists': os.path.exists(db_path), 'path': db_path, 'counts': {}, 'latest_run': None,
           'heat': None, 'alpha': None, 'regime_logged': None, 'error': None}
    if not out['exists']:
        return out
    conn = T._connect(db_path)
    try:
        for table in ('runs', 'narratives', 'feeds', 'prices', 'regime_history', 'narrative_returns'):
            if T._table_exists(conn, table):
                out['counts'][table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
        if out['counts'].get('runs'):
            runs = T.build_runs(conn)
            out['latest_run'] = runs[0] if runs else None
        if out['counts'].get('regime_history'):
            hist = T.build_regime(conn)
            out['regime_logged'] = hist[-1] if hist else None
        try:
            import redhood_pnl
            out['heat'] = redhood_pnl.current_heat(conn, equity=equity)
        except Exception as e:                                # noqa: BLE001
            out['heat'] = None
            out['error'] = f"heat: {e}"[:160]
        try:
            alpha = T.build_alpha(T.build_narratives(conn))
            out['alpha'] = {'by_horizon': alpha['by_horizon'], 'by_grade': alpha['by_grade'],
                            'leaders': alpha['leaders'][:6], 'laggards': alpha['laggards'][:6]}
        except Exception as e:                                # noqa: BLE001
            out['error'] = f"alpha: {e}"[:160]
    finally:
        conn.close()
    return out


def db_narratives(db_path: str, limit: int, query: str = '') -> dict:
    if not os.path.exists(db_path):
        return {'narratives': [], 'total': 0, 'runs': [], 'error': 'no database yet - run the pipeline'}
    conn = T._connect(db_path)
    try:
        if not T._table_exists(conn, 'narratives'):
            return {'narratives': [], 'total': 0, 'runs': [], 'error': 'database has no narratives table'}
        items = T.build_narratives(conn)
        runs = T.build_runs(conn)[:40]
    except sqlite3.Error as e:
        return {'narratives': [], 'total': 0, 'runs': [],
                'error': f"{e} - run `python backfill.py` to bring the database up to date"}
    finally:
        conn.close()
    q = query.strip().lower()
    if q:
        def hit(n: dict) -> bool:
            if q in (n['title'] or '').lower() or q in (n['hyp'] or '').lower():
                return True
            return any(q == (t['t'] or '').lower() for t in n['tk'])
        items = [n for n in items if hit(n)]
    return {'narratives': items[:limit], 'total': len(items), 'runs': runs, 'error': None}


# ---------------------------------------------------------------------------
# pipeline jobs (a fixed whitelist - the browser never supplies a command)
# ---------------------------------------------------------------------------

class JobRunner:
    """Runs one whitelisted pipeline script at a time and keeps its output."""

    JOBS = {
        'aggregate': 'Collect feeds, extract narratives with Claude, grade, update P&L',
        'score':     'Re-grade narratives and recompute realised forward returns',
        'terminal':  'Rebuild docs/terminal.html from the database',
    }

    def __init__(self, cwd: str = HERE, db_path: str = DB_PATH):
        self.cwd = cwd
        self.db_path = db_path
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._log: deque[str] = deque(maxlen=3000)
        self._lines = 0
        self.state = {'job': None, 'status': 'idle', 'started_at': None,
                      'ended_at': None, 'returncode': None, 'args': None}

    def command(self, job: str, hours: float) -> list[str]:
        py = [sys.executable, '-u']
        if job == 'aggregate':
            return py + ['redhood_aggregator.py', '--hours', f'{hours:g}']
        if job == 'score':
            return py + ['score_narratives.py', '--forward', '--db', self.db_path]
        if job == 'terminal':
            return py + ['redhood_terminal.py', '--html', '--stats', '--db', self.db_path]
        raise HTTPException(400, f"unknown job {job!r}")

    def start(self, job: str, hours: float = 1.0, publish: bool = False) -> dict:
        cmd = self.command(job, hours)
        if job == 'aggregate' and not os.getenv('ANTHROPIC_API_KEY'):
            raise HTTPException(409, "ANTHROPIC_API_KEY is not set - add it to .env and restart the app")
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                raise HTTPException(409, f"{self.state['job']} is still running")
            env = dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUTF8='1')
            if not publish:
                env['REDHOOD_NO_PUBLISH'] = '1'               # never reach GitHub Pages unless asked
            else:
                env.pop('REDHOOD_NO_PUBLISH', None)
            self._log.clear()
            self._lines = 0
            self._proc = subprocess.Popen(                    # noqa: S603 - whitelisted argv, no shell
                cmd, cwd=self.cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, text=True, encoding='utf-8', errors='replace', bufsize=1)
            self.state = {'job': job, 'status': 'running', 'started_at': _now_iso(),
                          'ended_at': None, 'returncode': None,
                          'args': {'hours': hours, 'publish': publish} if job == 'aggregate' else {}}
            threading.Thread(target=self._pump, args=(self._proc,), daemon=True).start()
        return self.status()

    def _pump(self, proc: subprocess.Popen) -> None:
        for line in proc.stdout:                              # type: ignore[union-attr]
            self._log.append(line.rstrip('\n'))
            self._lines += 1
        code = proc.wait()
        with self._lock:
            if self._proc is proc:
                self.state.update(status='done' if code == 0 else 'failed',
                                  ended_at=_now_iso(), returncode=code)

    def stop(self) -> dict:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                self._proc.terminate()
                self._log.append('-- stopped from the app --')
                self._lines += 1
        return self.status()

    def status(self, since: int = 0) -> dict:
        """State plus the log lines numbered > `since` (so the page can tail)."""
        total = self._lines
        buf = list(self._log)
        first = total - len(buf)                              # number of the first buffered line
        skip = max(0, since - first)
        return {**self.state, 'lines': buf[skip:], 'next': total}


# ---------------------------------------------------------------------------
# app
# ---------------------------------------------------------------------------

def _host_of(value: str) -> str:
    """Host name from a Host header or an Origin URL, without the port."""
    v = value.split('://', 1)[-1].split('/', 1)[0]
    if v.startswith('['):                                     # [::1]:8800
        return v[1:].split(']', 1)[0]
    return v.rsplit(':', 1)[0] if ':' in v else v


def create_app(db_path: str = DB_PATH, default_symbols: list[str] | None = None) -> FastAPI:
    app = FastAPI(title='RedHood Systems', version=VERSION, docs_url=None, redoc_url=None)
    prices = PriceStore(db_path)
    jobs = JobRunner(db_path=db_path)
    defaults = list(default_symbols or DEFAULT_SYMBOLS)
    equity_default = float(os.getenv('REDHOOD_EQUITY', '100000'))
    app.state.prices = prices
    app.state.jobs = jobs

    @app.middleware('http')
    async def local_only(request: Request, call_next):
        # DNS-rebinding and cross-site guard: the app answers only when it is
        # addressed as localhost, and state-changing calls only from its own page.
        if _host_of(request.headers.get('host', '')) not in LOCAL_HOSTS:
            return JSONResponse({'detail': 'this app only answers on localhost'}, 403)
        origin = request.headers.get('origin')
        if request.method not in ('GET', 'HEAD') and origin and _host_of(origin) not in LOCAL_HOSTS:
            return JSONResponse({'detail': 'cross-origin request refused'}, 403)
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        return response

    def heat_now(equity: float) -> float:
        if not os.path.exists(db_path):
            return 0.0
        conn = T._connect(db_path)
        try:
            import redhood_pnl
            return float(redhood_pnl.current_heat(conn, equity=equity)['heat'])
        except Exception:                                     # noqa: BLE001 - heat is optional
            return 0.0
        finally:
            conn.close()

    def regimes(symbols: list[str], base_temp: float, equity: float, force: bool = False,
                history: int = HISTORY_POINTS) -> list[dict]:
        heat = heat_now(equity)
        fetched = prices.get_many(symbols, force)
        out = []
        for s in symbols:
            p = fetched[s]
            reg = compute_regime(p['rows'], base_temp, heat, history) if p['rows'] else None
            last, prev = p.get('last'), p.get('prev')
            out.append({
                'symbol': s, 'name': p.get('name'), 'source': p['source'], 'error': p['error'],
                'fetched_at': p['fetched_at'], 'n': len(p['rows']),
                'last': last, 'chg': (last / prev - 1.0) if last and prev else None,
                'regime': reg['state'] if reg else None,
                'history': reg['history'] if reg else None,
                'thresholds': reg['thresholds'] if reg else None,
            })
        return out

    # ---- pages ------------------------------------------------------------

    @app.get('/', include_in_schema=False)
    def index():
        return FileResponse(os.path.join(APP_DIR, 'index.html'), media_type='text/html')

    @app.get('/terminal', include_in_schema=False)
    def terminal():
        return HTMLResponse(T.render_page(None, mode='live', api_base='/api'))

    app.mount('/assets/app', StaticFiles(directory=APP_DIR), name='app-assets')

    @app.get('/{name}', include_in_schema=False)
    def docs_file(name: str):
        # The terminal page links to its siblings in docs/ (latest.html,
        # timeline.html, its favicon) by bare file name.
        if not DOCS_FILE_RE.match(name):
            raise HTTPException(404, 'not found')
        path = os.path.join(T.DOCS_DIR, name)
        if not os.path.isfile(path):
            raise HTTPException(404, f'{name} has not been generated yet')
        return FileResponse(path)

    # ---- api --------------------------------------------------------------

    @app.get('/api/status')
    def status(equity: float = Query(equity_default, gt=0)):
        return _clean({
            'version': VERSION, 'now': _now_iso(), 'defaults': defaults,
            'market_symbol': MARKET_SYMBOL, 'equity': equity,
            'has_api_key': bool(os.getenv('ANTHROPIC_API_KEY')),
            'can_publish': bool(os.getenv('GITHUB_TOKEN')),
            'db': db_summary(db_path, equity),
            'job': {k: v for k, v in jobs.status().items() if k != 'lines'},
            'jobs': JobRunner.JOBS,
        })

    @app.get('/api/regime')
    def regime(symbols: str | None = None, base_temp: float = Query(0.15, gt=0.01, le=1.5),
               equity: float = Query(equity_default, gt=0), refresh: bool = False,
               history: int = Query(HISTORY_POINTS, ge=20, le=500)):
        syms = parse_symbols(symbols, defaults)
        return _clean({'at': _now_iso(), 'base_temp': base_temp,
                       'items': regimes(syms, base_temp, equity, refresh, history)})

    @app.get('/api/kelly')
    def kelly(symbols: str | None = None,
              fraction: float = Query(0.5, ge=0.0, le=1.0),
              rf: float = Query(0.04, ge=-0.05, le=0.25),
              lookback: int = Query(252, ge=20, le=504),
              equity: float = Query(equity_default, gt=0),
              position_cap: float = Query(0.25, gt=0, le=5),
              gross_cap: float = Query(1.0, gt=0, le=10),
              long_only: bool = True,
              tail_budget: float = Query(0.0, ge=0.0, le=1.0),
              regime_mode: str = Query('market', pattern='^(market|asset|off)$'),
              base_temp: float = Query(0.15, gt=0.01, le=1.5)):
        syms = [s for s in parse_symbols(symbols, [s for s in defaults if s != MARKET_SYMBOL])]
        need = syms if regime_mode != 'market' or MARKET_SYMBOL in syms else syms + [MARKET_SYMBOL]
        fetched = prices.get_many(need)
        heat = heat_now(equity)

        def mult_of(sym: str):
            rows = fetched[sym]['rows']
            reg = compute_regime(rows, base_temp, heat, history=20) if rows else None
            return reg['state'] if reg else None

        regime_info: dict = {'mode': regime_mode}
        if regime_mode == 'market':
            st = mult_of(MARKET_SYMBOL)
            mult: float | dict = st['signal_multiplier'] if st else 1.0
            regime_info.update(symbol=MARKET_SYMBOL, label=st['label'] if st else None,
                               multiplier=mult, missing=st is None)
        elif regime_mode == 'asset':
            states = {s: mult_of(s) for s in syms}
            mult = {s: (st['signal_multiplier'] if st else 1.0) for s, st in states.items()}
            regime_info['labels'] = {s: (st['label'] if st else None) for s, st in states.items()}
        else:
            mult = 1.0
        book = kelly_sizer.size_book(
            {s: fetched[s]['rows'] for s in syms}, fraction=fraction, rf=rf, lookback=lookback,
            regime_multiplier=mult, position_cap=position_cap, gross_cap=gross_cap,
            equity=equity, long_only=long_only, tail_budget=tail_budget)
        book['regime'] = regime_info
        book['sources'] = {s: fetched[s]['source'] for s in syms}
        book['missing'] = [s for s in syms if not fetched[s]['rows']]
        book['at'] = _now_iso()
        return _clean(book)

    @app.get('/api/narratives')
    def narratives(limit: int = Query(40, ge=1, le=500), q: str = Query('', max_length=80)):
        return _clean(db_narratives(db_path, limit, q))

    @app.get('/api/bundle')
    def bundle():
        if not os.path.exists(db_path):
            raise HTTPException(404, 'no database yet - run the pipeline first')
        conn = T._connect(db_path)
        try:
            data = T.build_bundle(conn)
        except sqlite3.Error as e:
            raise HTTPException(500, f"{e} - run `python backfill.py`") from e
        finally:
            conn.close()
        data['meta']['mode'] = 'live'
        return _clean(data)

    @app.get('/api/quotes')
    def quotes(symbols: str = ''):
        syms = parse_symbols(symbols, [])
        return {'at': _now_iso(), 'quotes': T.live_quotes(syms)}

    @app.get('/api/pipeline')
    def pipeline_status(since: int = Query(0, ge=0)):
        return jobs.status(since)

    @app.post('/api/pipeline/run')
    def pipeline_run(job: str = Body(..., embed=True),
                     hours: float = Body(1.0, embed=True, gt=0, le=168),
                     publish: bool = Body(False, embed=True)):
        if job not in JobRunner.JOBS:
            raise HTTPException(400, f"unknown job {job!r}")
        return jobs.start(job, hours, publish)

    @app.post('/api/pipeline/stop')
    def pipeline_stop():
        return jobs.stop()

    return app


def main() -> int:
    p = argparse.ArgumentParser(description='RedHood Systems local app')
    p.add_argument('--port', type=int, default=8800)
    p.add_argument('--db', default=DB_PATH,
                   help='database to read (aggregation runs always write the repo redhood.db)')
    p.add_argument('--symbols', default=','.join(DEFAULT_SYMBOLS),
                   help='default symbols shown on first load (comma-separated)')
    p.add_argument('--no-open', action='store_true', help="don't open a browser tab")
    args = p.parse_args()

    try:
        import uvicorn
    except ImportError:
        print("uvicorn is required: pip install fastapi uvicorn", file=sys.stderr)
        return 1

    try:
        symbols = parse_symbols(args.symbols)
    except HTTPException as e:
        print(f"--symbols: {e.detail}", file=sys.stderr)
        return 1

    url = f'http://127.0.0.1:{args.port}/'
    print(f"RedHood Systems app -> {url}")
    print(f"  database  {args.db}" + ('' if os.path.exists(args.db) else '  (not created yet)'))
    print(f"  API key   {'set' if os.getenv('ANTHROPIC_API_KEY') else 'NOT SET - pipeline runs disabled'}")
    print("Ctrl-C to stop.")
    if not args.no_open:
        import webbrowser
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    uvicorn.run(create_app(args.db, symbols), host='127.0.0.1', port=args.port, log_level='warning')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
