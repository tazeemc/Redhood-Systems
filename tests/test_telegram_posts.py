"""TelegramScraper post parsing for the shapes the curated-link and commentary
channels produce: replies (the quoted post is rendered before the reply's own
text), link-only posts (the substance sits in Telegram's link-preview card),
and channels that are quiet in the window versus channels with no preview."""

import io
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from redhood_aggregator import Config, TelegramScraper


def _iso_utc(dt):
    return dt.astimezone(timezone.utc).isoformat()


def _wrap(inner, post, dt):
    return f'''tgme_widget_message_wrap js-widget_message_wrap">
      <div class="tgme_widget_message" data-post="{post}">
        {inner}
        <a class="tgme_widget_message_date" href="https://t.me/{post}">
          <time datetime="{_iso_utc(dt)}" class="time">01:41</time>
        </a>
      </div>'''


def _own(text_html):
    return f'<div class="tgme_widget_message_text js-message_text" dir="auto">{text_html}</div>'


def _quote(text_html):
    return ('<a class="tgme_widget_message_reply" href="https://t.me/chan/1">'
            f'<div class="tgme_widget_message_text js-message_reply_text" dir="auto">{text_html}</div></a>')


def _preview(title, description):
    return ('<a class="tgme_widget_message_link_preview" href="https://x.com/a/status/1">'
            '<div class="link_preview_site_name accent_color" dir="auto">X (formerly Twitter)</div>'
            f'<div class="link_preview_title" dir="auto">{title}</div>'
            f'<div class="link_preview_description" dir="auto">{description}</div></a>')


def _page(*blocks):
    return '<html><body><section class="tgme_channel_history">' + ''.join(blocks) + '</section></body></html>'


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


@pytest.fixture
def serve_page(monkeypatch):
    state = {'page': ''}

    def fake_urlopen(req, timeout=None):
        return _FakeResponse(state['page'].encode('utf-8'))

    monkeypatch.setattr(urllib.request, 'urlopen', fake_urlopen)
    monkeypatch.setattr(time, 'sleep', lambda s: None)
    return state


NOW = datetime.now()


class TestReplies:
    def test_reply_keeps_its_own_text_not_the_quoted_post(self, serve_page):
        serve_page['page'] = _page(_wrap(
            _quote('Risk-on szn') + _own('Update: this risk-on szn lasted 6 weeks'), 'chan/10', NOW))
        [item] = TelegramScraper().fetch(['chan'], hours_back=24)
        assert item.content == 'Update: this risk-on szn lasted 6 weeks'
        assert item.url == 'https://t.me/chan/10'

    def test_reply_with_no_text_of_its_own_is_skipped(self, serve_page):
        # A media-only reply holds nothing but the quote; that is not its content.
        serve_page['page'] = _page(_wrap(_quote('an older post'), 'chan/11', NOW))
        assert TelegramScraper().fetch(['chan'], hours_back=24) == []

    def test_plain_post_is_unchanged(self, serve_page):
        serve_page['page'] = _page(_wrap(_own('Plain post'), 'chan/12', NOW))
        [item] = TelegramScraper().fetch(['chan'], hours_back=24)
        assert item.content == 'Plain post'


class TestLinkOnlyPosts:
    URL = 'https://x.com/a/status/1'

    def _link(self):
        return f'<a href="{self.URL}">{self.URL}</a>'

    def test_bare_url_gets_the_link_preview_text(self, serve_page):
        serve_page['page'] = _page(_wrap(
            _own(self._link()) + _preview('sneaky (@a) on X', 'All this talk about CT<br/><br/>dying'),
            'chan/20', NOW))
        [item] = TelegramScraper().fetch(['chan'], hours_back=24)
        assert item.content == f'sneaky (@a) on X — All this talk about CT dying\n{self.URL}'

    def test_bare_url_without_a_preview_is_left_alone(self, serve_page):
        serve_page['page'] = _page(_wrap(_own(self._link()), 'chan/21', NOW))
        [item] = TelegramScraper().fetch(['chan'], hours_back=24)
        assert item.content == self.URL

    def test_post_with_words_and_a_preview_is_not_rewritten(self, serve_page):
        serve_page['page'] = _page(_wrap(
            _own('Worth reading ' + self._link()) + _preview('Title', 'Description'), 'chan/22', NOW))
        [item] = TelegramScraper().fetch(['chan'], hours_back=24)
        assert item.content == f'Worth reading {self.URL}'

    def test_preview_with_only_a_title_still_helps(self, serve_page):
        serve_page['page'] = _page(_wrap(
            _own(self._link()) + _preview('Only a title', ''), 'chan/23', NOW))
        [item] = TelegramScraper().fetch(['chan'], hours_back=24)
        assert item.content == f'Only a title\n{self.URL}'


class TestQuietVersusUnreachable:
    def test_channel_with_only_old_posts_is_quiet_not_broken(self, serve_page, capsys):
        old = NOW - timedelta(days=3)
        serve_page['page'] = _page(_wrap(_own('old news'), 'chan/30', old))
        assert TelegramScraper().fetch(['chan'], hours_back=9) == []
        out = capsys.readouterr().out
        assert 'quiet' in out and 'No recent messages parsed' not in out

    def test_page_with_no_posts_at_all_still_warns(self, serve_page, capsys):
        serve_page['page'] = '<html><body>Preview unavailable</body></html>'
        assert TelegramScraper().fetch(['chan'], hours_back=9) == []
        assert 'No recent messages parsed for Telegram @chan' in capsys.readouterr().out


class TestChannelList:
    def test_handles_are_unique_ignoring_case(self):
        # t.me treats handles case-insensitively, so a case variant would fetch
        # the same channel twice and double every post it makes.
        lowered = [c.lower() for c in Config.TELEGRAM_CHANNELS]
        assert len(set(lowered)) == len(lowered)
