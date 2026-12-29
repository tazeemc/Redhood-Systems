"""
kelly_sizer.py
RedHood Systems — Kelly Criterion position sizing

Three layers, each a pure function over daily closes:

  1. Univariate Kelly      f*  = (mu - r) / sigma^2          (continuous-time)
  2. Multivariate Kelly    F*  = Sigma^-1 (mu - r 1)         (Nekrasov 2014,
                                                              quadratic approximation)
  3. Fractional Kelly      f   = fraction * F* * regime_multiplier,
                           then a per-position cap and a gross-exposure cap.
  4. Tail budget (opt-in)  the capped book scaled down until every asset's
                           1-in-N-day loss landing together costs no more than
                           `tail_budget` of equity (see tail_risk.py). Layers
                           1-3 see only mean and variance; this one sees tails.

mu and Sigma are annualised sample moments of simple daily returns over a
trailing lookback. Kelly is extremely sensitive to mu, and a trailing mean is
a noisy estimate of it — which is why the fractional layer exists and why the
regime multiplier is never allowed to lever a position above its fractional
Kelly weight (it is clamped to [0, 1]).

Usage:
    from kelly_sizer import size_book

    book = size_book({'NU': [(date, close), ...], 'BTC-USD': [...]},
                     fraction=0.5, rf=0.04, lookback=252,
                     regime_multiplier=0.8, equity=100_000)
"""

from __future__ import annotations

import math

import numpy as np

import tail_risk

TRADING_DAYS = 252
RIDGE = 1e-8                       # keeps Sigma invertible for near-collinear assets


# ---------------------------------------------------------------------------
# moments
# ---------------------------------------------------------------------------

def align_returns(series: dict[str, list[tuple[str, float]]],
                  lookback: int = TRADING_DAYS) -> tuple[list[str], list[str], np.ndarray]:
    """Simple daily returns on the dates every asset has a close for.

    `series` maps symbol -> [(iso_date, close), ...] ascending. Crypto trades
    weekends and equities do not, so the intersection of dates is used and
    each return spans consecutive *common* sessions.

    Returns (symbols, dates, R) with R of shape (n_days, n_assets); dates[i]
    is the date return row i ends on.
    """
    symbols = [s for s, rows in series.items() if rows]
    if not symbols:
        return [], [], np.empty((0, 0))
    maps = {s: {d: float(c) for d, c in series[s] if c is not None and c > 0} for s in symbols}
    common = sorted(set.intersection(*(set(m) for m in maps.values())))
    if len(common) < 3:
        return symbols, [], np.empty((0, len(symbols)))
    common = common[-(int(lookback) + 1):]
    px = np.array([[maps[s][d] for s in symbols] for d in common], dtype=float)
    rets = px[1:] / px[:-1] - 1.0
    return symbols, common[1:], rets


