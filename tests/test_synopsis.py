"""The report's opening synopsis: the request built from the lead narrative, the guard that keeps the
model from adding facts, the deterministic fallback, the model pass with its single retry, and the
report itself (model text, escaped; else fallback)."""

import json

import pytest

from redhood_aggregator import (Narrative, NarrativeExtractor, RedHoodAggregator,
                                _fallback_synopsis, _parse_synopsis, _split_conviction,
                                _synopsis_material, _synopsis_problems, _synopsis_request)


def _n(title, hypothesis='Long XLP', rationale='Heat budget is exhausted at 0% so hedge only.',
       catalysts=None, bear='', signs=None, conviction='', prior=0):
    n = Narrative(title, 6, hypothesis, rationale, catalysts or [], [], bear_case=bear,
                  disconfirming_signals=signs or [], conviction_adjustment=conviction)
    n.prior_mentions = prior
    return n


def _tested_lead():
    return _n('Nvidia Governance Shock', 'Long XLP vs short SMH',
              catalysts=['Nvidia statement', 'DOJ update'],
              bear='The pair bleeds carry if AI grinds higher.', signs=['NVDA reclaims 120'],
              conviction='Quarter Size \u2014 crowded', prior=2)


def _untested_lead():
    return _n('Nvidia Governance Shock', 'Long XLP vs short SMH',
              catalysts=['Nvidia statement', 'DOJ update'])


def _second():
    return _n('Iran Oil Risk', 'Long CRAK', 'Tanker squeeze lifts refining margins.',
              catalysts=['EIA data'], bear='Crude reverses on talks.', signs=['Brent below 80'],
              conviction='Half Size \u2014 fine')


GOOD = [
    "Nvidia's governance shock is the lead idea, and the desk answers it defensively with long XLP against short SMH.",
    'The pair is held at Quarter Size because the heat budget is exhausted at 0%, and it waits on a Nvidia statement and a DOJ update.',
    'The stress test warns that the pair bleeds carry if AI grinds higher, and the idea fails if NVDA reclaims 120.',
]

GOOD_UNTESTED = [
    "Nvidia's governance shock is the lead idea, and the desk answers it defensively with long XLP against short SMH.",
    'The heat budget is exhausted at 0%, so it is a hedge only, and it waits on a Nvidia statement and a DOJ update. The desk has no tested counter-argument today.',
]


