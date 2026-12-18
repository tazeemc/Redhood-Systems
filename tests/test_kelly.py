"""Kelly sizer: the closed forms mean what they say, and the safety layers hold."""

import math

import pytest

np = pytest.importorskip("numpy")

import kelly_sizer as K  # noqa: E402


def _series(rets, start=100.0, first_day=1):
    """[(iso_date, close)] from daily simple returns (dates are just ordered labels)."""
    px = [start]
    for r in rets:
        px.append(px[-1] * (1 + r))
    return [(f"2026-{1 + (first_day + i) // 28:02d}-{1 + (first_day + i) % 28:02d}", p)
            for i, p in enumerate(px)]


def test_univariate_matches_closed_form():
    assert K.univariate_kelly(0.12, 0.20, 0.04) == pytest.approx(0.08 / 0.04)
    assert K.univariate_kelly(0.12, 0.0, 0.04) == 0.0
    assert K.univariate_kelly(float('nan'), 0.2) == 0.0


def test_growth_peaks_at_kelly_and_returns_to_rf_at_twice_kelly():
    mu, sig, rf = 0.15, 0.30, 0.03
    f = K.univariate_kelly(mu, sig, rf)
    g = K.growth_rate(f, mu, sig, rf)
    assert g > K.growth_rate(f * 0.9, mu, sig, rf)
    assert g > K.growth_rate(f * 1.1, mu, sig, rf)
    assert K.growth_rate(2 * f, mu, sig, rf) == pytest.approx(rf)
    curve = K.growth_curve(mu, sig, rf)
    assert curve['g'][0] == pytest.approx(rf)
    assert max(curve['g']) == pytest.approx(curve['g_star'], abs=1e-6)


def test_multivariate_reduces_to_univariate_when_uncorrelated():
    mu = np.array([0.10, 0.20])
    cov = np.diag([0.04, 0.25])
    w = K.multivariate_kelly(mu, cov, rf=0.02, long_only=False)
    assert w[0] == pytest.approx(0.08 / 0.04, rel=1e-5)
    assert w[1] == pytest.approx(0.18 / 0.25, rel=1e-5)


def test_long_only_drops_the_negative_asset_and_resolves():
    mu = np.array([0.12, -0.05])
    cov = np.array([[0.04, 0.01], [0.01, 0.09]])
    free = K.multivariate_kelly(mu, cov, long_only=False)
    assert free[1] < 0
    w = K.multivariate_kelly(mu, cov, long_only=True)
    assert w[1] == 0.0
    assert w[0] == pytest.approx(0.12 / 0.04, rel=1e-5)      # re-solved alone, not just clipped


def test_caps_clip_positions_then_scale_gross():
    w = K.apply_caps(np.array([2.0, 0.5, 0.1]), position_cap=0.4, gross_cap=0.6)
    assert np.abs(w).sum() == pytest.approx(0.6)
    assert w[0] == pytest.approx(w[1])                        # both hit the 0.4 cap first
    assert (K.apply_caps(np.array([0.1, 0.1]), 0.25, 1.0) == np.array([0.1, 0.1])).all()


def test_align_uses_only_common_dates():
    a = [("2026-01-02", 100.0), ("2026-01-03", 101.0), ("2026-01-05", 102.0), ("2026-01-06", 103.0)]
    b = [("2026-01-02", 50.0), ("2026-01-05", 55.0), ("2026-01-06", 55.0)]     # no weekend bar
    syms, dates, rets = K.align_returns({'A': a, 'B': b})
    assert syms == ['A', 'B']
    assert dates == ["2026-01-05", "2026-01-06"]
    assert rets[0, 0] == pytest.approx(0.02)                  # 100 -> 102 across the gap
    assert rets[0, 1] == pytest.approx(0.10)


def test_size_book_end_to_end_and_regime_never_levers_up():
    rng = np.random.default_rng(3)
    series = {'UP': _series(rng.normal(0.002, 0.01, 300)),
              'DOWN': _series(rng.normal(-0.006, 0.02, 300))}
    base = K.size_book(series, fraction=0.5, rf=0.0, regime_multiplier=1.0,
                       position_cap=10, gross_cap=100)
    by = {a['symbol']: a for a in base['assets']}
    assert by['UP']['weight'] > 0
    assert by['DOWN']['weight'] == 0                          # long only
    assert by['UP']['fractional'] == pytest.approx(by['UP']['kelly_multi'] * 0.5, rel=1e-3)

    hot = K.size_book(series, fraction=0.5, rf=0.0, regime_multiplier=2.5,
                      position_cap=10, gross_cap=100)
    assert hot['assets'][0]['weight'] == pytest.approx(by['UP']['weight'])    # clamped to 1x

    crisis = K.size_book(series, fraction=0.5, rf=0.0, regime_multiplier={'UP': 0.0})
    assert all(a['weight'] == 0 for a in crisis['assets'])
    assert crisis['cash'] == pytest.approx(1.0)

    capped = K.size_book(series, fraction=1.0, rf=0.0, position_cap=0.25, gross_cap=1.0,
                         equity=40_000)
    assert capped['assets'][0]['weight'] <= 0.25 + 1e-9
    assert capped['assets'][0]['dollars'] == pytest.approx(capped['assets'][0]['weight'] * 40_000, abs=0.01)
    assert not any(isinstance(v, float) and math.isnan(v) for a in capped['assets'] for v in a.values()
                   if not isinstance(v, dict))


def test_size_book_reports_too_little_data():
    out = K.size_book({'A': _series([0.01] * 5)})
    assert 'error' in out and out['assets'] == []
    assert K.size_book({})['error'] == 'no price data'
