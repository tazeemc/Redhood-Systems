"""
tail_risk.py
RedHood Systems — heavy-tail estimates and a tail budget for position sizing

Kelly sizing (kelly_sizer.py) sees each asset through a mean and a variance.
That is a second-order approximation, and it is weakest exactly where daily
returns are heavy tailed: P(loss > x) ~ x^-alpha, with moments above order
alpha not existing at all. This module estimates that tail and turns it into
a limit the sizer can apply:

  1. tail index     alpha from two estimators, Hill and log-rank regression
                    (rank - 1/2). They fail differently, so disagreement is
                    itself a warning.
  2. stability      alpha re-estimated over a range of cut-offs k. A fragile
                    number moves when the cut-off does.
  3. tail loss      a generalised Pareto fitted to losses over a threshold
                    (peaks over threshold), read off at "1 day in N".
  4. tail budget    the book is scaled down, never up, until every position
                    having its own 1-in-N-day loss on the same day would cost
                    no more than `budget` of equity.

Two conventions worth knowing:
  * Probabilities are over ALL days, not losing days only. Conditioning on
    losing days roughly doubles how often a quoted loss seems to occur.
  * The confidence interval assumes independent days. Volatility clusters, so
    the true interval is wider. Two years of data leave about 50 tail points,
    which pins alpha down to roughly +/- 30% at best.

References: S. Resnick, Heavy-Tail Phenomena (2007), ch. 4; J. Nair, A. Wierman
and B. Zwart, The Fundamentals of Heavy Tails (SIGMETRICS tutorial, 2013);
Hosking & Wallis (1987) for the GPD fit; Gabaix & Ibragimov (2011) for rank - 1/2.

Usage:
    from tail_risk import tail_profile
    p = tail_profile([(date, close), ...])
    print(p['alpha'], p['loss_1_in_n'], p['flags'])
"""

from __future__ import annotations

import math

import numpy as np

TAIL_FRACTION = 0.10        # share of all days treated as the tail
MIN_TAIL = 20               # fewest exceedances worth fitting
MIN_DAYS = 200              # below this a 10% tail is too thin
ONE_IN_N = 250              # "about once a trading year" (equities)
AGREE_TOL = 0.30            # Hill vs rank regression, relative
STABLE_TOL = 0.50           # spread of Hill alpha across cut-offs, relative


# ---------------------------------------------------------------------------
# estimators (pure functions, unit-tested against known distributions)
# ---------------------------------------------------------------------------

def _top(x, k: int) -> np.ndarray:
    """The k+1 largest positive finite values of x, descending."""
    a = np.asarray(x, dtype=float)
    a = np.sort(a[np.isfinite(a) & (a > 0)])[::-1]
    return a[:k + 1]


def hill(x, k: int) -> float:
    """Hill estimate of alpha from the k largest values. NaN if undefined."""
    top = _top(x, k)
    if k < 2 or len(top) < k + 1:
        return float('nan')
    m = float(np.mean(np.log(top[:k] / top[k])))
    return 1.0 / m if m > 0 else float('nan')


def rank_alpha(x, k: int) -> float:
    """alpha from regressing log(rank - 1/2) on log(size) over the k largest.

    This is a rank plot (the empirical P(X > x) on log-log axes) read by least
    squares, not a histogram: a log-log frequency plot is badly biased in the
    tail because the counts there are tiny. The 1/2 removes the leading
    small-sample bias.
    """
    top = _top(x, k)[:k]
    if k < 3 or len(top) < k:
        return float('nan')
    lx = np.log(top)
    ly = np.log(np.arange(1, k + 1) - 0.5)
    dx = lx - lx.mean()
    den = float(dx @ dx)
    return float(-(dx @ ly) / den) if den > 0 else float('nan')


def fit_gpd(excess) -> tuple[float, float]:
    """(xi, beta) of a generalised Pareto by probability-weighted moments.

    Closed form, so no optimiser and no convergence failures. Reliable for
    xi < 1/2 (alpha > 2); heavier tails are flagged by tail_profile.
    """
    y = np.sort(np.asarray(excess, dtype=float))
    n = len(y)
    if n < 5:
        return float('nan'), float('nan')
    p = (np.arange(1, n + 1) - 0.35) / n
    a0, a1 = float(y.mean()), float(np.mean((1.0 - p) * y))
    den = a0 - 2.0 * a1
    if den <= 0:
        return float('nan'), float('nan')
    return 2.0 - a0 / den, 2.0 * a0 * a1 / den