class _Client:
    """Fake Anthropic client: returns (or raises) the queued replies in order."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts = []
        self.messages = self

    def create(self, **kwargs):
        self.prompts.append(kwargs['messages'][0]['content'])
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return type('R', (), {'content': [type('C', (), {'text': reply})()]})()


def _extractor(*replies):
    ex = NarrativeExtractor.__new__(NarrativeExtractor)
    ex.model = 'test'
    ex.client = _Client(*replies)
    return ex


def _json(paragraphs):
    return json.dumps({'paragraphs': paragraphs})


class TestMaterial:
    def test_lists_each_narrative_with_its_stress_test(self):
        text = _synopsis_material([_tested_lead(), _second()])
        assert 'NARRATIVE 1 (lead): Nvidia Governance Shock' in text
        assert 'NARRATIVE 2: Iran Oil Risk' in text
        assert 'Stress test, bear case: The pair bleeds carry if AI grinds higher.' in text
        assert 'Stress test, disconfirming signals: NVDA reclaims 120' in text
        assert 'Stress test, conviction: Quarter Size \u2014 crowded' in text
        assert 'Seen before' not in text      # pipeline bookkeeping, not analysis: it only confuses the writer

    def test_untested_narrative_has_no_stress_test_lines(self):
        text = _synopsis_material([_n('Plain')])
        assert 'Stress test' not in text and 'Seen before' not in text


class TestRequest:
    def test_only_the_lead_goes_in(self):
        prompt, material, tested, count = _synopsis_request([_tested_lead(), _second()])
        assert 'Nvidia Governance Shock' in material
        assert 'Iran Oil Risk' not in prompt and 'CRAK' not in prompt
        assert tested is True and count == 3
        assert 'three paragraphs' in prompt
        assert '{"paragraphs": ["paragraph 1", "paragraph 2", "paragraph 3"]}' in prompt
        assert 'The idea has a stress test' in prompt
        assert '{{' not in prompt                     # every placeholder was filled
        assert 'MARKET REGIME' not in prompt          # the regime figures are not given to the writer

    def test_lead_without_a_stress_test_gets_two_paragraphs(self):
        prompt, material, tested, count = _synopsis_request([_untested_lead(), _second()])
        assert tested is False and count == 2
        assert 'two paragraphs' in prompt
        assert '{"paragraphs": ["paragraph 1", "paragraph 2"]}' in prompt
        assert 'The idea has NO stress test today' in prompt
        assert 'There is no third paragraph' in prompt
        assert 'Iran Oil Risk' not in prompt           # a tested narrative further down does not leak in
        assert 'Stress test, bear case' not in material

    def test_material_is_never_rescanned_for_placeholders(self):
        lead = _n('Lead', rationale='mentions {{COUNT}} and {{OUTPUT}} literally', bear='b')
        prompt, *_ = _synopsis_request([lead])
        assert 'mentions {{COUNT}} and {{OUTPUT}} literally' in prompt


class TestGuard:
    MATERIAL = _synopsis_material([_tested_lead()])

    def problems(self, paragraphs, **kw):
        return _synopsis_problems(paragraphs, self.MATERIAL, **kw)

    def test_faithful_text_passes(self):
        assert self.problems(GOOD) == []

    def test_invented_figure_is_caught(self):
        bad = [*GOOD[:2], GOOD[2].replace('120', '135')]
        [problem] = self.problems(bad)
        assert problem == 'figures not in the material: 135'

    def test_figure_formatting_with_commas_matches(self):
        material = 'Hypothesis: long 1200 shares'
        assert _synopsis_problems(['It is long 1,200 shares.', 'Then more.', 'Last.'], material) == []

    def test_invented_ticker_is_caught_but_common_acronyms_are_not(self):
        bad = [GOOD[0], GOOD[1] + ' TSLA is not part of this.', GOOD[2] + ' The Fed and the SEC watch.']
        [problem] = self.problems(bad)
        assert problem == 'tokens not in the material: TSLA'

    def test_stress_test_claimed_when_none_ran(self):
        assert 'mentions a stress test although none was run' in self.problems(GOOD, stress_tested=False)
        assert self.problems(GOOD, stress_tested=True) == []

    def test_bear_case_wording_counts_too(self):
        bad = [GOOD[0], GOOD[1], 'The bear case is that AI grinds higher.']
        assert 'mentions a stress test although none was run' in self.problems(bad, stress_tested=False)

    def test_narrative_numbers_are_caught(self):
        bad = [GOOD[0], GOOD[1] + ' Narrative 2 agrees.', GOOD[2]]
        assert 'refers to narratives by number' in self.problems(bad)

    def test_markdown_is_caught(self):
        assert 'markdown or list formatting' in self.problems([GOOD[0], '- a bullet about XLP', GOOD[2]])
        assert 'markdown or list formatting' in self.problems([GOOD[0], '**XLP** is long', GOOD[2]])

    def test_paragraph_count_must_match_the_request(self):
        assert '1 paragraphs (write exactly 3)' in self.problems([GOOD[0]])
        assert '5 paragraphs (write exactly 3)' in self.problems([GOOD[0]] * 5)
        assert '3 paragraphs (write exactly 2)' in self.problems(GOOD, expected=2)
        assert self.problems(GOOD[:2], stress_tested=False, expected=2) == []


class TestParse:
    def test_plain_json(self):
        assert _parse_synopsis(_json(['a', ' b '])) == ['a', 'b']

    def test_fenced_json(self):
        assert _parse_synopsis('```json\n' + _json(['a', 'b']) + '\n```') == ['a', 'b']

    def test_wrong_shape_raises_value_error(self):
        for reply in ('{"text": "x"}', '["a", "b"]', 'not json'):
            with pytest.raises(ValueError):
                _parse_synopsis(reply)


class TestFallback:
    def test_stays_on_the_lead_narrative(self):
        paragraphs = _fallback_synopsis([_tested_lead(), _second()])
        assert len(paragraphs) == 3
        assert paragraphs[0] == 'Heat budget is exhausted at 0% so hedge only.'
        assert 'What settles it next: Nvidia statement; DOJ update.' in paragraphs[1]
        assert 'holds the idea at Quarter Size: crowded.' in paragraphs[1]
        assert 'a second theme, Iran Oil Risk: Long CRAK.' in paragraphs[1]
        assert paragraphs[2] == ('Where it goes wrong: The pair bleeds carry if AI grinds higher. '
                                 'Signs of that: NVDA reclaims 120.')

    def test_pushback_from_another_narrative_is_named_as_such(self):
        paragraphs = _fallback_synopsis([_n('Lead'), _second()])
        assert paragraphs[-1].startswith('The sharpest pushback is on Iran Oil Risk: Crude reverses on talks.')
        assert 'However' not in ' '.join(paragraphs)

    def test_no_stress_tests_gives_two_paragraphs(self):
        paragraphs = _fallback_synopsis([_n('Lead', catalysts=['EIA data']), _n('Other', 'Long CRAK')])
        assert len(paragraphs) == 2
        assert 'bear' not in ' '.join(paragraphs).lower()

    def test_pass_verdict_reads_naturally(self):
        lead = _n('Lead', conviction='Pass \u2014 the edge is gone')
        assert 'the stress test advises passing on it: the edge is gone.' in _fallback_synopsis([lead])[1]

    def test_empty(self):
        assert _fallback_synopsis([]) == []

    @pytest.mark.parametrize('text,expected', [
        ('Quarter Size \u2014 crowded', ('Quarter Size', 'crowded')),
        ('Half Size - fine', ('Half Size', 'fine')),
        ('Pass', ('Pass', '')),
        ('', ('', '')),
    ])
    def test_split_conviction(self, text, expected):
        assert _split_conviction(text) == expected


class TestWriteSynopsis:
    def test_returns_the_model_paragraphs_and_sends_the_lead_only(self):
        ex = _extractor(_json(GOOD))
        assert ex.write_synopsis([_tested_lead(), _second()]) == GOOD
        [prompt] = ex.client.prompts
        assert 'NARRATIVE 1 (lead): Nvidia Governance Shock' in prompt
        assert 'Iran Oil Risk' not in prompt
        assert '{{' not in prompt
        assert '{"paragraphs"' in prompt               # the JSON braces survive

    def test_a_lead_without_a_stress_test_gets_a_two_paragraph_synopsis(self):
        ex = _extractor(_json(GOOD_UNTESTED))
        assert ex.write_synopsis([_untested_lead(), _second()]) == GOOD_UNTESTED
        assert 'NO stress test today' in ex.client.prompts[0]

    def test_a_third_paragraph_is_rejected_when_the_lead_has_no_case_against(self):
        three = [*GOOD_UNTESTED, 'A third paragraph about XLP.']
        ex = _extractor(_json(three), _json(GOOD_UNTESTED))
        assert ex.write_synopsis([_untested_lead()]) == GOOD_UNTESTED
        assert '3 paragraphs (write exactly 2)' in ex.client.prompts[1]

    def test_a_rejected_reply_gets_one_retry_with_the_reason(self):
        invented = [GOOD[0], GOOD[1] + ' TSLA also.', GOOD[2]]
        ex = _extractor(_json(invented), _json(GOOD))
        assert ex.write_synopsis([_tested_lead(), _second()]) == GOOD
        assert len(ex.client.prompts) == 2
        assert 'YOUR PREVIOUS REPLY WAS REJECTED: tokens not in the material: TSLA' in ex.client.prompts[1]
        assert 'YOUR PREVIOUS REPLY' not in ex.client.prompts[0]

    def test_unreadable_reply_is_retried(self):
        ex = _extractor('Sure! Here is the synopsis.', _json(GOOD))
        assert ex.write_synopsis([_tested_lead(), _second()]) == GOOD
        assert 'unreadable reply' in ex.client.prompts[1]

    def test_two_rejections_mean_none(self, capsys):
        invented = [GOOD[0], GOOD[1] + ' TSLA also.', GOOD[2]]
        ex = _extractor(_json(invented), _json(invented))
        assert ex.write_synopsis([_tested_lead(), _second()]) is None
        assert 'rejected twice' in capsys.readouterr().out

    def test_no_stress_test_claim_when_none_ran(self):
        claim = [GOOD_UNTESTED[0], 'The stress test says the pair fails.']
        ex = _extractor(_json(claim), _json(claim))
        assert ex.write_synopsis([_untested_lead(), _second()]) is None
        assert 'mentions a stress test although none was run' in ex.client.prompts[1]

    def test_api_failure_is_not_retried(self, capsys):
        ex = _extractor(RuntimeError('network down'))
        assert ex.write_synopsis([_tested_lead()]) is None
        assert len(ex.client.prompts) == 1
        assert 'Synopsis pass failed (RuntimeError: network down)' in capsys.readouterr().out

    def test_nothing_to_write_makes_no_call(self):
        ex = _extractor()
        assert ex.write_synopsis([]) is None
        assert ex.client.prompts == []


class TestReport:
    def _html(self, tmp_path, monkeypatch, narratives, **results):
        agg = RedHoodAggregator.__new__(RedHoodAggregator)
        monkeypatch.setattr(agg, '_fetch_ticker_prices', lambda: '', raising=False)
        out = tmp_path / 'report.html'
        agg._save_html_report({'feeds': [], 'narratives': [n.to_dict() for n in narratives], **results},
                              narratives, str(out), '20261114_100000', 9)
        return out.read_text(encoding='utf-8')

    def test_model_paragraphs_are_used_and_escaped(self, tmp_path, monkeypatch):
        html = self._html(tmp_path, monkeypatch, [_tested_lead()],
                          synopsis=['Long XLP <b>vs</b> short SMH & more.', 'Second.', 'Third.'])
        assert 'Long XLP &lt;b&gt;vs&lt;/b&gt; short SMH &amp; more.' in html
        assert html.count('class="synopsis-para"') == 3
        assert 'However, analysts have flagged' not in html

    def test_two_paragraph_synopsis_renders(self, tmp_path, monkeypatch):
        html = self._html(tmp_path, monkeypatch, [_untested_lead()], synopsis=GOOD_UNTESTED)
        assert html.count('class="synopsis-para"') == 2

    def test_fallback_is_used_without_a_model_synopsis(self, tmp_path, monkeypatch):
        for results in ({}, {'synopsis': None}, {'synopsis': []}):
            html = self._html(tmp_path, monkeypatch, [_tested_lead(), _second()], **results)
            assert 'Where it goes wrong: The pair bleeds carry if AI grinds higher.' in html
            assert 'However, analysts have flagged' not in html

    def test_no_narratives_no_synopsis_section(self, tmp_path, monkeypatch):
        html = self._html(tmp_path, monkeypatch, [])
        assert 'class="synopsis-para"' not in html