def annualised_moments(rets: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(mu, Sigma) annualised from a (n_days, n_assets) return matrix."""
    n, k = rets.shape
    mu = rets.mean(axis=0) * TRADING_DAYS
    if n < 2:
        return mu, np.zeros((k, k))
    cov = np.atleast_2d(np.cov(rets, rowvar=False, ddof=1)) * TRADING_DAYS
    return mu, cov


# ---------------------------------------------------------------------------
# Kelly
# ---------------------------------------------------------------------------

def univariate_kelly(mu: float, sigma: float, rf: float = 0.0) -> float:
    """f* = (mu - r) / sigma^2. Zero when volatility is zero or undefined."""
    if not (sigma and sigma > 0) or math.isnan(mu) or math.isnan(sigma):
        return 0.0
    return (mu - rf) / (sigma * sigma)


def multivariate_kelly(mu: np.ndarray, cov: np.ndarray, rf: float = 0.0,
                       long_only: bool = True) -> np.ndarray:
    """F* = Sigma^-1 (mu - r 1), optionally restricted to non-negative weights.

    The long-only solution is found with an active-set pass: solve, drop the
    assets with a negative weight, re-solve on the remainder, repeat. That is
    the constrained optimum of the same quadratic whenever the dropped assets
    stay unattractive given the survivors, which is the usual case for a
    small book; it is never worse than clipping the unconstrained solution.
    """
    k = len(mu)
    excess = np.asarray(mu, dtype=float) - rf
    weights = np.zeros(k)
    active = list(range(k))
    while active:
        sub = cov[np.ix_(active, active)] + RIDGE * np.eye(len(active))
        try:
            w = np.linalg.solve(sub, excess[active])
        except np.linalg.LinAlgError:
            w = np.linalg.pinv(sub) @ excess[active]
        if not long_only or (w >= 0).all():
            weights[active] = w
            break
        active = [a for a, wi in zip(active, w, strict=True) if wi > 0]
    return weights


def growth_rate(f: float, mu: float, sigma: float, rf: float = 0.0) -> float:
    """Expected log-growth of a single-asset bet: g(f) = r + f (mu - r) - f^2 sigma^2 / 2."""
    return rf + f * (mu - rf) - 0.5 * f * f * sigma * sigma


def growth_curve(mu: float, sigma: float, rf: float = 0.0, points: int = 41) -> dict:
    """g(f) sampled from 0 to 2 f* (where growth returns to r), for charting."""
    f_star = univariate_kelly(mu, sigma, rf)
    top = 2.0 * f_star if f_star > 0 else 1.0
    fs = np.linspace(0.0, top, points)
    return {'f': [round(float(x), 5) for x in fs],
            'g': [round(float(growth_rate(x, mu, sigma, rf)), 6) for x in fs],
            'f_star': round(float(f_star), 5),
            'g_star': round(float(growth_rate(max(f_star, 0.0), mu, sigma, rf)), 6)}


def apply_caps(weights: np.ndarray, position_cap: float = 0.25,
               gross_cap: float = 1.0) -> np.ndarray:
    """Clip each |weight| to position_cap, then scale the book down to gross_cap."""
    w = np.clip(np.asarray(weights, dtype=float), -position_cap, position_cap)
    gross = float(np.abs(w).sum())
    if gross_cap > 0 and gross > gross_cap:
        w = w * (gross_cap / gross)
    return w


# ---------------------------------------------------------------------------
# the book
# ---------------------------------------------------------------------------

def _clean(v, nd: int = 6):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return round(f, nd)


def size_book(series: dict[str, list[tuple[str, float]]], *,
              fraction: float = 0.5, rf: float = 0.04, lookback: int = TRADING_DAYS,
              regime_multiplier: float | dict[str, float] = 1.0,
              position_cap: float = 0.25, gross_cap: float = 1.0,
              equity: float = 100_000.0, long_only: bool = True,
              tail_budget: float | None = None) -> dict:
    """Size a book of assets end to end.

    regime_multiplier is either one scalar for the whole book (the market
    regime) or a dict symbol -> multiplier (each asset's own regime). Either
    way it is clamped to [0, 1]: a calm regime restores the fractional Kelly
    weight, it never exceeds it.

    tail_budget is a fraction of equity (0.05 = 5%); None or 0 leaves sizing
    unchanged. Tail estimates are reported either way. They use each asset's
    whole price history, not `lookback`: the tail is where data is scarcest.
    """
    fraction = min(max(float(fraction), 0.0), 1.0)
    symbols, dates, rets = align_returns(series, lookback)
    out = {'symbols': symbols, 'n_days': int(rets.shape[0]) if rets.size else 0,
           'from': dates[0] if dates else None, 'to': dates[-1] if dates else None,
           'params': {'fraction': fraction, 'rf': rf, 'lookback': int(lookback),
                      'position_cap': position_cap, 'gross_cap': gross_cap,
                      'equity': equity, 'long_only': bool(long_only),
                      'tail_budget': tail_budget or None},
           'assets': [], 'corr': [], 'gross': 0.0, 'cash': 1.0, 'portfolio': None, 'tail': None}
    if not symbols or rets.shape[0] < 20:
        out['error'] = (f"need at least 20 common trading days, have {out['n_days']}"
                        if symbols else "no price data")
        return out

    mu, cov = annualised_moments(rets)
    sig = np.sqrt(np.clip(np.diag(cov), 0.0, None))
    multi = multivariate_kelly(mu, cov, rf, long_only=long_only)

    def mult_for(sym: str) -> float:
        m = regime_multiplier.get(sym, 1.0) if isinstance(regime_multiplier, dict) else regime_multiplier
        try:
            m = float(m)
        except (TypeError, ValueError):
            m = 1.0
        return 0.0 if math.isnan(m) else min(max(m, 0.0), 1.0)

    mults = np.array([mult_for(s) for s in symbols])
    fractional = multi * fraction
    scaled = fractional * mults
    capped = apply_caps(scaled, position_cap, gross_cap)
    tails = [tail_risk.tail_profile(series[s], side='gain' if capped[i] < 0 else 'loss')
             for i, s in enumerate(symbols)]
    final, tail_heat, tail_scale = tail_risk.apply_tail_budget(
        capped, [t['loss_1_in_n'] for t in tails], tail_budget)

    with np.errstate(divide='ignore', invalid='ignore'):
        denom = np.outer(sig, sig)
        corr = np.where(denom > 0, cov / denom, 0.0)

    for i, s in enumerate(symbols):
        uni = univariate_kelly(float(mu[i]), float(sig[i]), rf)
        if long_only:
            uni = max(uni, 0.0)
        out['assets'].append({
            'symbol': s,
            'mu': _clean(mu[i]), 'sigma': _clean(sig[i]),
            'sharpe': _clean((mu[i] - rf) / sig[i]) if sig[i] > 0 else None,
            'kelly_uni': _clean(uni, 4),
            'kelly_multi': _clean(multi[i], 4),
            'fractional': _clean(fractional[i], 4),
            'regime_mult': _clean(mults[i], 4),
            'scaled': _clean(scaled[i], 4),
            'weight': _clean(final[i], 4),
            'dollars': _clean(final[i] * equity, 2),
            'tail': {key: _clean(v) if isinstance(v, float) else v for key, v in tails[i].items()},
            'curve': growth_curve(float(mu[i]), float(sig[i]), rf),
        })
    out['corr'] = [[_clean(c, 3) for c in row] for row in corr]
    out['tail'] = {'one_in_n': tail_risk.ONE_IN_N, 'budget': tail_budget or None,
                   'heat_before': _clean(tail_heat), 'heat': _clean(tail_heat * tail_scale),
                   'scale': _clean(tail_scale)}
    gross = float(np.abs(final).sum())
    out['gross'] = _clean(gross, 4)
    out['cash'] = _clean(1.0 - float(final.sum()), 4)
    p_mu = float(final @ mu + (1.0 - final.sum()) * rf)
    p_var = float(final @ cov @ final)
    p_sig = math.sqrt(max(p_var, 0.0))
    out['portfolio'] = {
        'mu': _clean(p_mu), 'sigma': _clean(p_sig),
        'growth': _clean(p_mu - 0.5 * p_var),
        'sharpe': _clean((p_mu - rf) / p_sig) if p_sig > 0 else None,
    }
    return out
