"""The local app: API contract, the live -> database price fallback, and the
guards that keep a pipeline run from being started by anything but its own page."""

import sqlite3
import sys

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

import models  # noqa: E402
import redhood_app as A  # noqa: E402


def _rows(n=320, drift=0.0006, vol=0.008, seed=1, start=100.0):
    rng = np.random.default_rng(seed)
    px = start * np.exp(np.cumsum(rng.normal(drift, vol, n)))
    days = np.arange('2025-06-02', n, dtype='datetime64[D]')
    return [(str(d), float(p)) for d, p in zip(days, px, strict=True)]


@pytest.fixture
def live(monkeypatch):
    """Yahoo, replaced: every symbol resolves to a deterministic series."""
    calls = []

    def fake(symbol, range_='2y', timeout=8.0):
        calls.append(symbol)
        if symbol == 'NOPE':
            raise OSError('unreachable')
        rows = _rows(seed=sum(map(ord, symbol)), vol=0.03 if symbol.startswith('BTC') else 0.008)
        return {'rows': rows, 'last': rows[-1][1], 'prev': rows[-2][1], 'currency': 'USD', 'name': symbol}

    monkeypatch.setattr(A, 'fetch_yahoo', fake)
    return calls


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / 'redhood.db')
    models.init_schema(path)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO runs (id, run_at, hours_back, feeds_collected, narratives_extracted) "
                 "VALUES (1, '2026-12-01T12:00:00', 1, 12, 1)")
    conn.execute("INSERT INTO narratives (id, run_id, title, entropy_risk, hypothesis, rationale, catalysts, "
                 "created_at) VALUES ('n1', 1, 'Fintech rerating', 4, 'Long NU into earnings', 'why', '[\"Q4\"]', "
                 "'2026-12-01T12:00:00')")
    conn.executemany("INSERT INTO prices (ticker, price_date, close) VALUES ('NOPE', ?, ?)", _rows(120))
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def client(db, live):
    return TestClient(A.create_app(db))


def test_parse_symbols_validates_and_dedupes():
    assert A.parse_symbols(' spy, nu;BTC nu ') == ['SPY', 'NU', 'BTC']
    assert A.parse_symbols('') == A.DEFAULT_SYMBOLS
    with pytest.raises(A.HTTPException):
        A.parse_symbols('SPY,../etc')
    with pytest.raises(A.HTTPException):
        A.parse_symbols(','.join(f'S{i}' for i in range(20)))
    assert A.yahoo_symbol('BTC') == 'BTC-USD' and A.yahoo_symbol('NU') == 'NU'


def test_index_and_assets_are_served(client):
    r = client.get('/')
    assert r.status_code == 200 and 'REDHOOD' in r.text
    assert client.get('/assets/app/app.js').status_code == 200
    assert 'RH_CONFIG' in client.get('/terminal').text
    assert client.get('/favicon-terminal.svg').status_code == 200           # docs/ siblings of the terminal
    assert client.get('/nope.html').status_code == 404
    assert client.get('/..%2F.env').status_code == 404