def gpd_quantile(p: float, u: float, xi: float, beta: float, rate: float) -> float:
    """Loss exceeded with probability p per day, given P(loss > u) = rate."""
    r = p / rate
    if abs(xi) < 1e-6:
        return u - beta * math.log(r)
    return u + beta / xi * (r ** -xi - 1.0)


# ---------------------------------------------------------------------------
# one asset
# ---------------------------------------------------------------------------

def simple_returns(rows) -> np.ndarray:
    """Simple daily returns from [(iso_date, close), ...]; bad closes dropped."""
    px = np.array([float(c) for _, c in rows
                   if c is not None and math.isfinite(float(c)) and float(c) > 0])
    return px[1:] / px[:-1] - 1.0 if len(px) > 1 else np.empty(0)


def tail_profile(rows, *, side: str = 'loss', one_in_n: int = ONE_IN_N) -> dict:
    """Tail summary for one asset. side='loss' (longs) or 'gain' (shorts).

    With too little data the fitted fields are None and `loss_1_in_n` falls
    back to the worst move observed, so a budget still has something to bite on.
    """
    r = simple_returns(rows)
    x = -r if side == 'loss' else r
    n = len(x)
    worst = float(x.max()) if n else 0.0
    out = {'side': side, 'n_days': n, 'k': None, 'alpha': None, 'alpha_lo': None, 'alpha_hi': None,
           'alpha_rank': None, 'alpha_min': None, 'alpha_max': None, 'threshold': None, 'xi': None,
           'beta': None, 'one_in_n': int(one_in_n), 'loss_1_in_n': max(worst, 0.0),
           'worst': max(worst, 0.0), 'source': 'observed', 'flags': []}
    k = max(MIN_TAIL, int(TAIL_FRACTION * n))
    if n < MIN_DAYS or len(_top(x, k)) < k + 1:
        out['flags'].append(f'only {n} days of history: using the worst observed move')
        return out

    a, ar = hill(x, k), rank_alpha(x, k)
    half = 1.96 / math.sqrt(k)
    grid = [hill(x, j) for j in range(max(MIN_TAIL, k // 2), k + 1)]
    grid = [g for g in grid if math.isfinite(g)]
    u = float(_top(x, k)[k])
    exceed = x[x > u]
    rate = len(exceed) / n
    xi, beta = fit_gpd(exceed - u)
    out.update(k=k, alpha=a, alpha_lo=a * max(1 - half, 0.0), alpha_hi=a * (1 + half), alpha_rank=ar,
               alpha_min=min(grid, default=None), alpha_max=max(grid, default=None),
               threshold=u, xi=xi, beta=beta)

    p = 1.0 / one_in_n
    if math.isfinite(xi) and math.isfinite(beta) and beta > 0 and p < rate:
        q = gpd_quantile(p, u, xi, beta, rate)
        # a long position cannot lose more than itself; a short can
        out['loss_1_in_n'] = min(q, 1.0) if side == 'loss' else q
        out['source'] = 'fitted'
    else:
        out['flags'].append('tail fit failed: using the worst observed move')

    f = out['flags']
    if a <= 2:
        f.append('alpha at or below 2: variance may not exist, so Kelly is unreliable')
    elif out['alpha_lo'] <= 2:
        f.append('alpha could be below 2 within its error band')
    if abs(a - ar) > AGREE_TOL * a:
        f.append('Hill and rank estimates disagree')
    if grid and max(grid) - min(grid) > STABLE_TOL * a:
        f.append('alpha moves with the cut-off')
    if math.isfinite(xi) and xi >= 0.5:
        f.append('tail too heavy for a reliable loss fit')
    if p * n < 1:
        f.append(f'1-in-{one_in_n} lies beyond the {n} days observed')
    return out


# ---------------------------------------------------------------------------
# the book
# ---------------------------------------------------------------------------

def apply_tail_budget(weights, tail_losses, budget: float | None) -> tuple[np.ndarray, float, float]:
    """Scale the whole book so that sum |w_i| * loss_i <= budget.

    Adding the losses assumes every tail hits on the same day. That is the
    conservative end, and deliberately so: correlations measured on ordinary
    days say little about joint extremes. Returns (weights, tail_heat, scale)
    where tail_heat is measured before scaling and scale is in (0, 1].
    A budget of None or 0 switches the limit off.
    """
    w = np.asarray(weights, dtype=float)
    heat = float(np.abs(w) @ np.asarray(tail_losses, dtype=float)) if w.size else 0.0
    if not budget or budget <= 0 or heat <= budget:
        return w, heat, 1.0
    scale = budget / heat
    return w * scale, heat, scale
