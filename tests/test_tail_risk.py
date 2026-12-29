"""Tail estimators recover known tails, warn when they cannot, and only ever shrink a book."""

import math

import pytest

np = pytest.importorskip("numpy")

import kelly_sizer as K  # noqa: E402
import tail_risk as R  # noqa: E402


def _pareto(alpha, n, seed=0):
    return np.random.default_rng(seed).random(n) ** (-1.0 / alpha)


def _rows(rets, start=100.0):
    px = start * np.cumprod(np.concatenate([[1.0], 1.0 + np.asarray(rets)]))
    days = np.arange('2020-01-01', len(px), dtype='datetime64[D]')
    return [(str(d), float(p)) for d, p in zip(days, px, strict=True)]


def _t_returns(df, n, scale=0.01, seed=0):
    return np.clip(np.random.default_rng(seed).standard_t(df, n) * scale, -0.9, None)


@pytest.mark.parametrize('alpha', [1.5, 3.0, 4.0])
def test_both_estimators_recover_a_pareto_index(alpha):
    x = _pareto(alpha, 20_000)
    assert R.hill(x, 2_000) == pytest.approx(alpha, rel=0.08)
    assert R.rank_alpha(x, 2_000) == pytest.approx(alpha, rel=0.10)


def test_hill_is_fooled_by_a_shift():
    # Resnick's example: the same tail moved along the axis. Hill reads the clean
    # sample correctly and the shifted one badly, at the same cut-off.
    x = _pareto(1.0, 5_000)
    assert R.hill(x, 2_500) == pytest.approx(1.0, abs=0.06)
    assert R.hill(x + 2.0, 2_500) > 1.3


@pytest.mark.parametrize('xi', [0.0, 0.25, 0.4])
def test_gpd_fit_recovers_parameters(xi):
    v = np.random.default_rng(1).random(50_000)
    y = -2.0 * np.log(v) if xi == 0 else 2.0 / xi * (v ** -xi - 1.0)
    got_xi, got_beta = R.fit_gpd(y)
    assert got_xi == pytest.approx(xi, abs=0.04)
    assert got_beta == pytest.approx(2.0, rel=0.04)


def test_tail_loss_is_a_probability_over_all_days():
    r = _t_returns(4, 40_000)
    p = R.tail_profile(_rows(r), one_in_n=1000)
    assert p['source'] == 'fitted'
    assert np.mean(-r > p['loss_1_in_n']) == pytest.approx(1 / 1000, rel=0.25)


def test_heavier_tails_get_a_lower_alpha_and_a_bigger_loss():
    heavy, light = _t_returns(3, 5_000), np.random.default_rng(0).normal(0, 1, 5_000)
    light = light * heavy.std() / light.std()                 # same variance: Kelly cannot tell them apart
    a, b = R.tail_profile(_rows(heavy), one_in_n=2000), R.tail_profile(_rows(light), one_in_n=2000)
    assert a['alpha'] < b['alpha']
    assert a['loss_1_in_n'] > 1.3 * b['loss_1_in_n']


def test_short_side_uses_the_gain_tail():
    r = np.abs(_t_returns(3, 2_000)) * np.where(np.arange(2_000) % 2, 1.0, -0.2)
    rows = _rows(r)
    assert R.tail_profile(rows, side='gain')['loss_1_in_n'] > R.tail_profile(rows)['loss_1_in_n']


def test_short_history_falls_back_to_the_worst_move_and_says_so():
    p = R.tail_profile(_rows([0.01, -0.07, 0.02] * 10))
    assert p['alpha'] is None and p['source'] == 'observed'
    assert p['loss_1_in_n'] == pytest.approx(0.07)
    assert p['flags'] and 'worst observed' in p['flags'][0]
    assert R.tail_profile([])['loss_1_in_n'] == 0.0


def test_infinite_variance_is_flagged():
    p = R.tail_profile(_rows(_t_returns(1.3, 4_000, scale=0.003)))
    assert p['alpha'] < 2
    assert any('variance may not exist' in f for f in p['flags'])


def test_flat_prices_do_not_crash():
    p = R.tail_profile(_rows(np.zeros(400)))
    assert p['alpha'] is None and p['loss_1_in_n'] == 0.0


def test_budget_scales_down_and_never_up():
    w, heat, scale = R.apply_tail_budget([0.5, -0.5], [0.10, 0.20], 0.05)
    assert heat == pytest.approx(0.15) and scale == pytest.approx(1 / 3)
    assert np.abs(w) @ np.array([0.10, 0.20]) == pytest.approx(0.05)
    for off in (None, 0, 0.5):
        w, _, scale = R.apply_tail_budget([0.5, -0.5], [0.10, 0.20], off)
        assert scale == 1.0 and list(w) == [0.5, -0.5]


def test_size_book_is_unchanged_until_a_budget_is_set():
    series = {'A': _rows(0.002 + _t_returns(4, 500, 0.008, 2)), 'B': _rows(0.002 + _t_returns(3, 500, 0.012, 3))}
    kw = dict(rf=0.0, position_cap=0.5, gross_cap=1.0)
    base = K.size_book(series, **kw)
    assert base['tail']['scale'] == 1.0 and base['tail']['heat'] > 0
    tight = K.size_book(series, tail_budget=0.01, **kw)
    assert tight['tail']['heat'] == pytest.approx(0.01, abs=1e-6)
    s = tight['tail']['scale']
    assert 0 < s < 1
    for a, b in zip(base['assets'], tight['assets'], strict=True):
        assert b['weight'] == pytest.approx(a['weight'] * s, abs=2e-4)
    assert not any(isinstance(v, float) and not math.isfinite(v) for a in base['assets'] for v in a['tail'].values())
