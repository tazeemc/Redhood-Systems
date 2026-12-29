"""The stress-test pass answers per narrative title; a title the model echoes
slightly differently must not silently drop that narrative's bear case (runs
#59 and #60 each published narratives with an empty "Bear Case")."""

import json

from redhood_aggregator import Narrative, NarrativeExtractor


def _n(title):
    return Narrative(title, 5, 'hypothesis', 'rationale', [], [])


def _test(title, bear='bear'):
    return {'narrative_title': title, 'bear_case': bear,
            'disconfirming_signals': ['sig'], 'conviction_adjustment': 'Half Size - ok'}


class _FakeMessages:
    def __init__(self, text):
        self._text = text

    def create(self, **kwargs):
        return type('R', (), {'content': [type('C', (), {'text': self._text})()]})()


def _extractor(reply_json):
    ex = NarrativeExtractor.__new__(NarrativeExtractor)
    ex.model = 'test'
    ex.client = type('Client', (), {})()
    ex.client.messages = _FakeMessages(json.dumps(reply_json))
    return ex


class TestMatch:
    def test_exact_titles_match_in_any_order(self):
        a, b = _n('AI Capex'), _n('Iran Oil')
        tests = [_test('Iran Oil', 'oil'), _test('AI Capex', 'capex')]
        assert NarrativeExtractor._match_stress_tests([a, b], tests) == [tests[1], tests[0]]

    def test_label_case_and_punctuation_do_not_matter(self):
        n = _n('AI Capex Durability & Neocloud Credit Stress')
        t = _test('NARRATIVE 2: ai capex durability and neocloud credit stress')
        assert NarrativeExtractor._match_stress_tests([n], [t]) == [t]

    def test_leftovers_pair_by_order_when_counts_line_up(self):
        a, b, c = _n('One'), _n('Two'), _n('Three')
        tests = [_test('One'), _test('Zwei'), _test('Drei')]
        assert NarrativeExtractor._match_stress_tests([a, b, c], tests) == tests

    def test_leftovers_stay_unmatched_when_counts_differ(self):
        a, b, c = _n('One'), _n('Two'), _n('Three')
        tests = [_test('One'), _test('Zwei')]
        assert NarrativeExtractor._match_stress_tests([a, b, c], tests) == [tests[0], None, None]

    def test_no_tests_means_no_matches(self):
        assert NarrativeExtractor._match_stress_tests([_n('One')], []) == [None]


class TestPass:
    def test_mismatched_titles_still_get_their_bear_case_and_warn(self, capsys):
        narratives = [_n('AI Capex'), _n('Iran Oil')]
        ex = _extractor({'stress_tests': [_test('Capex (AI)', 'capex bear'), _test('Oil: Iran', 'oil bear')]})
        ex._stress_test_narratives(narratives)
        assert [n.bear_case for n in narratives] == ['capex bear', 'oil bear']
        assert [n.disconfirming_signals for n in narratives] == [['sig'], ['sig']]

    def test_unmatched_titles_are_reported_in_the_log(self, capsys):
        narratives = [_n('AI Capex'), _n('Iran Oil'), _n('Crypto')]
        ex = _extractor({'stress_tests': [_test('Something else', 'x')]})
        ex._stress_test_narratives(narratives)
        out = capsys.readouterr().out
        assert [n.bear_case for n in narratives] == ['', '', '']
        assert 'matched 0 of 3' in out and "'Something else'" in out