def test_status_reports_database_and_never_leaks_the_key(client, monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-ant-secret-value')
    body = client.get('/api/status').json()
    assert body['has_api_key'] is True
    assert 'sk-ant' not in client.get('/api/status').text
    assert body['db']['exists'] and body['db']['counts']['runs'] == 1
    assert body['db']['latest_run']['id'] == 1


def test_regime_is_live_json_safe_and_cached(client, live):
    body = client.get('/api/regime?symbols=SPY,BTC').json()
    spy, btc = body['items']
    assert spy['source'] == 'live' and spy['regime']['label'] in A.REGIME_DESCRIPTIONS
    h = spy['history']
    assert len(h['date']) == len(h['T']) == len(h['label']) == A.HISTORY_POINTS
    assert h['date'][-1] == spy['regime']['as_of']
    assert btc['regime']['temperature'] > spy['regime']['temperature']        # 3% vs 0.8% daily vol
    assert btc['regime']['hot'] is True
    client.get('/api/regime?symbols=SPY,BTC')
    assert live.count('SPY') == 1                             # second call served from the TTL cache
    client.get('/api/regime?symbols=SPY&refresh=true')
    assert live.count('SPY') == 2


def test_price_fallback_to_database_is_labelled(client):
    item = client.get('/api/regime?symbols=NOPE').json()['items'][0]
    assert item['source'] == 'db' and 'unreachable' in item['error']
    assert item['regime'] is not None and item['n'] == 120


def test_no_data_anywhere_is_reported_not_raised(tmp_path, monkeypatch):
    def down(symbol, range_='2y', timeout=8.0):
        raise OSError('offline')
    monkeypatch.setattr(A, 'fetch_yahoo', down)
    c = TestClient(A.create_app(str(tmp_path / 'missing.db')))
    item = c.get('/api/regime?symbols=SPY').json()['items'][0]
    assert item['source'] == 'none' and item['regime'] is None
    assert c.get('/api/status').json()['db']['exists'] is False
    assert c.get('/api/narratives').json()['narratives'] == []
    assert c.get('/api/kelly?symbols=SPY').json()['error']
    assert c.get('/api/bundle').status_code == 404


def test_kelly_scales_by_market_regime_and_respects_caps(client, live):
    body = client.get('/api/kelly?symbols=NU,BTC&fraction=0.5&position_cap=0.2&gross_cap=0.3').json()
    assert [a['symbol'] for a in body['assets']] == ['NU', 'BTC']
    assert body['regime']['mode'] == 'market' and body['regime']['symbol'] == 'SPY'
    assert 'SPY' in live                                      # fetched for the regime, not sized
    assert all(0 <= a['weight'] <= 0.2 + 1e-9 for a in body['assets'])
    assert body['gross'] <= 0.3 + 1e-9
    for a in body['assets']:
        assert a['regime_mult'] <= 1.0
    off = client.get('/api/kelly?symbols=NU,BTC&regime_mode=off').json()
    assert all(a['regime_mult'] == 1.0 for a in off['assets'])
    assert client.get('/api/kelly?regime_mode=bogus').status_code == 422
    assert client.get('/api/kelly?fraction=3').status_code == 422


def test_narratives_filter(client):
    assert client.get('/api/narratives').json()['total'] == 1
    assert client.get('/api/narratives?q=fintech').json()['total'] == 1
    assert client.get('/api/narratives?q=zzz').json()['total'] == 0


def test_requests_for_another_host_or_origin_are_refused(client):
    assert client.get('/api/status', headers={'host': 'evil.example'}).status_code == 403
    r = client.post('/api/pipeline/run', json={'job': 'terminal'},
                    headers={'origin': 'https://evil.example'})
    assert r.status_code == 403
    assert A._host_of('[::1]:8800') == '::1' and A._host_of('http://localhost:8800') == 'localhost'


def test_pipeline_only_runs_whitelisted_jobs(client, monkeypatch):
    assert client.post('/api/pipeline/run', json={'job': 'rm -rf /'}).status_code == 400
    monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
    r = client.post('/api/pipeline/run', json={'job': 'aggregate', 'hours': 1})
    assert r.status_code == 409 and 'ANTHROPIC_API_KEY' in r.json()['detail']
    assert client.get('/api/pipeline').json()['status'] == 'idle'


def test_job_runner_streams_output_and_blocks_a_second_job(monkeypatch):
    runner = A.JobRunner()
    monkeypatch.setattr(runner, 'command', lambda job, hours: [
        sys.executable, '-u', '-c',
        "import os,time;print('one');print(os.environ.get('REDHOOD_NO_PUBLISH'));time.sleep(0.4);print('three')"])
    runner.start('terminal')
    with pytest.raises(A.HTTPException):
        runner.start('terminal')
    for _ in range(100):
        if runner.status()['status'] != 'running':
            break
        A.time.sleep(0.05)
    st = runner.status()
    assert st['status'] == 'done' and st['returncode'] == 0
    assert st['lines'] == ['one', '1', 'three']               # publishing is off unless asked for
    assert runner.status(since=2)['lines'] == ['three'] and st['next'] == 3


def test_fetch_yahoo_parses_the_chart_payload(monkeypatch):
    import io
    import json as _json
    day = 86400
    t0 = 1764599400                                           # 2025-12-01 14:30 UTC (09:30 New York)
    payload = {'chart': {'result': [{
        'meta': {'gmtoffset': -18000, 'regularMarketPrice': 103.5, 'currency': 'USD', 'shortName': 'Test'},
        'timestamp': [t0, t0 + day, t0 + 2 * day, t0 + 2 * day + 3600],
        'indicators': {'quote': [{'close': [100.0, None, 102.0, 103.0]}]}}]}}
    seen = {}

    def fake_urlopen(req, timeout=0):
        seen['url'] = req.full_url
        return io.BytesIO(_json.dumps(payload).encode())

    monkeypatch.setattr(A.urllib.request, 'urlopen', fake_urlopen)
    got = A.fetch_yahoo('BTC')
    assert '/chart/BTC-USD?' in seen['url']                   # alias applied, symbol URL-quoted
    # the null close is dropped and the same-day live bar replaces, not duplicates
    assert got['rows'] == [('2025-12-01', 100.0), ('2025-12-03', 103.0)]
    assert got['last'] == 103.5 and got['prev'] == 100.0


def test_kelly_reports_tails_and_applies_the_budget(client):
    url = '/api/kelly?symbols=NU,BTC&regime_mode=off&long_only=false'   # both sides, so weights are non-zero
    base = client.get(url).json()
    assert base['tail']['budget'] is None and base['tail']['scale'] == 1.0      # off unless asked for
    assert all(a['tail']['loss_1_in_n'] > 0 for a in base['assets'])
    heat = base['tail']['heat']
    assert heat > 0
    cut = client.get(f'{url}&tail_budget={heat / 2}').json()
    assert cut['tail']['scale'] == pytest.approx(0.5, abs=0.01)
    assert cut['gross'] == pytest.approx(base['gross'] / 2, abs=0.01)
    assert client.get(url + '&tail_budget=2').status_code == 422
