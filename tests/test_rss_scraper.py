"""Tests for RSSFeedScraper, offline via a fake feedparser."""

import time
from datetime import datetime, timedelta, timezone

import redhood_aggregator
from redhood_aggregator import FeedItem, RSSFeedScraper

GHOST_FEED = 'https://unusual-whales.ghost.io/rss/'


class _FakeFeed:
    def __init__(self, title, entries):
        self.feed = {'title': title}
        self.entries = entries


class _FakeEntry(dict):
    """Like feedparser's FeedParserDict: keys readable as attributes too."""
    __getattr__ = dict.__getitem__


def _entry(title, summary, link, age_hours=1):
    # feedparser normalises published_parsed to UTC
    published = datetime.now(timezone.utc) - timedelta(hours=age_hours)
    return _FakeEntry({
        'title': title,
        'summary': summary,
        'link': link,
        'published_parsed': time.struct_time(published.timetuple()),
    })


def _patch_parse(monkeypatch, feeds):
    monkeypatch.setattr(redhood_aggregator.feedparser, 'parse', lambda url: feeds[url])


def test_unusual_whales_is_configured():
    assert GHOST_FEED in redhood_aggregator.Config.SUBSTACK_FEEDS


def test_ghost_links_rewritten_to_public_news_url(monkeypatch):
    _patch_parse(monkeypatch, {GHOST_FEED: _FakeFeed('Unusual Whales', [
        _entry('SpaceX Seeks Cell Sites', 'SpaceX is in talks...',
               'https://unusual-whales.ghost.io/unusual_blog/post/spacex-cell-sites/'),
    ])})
    [item] = RSSFeedScraper.fetch([GHOST_FEED])
    assert item.url == 'https://unusualwhales.com/news/spacex-cell-sites/'
    assert item.author == 'Unusual Whales'
    assert item.content == 'SpaceX Seeks Cell Sites\nSpaceX is in talks...'


def test_other_links_untouched_and_old_items_dropped(monkeypatch):
    url = 'https://doomberg.substack.com/feed'
    _patch_parse(monkeypatch, {url: _FakeFeed('Doomberg', [
        _entry('Fresh', 'New post', 'https://doomberg.substack.com/p/fresh'),
        _entry('Stale', 'Old post', 'https://doomberg.substack.com/p/stale', age_hours=48),
    ])})
    [item] = RSSFeedScraper.fetch([url], hours_back=24)
    assert item.url == 'https://doomberg.substack.com/p/fresh'


def test_content_falls_back_when_summary_missing_or_repeats_title():
    assert RSSFeedScraper._content({'title': 'Headline'}) == 'Headline'
    assert RSSFeedScraper._content({'title': 'Head', 'summary': 'Head and more'}) == 'Head and more'


def test_entry_guid_recorded_and_same_second_entries_keep_distinct_ids(monkeypatch):
    url = 'https://doomberg.substack.com/feed'
    a = _entry('A', 'first', 'https://doomberg.substack.com/p/a')
    b = _entry('B', 'second', 'https://doomberg.substack.com/p/b')
    b['published_parsed'] = a['published_parsed']
    a['id'] = 'guid-a'
    _patch_parse(monkeypatch, {url: _FakeFeed('Doomberg', [a, b])})
    first, second = RSSFeedScraper.fetch([url])
    assert first.metadata['entry_id'] == 'guid-a'
    assert second.metadata['entry_id'] is None
    assert first.timestamp == second.timestamp
    assert first.id != second.id
    # The same guid seen again under any link or timestamp maps to the same id.
    assert first.id == FeedItem('rss', 'Doomberg', 'A', datetime.now(), url='https://elsewhere',
                                metadata={'entry_id': 'guid-a'}).id


def test_utc_publish_times_are_judged_in_local_time(monkeypatch):
    # feedparser reports UTC; the cutoff and the Telegram timestamps are naive
    # local time. Compared raw, a 4 h old item looked "in the future" on a
    # UTC-5 machine and every RSS item came in up to 5 h outside the window.
    url = 'https://doomberg.substack.com/feed'
    _patch_parse(monkeypatch, {url: _FakeFeed('Doomberg', [
        _entry('Inside', 'x', 'https://doomberg.substack.com/p/inside', age_hours=2),
        _entry('Outside', 'y', 'https://doomberg.substack.com/p/outside', age_hours=4),
    ])})
    [item] = RSSFeedScraper.fetch([url], hours_back=3)
    assert item.url.endswith('/inside')
    assert item.timestamp.tzinfo is None
    assert abs((datetime.now() - item.timestamp) - timedelta(hours=2)) < timedelta(minutes=2)
