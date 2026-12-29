"""
RedHood Systems - Feed Aggregator & AI Analysis Tool
======================================================

A production-ready prototype for aggregating market intelligence from multiple sources
and extracting actionable narratives using Claude AI.

Author: Tazeem Chowdhury
Created: February 15, 2026
GitHub: https://github.com/tazeemc/Redhood-Systems

Key Features:
- Multi-source scraping (X/Twitter, Substack RSS)
- AI-powered narrative extraction using Claude API
- Entropy risk scoring (market uncertainty quantification)
- Trade hypothesis generation
- Exportable insights (JSON, CSV)

Dependencies:
    pip install anthropic feedparser pandas python-dotenv --break-system-packages
"""

import os
import re
import http.client
import json
import time
import base64
import hashlib
import html as _html
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from typing import Any
import sqlite3
import feedparser
from anthropic import Anthropic
from dotenv import load_dotenv
import card_history
from models import DB_PATH, init_schema

from ticker_extraction import (
    extract_tickers,
    entropy_band as _entropy_band,
    conviction_size as _conviction_size,
    catalyst_count as _catalyst_count,
)

try:
    from redhood_regime_detector import RegimeDetector
    _REGIME_AVAILABLE = True
except ImportError:
    _REGIME_AVAILABLE = False

# History layer (paper v3): paginated timeline, continuation flags, prompt context,
# realised returns and portfolio heat. All stdlib; imported defensively so the
# aggregator still runs if a module is missing.
try:
    from redhood_timeline import (recent_context as _recent_context,
                                  find_continuation as _find_continuation,
                                  write_html as _write_timeline_html)
    _TIMELINE_AVAILABLE = True
except ImportError:
    _TIMELINE_AVAILABLE = False
try:
    from redhood_pnl import current_heat as _current_heat, compute_forward_returns as _compute_forward_returns
    _PNL_AVAILABLE = True
except ImportError:
    _PNL_AVAILABLE = False

load_dotenv()  # loads .env from project root if present

# ============================================================================
# CONFIGURATION
# ============================================================================

class Config:
    """Centralized configuration for API keys and feed sources"""

    # API Keys (set via environment variables)
    ANTHROPIC_API_KEY = os.getenv('ANTHROPIC_API_KEY', '')

    # Feed Sources (customize these!)
    #
    # X/Twitter was dropped on 2026-11-01. It was read through Nitter RSS, which
    # needed no API key but depended on X's guest access tokens; once those were
    # withdrawn every public instance shut down (nitter.net answers 410 Gone,
    # nitter.privacydev.net resolves to a null route, nitter.poast.org lost its
    # DNS record), and no tweet had been collected since 2026-08-21. The closed
    # record lives in the twitter_archive table -- see archive_twitter.py.
    # @DeItaone and @financialjuice are still covered, via their Telegram
    # mirrors @walterbloomberg and @financialjuice below.

    SUBSTACK_FEEDS = [
        'https://arbitrageandy.substack.com/feed',
        'https://doomberg.substack.com/feed',
        'https://noahpinion.substack.com/feed',
        # unusualwhales.com/news has no feed of its own; it is served from this
        # Ghost blog, whose links are rewritten to unusualwhales.com/news/<slug>.
        'https://unusual-whales.ghost.io/rss/',
    ]

    # Public Telegram channels (scraped via the t.me/s/ web preview — no API key
    # or bot token required). This is now the pipeline's only social source.
    #
    # The list is kept by hand. As of 2026-11-14 it follows the maintainer's own
    # Telegram reading list (a chat folder), as far as the web preview can read
    # it, plus @financialjuice. Nothing syncs: a Telegram folder is private to
    # an account, so a channel has to be added here to be scraped, and only
    # channels with a public https://t.me/s/<handle> page can be. A channel
    # whose /s/ page redirects to t.me/<handle> (e.g. @rektproof) has no
    # preview and cannot be listed.
    TELEGRAM_CHANNELS = [
        'marketfeed',      # high-volume macro/markets headline wire
        'tradehaven',      # macro / geopolitics / rates-FX wire with a daily KEY DATA calendar
        'financefeeds',    # markets + macro headlines, equities and crypto mixed
        'WatcherGuru',     # breaking crypto/markets wire, very high volume
        # Mirrors of X accounts the pipeline lost when Nitter shut down.
        'walterbloomberg',  # terminal headlines; the mirror of X's @DeItaone
        'financialjuice',   # macro squawk; the mirror of X's @financialjuice
        'ahboyashreads',   # on-chain security, exploit and protocol-risk reads
        # Added 2026-11-12 from the same list. The quoted name is the channel's
        # title in Telegram, where it differs from the handle.
        'marketsAlpha',         # "Alpha": high-volume geopolitics/markets headlines, auto-rewritten
        'fxstreetforex',        # "FXStreet Forex News": FX, gold and central-bank article teasers, with house promos
        'wublockchainenglish',  # "Wu Blockchain News": crypto news, Asia-weighted
        'cointelegraph',        # crypto news wire
        'OneCryptoFeed',        # "One Crypto Feed with Avalanche": aggregated crypto headlines
        'finbold',              # "Finbold - Finance & Crypto News": equities and crypto articles
        'CryptoNarratives1',    # "Crypto Narratives": crypto narrative and rotation commentary
        'cryptogoodreads',      # "Crypto Goodreads": curated links to crypto threads and articles
        'ponzitrades',          # "Ponzi Trades": one trader's low-volume channel; terse position notes, X links, sponsor promos
        # Added 2026-11-14.
        'degentradinghouse',    # "degen trading": a trader community; X links, pre-market notes, reposted headlines
    ]
    # Each t.me/s/ page holds ~20 posts. Paging back (via ?before=<id>) stops
    # once a channel reaches the window's cutoff; this ceiling is only a safety
    # net against runaway paging (60 pages ≈ 1,200 posts ≈ 25 posts/h over a
    # 48 h window). The scraper warns when a channel hits it before the cutoff.
    TELEGRAM_MAX_PAGES = 60

    # AI Configuration
    CLAUDE_MODEL = 'claude-opus-4-8'
    MAX_FEEDS_TO_PROCESS = 50  # Limit for cost control

    # History / thermodynamics (paper v3)
    EQUITY = float(os.getenv('REDHOOD_EQUITY', '100000'))   # book size for heat
    BASE_TEMP = 0.15                                         # annualised, decimal (15%)
    HISTORY_RUNS = 8                                         # runs shown to the LLM
    HISTORY_MAX_CHARS = 3500

    # Output
    OUTPUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')


# ============================================================================
# DATA MODELS
# ============================================================================

class FeedItem:
    """Represents a single feed item from any source"""

    # Per-source natural keys, read off the post's permalink: the post number
    # in ``t.me/<channel>/<id>`` and the tweet id in ``/status/<id>``. A channel
    # preview url (``t.me/s/<channel>``) names no post and gets no key.
    _NATURAL_KEY_PATTERNS = {
        'telegram': re.compile(r'^https?://t\.me/(?!s/)[^/?#]+/(?P<key>\d+)'),
        'twitter':  re.compile(r'/status/(?P<key>\d+)'),
    }

    def __init__(self, source: str, author: str, content: str,
                 timestamp: datetime, url: str = None, metadata: dict = None):
        self.source = source
        self.author = author
        self.content = content
        self.timestamp = timestamp
        self.url = url
        self.metadata = metadata or {}
        self.id = self._make_id()

    def _make_id(self) -> str:
        """Stable per-post id.

        ``feeds.id`` is the PRIMARY KEY and ``INSERT OR IGNORE`` on it is how a
        post re-seen by an overlapping run is deduplicated, so the same post must
        always map to the same id while two different posts never share one.
        Prefers the source's natural key (Telegram post id, tweet id, RSS entry
        guid or link). Without one, falls back to the legacy
        ``source_author_epoch`` form plus a short hash of url and content, so two
        posts from one author in the same second no longer collide.
        """
        key = self._natural_key()
        if key is None:
            digest = hashlib.sha1(
                f"{self.url or ''}\n{self.content or ''}".encode('utf-8')).hexdigest()[:8]
            key = f"{int(self.timestamp.timestamp())}_{digest}"
        return f"{self.source}_{self.author}_{key}"

    def _natural_key(self) -> str | None:
        pattern = self._NATURAL_KEY_PATTERNS.get(self.source)
        if pattern is not None:
            match = pattern.search(self.url or '')
            return match.group('key') if match else None
        if self.source == 'rss':
            # The guid outlives link rewrites (RSSFeedScraper.LINK_REWRITES).
            key = self.metadata.get('entry_id') or self.url
            if key:
                return hashlib.sha1(key.encode('utf-8')).hexdigest()[:12]
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            'id': self.id,
            'source': self.source,
            'author': self.author,
            'content': self.content,
            'timestamp': self.timestamp.isoformat(),
            'url': self.url,
            'metadata': self.metadata
        }

    def __repr__(self):
        return f"FeedItem({self.source}, {self.author}, {self.timestamp})"


class Narrative:
    """Represents an AI-extracted market narrative"""

    def __init__(self, title: str, entropy_risk: int, hypothesis: str,
                 rationale: str, catalysts: list[str], supporting_feeds: list[str],
                 bear_case: str = '', disconfirming_signals: list[str] = None,
                 conviction_adjustment: str = ''):
        self.id = f"narrative_{int(time.time())}_{id(self)}"
        self.date = datetime.now()
        self.title = title
        self.entropy_risk = entropy_risk  # 1-10 scale
        self.hypothesis = hypothesis
        self.rationale = rationale
        self.catalysts = catalysts
        self.supporting_feeds = supporting_feeds
        self.bear_case = bear_case
        self.disconfirming_signals = disconfirming_signals or []
        self.conviction_adjustment = conviction_adjustment
        self.prior_mentions = 0          # how many earlier narratives (30d) share this theme
        self.continuation_of = None      # id of the latest such narrative
        self.continues_prior = False     # the model's own flag from the prompt

    def to_dict(self) -> dict[str, Any]:
        return {
            'id': self.id,
            'date': self.date.isoformat(),
            'title': self.title,
            'entropy_risk': self.entropy_risk,
            'hypothesis': self.hypothesis,
            'rationale': self.rationale,
            'catalysts': self.catalysts,
            'supporting_feeds': self.supporting_feeds,
            'bear_case': self.bear_case,
            'disconfirming_signals': self.disconfirming_signals,
            'conviction_adjustment': self.conviction_adjustment,
            'prior_mentions': self.prior_mentions,
            'continuation_of': self.continuation_of,
            'continues_prior': self.continues_prior,
        }


# ============================================================================
# FEED SCRAPERS
# ============================================================================

class RSSFeedScraper:
    """Scraper for Substack and other RSS feeds"""

    # Feeds whose item links point at a backend host rather than the public site
    LINK_REWRITES = {
        'https://unusual-whales.ghost.io/unusual_blog/post/': 'https://unusualwhales.com/news/',
    }

    @classmethod
    def _public_link(cls, link: str | None) -> str | None:
        for prefix, public in cls.LINK_REWRITES.items():
            if link and link.startswith(prefix):
                return public + link[len(prefix):]
        return link

    @staticmethod
    def _content(entry) -> str:
        """Headline plus summary; news feeds like Unusual Whales put the story in the title."""
        title = entry.get('title', '').strip()
        summary = entry.get('summary', '').strip()
        if title and summary and not summary.startswith(title):
            return f"{title}\n{summary}"
        return summary or title

    @classmethod
    def fetch(cls, feed_urls: list[str], hours_back: float = 24) -> list[FeedItem]:
        """Fetch recent posts from RSS feeds"""
        items = []
        cutoff_time = datetime.now() - timedelta(hours=hours_back)

        for feed_url in feed_urls:
            try:
                feed = feedparser.parse(feed_url)
                source_name = feed.feed.get('title', 'Unknown RSS')

                for entry in feed.entries[:10]:  # Limit to 10 most recent
                    # feedparser normalises published_parsed to UTC, while the cutoff
                    # (like the Telegram timestamps) is naive local time.
                    pub_date = (datetime(*entry.published_parsed[:6], tzinfo=timezone.utc)
                                .astimezone().replace(tzinfo=None))

                    if pub_date < cutoff_time:
                        continue

                    item = FeedItem(
                        source='rss',
                        author=source_name,
                        content=cls._content(entry),
                        timestamp=pub_date,
                        url=cls._public_link(entry.get('link')),
                        metadata={'feed_url': feed_url, 'entry_id': entry.get('id')}
                    )
                    items.append(item)

            except Exception as e:
                print(f"Error fetching RSS {feed_url}: {e}")

        return items


class TelegramScraper:
    """Scraper for public Telegram channels via the t.me web preview.

    Public channels expose a read-only HTML preview at ``https://t.me/s/<channel>``
    that lists recent messages without requiring an API key or bot token — the
    "no credentials" philosophy the retired Nitter scraper also followed.
    """

    _PREVIEW_URL = 'https://t.me/s/{channel}'
    # Politeness pause between successive ?before= page requests (seconds).
    PAGE_DELAY = 0.3

    # Each rendered message lives in its own ``tgme_widget_message_wrap`` block.
    _TEXT_RE = re.compile(
        r'<div class="(?P<cls>tgme_widget_message_text[^"]*)"[^>]*>(?P<text>.*?)</div>',
        re.DOTALL,
    )
    # A reply shows the post it answers first, in a text div of its own (class
    # js-message_reply_text); the reply's own text is the div after it.
    _REPLY_QUOTE_CLASS = 'js-message_reply_text'
    # Telegram's link-preview card. Curated-link channels post a bare URL and
    # leave the substance of the post here.
    _PREVIEW_TITLE_RE = re.compile(
        r'<div class="link_preview_title"[^>]*>(?P<text>.*?)</div>', re.DOTALL)
    _PREVIEW_DESC_RE = re.compile(
        r'<div class="link_preview_description"[^>]*>(?P<text>.*?)</div>', re.DOTALL)
    _URL_ONLY_RE = re.compile(r'^\s*(?:https?://\S+\s*)+$')
    _TIME_RE = re.compile(r'<time[^>]*datetime="(?P<dt>[^"]+)"')
    _POST_RE = re.compile(r'data-post="(?P<post>[^"]+)"')

    @staticmethod
    def _clean(raw_html: str) -> str:
        """Strip HTML tags/entities from a message body, preserving line breaks."""
        text = re.sub(r'<br\s*/?>', '\n', raw_html)
        text = re.sub(r'<[^>]+>', '', text)
        text = _html.unescape(text)
        return re.sub(r'\n{3,}', '\n\n', text).strip()

    def _own_text(self, block: str):
        """Raw HTML of the post's own text, skipping the quote a reply shows first."""
        for m in self._TEXT_RE.finditer(block):
            if self._REPLY_QUOTE_CLASS not in m.group('cls'):
                return m.group('text')
        return None

    def _with_link_preview(self, content: str, block: str) -> str:
        """Give a link-only post the title and description of the page it links to.

        Without this the model, and the report's signal card, see a bare URL.
        """
        if not self._URL_ONLY_RE.match(content):
            return content
        parts = []
        for pattern in (self._PREVIEW_TITLE_RE, self._PREVIEW_DESC_RE):
            m = pattern.search(block)
            if m:
                text = ' '.join(self._clean(m.group('text')).split())
                if text:
                    parts.append(text)
        joined = ' — '.join(parts)
        return f"{joined}\n{content}" if parts else content

    def fetch(self, channels: list[str], hours_back: float = 24,
              max_pages: int = 1) -> list[FeedItem]:
        """Fetch recent posts from public Telegram channels via the web preview.

        With ``max_pages > 1``, pages back through older posts (``?before=<id>``)
        until the window's cutoff is reached, pausing ``PAGE_DELAY`` seconds
        between page requests. ``max_pages`` is only a safety ceiling (the
        pipeline passes ``Config.TELEGRAM_MAX_PAGES``). Whenever paging stops
        short of the cutoff -- ceiling hit, a page failed to download, or the
        channel ran out of posts -- a warning names the channel, the pages
        fetched and the oldest post reached, so the run log shows that the
        channel covers less than the requested window.
        """
        items = []
        cutoff_time = datetime.now() - timedelta(hours=hours_back)
        page_cap = max(1, max_pages)

        for channel in channels:
            handle = channel.lstrip('@')
            url = self._PREVIEW_URL.format(channel=handle)
            found = 0
            pages = 0
            oldest_ts = None
            stopped_short = None    # why paging stopped before the cutoff
            seen_urls = set()
            saw_posts = False   # the page listed posts, whether or not any is in the window
            before = None   # oldest post id seen so far; None = newest page
            while True:
                if pages:
                    time.sleep(self.PAGE_DELAY)
                page_url = url if before is None else f"{url}?before={before}"
                page = self._get(page_url, handle)
                if page is None:
                    stopped_short = 'page download failed'
                    break
                pages += 1
                page_items, oldest_id, reached_cutoff = self._parse_page(
                    page, handle, url, cutoff_time)
                saw_posts = saw_posts or oldest_id is not None
                page_items = [i for i in page_items if i.url not in seen_urls]
                seen_urls.update(i.url for i in page_items)
                items.extend(page_items)
                found += len(page_items)
                for item in page_items:
                    if oldest_ts is None or item.timestamp < oldest_ts:
                        oldest_ts = item.timestamp
                if reached_cutoff:
                    break
                # Stop short when the page had no posts, paging made no progress
                # (Telegram returned the same page), or the safety ceiling hit.
                if oldest_id is None:
                    stopped_short = 'channel has no older posts'
                    break
                if before is not None and oldest_id >= before:
                    stopped_short = 'paging made no progress'
                    break
                if pages >= page_cap:
                    stopped_short = f'page cap of {page_cap} hit'
                    break
                before = oldest_id

            if found == 0:
                if saw_posts:
                    print(f"   💤 Telegram @{handle}: quiet, no text posts in the last {hours_back:g}h")
                else:
                    print(f"   ⚠️  No recent messages parsed for Telegram @{handle}")
                continue
            span = (f"{found} posts across {pages} page(s), "
                    f"oldest {oldest_ts:%Y-%m-%d %H:%M}")
            if stopped_short:
                print(f"   ⚠️  Telegram @{handle}: stopped before the {hours_back:g}h "
                      f"cutoff ({stopped_short}): {span}. Coverage is shorter "
                      f"than the window.")
            else:
                print(f"   📄 Telegram @{handle}: {span}")

        return items

    @staticmethod
    def _get(url: str, handle: str):
        """Download one preview page; returns None (and logs) on failure."""
        try:
            req = urllib.request.Request(
                url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.read().decode('utf-8', errors='replace')
        except Exception as e:
            print(f"   ⚠️  Could not fetch Telegram channel @{handle}: {e}")
            return None

    def _parse_page(self, page: str, handle: str, url: str, cutoff_time: datetime):
        """Parse one preview page into (items, oldest post id, reached_cutoff)."""
        items = []
        oldest_id = None
        reached_cutoff = False

        # Split the page into per-message blocks and parse each independently.
        blocks = page.split('tgme_widget_message_wrap')[1:]
        for block in blocks:
            post_match = self._POST_RE.search(block)
            if post_match:
                post_id = post_match.group('post').rsplit('/', 1)[-1]
                if post_id.isdigit():
                    oldest_id = (int(post_id) if oldest_id is None
                                 else min(oldest_id, int(post_id)))

            raw_text = self._own_text(block)
            time_match = self._TIME_RE.search(block)
            if raw_text is None or not time_match:
                continue

            content = self._clean(raw_text)
            if not content:
                continue
            content = self._with_link_preview(content, block)

            try:
                # e.g. "2026-07-01T12:34:56+00:00" — normalize to naive local
                # time so timestamps sort alongside the other scrapers' feeds.
                pub_date = datetime.fromisoformat(time_match.group('dt'))
                if pub_date.tzinfo is not None:
                    pub_date = pub_date.astimezone().replace(tzinfo=None)
            except ValueError:
                continue

            if pub_date < cutoff_time:
                reached_cutoff = True
                continue

            link = (f"https://t.me/{post_match.group('post')}"
                    if post_match else url)

            items.append(FeedItem(
                source='telegram',
                author=f"@{handle}",
                content=content,
                timestamp=pub_date,
                url=link,
                metadata={'channel': handle},
            ))

        return items, oldest_id, reached_cutoff


# ============================================================================
# AI ANALYSIS ENGINE
# ============================================================================

def _balance_feeds_by_author(feeds: list, max_feeds: int) -> list:
    """Select up to `max_feeds` items, round-robin across authors.

    `feeds` is assumed newest-first. Grouping by author and taking one per
    author per round keeps a single high-frequency account (breaking-news /
    volatility posters like @Mayhem4Markets, @DeItaone) from crowding out
    quieter accounts in the newest-N slice Claude actually sees. Every author
    with content is represented (~max_feeds / author-count each) before any
    author contributes a further round. Re-sorted newest-first for the prompt.
    """
    if max_feeds <= 0 or len(feeds) <= max_feeds:
        return list(feeds)

    from collections import OrderedDict, deque
    buckets: "OrderedDict[str, deque]" = OrderedDict()
    for f in feeds:                       # newest-first preserved within each bucket
        buckets.setdefault(f.author, deque()).append(f)

    selected: list = []
    while len(selected) < max_feeds and buckets:
        for author in list(buckets.keys()):
            bucket = buckets[author]
            selected.append(bucket.popleft())
            if not bucket:
                del buckets[author]
            if len(selected) >= max_feeds:
                break

    selected.sort(key=lambda x: x.timestamp, reverse=True)
    return selected


# ============================================================================
# SYNOPSIS (the paragraphs that open the report)
# ============================================================================

# The prompt of the third model pass. The {{...}} placeholders are replaced with
# str.replace (the text holds literal braces, so not str.format): see
# _SYNOPSIS_VARIANTS and _synopsis_request.
SYNOPSIS_PROMPT = """You are the editor of a market-intelligence desk note. Below is today's lead idea: its trade hypothesis, the reasoning behind it, the catalysts ahead and, where one exists, a risk manager's stress test of it (bear case, disconfirming signals, conviction sizing). Write the synopsis that opens the report, about this one idea: {{COUNT}} paragraphs that read as one continuous piece and carry the reader {{ARC}}.

STRESS TEST: {{STRESS_STATUS}}

MATERIAL:
{{MATERIAL}}

WHAT EACH PARAGRAPH DOES
{{PLAN}}

HOW THE PARAGRAPHS CONNECT (this is the point of the exercise)
- The reader should never feel a jump. Each paragraph picks up the thought the one before it ended on, so end every paragraph but the last on the idea the next one develops.
- Earn each turn with content: a cause, a condition, a consequence, a shared subject. Do not announce the turn. Never open a paragraph with "However", "But", "Yet", "Still", "That said", "On the other hand", "Meanwhile", "Analysts have flagged" or "Market participants are monitoring".
- Vary the openings. Do not begin the piece with "The tape", and do not begin a later paragraph with a demonstrative ("That ...", "This ...", "Those ...") or with a phrase that announces what the next paragraph rests on ("What the position waits on ...", "The doubt rests on ..."). Carry the subject or the consequence forward in fresh words instead. Avoid stock phrases that would repeat every day, such as "the positioning that follows", "waits on", "still to come" and "the disconfirming signals are".
- Vary who acts. "The desk" may appear, but not as the subject of every sentence; use plain statements and "the view" as well.
- Confidence shades gradually: firm in the first paragraph, conditional after it. No paragraph flatly contradicts the one before it.

RULES
- Write about this one idea only.
- Use only what is in the material, and stay close to its wording; paraphrase only to join one sentence to the next. Every figure, ticker, name, instrument and event must appear above, and figures are copied exactly, never rounded or converted. Keep names as given (a surname alone stays a surname) and keep qualifiers such as "e.g.", "3+", "about", "historically", "often" and "can": they are part of the claim.
- Draw no conclusion of your own. Connect what the material says; where it does not say why something is so, do not say why.
- Never refer to "the rationale", "the material" or "the narrative": state what the desk or the view holds.
- Say what an event would do to the position only where the material says it; otherwise the event is simply still to come. Give no scenario of your own.
- A sizing term (Quarter Size, Half Size, Pass) is used only where the material's own conviction line or rationale gives it.
- Say "stress test" only for what sits on a "Stress test" line, and credit to the stress test everything that does, including the sizing and the reasons given for it. Everything else is the desk's own reasoning and must not be credited to a stress test or a risk manager.
- Plain, measured news prose in complete sentences; check that every sentence has a subject that agrees with its verb. Write in the third person. At most one physics image in the whole piece.
- No bullet points, headings, labels such as "Bull case:", markdown, or feed numbers.
- Write tickers and sizing terms exactly as given (for example "Quarter Size").
- {{LENGTH}}

OUTPUT (strict JSON, nothing else):
{{OUTPUT}}"""

# What differs when the lead idea has no stress test (a failed or unmatched
# stress-test pass): there is no case against to write from, and a model asked
# for one invents it, so it writes two paragraphs and says so plainly.
_SYNOPSIS_VARIANTS = {
    True: {
        'COUNT': 'three',
        'ARC': 'from the case for the idea, through what is still unresolved, to the case against it',
        'STRESS_STATUS': 'The idea has a stress test (the "Stress test" lines in the material).',
        'PLAN': (
            '1. The case for. What is moving, and the positioning that follows from it.\n'
            '2. The balance. What is not yet settled: the catalysts the idea is waiting on, and what holds '
            'the position back: the size the stress test settles on and its reasons (the "Stress test, '
            'conviction" line), and any constraint the rationale itself names.\n'
            '3. The case against. How the idea fails, and the evidence that would show it failing, taken '
            'from its stress test (the bear case and the disconfirming signals). Never invent a bear case.'),
        'LENGTH': '60 to 110 words per paragraph.',
        'OUTPUT': '{"paragraphs": ["paragraph 1", "paragraph 2", "paragraph 3"]}',
    },
    False: {
        'COUNT': 'two',
        'ARC': 'from the case for the idea to what is still unresolved',
        'STRESS_STATUS': ('The idea has NO stress test today. Do not use the words "stress test" or "bear case", '
                          'and do not imply that any adversarial review took place.'),
        'PLAN': (
            '1. The case for. What is moving, and the positioning that follows from it.\n'
            '2. The balance. What is not yet settled: the catalysts the idea is waiting on, named as '
            'unresolved without saying how any of them would play out; what holds the position back (its '
            'sizing and the constraints its rationale names); and the risks the rationale itself concedes. '
            'Say in one short clause, in your own words, that no counter-argument has been tested today. There is no third '
            'paragraph and no case against: do not write one.'),
        'LENGTH': '60 to 110 words for the first paragraph; the second may be shorter and must not be padded.',
        'OUTPUT': '{"paragraphs": ["paragraph 1", "paragraph 2"]}',
    },
}

# Capitalised tokens a synopsis may use without them appearing in its source
# material: acronyms any market note carries. Tickers and names are not here,
# so one the material never mentioned is caught.
_SYNOPSIS_COMMON_CAPS = frozenset({
    'AI', 'US', 'USA', 'USD', 'UK', 'EU', 'UN', 'ETF', 'ETFS', 'CEO', 'CFO', 'CIO', 'IPO', 'FX', 'GDP',
    'CPI', 'PPI', 'PCE', 'PMI', 'FOMC', 'FED', 'ECB', 'BOJ', 'BOE', 'SEC', 'DOJ', 'CFTC', 'FBI', 'OPEC',
    'NATO', 'YTD', 'QE', 'QT', 'EPS', 'OK', 'TV', 'PM', 'AM', 'ET', 'UTC', 'II', 'III',
})
_SYNOPSIS_NUM_RE = re.compile(r'\d[\d,]*(?:\.\d+)?')
_SYNOPSIS_CAPS_RE = re.compile(r'\b[A-Z][A-Z0-9]{1,5}\b')


def _synopsis_material(narratives) -> str:
    """The narratives and their stress tests, as the synopsis prompt's source text."""
    blocks = []
    for i, n in enumerate(narratives, 1):
        lines = [f"NARRATIVE {i}{' (lead)' if i == 1 else ''}: {n.title}",
                 f"Entropy risk: {n.entropy_risk}/10",
                 f"Trade hypothesis: {n.hypothesis}",
                 f"Rationale: {n.rationale}"]
        if n.catalysts:
            lines.append("Catalysts: " + '; '.join(str(c) for c in n.catalysts))
        if n.bear_case:
            lines.append(f"Stress test, bear case: {n.bear_case}")
        if n.disconfirming_signals:
            lines.append("Stress test, disconfirming signals: "
                         + '; '.join(str(x) for x in n.disconfirming_signals))
        if n.conviction_adjustment:
            lines.append(f"Stress test, conviction: {n.conviction_adjustment}")
        blocks.append('\n'.join(lines))
    return '\n\n'.join(blocks)


def _synopsis_request(narratives):
    """The prompt for the synopsis pass, and what its reply is checked against.

    Only the lead narrative goes in: a synopsis that may draw on the others
    bridges them with links the material never makes. Returns (prompt, material,
    stress_tested, paragraph_count). A lead without a stress test gets two
    paragraphs, because the third (the case against) has nothing to be written
    from.
    """
    lead = narratives[0]
    stress_tested = bool(lead.bear_case)
    material = _synopsis_material([lead])
    prompt = SYNOPSIS_PROMPT
    for key, value in _SYNOPSIS_VARIANTS[stress_tested].items():
        prompt = prompt.replace('{{%s}}' % key, value)
    prompt = prompt.replace('{{MATERIAL}}', material)     # last: the material is never re-scanned
    return prompt, material, stress_tested, (3 if stress_tested else 2)


def _synopsis_numbers(text: str) -> set:
    return {m.group(0).replace(',', '') for m in _SYNOPSIS_NUM_RE.finditer(text or '')}


def _synopsis_problems(paragraphs: list, material: str, stress_tested: bool = True,
                       expected: int = 3) -> list:
    """Why a model-written synopsis cannot be published (an empty list: it can).

    The synopsis must not add facts, so every figure and every capitalised token
    (a ticker, an acronym) has to occur in the material it was written from or be
    a common acronym. When the lead was not stress-tested the synopsis must not
    claim a stress test.
    """
    problems = []
    if len(paragraphs) != expected:
        problems.append(f"{len(paragraphs)} paragraphs (write exactly {expected})")
    text = '\n'.join(paragraphs)
    if re.search(r'(?m)^\s*(?:[-*\u2022#]|\d+[.)])\s', text) or '**' in text:
        problems.append('markdown or list formatting')
    numbers = sorted(_synopsis_numbers(text) - _synopsis_numbers(material))
    if numbers:
        problems.append('figures not in the material: ' + ', '.join(numbers[:6]))
    known = set(_SYNOPSIS_CAPS_RE.findall(material)) | _SYNOPSIS_COMMON_CAPS
    tokens = sorted(set(_SYNOPSIS_CAPS_RE.findall(text)) - known)
    if tokens:
        problems.append('tokens not in the material: ' + ', '.join(tokens[:6]))
    if not stress_tested and re.search(r'stress[- ]?test|bear case', text, re.IGNORECASE):
        problems.append('mentions a stress test although none was run')
    if re.search(r'\bnarratives?\s*#?\d', text, re.IGNORECASE):
        problems.append('refers to narratives by number')
    return problems


def _parse_synopsis(text: str) -> list:
    """The "paragraphs" list from the model's JSON reply."""
    t = text.strip()
    if t.startswith('```'):
        t = t.split('```')[1]
        if t.startswith('json'):
            t = t[4:]
    data = json.loads(t.strip())
    paragraphs = data.get('paragraphs') if isinstance(data, dict) else None
    if not isinstance(paragraphs, list):
        raise ValueError('reply has no "paragraphs" list')
    return [str(p).strip() for p in paragraphs if str(p).strip()]


def _sentence(text) -> str:
    t = (text or '').strip()
    return t if not t or t[-1] in '.!?\u2026' else t + '.'


def _join_items(items, limit: int = 3) -> str:
    return '; '.join(str(i).strip().rstrip('.') for i in (items or [])[:limit] if str(i).strip())


def _split_conviction(text: str):
    """("Quarter Size", "the governance tail is real...") from the stress test's
    "Quarter Size \u2014 the governance tail is real..." (the reason may be absent)."""
    text = (text or '').strip()
    for dash in (' \u2014 ', ' - '):
        head, sep, tail = text.partition(dash)
        if sep:
            return head.strip(), tail.strip()
    return text, ''


def _fallback_synopsis(narratives) -> list:
    """Deterministic synopsis, for when the model's third pass is unavailable.

    It stays on the lead narrative: its rationale, then what settles it (its
    catalysts and its stress-test sizing, with one line on the next theme), then
    the strongest pushback. The version it replaced stitched the second
    narrative's trade line and an unrelated bear case under the lead's thesis.
    """
    if not narratives:
        return []
    lead = narratives[0]
    paragraphs = []
    thesis = _sentence(lead.rationale or lead.hypothesis)
    if thesis:
        paragraphs.append(thesis)

    middle = []
    catalysts = _join_items(lead.catalysts)
    if catalysts:
        middle.append(f"What settles it next: {catalysts}.")
    if lead.conviction_adjustment:
        size, reason = _split_conviction(lead.conviction_adjustment)
        if size.lower().startswith('pass'):
            middle.append("Until then the stress test advises passing on it"
                          + (f": {reason}" if reason else '.'))
        else:
            middle.append(f"Until then the stress test holds the idea at {size}"
                          + (f": {reason}" if reason else '.'))
    if len(narratives) >= 2 and narratives[1].hypothesis:
        second = narratives[1]
        middle.append(f"The same tape carries a second theme, {second.title}: "
                      f"{_sentence(second.hypothesis)}")
    if middle:
        paragraphs.append(' '.join(_sentence(m) for m in middle))

    owner = lead if lead.bear_case else next((n for n in narratives[1:5] if n.bear_case), None)
    if owner is not None:
        opener = ("Where it goes wrong: " if owner is lead
                  else f"The sharpest pushback is on {owner.title}: ")
        text = opener + _sentence(owner.bear_case)
        signs = _join_items(owner.disconfirming_signals)
        if signs:
            text += f" Signs of that: {signs}."
        paragraphs.append(text)
    return paragraphs


class NarrativeExtractor:
    """Uses Claude AI to extract market narratives from feeds"""

    def __init__(self, api_key: str):
        self.client = Anthropic(api_key=api_key)
        self.model = Config.CLAUDE_MODEL

    def extract_narratives(self, feeds: list[FeedItem], max_feeds: int = 50, regime_context: str = '',
                           history_context: str = '') -> list[Narrative]:
        """
        Process feeds through Claude to extract top narratives

        Args:
            feeds: List of FeedItem objects
            max_feeds: Maximum number of feeds to process (cost control)
            regime_context: Optional thermodynamic regime string to include in prompt
            history_context: Optional block from redhood_timeline.recent_context()
                (recent narratives, crowded tickers, realised lessons)

        Returns:
            List of Narrative objects
        """

        # Cost control: cap the feed set — but balance across authors first so a
        # single high-frequency account can't dominate the newest-N slice and skew
        # every narrative toward its (often market-panic) voice. Round-robin gives
        # each account with content a fair share (~max_feeds / author-count).
        feeds_to_process = _balance_feeds_by_author(feeds, max_feeds)

        if len(feeds) > len(feeds_to_process):
            from collections import Counter
            spread = Counter(f.author for f in feeds_to_process)
            print(f"   ⚖️  Balanced to {len(feeds_to_process)} feeds across "
                  f"{len(spread)} authors (max {max(spread.values())}/author)")

        # Record the [N] index Claude sees so the report's "feed N" anchors match.
        for i, f in enumerate(feeds_to_process, 1):
            f.metadata['prompt_index'] = i

        # Format feeds for prompt
        feeds_text = self._format_feeds_for_prompt(feeds_to_process)

        # Build prompt
        prompt = self._build_extraction_prompt(feeds_text, regime_context, history_context)

        # Call Claude API
        try:
            print(f"🤖 Analyzing {len(feeds_to_process)} feeds with Claude...")

            response = self.client.messages.create(
                model=self.model,
                max_tokens=4000,
                messages=[
                    {"role": "user", "content": prompt}
                ]
            )

            # Parse response
            response_text = response.content[0].text
            narratives = self._parse_claude_response(response_text, feeds_to_process)

            print(f"✅ Extracted {len(narratives)} narratives")

            # Second pass: adversarial stress-test
            if narratives:
                print("🔴 Running adversarial stress-test...")
                narratives = self._stress_test_narratives(narratives)

            return narratives

        except Exception as e:
            print(f"❌ Error calling Claude API: {e}")
            return []

    def _format_feeds_for_prompt(self, feeds: list[FeedItem]) -> str:
        """Format feeds into readable text for Claude"""

        formatted = []
        for i, feed in enumerate(feeds, 1):
            formatted.append(
                f"[{i}] {feed.source.upper()} | {feed.author} | "
                f"{feed.timestamp.strftime('%Y-%m-%d %H:%M')}\n"
                f"{feed.content[:300]}...\n"
            )

        return "\n".join(formatted)

    def _build_extraction_prompt(self, feeds_text: str, regime_context: str = '',
                                 history_context: str = '') -> str:
        """Build the prompt for Claude"""
        regime_section = (
            f'\nCURRENT MARKET REGIME (thermodynamic): {regime_context}\n'
            'Calibrate entropy risk scoring and position sizing recommendations to this regime.\n'
            'In CRISIS regime, flag all hypotheses as high-risk and propose no new longs. '
            'In TRANSITION, size at most neutral. In TRENDING, amplify high-conviction ideas.\n'
        ) if regime_context else ''
        history_section = (
            f'\n{history_context}\n'
            'Use this history: (a) if a narrative continues one listed above, say so by setting '
            '"continues_prior": true and keep the title wording close to the earlier one; '
            '(b) tickers in TICKER REDUNDANCY are crowded — do not propose a new long in a ticker '
            'already mentioned 2+ times unless you cite a genuinely new catalyst, and prefer a '
            'different instrument for the same theme; (c) when realised returns are shown, let them '
            'temper conviction and say so in the rationale.\n'
        ) if history_context else ''

        return f"""You are a portfolio manager with a physics PhD analyzing market intelligence feeds.
{regime_section}{history_section}
Your task: Extract the top 5 market narratives from these feeds and generate actionable trade hypotheses.

FEEDS:
{feeds_text}

ANALYSIS FRAMEWORK:
1. Identify the 5 most significant narratives (themes repeated across multiple sources)
2. If any feeds reference Canada — trade policy, tariffs, CAD/USD, Canadian equities, energy, housing, or Canada-US geopolitics — dedicate one narrative specifically to that Canadian angle. If no Canadian content is present, use your best judgement on the 5th narrative.
3. Score "entropy risk" for each narrative (1-10 scale):
   - Low (1-3): Stable consensus, low uncertainty
   - Medium (4-7): Mixed signals, moderate debate
   - High (8-10): Conflicting information, high volatility potential
4. Generate a trade hypothesis for each narrative with:
   - Entry logic (why this trade, why now?)
   - Risk parameters (position size, stop loss)
   - Expected catalysts (upcoming events that could move the market)
5. Use physics analogies where helpful (entropy, momentum, phase transitions, etc.)

OUTPUT FORMAT (strict JSON):
{{
  "narratives": [
    {{
      "title": "Narrative title (5-8 words)",
      "entropy_risk": 1-10,
      "hypothesis": "Specific trade idea (e.g., 'Long QQQ calls, short XLE')",
      "rationale": "Why this trade makes sense given the narrative (2-3 sentences)",
      "catalysts": ["Upcoming event 1", "Data release 2"],
      "supporting_feed_indices": [1, 3, 5],
      "continues_prior": false
    }}
  ]
}}

IMPORTANT:
- Return ONLY valid JSON, no markdown formatting
- Include exactly 5 narratives
- Be specific with trade ideas (not just "buy tech")
- Entropy scoring should reflect information quality/consensus level
- "continues_prior" is true only when the narrative continues a theme listed in HISTORICAL CONTEXT"""

    def _build_adversarial_prompt(self, narratives: list['Narrative']) -> str:
        """Build the adversarial stress-test prompt from extracted narratives"""
        narr_text = ''
        for i, n in enumerate(narratives, 1):
            narr_text += (
                f"NARRATIVE {i}: {n.title}\n"
                f"Hypothesis: {n.hypothesis}\n"
                f"Rationale: {n.rationale}\n"
                f"Catalysts: {', '.join(n.catalysts)}\n"
                f"Entropy Risk: {n.entropy_risk}/10\n\n"
            )

        return f"""You are a skeptical short-seller and risk manager stress-testing trade ideas.

For each narrative below, produce the strongest case AGAINST the trade. Your job is honest pushback, not validation.

NARRATIVES TO STRESS-TEST:
{narr_text}
For each narrative produce:
1. bear_case: The single most compelling reason this trade fails (2-3 sentences). Be specific — cite crowded positioning, structural headwinds, or catalysts that could invalidate the thesis.
2. disconfirming_signals: 2-3 concrete data points or events that would signal the narrative is breaking down.
3. conviction_adjustment: One of "Full Size", "Half Size", "Quarter Size", or "Pass" — followed by a one-sentence rationale weighing bear-case severity against the original thesis.

OUTPUT FORMAT (strict JSON):
{{
  "stress_tests": [
    {{
      "narrative_title": "exact title from above",
      "bear_case": "...",
      "disconfirming_signals": ["signal 1", "signal 2"],
      "conviction_adjustment": "Half Size — because..."
    }}
  ]
}}

IMPORTANT:
- Return ONLY valid JSON, no markdown formatting
- Match narrative_title exactly to the titles provided above
- conviction_adjustment must start with one of: Full Size / Half Size / Quarter Size / Pass"""

    @staticmethod
    def _stress_key(title) -> str:
        """Comparable form of a title: the model may echo the "NARRATIVE 2:" label
        from the prompt, change the case or swap punctuation."""
        t = re.sub(r'^\s*narrative\s*\d+\s*[:.\-\u2013\u2014]\s*', '', str(title or ''),
                   flags=re.IGNORECASE)
        return re.sub(r'[^a-z0-9]+', ' ', t.casefold()).strip()

    @classmethod
    def _match_stress_tests(cls, narratives: list['Narrative'], tests: list[dict]) -> list:
        """One stress test (or None) per narrative: by title first, then, for the
        narratives left over, by order, but only when the leftover tests line up
        with them one for one."""
        by_key = {}
        for t in tests:
            by_key.setdefault(cls._stress_key(t.get('narrative_title')), t)
        matched = [by_key.get(cls._stress_key(n.title)) for n in narratives]
        used = {id(m) for m in matched if m is not None}
        spare = [t for t in tests if id(t) not in used]
        open_slots = [i for i, m in enumerate(matched) if m is None]
        if open_slots and len(spare) == len(open_slots):
            for i, t in zip(open_slots, spare, strict=True):
                matched[i] = t
        return matched

    def _stress_test_narratives(self, narratives: list['Narrative']) -> list['Narrative']:
        """Second Claude pass: adversarial stress-test of each narrative."""
        prompt = self._build_adversarial_prompt(narratives)
        try:
            response = self.client.messages.create(
                model=self.model,
                max_tokens=4000,
                messages=[{"role": "user", "content": prompt}]
            )
            response_text = response.content[0].text

            if response_text.strip().startswith('```'):
                response_text = response_text.split('```')[1]
                if response_text.startswith('json'):
                    response_text = response_text[4:]

            data = json.loads(response_text.strip())
            tests = [t for t in data.get('stress_tests', []) if isinstance(t, dict)]
            matched = self._match_stress_tests(narratives, tests)

            for narrative, st in zip(narratives, matched, strict=True):
                st = st or {}
                narrative.bear_case = st.get('bear_case', '')
                narrative.disconfirming_signals = st.get('disconfirming_signals', [])
                narrative.conviction_adjustment = st.get('conviction_adjustment', '')

            missing = sum(1 for st in matched if st is None)
            if missing:
                returned = ', '.join(repr(str(t.get('narrative_title', ''))[:40]) for t in tests) or 'none'
                print(f"   ⚠️  Stress test matched {len(narratives) - missing} of "
                      f"{len(narratives)} narratives; titles returned: {returned}")
            print("🔴 Adversarial stress-test complete")
        except Exception as e:
            print(f"⚠️  Stress-test pass failed: {e}")

        return narratives

    def write_synopsis(self, narratives: list['Narrative']) -> list | None:
        """Third pass: the report's opening synopsis as one continuous piece.

        Written about the lead narrative from its own text and stress test rather
        than stitched from fragments of several narratives, so the case for, the
        open questions and the case against read as one argument. A reply that
        adds facts or breaks the format gets one more try, told why it was
        rejected; after that, or when the call itself fails, this returns None and
        the report builds its deterministic synopsis from the same material.
        """
        if not narratives:
            return None
        base_prompt, material, stress_tested, expected = _synopsis_request(narratives)
        prompt = base_prompt
        problems: list = []
        for attempt in (1, 2):
            try:
                response = self.client.messages.create(
                    model=self.model,
                    max_tokens=2000,
                    messages=[{"role": "user", "content": prompt}]
                )
                reply = response.content[0].text
            except Exception as e:
                print(f"⚠️  Synopsis pass failed ({type(e).__name__}: {e}); using the deterministic synopsis")
                return None
            try:
                paragraphs = _parse_synopsis(reply)
                problems = _synopsis_problems(paragraphs, material, stress_tested, expected)
            except ValueError as e:      # includes json.JSONDecodeError
                paragraphs = []
                problems = [f"unreadable reply ({type(e).__name__})"]
            if not problems:
                print(f"📝 Synopsis written ({len(paragraphs)} paragraphs)")
                return paragraphs
            if attempt == 1:
                print("   ↻ Synopsis rejected (" + '; '.join(problems) + "); asking once more")
                prompt = (base_prompt + "\n\nYOUR PREVIOUS REPLY WAS REJECTED: " + '; '.join(problems)
                          + ". Write the paragraphs again, fixing exactly that and nothing else.")
        print("⚠️  Synopsis pass rejected twice (" + '; '.join(problems)
              + "); using the deterministic synopsis")
        return None

    def _parse_claude_response(self, response_text: str, feeds: list[FeedItem]) -> list[Narrative]:
        """Parse Claude's JSON response into Narrative objects"""

        try:
            # Remove markdown code blocks if present
            if response_text.strip().startswith('```'):
                response_text = response_text.split('```')[1]
                if response_text.startswith('json'):
                    response_text = response_text[4:]

            data = json.loads(response_text.strip())
            narratives = []

            for n in data.get('narratives', []):
                # Map feed indices to feed IDs; a repeated index must not cite
                # the same feed twice, so dedupe while keeping Claude's order.
                supporting_feeds = list(dict.fromkeys(
                    feeds[i-1].id for i in n.get('supporting_feed_indices', [])
                    if 0 < i <= len(feeds)
                ))

                narrative = Narrative(
                    title=n['title'],
                    entropy_risk=n['entropy_risk'],
                    hypothesis=n['hypothesis'],
                    rationale=n['rationale'],
                    catalysts=n.get('catalysts', []),
                    supporting_feeds=supporting_feeds
                )
                narrative.continues_prior = bool(n.get('continues_prior', False))
                narratives.append(narrative)

            return narratives

        except json.JSONDecodeError as e:
            print(f"❌ Failed to parse Claude response as JSON: {e}")
            print(f"Response was: {response_text[:500]}...")
            return []
        except Exception as e:
            print(f"❌ Error parsing response: {e}")
            return []


# ============================================================================
# GITHUB PAGES PUBLISHER
# ============================================================================

class GitHubPagesPublisher:
    """Publishes RedHood Reads HTML reports to GitHub Pages via the Contents API."""

    OWNER     = "tazeemc"
    REPO      = "Redhood-Systems"
    BRANCH    = "main"
    DOCS_PATH = "docs"
    BASE_URL  = "https://tazeemc.github.io/Redhood-Systems"
    # The terminal is multi-megabyte and cards_history.json grows every run, so
    # a single flat 20s budget timed both of them out. Reads get room for a slow
    # body; writes get more, because the payload is base64 and uploaded whole.
    GET_TIMEOUT = 60
    PUT_TIMEOUT = 180
    GET_RETRIES = 3

    def __init__(self, token: str):
        self._headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "RedHood-Systems",
        }

    def _get_sha(self, path: str):
        """Return current blob SHA for a file (needed to update existing files)."""
        url = (f"https://api.github.com/repos/{self.OWNER}/{self.REPO}"
               f"/contents/{path}?ref={self.BRANCH}")
        req = urllib.request.Request(url, headers=self._headers)
        try:
            with urllib.request.urlopen(req, timeout=self.GET_TIMEOUT) as r:
                return json.loads(r.read()).get("sha")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise

    def _put_file(self, path: str, content: str, message: str, sha=None):
        """Create or update a file via the GitHub Contents API."""
        url = (f"https://api.github.com/repos/{self.OWNER}/{self.REPO}"
               f"/contents/{path}")
        body: dict[str, Any] = {
            "message": message,
            "content": base64.b64encode(content.encode("utf-8")).decode(),
            "branch": self.BRANCH,
        }
        if sha:
            body["sha"] = sha
        data = json.dumps(body).encode()
        req = urllib.request.Request(
            url, data=data,
            headers={**self._headers, "Content-Type": "application/json"},
            method="PUT",
        )
        with urllib.request.urlopen(req, timeout=self.PUT_TIMEOUT) as r:
            return json.loads(r.read())

    def publish(self, html_path: str) -> str:
        """
        Push html_path to docs/ on GitHub Pages.

        Publishes two files:
          - docs/redhood_reads_TIMESTAMP.html  (permanent archive URL)
          - docs/latest.html                   (stable link, always current)

        Returns the permanent archive URL.
        """
        filename = os.path.basename(html_path)
        with open(html_path, encoding="utf-8") as f:
            html = f.read()
        ts  = datetime.now().strftime("%Y-%m-%d %H:%M UTC")
        msg = f"Auto-publish RedHood Reads {ts}"

        archive_path = f"{self.DOCS_PATH}/{filename}"
        self._put_file(archive_path, html, msg, self._get_sha(archive_path))

        latest_path = f"{self.DOCS_PATH}/latest.html"
        self._put_file(latest_path, html, f"Update latest {ts}", self._get_sha(latest_path))

        try:
            self._publish_card_history(html, filename, ts)
        except Exception as e:  # history is a bonus; never fail the report publish
            print(f"   ⚠️  [GitHub Pages] Card history update failed: {e}")

        try:
            self._publish_terminal(ts)
        except Exception as e:  # ditto: the terminal must never block the report
            print(f"   ⚠️  [GitHub Pages] Terminal publish failed: {e}")

        return f"{self.BASE_URL}/{filename}"

    def _publish_terminal(self, ts: str):
        """Rebuild docs/terminal.html from the database and push it.

        Built here rather than uploaded from disk so the published terminal
        always reflects the run that just finished, even when run.ps1 was not
        the entry point.
        """
        try:
            import redhood_terminal
        except ImportError:
            return
        conn = redhood_terminal._connect(redhood_terminal.DB_PATH)
        try:
            bundle = redhood_terminal.build_bundle(conn)
        finally:
            conn.close()
        page = redhood_terminal.render_page(bundle, mode='static')
        path = f"{self.DOCS_PATH}/terminal.html"
        self._put_file(path, page, f"Update RedHood Terminal {ts}", self._get_sha(path))
        c = bundle['meta']['counts']
        print(f"📟 [GitHub Pages] Terminal: {c['symbols']} symbols, "
              f"{c['narratives']} narratives → {self.BASE_URL}/terminal.html")

    def _get_text(self, path: str):
        """Return a file's raw text (raw media type handles files over 1 MB), or None."""
        url = (f"https://api.github.com/repos/{self.OWNER}/{self.REPO}"
               f"/contents/{path}?ref={self.BRANCH}")
        req = urllib.request.Request(
            url, headers={**self._headers, "Accept": "application/vnd.github.raw"})
        for attempt in range(1, self.GET_RETRIES + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.GET_TIMEOUT) as r:
                    return r.read().decode("utf-8")
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                raise
            except (TimeoutError, http.client.IncompleteRead, urllib.error.URLError) as e:
                # A large blob sometimes arrives truncated; that is transient and
                # worth another go rather than silently losing the run's cards.
                if attempt == self.GET_RETRIES:
                    raise
                print(f"   ... re-reading {path} after {type(e).__name__} "
                      f"(attempt {attempt}/{self.GET_RETRIES})")
        return None

    def _publish_card_history(self, html: str, filename: str, ts: str):
        """Fold this report's signal cards into docs/cards_history.json and re-render docs/cards.html."""
        cards = card_history.extract_cards(html)
        if not cards:
            return
        json_path = f"{self.DOCS_PATH}/{card_history.HISTORY_JSON}"
        history = card_history.load(self._get_text(json_path))
        added = card_history.merge(history, cards, filename, card_history.report_time(filename))
        self._put_file(json_path, card_history.dump(history),
                       f"Update card history {ts}", self._get_sha(json_path))
        page_path = f"{self.DOCS_PATH}/{card_history.HISTORY_HTML}"
        self._put_file(page_path, card_history.render_page(history),
                       f"Update card history page {ts}", self._get_sha(page_path))
        print(f"🗂️  [GitHub Pages] Card history: +{added} new, {len(history['cards'])} total")


# ============================================================================
# MAIN AGGREGATOR
# ============================================================================

class RedHoodAggregator:
    """Main orchestrator for feed aggregation and analysis"""

    DEFAULT_EDITION = 'Live Edition'
    # Class-level default so the label resolves even on instances built
    # without __init__ - the report tests construct one that way.
    edition = DEFAULT_EDITION

    def __init__(self, edition: str | None = None):
        self.config = Config()
        # Masthead label in the report topbar. Every ordinary run is the "Live
        # Edition"; a one-off (an after-hours wrap, a holiday run) can say so
        # without the page pretending it was scheduled.
        self.edition = (edition or '').strip() or self.DEFAULT_EDITION
        init_schema()  # ensure all tables exist (runs, feeds, narratives, etc.)

        # Initialize scrapers
        self.rss_scraper = RSSFeedScraper()
        self.telegram_scraper = TelegramScraper()

        # Initialize AI engine
        self.ai_engine = NarrativeExtractor(self.config.ANTHROPIC_API_KEY)

        # Ensure output directory exists
        os.makedirs(self.config.OUTPUT_DIR, exist_ok=True)

    def _current_heat(self) -> dict | None:
        """Portfolio heat from the ledger (fraction of equity at risk at stops); None if unavailable."""
        if not _PNL_AVAILABLE:
            return None
        try:
            conn = sqlite3.connect(DB_PATH)
            try:
                return _current_heat(conn, equity=self.config.EQUITY)
            finally:
                conn.close()
        except Exception as e:
            print(f"   ⚠️  Heat computation failed: {e}")
            return None

    def _compute_regime(self):
        """Fetch 6 months of SPY closes from Yahoo Finance and compute the v2 regime state.

        Six months (~125 closes) are needed because the shape statistics
        (occupation entropy, KL departure) use a 60-return window; the
        temperature itself uses 20.  Heat is fed from the ledger so the
        heat budget in the report is measured, not assumed.
        """
        try:
            import pandas as pd
            url = ('https://query1.finance.yahoo.com/v8/finance/chart/'
                   'SPY?interval=1d&range=6mo')
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=8) as r:
                data = json.loads(r.read())
            result = data['chart']['result'][0]
            closes = result['indicators']['quote'][0]['close']
            stamps = result.get('timestamp') or []
            pairs = ([(t, c) for t, c in zip(stamps, closes, strict=False) if c is not None]
                     if stamps else [(None, c) for c in closes if c is not None])
            if len(pairs) < 25:
                return None
            if pairs[0][0] is not None:
                idx = pd.to_datetime([t for t, _ in pairs], unit='s')
                prices = pd.Series([c for _, c in pairs], index=idx)
            else:
                prices = pd.Series([c for _, c in pairs])
            detector = RegimeDetector(base_temp=self.config.BASE_TEMP, window=20, shape_window=60)
            heat = self._current_heat()
            if heat:
                detector.set_current_heat(heat['heat'])
                self._heat_info = heat
            return detector.update(prices)
        except Exception as e:
            print(f"   ⚠️  Regime detection failed: {e}")
            return None

    def run(self, hours_back: float = 24, trading_json: str = None) -> dict[str, Any]:
        """
        Run full aggregation and analysis pipeline

        Returns:
            Dictionary with feeds and narratives
        """

        print("=" * 60)
        print("🔥 REDHOOD SYSTEMS - Feed Aggregator")
        print("=" * 60)
        print(f"📅 Fetching feeds from last {hours_back} hours...\n")

        # Fetch from all sources
        all_feeds = []

        print("📰 Fetching RSS feeds...")
        rss_feeds = self.rss_scraper.fetch(self.config.SUBSTACK_FEEDS, hours_back)
        all_feeds.extend(rss_feeds)
        print(f"   ✅ Found {len(rss_feeds)} RSS items\n")

        print("📢 Fetching Telegram channels...")
        channels = self.config.TELEGRAM_CHANNELS
        print(f"   📋 Channels: {', '.join('@' + c for c in channels)}")
        telegram_feeds = self.telegram_scraper.fetch(
            channels, hours_back, max_pages=self.config.TELEGRAM_MAX_PAGES)
        all_feeds.extend(telegram_feeds)
        print(f"   ✅ Found {len(telegram_feeds)} Telegram messages\n")

        print(f"📊 Total feeds collected: {len(all_feeds)}\n")

        if not all_feeds:
            print("⚠️  No feeds found. Check your API keys and feed URLs.")
            return {'feeds': [], 'narratives': []}

        # Sort by timestamp (most recent first)
        all_feeds.sort(key=lambda x: x.timestamp, reverse=True)

        # Thermodynamic regime detection
        regime_state = None
        regime_context = ''
        if _REGIME_AVAILABLE:
            print("🌡️  Computing thermodynamic regime (SPY)...")
            regime_state = self._compute_regime()
            if regime_state:
                label = regime_state.label.value
                print(f"   Regime: {label} | T={regime_state.temperature:.1%} | "
                      f"S={regime_state.entropy:.3f} (eq {regime_state.entropy_eq:.3f}) | "
                      f"D={regime_state.kl_divergence:.4f} (thr {regime_state.kl_threshold:.4f}) | "
                      f"heat={regime_state.heat:.1%} | Mult={regime_state.signal_multiplier:.2f}×"
                      + (" | ⚠ DRIFT" if regime_state.warning else ""))
                regime_context = (
                    f"Regime={label} ({regime_state.description}) | "
                    f"Temperature={regime_state.temperature:.1%} (base {regime_state.base_temp:.0%}) | "
                    f"Occupation entropy={regime_state.entropy:.3f} nats (equilibrium at this T "
                    f"{regime_state.entropy_eq:.3f}; crisis band above {regime_state.entropy_hi:.3f}) | "
                    f"Departure from Boltzmann D={regime_state.kl_divergence:.4f} (alert above "
                    f"{regime_state.kl_threshold:.4f}) | Portfolio heat={regime_state.heat:.1%} of equity "
                    f"(budget {regime_state.heat_budget:.0%} remaining) | "
                    f"Signal Multiplier={regime_state.signal_multiplier:.2f}×"
                    + (" | ⚠ DRIFT ALERT" if regime_state.warning else "")
                )
            print()

        # Historical context for the prompt (paginated timeline, paper v3)
        history_context = ''
        if _TIMELINE_AVAILABLE:
            try:
                conn = sqlite3.connect(DB_PATH)
                try:
                    history_context = _recent_context(conn, n_runs=self.config.HISTORY_RUNS,
                                                      max_chars=self.config.HISTORY_MAX_CHARS)
                finally:
                    conn.close()
                if history_context:
                    print(f"🕰️  History context: {len(history_context)} chars from the timeline\n")
            except Exception as e:
                print(f"   ⚠️  History context unavailable: {e}\n")

        # Extract narratives using AI
        print("🧠 AI Analysis Phase...\n")
        narratives = self.ai_engine.extract_narratives(
            all_feeds,
            max_feeds=self.config.MAX_FEEDS_TO_PROCESS,
            regime_context=regime_context,
            history_context=history_context,
        )

        # Continuation flags: how often each theme already appeared (30-day window)
        self._flag_continuations(narratives)

        # The synopsis that opens the report. None (the call failed or its reply
        # was rejected) makes the report build its deterministic version instead.
        try:
            synopsis = self.ai_engine.write_synopsis(narratives)
        except Exception as e:      # an embellishment: never lose the run over it
            print(f"⚠️  Synopsis pass crashed ({type(e).__name__}: {e}); using the deterministic synopsis")
            synopsis = None

        # Save results
        results = {
            'timestamp': datetime.now().isoformat(),
            'regime': regime_state.to_dict() if regime_state else None,
            'feeds': [f.to_dict() for f in all_feeds],
            'narratives': [n.to_dict() for n in narratives],
            'synopsis': synopsis,
        }

        json_path, html_path = self._save_results(results, narratives, hours_back, trading_json, regime_state)
        run_id = self._persist_to_db(hours_back, all_feeds, narratives, json_path, html_path, regime_state)
        self._post_run(run_id, narratives)

        github_token = os.getenv("GITHUB_TOKEN")
        if github_token and not os.getenv("REDHOOD_NO_PUBLISH"):
            try:
                pub_url = GitHubPagesPublisher(github_token).publish(html_path)
                print(f"\n🌐 [GitHub Pages] Published:  {pub_url}")
                print(f"🌐 [GitHub Pages] Latest URL: {GitHubPagesPublisher.BASE_URL}/latest.html")
            except Exception as e:
                print(f"\n⚠️  [GitHub Pages] Publish failed: {e}")

        # Reload trading data for terminal display
        trading_data_for_print = []
        if trading_json and os.path.exists(trading_json):
            try:
                with open(trading_json, encoding='utf-8-sig') as f:
                    raw = json.load(f)
                trading_data_for_print = raw if isinstance(raw, list) else [raw]
            except Exception:
                pass
        self._print_summary(narratives, trading_data_for_print)

        return results

    def _flag_continuations(self, narratives: list[Narrative]) -> None:
        """Set prior_mentions / continuation_of on each new narrative from the timeline."""
        if not _TIMELINE_AVAILABLE or not narratives:
            return
        try:
            conn = sqlite3.connect(DB_PATH)
            try:
                for n in narratives:
                    count, latest = _find_continuation(conn, n.title, n.date.isoformat())
                    n.prior_mentions = count
                    n.continuation_of = latest
            finally:
                conn.close()
            seen = [n for n in narratives if n.prior_mentions]
            if seen:
                print("🔁 Continuations: " + "; ".join(f"\"{n.title[:40]}\" x{n.prior_mentions}" for n in seen))
        except Exception as e:
            print(f"   ⚠️  Continuation flags failed: {e}")

    def _post_run(self, run_id, narratives: list[Narrative]) -> None:
        """Close the loop after persisting: grade + extract long tickers, realised
        returns from cached prices, and regenerate the timeline page.

        Price refresh via yfinance is attempted when the package is installed
        (tail top-up for tickers mentioned in the last 60 days plus SPY);
        set REDHOOD_NO_PRICE_REFRESH=1 to skip it.
        """
        if run_id is None:
            return
        try:
            from score_narratives import score_all
            # Narratives are stamped with local time (Narrative.date), so the cutoff
            # must be the local date. The UTC date is already "tomorrow" in the
            # evening west of Greenwich and would leave this run's own narratives
            # ungraded, and no later run would pick them up.
            since = datetime.now().date().isoformat()
            score_all(db_path=DB_PATH, since=since)
        except Exception as e:
            print(f"   ⚠️  Scoring step failed: {e}")
        if _PNL_AVAILABLE and not os.getenv('REDHOOD_NO_PRICE_REFRESH'):
            try:
                import redhood_pnl
                if redhood_pnl._need_yfinance(quiet=True):
                    conn = sqlite3.connect(DB_PATH)
                    try:
                        cutoff = (datetime.now(timezone.utc) - timedelta(days=60)).replace(tzinfo=None).isoformat()
                        tickers = [r[0] for r in conn.execute(
                            "SELECT DISTINCT nt.ticker FROM narrative_tickers nt JOIN narratives n ON n.id = nt.narrative_id "
                            "WHERE nt.is_long_equity = 1 AND n.created_at >= ?", (cutoff,)).fetchall()]
                        # Rows stored before a stoplist/suffix fix can still name
                        # a non-symbol (run 53 stored GPU as a long equity), and
                        # every later run would re-request it from Yahoo and warn.
                        # Skip them here so old data cannot cost a network call.
                        from ticker_extraction import NON_TICKER_TOKENS
                        skipped = sorted({t for t in tickers if t.upper() in NON_TICKER_TOKENS})
                        if skipped:
                            print("   ⚠️  Skipping %d non-symbol ticker row(s) from earlier runs: %s"
                                  % (len(skipped), ", ".join(skipped)))
                        tickers = [t for t in tickers if t.upper() not in NON_TICKER_TOKENS]
                        n_rows = 0
                        for t in tickers + [redhood_pnl.BENCHMARK]:
                            n_rows += redhood_pnl.update_cache(conn, t, since='2026-01-01')
                        print(f"💲 Prices: {len(tickers) + 1} tickers topped up ({n_rows} rows)")
                    finally:
                        conn.close()
            except Exception as e:
                print(f"   ⚠️  Price refresh failed: {e}")
        if _PNL_AVAILABLE:
            try:
                conn = sqlite3.connect(DB_PATH)
                conn.row_factory = sqlite3.Row
                try:
                    stats = _compute_forward_returns(conn)
                    print(f"📈 Realised returns: {stats['written']} long-side pairs updated "
                          f"({stats['missing_prices']} without prices)")
                finally:
                    conn.close()
            except Exception as e:
                print(f"   ⚠️  Forward-return step failed: {e}")
        if _TIMELINE_AVAILABLE:
            try:
                conn = sqlite3.connect(DB_PATH)
                try:
                    path = _write_timeline_html(conn)
                    print(f"🕰️  Timeline updated: {path}")
                finally:
                    conn.close()
            except Exception as e:
                print(f"   ⚠️  Timeline page failed: {e}")

    def _save_results(self, results: dict[str, Any],
                      narratives: list[Narrative], hours_back: float,
                      trading_json: str = None, regime_state=None):
        """Save results to JSON and HTML report. Returns (json_path, html_path)."""
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')

        json_path = os.path.join(self.config.OUTPUT_DIR,
                                 f'redhood_insights_{timestamp}.json')
        with open(json_path, 'w', encoding='utf-8') as f:
            json.dump(results, f, indent=2)
        print(f"\n💾 Results saved to: {json_path}")

        # Load trading data if provided
        trading_data = []
        if trading_json and os.path.exists(trading_json):
            try:
                with open(trading_json, encoding='utf-8-sig') as f:
                    raw = json.load(f)
                trading_data = raw if isinstance(raw, list) else [raw]
            except Exception as e:
                print(f"⚠️  Could not load trading JSON: {e}")

        html_path = os.path.join(self.config.OUTPUT_DIR,
                                 f'redhood_reads_{timestamp}.html')
        self._save_html_report(results, narratives, html_path, timestamp,
                               hours_back, trading_data, regime_state)
        print(f"📰 Report saved to:   {html_path}")

        return json_path, html_path

    @staticmethod
    def _fetch_ticker_prices() -> str:
        """Fetch live prices from Yahoo Finance and return ticker tape HTML (doubled for loop)."""
        TICKERS = [
            ('BTC/USD',  'BTC-USD',   '{:,.0f}',  '$'),
            ('$BLSH',    'BLSH',      '{:.2f}',   '$'),
            ('$NVDA',    'NVDA',      '{:.2f}',   '$'),
            ('$AVGO',    'AVGO',      '{:.2f}',   '$'),
            ('$MU',      'MU',        '{:.2f}',   '$'),
            ('S&P 500',  '^GSPC',     '{:,.0f}',  ''),
            ('WTI',      'CL=F',      '{:.2f}',   '$'),
            ('GOLD',     'GC=F',      '{:,.0f}',  '$'),
            ('VIX',      '^VIX',      '{:.2f}',   ''),
            ('10YR UST', '^TNX',      '{:.3f}',   ''),
            ('USD/CAD',  'USDCAD=X',  '{:.4f}',   ''),
        ]
        items = []
        for label, symbol, fmt, prefix in TICKERS:
            try:
                url = (f'https://query1.finance.yahoo.com/v8/finance/chart/'
                       f'{urllib.request.quote(symbol)}?interval=1d&range=5d')
                req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    data = json.loads(resp.read())
                result = data['chart']['result'][0]
                meta = result['meta']
                quote = (result.get('indicators') or {}).get('quote') or [{}]
                closes = [c for c in (quote[0].get('close') or []) if c is not None]
                price = meta.get('regularMarketPrice') or (closes[-1] if closes else 0)
                # 'previousClose' only exists on intraday ranges; take the prior daily
                # bar instead so the change is not a permanent +0.00%.
                stamps = result.get('timestamp') or []
                rmt = meta.get('regularMarketTime') or (stamps[-1] if stamps else 0)
                same_session = bool(stamps) and abs(rmt - stamps[-1]) < 24 * 3600
                prev = meta.get('previousClose')
                if not prev and len(closes) >= 2:
                    prev = closes[-2] if same_session else closes[-1]
                if not prev:
                    prev = meta.get('chartPreviousClose') or price
                chg   = ((price - prev) / prev * 100) if prev else 0
                val_str = prefix + fmt.format(price)
                chg_str = f'{chg:+.2f}%'
                css = 'up' if chg >= 0 else 'down'
                items.append(
                    f'<span class="tick-item">'
                    f'<span class="tick-sym">{label}</span>'
                    f'<span class="tick-val {css}">{val_str}</span>'
                    f'<span class="tick-chg {css}">{chg_str}</span>'
                    f'</span>'
                )
            except Exception:
                items.append(
                    f'<span class="tick-item">'
                    f'<span class="tick-sym">{label}</span>'
                    f'<span class="tick-val">—</span>'
                    f'</span>'
                )
        tape = '\n    '.join(items)
        return tape + '\n    ' + tape  # duplicate for seamless loop

    def _save_html_report(self, results: dict[str, Any], narratives: list[Narrative],
                          filepath: str, timestamp: str, hours_back: float,
                          trading_data: list = None, regime_state=None):
        """Generate styled RedHood Reads HTML report from run data."""
        import html as H

        dt = datetime.strptime(timestamp, '%Y%m%d_%H%M%S')
        run_date_full = dt.strftime('%A, %d %B %Y')
        week_num = dt.isocalendar()[1]
        run_time_short = dt.strftime('%Y-%m-%d %H:%M')

        # Feeds Claude saw, numbered by their prompt [N] index so "feed N"
        # references in the synopsis resolve to the right card/row.
        signal_feeds = sorted(
            ((f['metadata']['prompt_index'], f) for f in results['feeds']
             if f.get('url') and (f.get('metadata') or {}).get('prompt_index')),
            key=lambda x: x[0])
        feed_count = len(results['feeds'])
        window_label = (f"{int(hours_back * 60)}m window"
                        if hours_back < 1 else f"{hours_back:.1f}h window")

        narrs = list(narratives[:5]) + [None] * max(0, 5 - len(narratives))
        top = narrs[0]

        def ecolor(s):
            return '#C1121F' if s >= 8 else '#B8975A' if s >= 5 else '#4CAF50'

        def elabel(s):
            return 'HIGH' if s >= 8 else 'MEDIUM' if s >= 5 else 'LOW'

        def dclass(s):
            return 'dn' if s >= 8 else 'neutral' if s >= 5 else 'up'

        def sparkline(entropy):
            if entropy >= 8:
                bars = [(20,'lo'),(45,'lo'),(30,'lo'),(80,'hi'),(55,'mid-hi'),(90,'hi'),(100,'hi')]
            elif entropy >= 5:
                bars = [(60,'mid-hi'),(45,'lo'),(70,'mid-hi'),(55,'mid-hi'),(80,'hi'),(65,'mid-hi'),(75,'hi')]
            else:
                bars = [(90,'hi'),(80,'hi'),(70,'hi'),(60,'mid-hi'),(50,'mid-hi'),(40,'lo'),(35,'lo')]
            return ('<div class="sparkline">'
                    + ''.join(f'<div class="bar {c}" style="height:{h}%"></div>' for h, c in bars)
                    + '</div>')

        col_tags = ['Intelligence', 'Market Signal', 'Macro View', 'Geopolitical', 'Canada / FX']

        def grid_col(narr, idx):
            if narr is None:
                return '<div class="grid-col"><div class="col-tag">—</div></div>'
            tag = H.escape(f'{col_tags[idx]} · Risk {narr.entropy_risk}/10')
            title = H.escape(narr.title)
            body = H.escape(narr.hypothesis[:240] + ('…' if len(narr.hypothesis) > 240 else ''))
            bear = H.escape(narr.bear_case[:200] + ('…' if len(narr.bear_case) > 200 else '')) if narr.bear_case else ''
            conviction = H.escape(narr.conviction_adjustment) if narr.conviction_adjustment else ''
            bear_html = (
                f'<div class="bear-label">Bear Case</div>'
                f'<div class="bear-body">{bear}</div>'
                f'<div class="conviction-tag">{conviction}</div>'
            ) if bear else ''
            seen_n = int(getattr(narr, 'prior_mentions', 0) or 0)
            seen_html = (f'<div class="seen-tag">&#8635; seen {seen_n}&times; in the last 30 days</div>'
                         if seen_n else '')
            return (f'<div class="grid-col">'
                    f'<div class="col-tag">{tag}</div>'
                    f'<div class="col-title">{title}</div>'
                    f'{seen_html}'
                    f'<div class="col-body">{body}</div>'
                    f'{sparkline(narr.entropy_risk)}'
                    f'{bear_html}</div>')

        # Metrics: feeds + 3 narrative entropy scores + narrative count
        metric_blocks = []
        if feed_count:  # a "0 feeds" tile reads as broken; omit it instead
            metric_blocks.append(
                f'<div class="metric"><div class="metric-label">Feeds Collected</div>'
                f'<div class="metric-val">{feed_count}</div>'
                f'<div class="metric-delta neutral">{window_label}</div></div>'
            )
        for narr in narrs:
            if narr is None:
                metric_blocks.append('<div class="metric"><div class="metric-label">—</div></div>')
            else:
                short = H.escape(narr.title[:26] + ('…' if len(narr.title) > 26 else ''))
                metric_blocks.append(
                    f'<div class="metric"><div class="metric-label">{short}</div>'
                    f'<div class="metric-val" style="color:{ecolor(narr.entropy_risk)}">'
                    f'{narr.entropy_risk}/10</div>'
                    f'<div class="metric-delta {dclass(narr.entropy_risk)}">'
                    f'{elabel(narr.entropy_risk)} entropy</div></div>'
                )
        metric_blocks.append(
            f'<div class="metric"><div class="metric-label">Narratives</div>'
            f'<div class="metric-val">{len(narratives)}</div>'
            f'<div class="metric-delta neutral">Extracted</div></div>'
        )
        metrics_html = '\n'.join(metric_blocks[:7])

        headline = H.escape(top.title) if top else 'Market Intelligence Brief'
        deck = H.escape((top.rationale[:240] + '…') if top and len(top.rationale) > 240
                        else (top.rationale if top else ''))
        thought_q = H.escape(top.hypothesis) if top else ''
        thought_body = H.escape(', '.join(top.catalysts)) if top else ''
        thought_bear = H.escape(top.bear_case) if top and top.bear_case else ''
        thought_conviction = H.escape(top.conviction_adjustment) if top and top.conviction_adjustment else ''
        grid_html = '\n'.join(grid_col(n, i) for i, n in enumerate(narrs))

        # ---- Signal cards: narrative-cited tweets ∪ top-N most recent ----
        # Self-contained "trade reference" cards — no external X widget, so the
        # report renders fully offline and identically every time. Tweets cited
        # as supporting evidence by a narrative are always carded and flagged.
        import re as _re
        EMBED_LIMIT = 55

        def _tweet_text(s, limit=280):
            t = _re.sub(r'<[^>]+>', ' ', s or '')   # strip feed HTML
            t = H.unescape(t)
            t = _re.sub(r'\s+', ' ', t).strip()
            return t[:limit] + ('…' if len(t) > limit else '')

        cited_ids = set()
        for _n in narratives:
            cited_ids.update(getattr(_n, 'supporting_feeds', None) or [])

        def _tweet_card(i, f):
            handle = f['author'].lstrip('@')
            ts     = f['timestamp'][:16].replace('T', ' ')
            text   = H.escape(_tweet_text(f.get('content', '')))
            url    = H.escape(f.get('url', ''))
            cited  = f.get('id') in cited_ids
            badge  = '<span class="tw-cited">&#9670; CITED</span>' if cited else ''
            cls    = 'tw-card tw-card-cited' if cited else 'tw-card'
            # data-* attributes drive the client-side command bar (search/filter/sort)
            search = H.escape(('@' + handle + ' ' + _tweet_text(f.get('content', ''), 10000)).lower())
            link_label = {'twitter': 'View on X', 'telegram': 'View on Telegram'}.get(
                f.get('source'), 'Read post')
            return (f'<div class="tweet-embed" id="feed-{i}" data-handle="{H.escape(handle.lower())}" '
                    f'data-cited="{"1" if cited else "0"}" data-ts="{H.escape(f.get("timestamp",""))}" '
                    f'data-search="{search}"><div class="{cls}">'
                    f'<div class="tw-head"><span class="tw-handle">{H.escape(f["author"])}</span>'
                    f'<span class="tw-meta">{badge}<span class="tw-ts">{ts}</span></span></div>'
                    f'<div class="tw-body">{text}</div>'
                    f'<a class="tw-link" href="{url}" target="_blank">{link_label} &rarr;</a>'
                    f'</div></div>')

        # Card a tweet if it's within the top-N recent OR cited by a narrative.
        embed_cards, rest = [], []
        for i, f in signal_feeds:
            if i <= EMBED_LIMIT or f.get('id') in cited_ids:
                embed_cards.append(_tweet_card(i, f))
            else:
                rest.append((i, f))
        embeds_html = '\n'.join(embed_cards)
        embed_count = len(embed_cards)
        cited_count = sum(1 for _, f in signal_feeds if f.get('id') in cited_ids)

        # Un-carded tweets stay as a compact links table so synopsis "feed N"
        # anchors beyond the card set still resolve.
        if rest:
            rest_rows = ''.join(
                f'<tr id="feed-{i}"><td class="feed-num">{i}</td>'
                f'<td class="ts">{f["timestamp"][:16].replace("T"," ")}</td>'
                f'<td class="author">{H.escape(f["author"])}</td>'
                f'<td><a href="{H.escape(f["url"])}" target="_blank">{H.escape(f["url"])}</a></td></tr>'
                for i, f in rest
            )
            links_section_html = (
                '<details class="links-section sec">'
                '<summary class="sec-summary">'
                f'<span class="links-header">Additional Signal Links &mdash; '
                f'{len(rest)} more &middot; {run_time_short}</span>'
                '<span class="sec-chevron">&#9662;</span></summary>'
                '<table class="links-table">'
                '<thead><tr><th>#</th><th>Timestamp</th><th>Account</th><th>Link</th></tr></thead>'
                f'<tbody>{rest_rows}</tbody></table></details>'
            )
        else:
            links_section_html = ''

        ticker_html = self._fetch_ticker_prices()

        # ---- Trading signal panel ----
        trading_html = ''
        if trading_data:
            def rec_css(r):
                return 'rec-in' if r == 'IN' else 'rec-out' if r == 'OUT' else 'rec-neutral'

            def trend_arrow(t):
                return '&#9650;' if t == 'UP' else '&#9660;'

            def trend_css(t):
                return 'up' if t == 'UP' else 'down'

            cards = []
            for s in trading_data:
                sym    = H.escape(str(s.get('Symbol', '—')))
                price  = H.escape(str(s.get('Price', '—')))
                rec    = str(s.get('Recommendation', 'NEUTRAL')).upper()
                ent_sig = str(s.get('EntropySignal', 'NEUTRAL')).upper()
                prc_sig = str(s.get('PriceSignal', 'NEUTRAL')).upper()
                trend  = str(s.get('Trend', '—')).upper()
                mom    = s.get('Momentum', 0) or 0
                rsi    = s.get('RSI', 0) or 0
                temp   = s.get('Temperature', 0) or 0
                t_stat = H.escape(str(s.get('TempStatus', '—')))
                entr   = s.get('Entropy', 0) or 0
                e_stat = H.escape(str(s.get('EntropyStatus', '—')))
                pos    = s.get('PositionSize', 0) or 0
                ma20   = s.get('MA20', 0) or 0
                ma50   = s.get('MA50', 0) or 0
                ts_raw = H.escape(str(s.get('Timestamp', '')))

                # Format price nicely
                try:
                    p_val = float(str(price).replace(',','').replace('$',''))
                    price_fmt = f'${p_val:,.0f}' if p_val > 999 else f'${p_val:,.2f}'
                except Exception:
                    price_fmt = price

                mom_sign = '+' if mom >= 0 else ''
                mom_css  = 'up' if mom >= 0 else 'down'

                cards.append(
                    f'<div class="tc-card">'
                    f'<div class="tc-header">'
                    f'<span class="tc-sym">{sym}</span>'
                    f'<span class="tc-rec {rec_css(rec)}">{rec}</span>'
                    f'</div>'
                    f'<div class="tc-price">{price_fmt}'
                    f'<span class="tc-trend {trend_css(trend)}">'
                    f'{trend_arrow(trend)} {trend}</span></div>'
                    f'<div class="tc-row"><span class="tc-lbl">Entropy Signal</span>'
                    f'<span class="tc-val"><span class="tc-rec {rec_css(ent_sig)}">{ent_sig}</span></span></div>'
                    f'<div class="tc-row"><span class="tc-lbl">Price Signal</span>'
                    f'<span class="tc-val"><span class="tc-rec {rec_css(prc_sig)}">{prc_sig}</span></span></div>'
                    f'<div class="tc-row"><span class="tc-lbl">Momentum</span>'
                    f'<span class="tc-val {mom_css}">{mom_sign}{mom:.2f}%</span></div>'
                    f'<div class="tc-row"><span class="tc-lbl">RSI</span>'
                    f'<span class="tc-val">{rsi:.1f}</span></div>'
                    f'<div class="tc-row"><span class="tc-lbl">Temperature</span>'
                    f'<span class="tc-val">{temp:.2f} <span class="tc-badge">{t_stat}</span></span></div>'
                    f'<div class="tc-row"><span class="tc-lbl">Entropy</span>'
                    f'<span class="tc-val">{entr:.3f} <span class="tc-badge">{e_stat}</span></span></div>'
                    f'<div class="tc-row"><span class="tc-lbl">MA20 / MA50</span>'
                    f'<span class="tc-val">${ma20:,.2f} / ${ma50:,.2f}</span></div>'
                    f'<div class="tc-row"><span class="tc-lbl">Position Size</span>'
                    f'<span class="tc-val">${pos:,.0f}</span></div>'
                    f'<div class="tc-ts">{ts_raw}</div>'
                    f'</div>'
                )

            cards_html = '\n'.join(cards)
            trading_html = (
                f'<div class="trading-section">'
                f'<div class="trading-label">Quantitative Signal Analysis</div>'
                f'<div class="trading-grid">{cards_html}</div>'
                f'</div>'
            )

        # ---- Market Intelligence Synopsis ----
        # Written by the model's third pass (NarrativeExtractor.write_synopsis).
        # When that did not run or its reply was rejected, the deterministic
        # version is built from the same narratives.
        synopsis_paras = [str(p) for p in (results.get('synopsis') or []) if str(p).strip()]
        bbc_paras = [H.escape(p) for p in (synopsis_paras or _fallback_synopsis(narratives))]

        if bbc_paras:
            byline = ' &middot; '.join(
                ([f"Compiled from {feed_count} signal sources"] if feed_count else [])
                + [run_time_short, "AI-assisted analysis"])
            paras_html = ''.join(
                f'<p class="synopsis-para">{p}</p>' for p in bbc_paras
            )
            synopsis_html = (
                f'<div class="synopsis-section">'
                f'<div class="synopsis-label">Market Intelligence Synopsis</div>'
                f'<div class="synopsis-byline">{byline}</div>'
                f'<div class="synopsis-body">{paras_html}</div>'
                f'</div>'
            )
        else:
            synopsis_html = ''

        # Auto-link "feed N" / "feeds N-M" references in synopsis to anchors in the links table
        def _linkify_feeds(text):
            def repl(m):
                word, nums = m.group(1), m.group(2)
                if '-' in nums:
                    a, b = nums.split('-', 1)
                    return (f'{word} <a class="feed-link" href="#feed-{a}">{a}</a>'
                            f'-<a class="feed-link" href="#feed-{b}">{b}</a>')
                return f'<a class="feed-link" href="#feed-{nums}">{word} {nums}</a>'
            return _re.sub(r'\b(feeds?)\s+(\d+(?:-\d+)?)\b', repl, text, flags=_re.IGNORECASE)
        synopsis_html = _linkify_feeds(synopsis_html)

        # Regime panel
        regime_panel_html = ''
        if regime_state:
            v2 = getattr(regime_state, 'detector_version', 'v1') == 'v2'
            _REGIME_COLORS = {
                'TRENDING':   ('#00e5a0', 'Low T &middot; Low S &mdash; amplify signals'),
                'CHOPPY':     ('#f5a623', 'High T &middot; Low S &mdash; reduce size'),
                'CRISIS':     ('#ff4060', 'High T &middot; High S &mdash; block entries'),
                'TRANSITION': ('#7b8cde', 'Low T &middot; High S &mdash; watch closely'),
            }
            rlabel = regime_state.label.value
            rcolor, rdesc = _REGIME_COLORS.get(rlabel, ('#c8d4f0', ''))
            rwarn = ('<span class="regime-warn">&#9888; REGIME DRIFT</span>'
                     if regime_state.warning else '')
            regime_panel_html = (
                f'<div class="regime-panel">'
                f'<div class="regime-panel-label">Thermodynamic Regime &mdash; SPY '
                f'({"T 20-bar &middot; shape 60-bar &middot; detector v2" if v2 else "20-bar"})</div>'
                f'<div class="regime-badge-row">'
                f'<span class="regime-badge" style="color:{rcolor};border-color:{rcolor}40;background:{rcolor}12">{rlabel}</span>'
                f'<span class="regime-desc">{rdesc}</span>'
                f'{rwarn}</div>'
                f'<div class="regime-metrics">'
                f'<div class="rm"><div class="rm-lbl">Temperature</div>'
                f'<div class="rm-val" style="color:{rcolor}">{regime_state.temperature:.1%}</div>'
                f'<div class="rm-sub">base 15%</div></div>'
                f'<div class="rm"><div class="rm-lbl">Entropy</div>'
                f'<div class="rm-val">{regime_state.entropy:.3f}</div>'
                f'<div class="rm-sub">base 2.50</div></div>'
                f'<div class="rm"><div class="rm-lbl">KL Divergence</div>'
                f'<div class="rm-val" style="color:{"#ff9a3c" if regime_state.warning else "#c8d4f0"}">'
                f'{regime_state.kl_divergence:.4f}</div>'
                f'<div class="rm-sub">{"drift detected" if regime_state.warning else "within bounds"}</div></div>'
                f'<div class="rm"><div class="rm-lbl">Signal Mult</div>'
                f'<div class="rm-val">{regime_state.signal_multiplier:.2f}&times;</div>'
                f'<div class="rm-sub">applied to signals</div></div>'
                f'<div class="rm"><div class="rm-lbl">Heat Budget</div>'
                f'<div class="rm-val">{regime_state.heat_budget:.0%}</div>'
                f'<div class="rm-sub">remaining</div></div>'
                f'</div></div>'
            )

        # Tactical posture badge derived from the thermodynamic regime, plus an
        # ISO run-timestamp the client clock uses for the live data-age readout.
        posture_html = ''
        if regime_state:
            _POSTURE = {
                'TRENDING':   ('WEAPONS FREE', '#00e5a0'),
                'CHOPPY':     ('TIGHTENED',    '#f5a623'),
                'CRISIS':     ('WEAPONS HOLD', '#ff4060'),
                'TRANSITION': ('WATCH',        '#7b8cde'),
            }
            plabel, pcolor = _POSTURE.get(regime_state.label.value, ('WATCH', '#c8d4f0'))
            posture_html = (f'<span class="posture-pill" style="color:{pcolor};'
                            f'border-color:{pcolor}55;background:{pcolor}14">'
                            f'POSTURE&nbsp;&middot;&nbsp;{plabel}</span>')
        run_iso = dt.strftime('%Y-%m-%dT%H:%M:%S')

        # The RedHood Terminal preview block: live numbers from redhood.db plus
        # a launch link. Never fail the report over it — it is a garnish.
        try:
            import redhood_terminal
            _conn = redhood_terminal._connect(redhood_terminal.DB_PATH)
            try:
                terminal_embed = redhood_terminal.render_snippet(
                    redhood_terminal.build_preview(_conn),
                    href='terminal.html', embed_src='terminal.html')
            finally:
                _conn.close()
        except Exception as e:                                   # noqa: BLE001
            print(f"   ⚠️  Terminal preview skipped: {e}")
            terminal_embed = ''

        # Build HTML using string replacement to avoid f-string brace conflicts with CSS
        tpl = self._html_report_template()
        html_out = (tpl
            .replace('%%TERMINAL_EMBED%%',    terminal_embed)
            .replace('%%POSTURE%%',           posture_html)
            .replace('%%RUN_ISO%%',           run_iso)
            .replace('%%EDITION%%',           H.escape(self.edition))
            .replace('%%TOPBAR_DATE%%',       f'{run_date_full} &nbsp;|&nbsp; Week {week_num:02d}')
            .replace('%%ISSUE_NUM%%',         f'Run &middot; {window_label} &middot; {run_time_short}')
            .replace('%%VOL_NUM%%',           str(dt.strftime('%d')))
            .replace('%%HEADLINE%%',          headline)
            .replace('%%DECK%%',              deck)
            .replace('%%METRICS%%',           metrics_html)
            .replace('%%GRID%%',              grid_html)
            .replace('%%THOUGHT_Q%%',         thought_q)
            .replace('%%THOUGHT_BODY%%',      thought_body)
            .replace('%%THOUGHT_BEAR%%',      thought_bear)
            .replace('%%THOUGHT_CONVICTION%%', thought_conviction)
            .replace('%%TRADING%%',           trading_html)
            .replace('%%SYNOPSIS%%',          synopsis_html)
            .replace('%%REGIME_PANEL%%',      regime_panel_html)
            .replace('%%EMBEDS%%',            embeds_html)
            .replace('%%EMBED_COUNT%%',       str(embed_count))
            .replace('%%CITED_COUNT%%',       str(cited_count))
            .replace('%%LINKS_SECTION%%',     links_section_html)
            .replace('%%FEED_COUNT%%',        str(feed_count))
            .replace('%%RUN_TIME%%',          run_time_short)
            .replace('%%TICKER_HTML%%',       ticker_html)
        )
        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(html_out)

    @staticmethod
    def _html_report_template() -> str:
        """RedHood Reads HTML template with %%TOKEN%% placeholders."""
        return '''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>RedHood Reads — %%RUN_TIME%%</title>
<link rel="icon" type="image/svg+xml" href="favicon.svg">
<link href="https://fonts.googleapis.com/css2?family=Playfair+Display:wght@400;700;900&family=IBM+Plex+Mono:wght@300;400;500&family=DM+Serif+Display:ital@0;1&display=swap" rel="stylesheet">
<style>
  *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
  :root {
    --red: #C1121F; --red-dim: #8B0D16; --cream: #F5F0E8; --gold: #B8975A;
    --dark: #0A0A0A; --charcoal: #111111; --mid: #1C1C1C;
    --wire: rgba(255,255,255,0.06); --text-muted: rgba(245,240,232,0.45);
    --purple: #7B4FD6; --pink: #E8517A; --tangerine: #F47B3A;
  }
  body { background: var(--dark); font-family: "IBM Plex Mono", monospace; color: var(--cream);
    min-height: 100vh; display: flex; align-items: center; justify-content: center;
    padding: 32px 16px; overflow-x: hidden; }
  body::before { content: ""; position: fixed; inset: 0;
    background-image: url("data:image/svg+xml,%3Csvg viewBox='0 0 256 256' xmlns='http://www.w3.org/2000/svg'%3E%3Cfilter id='noise'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.9' numOctaves='4' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23noise)' opacity='0.04'/%3E%3C/svg%3E");
    pointer-events: none; z-index: 0; opacity: 0.6; }
  .card { position: relative; width: 100%; max-width: 900px; background: var(--charcoal);
    border: 1px solid rgba(123,79,214,0.3); z-index: 1; overflow: hidden;
    box-shadow: 0 0 40px rgba(123,79,214,0.06), 0 0 80px rgba(232,81,122,0.03); }
  .card::before { content: ""; position: absolute; top: -60px; right: -60px; width: 200px;
    height: 200px; background: linear-gradient(135deg, var(--purple), var(--pink));
    transform: rotate(45deg); opacity: 0.1; }
  .topbar { display: flex; align-items: center; justify-content: space-between;
    padding: 12px 28px; border-bottom: 1px solid rgba(123,79,214,0.15);
    background: rgba(123,79,214,0.04); }
  .topbar-left { display: flex; align-items: center; gap: 12px; }
  .pulse { width: 8px; height: 8px; border-radius: 50%; background: var(--pink);
    animation: pulse 2s ease-in-out infinite; }
  @keyframes pulse {
    0%, 100% { opacity: 1; box-shadow: 0 0 0 0 rgba(232,81,122,0.5); }
    50% { opacity: 0.7; box-shadow: 0 0 0 5px rgba(232,81,122,0); }
  }
  .topbar-label { font-size: 9px; letter-spacing: 0.2em; text-transform: uppercase;
    color: var(--pink); font-weight: 500; }
  .topbar-date { font-size: 9px; letter-spacing: 0.1em; color: var(--text-muted); }
  .ticker-wrap { overflow: hidden; border-bottom: 1px solid var(--wire);
    background: var(--mid); padding: 7px 0; }
  .ticker-inner { display: flex; gap: 0; width: max-content; animation: ticker 60s linear infinite; white-space: nowrap; }
  @keyframes ticker { 0% { transform: translateX(0); } 100% { transform: translateX(-50%); } }
  .tick-item { display: inline-flex; align-items: center; gap: 6px; padding: 0 24px;
    font-size: 9.5px; letter-spacing: 0.08em; border-right: 1px solid var(--wire); }
  .tick-sym { color: var(--tangerine); font-weight: 500; }
  .tick-val { color: var(--cream); }
  .tick-chg { font-size: 8.5px; color: var(--text-muted); }
  .up { color: #4CAF50; } .down { color: var(--red); }
  .hero { padding: 44px 40px 36px; position: relative; border-bottom: 1px solid var(--wire); }
  .issue-line { display: flex; align-items: center; gap: 16px; margin-bottom: 20px; }
  .issue-num { font-size: 9px; letter-spacing: 0.25em; text-transform: uppercase; color: var(--text-muted); }
  .issue-rule { flex: 1; height: 1px; background: linear-gradient(to right, var(--wire), transparent); }
  .masthead { font-family: "Playfair Display", serif; font-weight: 900;
    font-size: clamp(48px, 8vw, 80px); line-height: 0.9; letter-spacing: -0.02em;
    color: var(--cream); margin-bottom: 6px; }
  .masthead .red-accent { color: var(--red); font-style: italic; }
  .site-nav { display: flex; flex-wrap: wrap; align-items: center; gap: 14px; margin-top: 14px;
              font-family: "IBM Plex Mono", monospace; font-size: 9px; letter-spacing: 0.22em;
              text-transform: uppercase; }
  .site-nav a { color: var(--text-muted); text-decoration: none; border-bottom: 1px solid transparent;
                padding-bottom: 2px; transition: color .15s, border-color .15s; }
  .site-nav a:hover { color: var(--cream); border-bottom-color: var(--gold); }
  .site-nav .site-nav-cta { color: var(--cream); border: 1px solid var(--red);
                            padding: 4px 10px; border-radius: 2px; }
  .site-nav .site-nav-cta:hover { background: var(--red); color: #fff; border-bottom-color: var(--red); }
  .sub-masthead { font-family: "IBM Plex Mono", monospace; font-size: 9px; letter-spacing: 0.3em;
    text-transform: uppercase; color: var(--tangerine); margin-bottom: 28px; }
  .headline-block { max-width: 620px; }
  .headline { font-family: "DM Serif Display", serif; font-size: clamp(18px, 3.2vw, 26px);
    line-height: 1.3; color: var(--cream); margin-bottom: 14px; font-style: italic; }
  .deck { font-size: 10.5px; line-height: 1.7; color: var(--text-muted);
    letter-spacing: 0.03em; max-width: 540px; }
  .corner-deco { position: absolute; top: 44px; right: 40px; text-align: right; }
  .corner-deco .vol-label { font-size: 8px; letter-spacing: 0.2em; color: var(--text-muted);
    text-transform: uppercase; }
  .corner-deco .vol-num { font-family: "Playfair Display", serif; font-size: 52px;
    font-weight: 900; color: rgba(123,79,214,0.15); line-height: 1; letter-spacing: -0.04em; }
  .grid-section { display: grid; grid-template-columns: 1fr 1fr 1fr;
    border-bottom: 1px solid var(--wire); }
  .grid-col { padding: 22px 24px; border-right: 1px solid var(--wire); position: relative; }
  .grid-col:last-child { border-right: none; }
  .col-tag { font-size: 7.5px; letter-spacing: 0.25em; text-transform: uppercase;
    color: var(--pink); margin-bottom: 10px; font-weight: 500; }
  .col-title { font-family: "Playfair Display", serif; font-size: 15px; font-weight: 700;
    line-height: 1.25; margin-bottom: 10px; color: var(--cream); }
  .col-body { font-size: 9.5px; line-height: 1.75; color: var(--text-muted); }
  .sparkline { margin-top: 14px; height: 32px; display: flex; align-items: flex-end; gap: 2px; }
  .bar { flex: 1; background: var(--wire); border-radius: 1px; }
  .bar.hi { background: rgba(244,123,58,0.55); }
  .bar.lo { background: rgba(193,18,31,0.5); }
  .bar.mid-hi { background: rgba(232,81,122,0.45); }
  .metrics-strip { display: grid; grid-template-columns: repeat(5, 1fr);
    border-bottom: 1px solid var(--wire); }
  .metric { padding: 16px 20px; border-right: 1px solid var(--wire); position: relative; }
  .metric:last-child { border-right: none; }
  .metric-label { font-size: 7.5px; letter-spacing: 0.2em; text-transform: uppercase;
    color: var(--text-muted); margin-bottom: 5px; }
  .metric-val { font-family: "Playfair Display", serif; font-size: 20px; font-weight: 700;
    color: var(--cream); line-height: 1; margin-bottom: 3px; }
  .metric-delta { font-size: 9px; letter-spacing: 0.05em; }
  .metric-delta.up { color: #4CAF50; }
  .metric-delta.dn { color: var(--red); }
  .metric-delta.neutral { color: var(--tangerine); }
  .thought-block { padding: 26px 40px; border-bottom: 1px solid var(--wire);
    display: grid; grid-template-columns: 3px 1fr; gap: 22px; align-items: start; }
  .thought-rule { background: linear-gradient(to bottom, var(--purple), var(--pink), transparent);
    height: 100%; min-height: 60px; }
  .thought-label { font-size: 8px; letter-spacing: 0.25em; text-transform: uppercase;
    color: var(--purple); margin-bottom: 8px; font-weight: 500; }
  .thought-q { font-family: "DM Serif Display", serif; font-size: 18px; font-style: italic;
    line-height: 1.4; color: var(--cream); margin-bottom: 10px; }
  .thought-body { font-size: 9.5px; line-height: 1.75; color: var(--text-muted); }
  .links-section { padding: 22px 28px; border-bottom: 1px solid var(--wire); }
  .links-header { font-size: 8px; letter-spacing: 0.25em; text-transform: uppercase;
    color: var(--purple); margin-bottom: 14px; font-weight: 500; }
  .links-table { border-collapse: collapse; width: 100%; font-size: 9px; }
  .links-table th { color: rgba(245,240,232,0.3); text-align: left; padding: 5px 10px;
    border-bottom: 1px solid var(--wire); letter-spacing: 0.1em; font-weight: 400; }
  .links-table td { padding: 6px 10px; border-bottom: 1px solid rgba(255,255,255,0.03);
    vertical-align: top; }
  .ts { color: var(--text-muted); white-space: nowrap; width: 120px; }
  .author { color: var(--tangerine); white-space: nowrap; width: 140px; }
  .links-table a { color: var(--pink); text-decoration: none; word-break: break-all; }
  .links-table a:hover { text-decoration: underline; color: var(--cream); }
  .feed-num { color: var(--text-muted); width: 28px; text-align: right; padding-right: 14px; font-size: 8px; letter-spacing: 0.05em; }
  .feed-link { color: var(--purple) !important; text-decoration: none !important; border-bottom: 1px solid rgba(123,79,214,0.4); }
  .feed-link:hover { color: var(--cream) !important; }
  tr:target { background: rgba(123,79,214,0.08); outline: 1px solid rgba(123,79,214,0.3); }
  .embeds-section { padding: 22px 28px; border-bottom: 1px solid var(--wire); }
  /* ---- SIGINT signal cards (tactical trade-reference look) ---- */
  .tweet-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(264px, 1fr));
    gap: 14px; align-items: stretch; }
  .tweet-embed { min-width: 0; display: flex; }
  .tweet-embed:target .tw-card { outline: 1px solid rgba(184,151,90,0.55); outline-offset: 2px; }
  .tw-card { position: relative; display: flex; flex-direction: column; width: 100%;
    background: linear-gradient(180deg, rgba(255,255,255,0.035), rgba(255,255,255,0.012));
    border: 1px solid var(--wire); border-left: 2px solid var(--tangerine);
    padding: 12px 14px; font-size: 10px; line-height: 1.65;
    color: rgba(245,240,232,0.78); transition: border-color .15s, transform .15s; }
  .tw-card::before, .tw-card::after { content: ""; position: absolute; width: 7px; height: 7px;
    border-color: rgba(244,123,58,0.5); pointer-events: none; }
  .tw-card::before { top: 4px; right: 4px; border-top: 1px solid; border-right: 1px solid; }
  .tw-card::after  { bottom: 4px; left: 4px; border-bottom: 1px solid; border-left: 1px solid; }
  .tw-card:hover { border-left-color: var(--cream); transform: translateY(-1px); }
  .tw-card-cited { border-left: 2px solid var(--gold);
    background: linear-gradient(180deg, rgba(184,151,90,0.10), rgba(184,151,90,0.02));
    box-shadow: inset 0 0 0 1px rgba(184,151,90,0.15); }
  .tw-card-cited::before, .tw-card-cited::after { border-color: rgba(184,151,90,0.7); }
  .tw-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline;
    gap: 8px; margin-bottom: 7px; }
  .tw-handle { color: var(--tangerine); font-weight: 500; letter-spacing: 0.05em; }
  .tw-meta { display: inline-flex; align-items: center; gap: 7px; white-space: nowrap; }
  .tw-cited { font-size: 7px; letter-spacing: 0.18em; color: var(--gold); font-weight: 600;
    border: 1px solid rgba(184,151,90,0.45); padding: 1px 5px; background: rgba(184,151,90,0.08); }
  .tw-ts { color: var(--text-muted); font-size: 8px; letter-spacing: 0.04em; }
  .tw-body { color: rgba(245,240,232,0.82); flex: 1; overflow-wrap: anywhere; }
  .tw-link { display: inline-block; margin-top: 10px; font-size: 8px; letter-spacing: 0.16em;
    text-transform: uppercase; color: var(--pink); text-decoration: none;
    border-top: 1px solid var(--wire); padding-top: 7px; }
  .tw-link:hover { color: var(--cream); }
  .footer { display: flex; align-items: center; justify-content: space-between;
    padding: 14px 28px; background: rgba(193,18,31,0.04); }
  .footer-left { font-size: 8.5px; color: var(--text-muted); letter-spacing: 0.1em; }
  .footer-left span { color: var(--pink); }
  .footer-right { display: flex; align-items: center; gap: 18px; }
  .footer-tag { font-size: 8px; letter-spacing: 0.18em; text-transform: uppercase;
    color: var(--text-muted); padding: 4px 10px; border: 1px solid var(--wire); }
  .footer-tag.active { border-color: rgba(123,79,214,0.5); color: var(--purple); }
  .scanline { position: absolute; inset: 0;
    background: repeating-linear-gradient(0deg, transparent, transparent 2px,
      rgba(0,0,0,0.03) 2px, rgba(0,0,0,0.03) 4px); pointer-events: none; }
  .bear-label { font-size: 7.5px; letter-spacing: 0.2em; text-transform: uppercase;
    color: var(--pink); margin-top: 14px; margin-bottom: 5px; font-weight: 500; }
  .bear-body { font-size: 9px; line-height: 1.7; color: rgba(245,240,232,0.38); }
  .conviction-tag { margin-top: 7px; font-size: 8.5px; letter-spacing: 0.08em;
    color: var(--tangerine); font-weight: 500; }
  .thought-bear-label { font-size: 7.5px; letter-spacing: 0.2em; text-transform: uppercase;
    color: var(--pink); margin-top: 16px; margin-bottom: 6px; font-weight: 500; }
  .thought-bear { font-size: 9.5px; line-height: 1.75; color: var(--text-muted); }
  .thought-conviction { margin-top: 8px; font-size: 9px; letter-spacing: 0.08em;
    color: var(--tangerine); font-weight: 500; }
  .synopsis-section { padding: 28px 40px; border-bottom: 1px solid var(--wire);
    background: rgba(123,79,214,0.03); }
  .synopsis-label { font-size: 8px; letter-spacing: 0.25em; text-transform: uppercase;
    color: var(--purple); margin-bottom: 6px; font-weight: 500; }
  .synopsis-byline { font-size: 8px; color: var(--text-muted); letter-spacing: 0.08em;
    margin-bottom: 18px; padding-bottom: 12px; border-bottom: 1px solid var(--wire); }
  .synopsis-body { column-count: 2; column-gap: 36px; }
  .synopsis-para { font-size: 10px; line-height: 1.8; color: var(--cream);
    margin-bottom: 14px; letter-spacing: 0.02em; text-align: justify; }
  .synopsis-para:first-child::first-letter { font-family: "Playfair Display", serif;
    font-size: 2.8em; font-weight: 900; float: left; line-height: 0.8;
    margin: 4px 8px 0 0; color: var(--purple); }
  @media (max-width: 600px) { .synopsis-body { column-count: 1; } }
  .trading-section { padding: 22px 28px; border-bottom: 1px solid var(--wire); }
  .trading-label { font-size: 8px; letter-spacing: 0.25em; text-transform: uppercase;
    color: var(--tangerine); margin-bottom: 14px; font-weight: 500; }
  .trading-grid { display: flex; gap: 14px; flex-wrap: wrap; }
  .tc-card { flex: 1; min-width: 180px; background: rgba(255,255,255,0.03);
    border: 1px solid var(--wire); padding: 14px 16px; }
  .tc-header { display: flex; align-items: center; justify-content: space-between;
    margin-bottom: 8px; }
  .tc-sym { font-family: "Playfair Display", serif; font-size: 18px; font-weight: 700;
    color: var(--cream); }
  .tc-rec { font-size: 8px; letter-spacing: 0.2em; font-weight: 600;
    padding: 3px 8px; border: 1px solid; }
  .rec-in  { color: #4CAF50; border-color: rgba(76,175,80,0.4); background: rgba(76,175,80,0.07); }
  .rec-out { color: var(--red); border-color: rgba(193,18,31,0.4); background: rgba(193,18,31,0.07); }
  .rec-neutral { color: var(--tangerine); border-color: rgba(244,123,58,0.4); background: rgba(244,123,58,0.07); }
  .tc-price { font-size: 15px; font-weight: 500; color: var(--cream);
    margin-bottom: 12px; display: flex; align-items: center; gap: 8px; }
  .tc-trend { font-size: 9px; letter-spacing: 0.05em; }
  .tc-row { display: flex; justify-content: space-between; align-items: baseline;
    padding: 3px 0; border-bottom: 1px solid rgba(255,255,255,0.03); }
  .tc-lbl { font-size: 8px; letter-spacing: 0.1em; color: var(--text-muted); }
  .tc-val { font-size: 8.5px; color: var(--cream); text-align: right; }
  .tc-badge { font-size: 7px; letter-spacing: 0.12em; color: var(--tangerine);
    border: 1px solid rgba(244,123,58,0.35); padding: 1px 4px; margin-left: 4px; }
  .tc-ts { font-size: 7px; color: var(--text-muted); margin-top: 8px;
    letter-spacing: 0.05em; text-align: right; }
  .regime-panel { padding: 22px 28px; border-bottom: 1px solid var(--wire);
    background: rgba(0,229,160,0.015); }
  .regime-panel-label { font-size: 8px; letter-spacing: 0.25em; text-transform: uppercase;
    color: #00e5a0; margin-bottom: 12px; font-weight: 500; }
  .regime-badge-row { display: flex; align-items: center; gap: 14px; margin-bottom: 14px;
    flex-wrap: wrap; }
  .regime-badge { font-family: "IBM Plex Mono", monospace; font-size: 13px; font-weight: 700;
    letter-spacing: 0.2em; padding: 5px 14px; border: 1px solid; }
  .regime-desc { font-size: 9px; color: var(--text-muted); letter-spacing: 0.08em; }
  .regime-warn { font-size: 8px; color: #ff9a3c; letter-spacing: 0.1em;
    border: 1px solid rgba(255,154,60,0.4); padding: 3px 8px; background: rgba(255,154,60,0.07); }
  .regime-metrics { display: flex; gap: 0; border: 1px solid var(--wire); }
  .rm { flex: 1; padding: 10px 14px; border-right: 1px solid var(--wire); }
  .rm:last-child { border-right: none; }
  .rm-lbl { font-size: 7.5px; letter-spacing: 0.2em; text-transform: uppercase;
    color: var(--text-muted); margin-bottom: 5px; }
  .rm-val { font-family: "Playfair Display", serif; font-size: 18px; font-weight: 700;
    color: var(--cream); line-height: 1; margin-bottom: 3px; }
  .rm-sub { font-size: 7.5px; color: var(--text-muted); letter-spacing: 0.05em; }
  /* ---- Tactical framing: reticle corners + classification banner ---- */
  .reticle { position: absolute; width: 16px; height: 16px; z-index: 3; pointer-events: none;
    border-color: rgba(244,123,58,0.55); }
  .reticle.tl { top: 6px; left: 6px; border-top: 1px solid; border-left: 1px solid; }
  .reticle.tr { top: 6px; right: 6px; border-top: 1px solid; border-right: 1px solid; }
  .reticle.bl { bottom: 6px; left: 6px; border-bottom: 1px solid; border-left: 1px solid; }
  .reticle.br { bottom: 6px; right: 6px; border-bottom: 1px solid; border-right: 1px solid; }
  .classbar { display: flex; align-items: center; justify-content: space-between;
    padding: 4px 28px; background: repeating-linear-gradient(45deg,
      rgba(193,18,31,0.12) 0 10px, rgba(193,18,31,0.04) 10px 20px);
    border-bottom: 1px solid rgba(193,18,31,0.25);
    font-size: 7.5px; letter-spacing: 0.28em; text-transform: uppercase; color: var(--gold); }
  .classbar .cb-mid { color: rgba(245,240,232,0.55); letter-spacing: 0.2em; }
  @media (max-width: 600px) { .classbar .cb-mid { display: none; } }
  .posture-pill { font-size: 7.5px; letter-spacing: 0.18em; font-weight: 600;
    padding: 2px 8px; border: 1px solid; margin-left: 6px; }
  #dataAge { color: var(--tangerine); }
  /* ---- collapsible sections (native <details>) ---- */
  details.sec { padding: 0; border-bottom: 1px solid var(--wire); }
  details.sec > summary { list-style: none; cursor: pointer; display: flex;
    align-items: center; justify-content: space-between; gap: 12px; padding: 18px 28px 0; }
  details.sec > summary::-webkit-details-marker { display: none; }
  .sec-summary .links-header { margin-bottom: 0; }
  .sec-chevron { color: var(--text-muted); font-size: 10px; transition: transform .2s; }
  details.sec[open] > summary .sec-chevron { transform: rotate(180deg); }
  details.sec > .tweet-grid, details.sec > .cmdbar { margin: 14px 28px 22px; }
  details.sec > table.links-table { margin: 8px 28px 20px; width: calc(100% - 56px); }
  /* ---- command bar (signal filter HUD) ---- */
  .cmdbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
    padding: 10px 12px; border: 1px solid var(--wire); background: rgba(255,255,255,0.02); }
  .cmd-input { flex: 1; min-width: 150px; background: rgba(0,0,0,0.3); border: 1px solid var(--wire);
    color: var(--cream); font-family: "IBM Plex Mono", monospace; font-size: 9px;
    letter-spacing: 0.1em; padding: 6px 9px; }
  .cmd-input::placeholder { color: var(--text-muted); letter-spacing: 0.18em; }
  .cmd-input:focus { outline: none; border-color: rgba(244,123,58,0.6); }
  .cmd-btn, .cmd-select { background: rgba(0,0,0,0.3); border: 1px solid var(--wire);
    color: var(--text-muted); font-family: "IBM Plex Mono", monospace; font-size: 8px;
    letter-spacing: 0.16em; text-transform: uppercase; padding: 6px 10px; cursor: pointer; }
  .cmd-btn:hover, .cmd-select:hover { color: var(--cream); border-color: rgba(244,123,58,0.5); }
  .cmd-btn.on { color: var(--gold); border-color: rgba(184,151,90,0.6); background: rgba(184,151,90,0.1); }
  .cmd-count { font-size: 8px; letter-spacing: 0.12em; color: var(--text-muted); margin-left: auto; }
  .cmd-link { text-decoration: none; }
  .seen-tag { font-size: 9px; letter-spacing: 0.14em; text-transform: uppercase;
    color: #a78bfa; margin: 2px 0 6px; }
</style>
</head>
<body>
<div class="card">
  <div class="scanline"></div>
  <div class="reticle tl"></div><div class="reticle tr"></div>
  <div class="reticle bl"></div><div class="reticle br"></div>

  <div class="topbar">
    <div class="topbar-left">
      <div class="pulse"></div>
      <span class="topbar-label">RedHood Reads &middot; %%EDITION%%</span>
      %%POSTURE%%
    </div>
    <span class="topbar-date">%%TOPBAR_DATE%% &middot; <span id="dataAge" data-runts="%%RUN_ISO%%">live</span></span>
  </div>

  <div class="classbar">
    <span>// SIGNAL INTELLIGENCE</span>
    <span class="cb-mid">TRADE REFERENCE &middot; HANDLE WITH DISCRETION</span>
    <span>NOT FINANCIAL ADVICE //</span>
  </div>

  <div class="ticker-wrap"><div class="ticker-inner">
    %%TICKER_HTML%%
  </div></div>

  <div class="hero">
    <div class="issue-line">
      <span class="issue-num">%%ISSUE_NUM%%</span>
      <div class="issue-rule"></div>
    </div>
    <div class="masthead">Red<span class="red-accent">Hood</span><br>Reads</div>
    <div class="sub-masthead">Markets &middot; Macro &middot; Intelligence</div>
    <div class="site-nav">
      <a class="site-nav-cta" href="terminal.html">&#9632; OPEN THE TERMINAL</a>
      <a href="timeline.html">TIMELINE</a>
      <a href="cards.html">SIGNAL HISTORY</a>
    </div>
    <div class="headline-block">
      <div class="headline">%%HEADLINE%%</div>
      <div class="deck">%%DECK%%</div>
    </div>
    <div class="corner-deco">
      <div class="vol-label">Day</div>
      <div class="vol-num">%%VOL_NUM%%</div>
    </div>
  </div>

  <div class="metrics-strip">%%METRICS%%</div>

  %%TERMINAL_EMBED%%

  <details class="embeds-section sec" open>
    <summary class="sec-summary">
      <span class="links-header">SIGINT &mdash; Signal Cards &middot; %%EMBED_COUNT%% of %%FEED_COUNT%% &middot; %%CITED_COUNT%% narrative-cited + top 55 &middot; %%RUN_TIME%%</span>
      <span class="sec-chevron">&#9662;</span>
    </summary>
    <div class="cmdbar">
      <input id="cardSearch" class="cmd-input" type="text" placeholder="SEARCH SIGNALS / HANDLES…" autocomplete="off">
      <button id="citedToggle" class="cmd-btn" type="button">&#9670; CITED ONLY</button>
      <select id="acctFilter" class="cmd-select" aria-label="Filter by account"><option value="">ALL ACCOUNTS</option></select>
      <select id="sortSel" class="cmd-select" aria-label="Sort cards">
        <option value="recent">SORT &middot; RECENT</option>
        <option value="handle">SORT &middot; HANDLE</option>
      </select>
      <span id="cardCount" class="cmd-count"></span>
      <a class="cmd-btn cmd-link" href="cards.html">HISTORY &rarr;</a>
    </div>
    <div class="tweet-grid" id="tweetGrid">%%EMBEDS%%</div>
  </details>

  %%SYNOPSIS%%

  <div class="grid-section">%%GRID%%</div>

  <div class="thought-block">
    <div class="thought-rule"></div>
    <div>
      <div class="thought-label">Top Trade Hypothesis</div>
      <div class="thought-q">%%THOUGHT_Q%%</div>
      <div class="thought-body">%%THOUGHT_BODY%%</div>
      <div class="thought-bear-label">Bear Case</div>
      <div class="thought-bear">%%THOUGHT_BEAR%%</div>
      <div class="thought-conviction">%%THOUGHT_CONVICTION%%</div>
    </div>
  </div>

  %%TRADING%%

  %%REGIME_PANEL%%

  %%LINKS_SECTION%%

  <div class="footer">
    <div class="footer-left"><span>@redhoodcapital</span> &nbsp;&middot;&nbsp; Not financial advice</div>
    <div class="footer-right">
      <span class="footer-tag active">AI</span>
      <span class="footer-tag">MACRO</span>
      <span class="footer-tag">CRYPTO</span>
      <span class="footer-tag">SIGNALS</span>
    </div>
  </div>
</div>
<script>
(function(){
  "use strict";
  var grid = document.getElementById('tweetGrid');
  if (grid) {
    var cards   = Array.prototype.slice.call(grid.querySelectorAll('.tweet-embed'));
    var search  = document.getElementById('cardSearch');
    var cited   = document.getElementById('citedToggle');
    var acct    = document.getElementById('acctFilter');
    var sortSel = document.getElementById('sortSel');
    var count   = document.getElementById('cardCount');
    var citedOnly = false;

    // Populate the account dropdown from the cards present.
    var seen = {};
    cards.forEach(function(c){ var h = c.getAttribute('data-handle'); if (h) seen[h] = 1; });
    Object.keys(seen).sort().forEach(function(h){
      var o = document.createElement('option'); o.value = h; o.textContent = '@' + h; acct.appendChild(o);
    });

    function apply(){
      var q = (search.value || '').toLowerCase().trim();
      var a = acct.value;
      var shown = 0;
      cards.forEach(function(c){
        var ok = true;
        if (q && c.getAttribute('data-search').indexOf(q) < 0) ok = false;
        if (a && c.getAttribute('data-handle') !== a) ok = false;
        if (citedOnly && c.getAttribute('data-cited') !== '1') ok = false;
        c.style.display = ok ? '' : 'none';
        if (ok) shown++;
      });
      count.textContent = shown + ' / ' + cards.length + ' shown';
    }
    function sortCards(){
      var mode = sortSel.value;
      cards.slice().sort(function(x, y){
        if (mode === 'handle') return x.getAttribute('data-handle').localeCompare(y.getAttribute('data-handle'));
        return y.getAttribute('data-ts').localeCompare(x.getAttribute('data-ts'));
      }).forEach(function(c){ grid.appendChild(c); });
    }

    search.addEventListener('input', apply);
    acct.addEventListener('change', apply);
    cited.addEventListener('click', function(){
      citedOnly = !citedOnly; cited.classList.toggle('on', citedOnly); apply();
    });
    sortSel.addEventListener('change', function(){ sortCards(); apply(); });
    apply();
  }

  // Live data-age readout: "T+Xh Ym" since the run timestamp.
  var age = document.getElementById('dataAge');
  if (age) {
    var t0 = new Date(age.getAttribute('data-runts')).getTime();
    var tick = function(){
      if (!t0 || isNaN(t0)) { age.textContent = 'live'; return; }
      var s = Math.max(0, Math.floor((Date.now() - t0) / 1000));
      var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
      age.textContent = 'T+' + (h ? h + 'h ' : '') + m + 'm';
    };
    tick(); setInterval(tick, 30000);
  }
})();
</script>
</body>
</html>'''

    def _persist_to_db(self, hours_back: float, all_feeds: list, narratives: list,
                        json_path: str, html_path: str, regime_state=None) -> int:
        """Persist run results into SQLite (runs, feeds, narratives, narrative_feeds, regime_history)."""
        conn = sqlite3.connect(DB_PATH)
        try:
            cursor = conn.execute(
                """INSERT INTO runs (run_at, hours_back, feeds_collected, narratives_extracted, json_path, html_path)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (datetime.now(timezone.utc).replace(tzinfo=None).isoformat(), hours_back,
                 len(all_feeds), len(narratives), json_path, html_path)
            )
            run_id = cursor.lastrowid
            conn.commit()

            # feeds.id is the PRIMARY KEY: a post already stored by an earlier,
            # overlapping run is skipped here and keeps its original run_id.
            new_feeds = 0
            for feed in all_feeds:
                new_feeds += conn.execute(
                    """INSERT OR IGNORE INTO feeds
                       (id, run_id, source, author, content, published_at, url)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (feed.id, run_id, feed.source, feed.author, feed.content,
                     feed.timestamp.isoformat(), feed.url)
                ).rowcount

            ticker_rows_total = 0
            now_iso = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
            for narrative in narratives:
                catalysts_json = json.dumps(narrative.catalysts)
                cat_count = _catalyst_count(catalysts_json)
                conv_size = _conviction_size(narrative.conviction_adjustment)
                ent_band  = _entropy_band(narrative.entropy_risk)

                conn.execute(
                    """INSERT OR IGNORE INTO narratives
                       (id, run_id, title, entropy_risk, hypothesis, rationale, catalysts, created_at,
                        bear_case, disconfirming_signals, conviction_adjustment,
                        catalyst_count, conviction_size, entropy_band, prior_mentions, continuation_of)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (narrative.id, run_id, narrative.title, narrative.entropy_risk,
                     narrative.hypothesis, narrative.rationale,
                     catalysts_json, narrative.date.isoformat(),
                     narrative.bear_case, json.dumps(narrative.disconfirming_signals),
                     narrative.conviction_adjustment,
                     cat_count, conv_size, ent_band,
                     int(getattr(narrative, 'prior_mentions', 0) or 0),
                     getattr(narrative, 'continuation_of', None))
                )
                for feed_id in narrative.supporting_feeds:
                    conn.execute(
                        "INSERT OR IGNORE INTO narrative_feeds (narrative_id, feed_id) VALUES (?, ?)",
                        (narrative.id, feed_id)
                    )

                # --- Ticker bridge + dim_ticker auto-seed (audit gaps G1, G2) ---
                ticker_rows = extract_tickers(narrative.hypothesis or "")
                for row in ticker_rows:
                    conn.execute(
                        """INSERT OR IGNORE INTO tickers (ticker, first_seen_at)
                           VALUES (?, ?)""",
                        (row["ticker"], now_iso)
                    )
                    conn.execute(
                        """INSERT OR IGNORE INTO narrative_tickers
                               (narrative_id, ticker, side, extracted_pattern)
                           VALUES (?, ?, ?, ?)""",
                        (narrative.id, row["ticker"], row["side"], row["pattern"])
                    )
                ticker_rows_total += len(ticker_rows)

            # --- Regime history (crisis status is now persisted per run) ---
            if regime_state is not None:
                conn.execute(
                    """INSERT INTO regime_history
                       (run_id, computed_at, symbol, as_of_date, label, temperature, entropy, eta,
                        entropy_eq, eta_eq, entropy_hi, kl_divergence, kl_threshold, heat, heat_budget,
                        signal_multiplier, warning, detector_version)
                       VALUES (?, ?, 'SPY', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (run_id, now_iso, getattr(regime_state, 'as_of', '') or None,
                     regime_state.label.value, regime_state.temperature, regime_state.entropy,
                     getattr(regime_state, 'eta', None), getattr(regime_state, 'entropy_eq', None),
                     getattr(regime_state, 'eta_eq', None), getattr(regime_state, 'entropy_hi', None),
                     regime_state.kl_divergence, getattr(regime_state, 'kl_threshold', None),
                     getattr(regime_state, 'heat', None), regime_state.heat_budget,
                     regime_state.signal_multiplier, int(bool(regime_state.warning)),
                     getattr(regime_state, 'detector_version', 'v1'))
                )

            conn.commit()
            print(f"🗄️  DB: run #{run_id} saved — {len(all_feeds)} feeds "
                  f"({new_feeds} new, {len(all_feeds) - new_feeds} already stored), "
                  f"{len(narratives)} narratives, {ticker_rows_total} ticker mentions"
                  + (f", regime {regime_state.label.value}" if regime_state is not None else ""))
            return run_id
        except Exception as e:
            conn.rollback()
            print(f"⚠️  DB persist error: {e}")
            return None
        finally:
            conn.close()

    def _print_summary(self, narratives: list[Narrative], trading_data: list = None):
        """Print formatted summary of narratives and trading signals"""

        if trading_data:
            print("\n" + "=" * 60)
            print("📊 POSITIONAL SIGNALS")
            print("=" * 60)
            for s in trading_data:
                sym  = s.get('Symbol', '—')
                price = s.get('Price', 0)
                rec  = str(s.get('Recommendation', 'NEUTRAL')).upper()
                ent_sig = str(s.get('EntropySignal', 'NEUTRAL')).upper()
                prc_sig = str(s.get('PriceSignal', 'NEUTRAL')).upper()
                trend = s.get('Trend', '—')
                rsi  = s.get('RSI', 0)
                mom  = s.get('Momentum', 0) or 0
                pos  = s.get('PositionSize', 0) or 0
                ma20 = s.get('MA20', 0) or 0
                ma50 = s.get('MA50', 0) or 0
                entr = s.get('EntropyStatus', '—')
                ts   = s.get('Timestamp', '—')
                rec_icon = '🟢 IN' if rec == 'IN' else '🔴 OUT' if rec == 'OUT' else '🟡 NEUTRAL'
                trend_icon = '↑' if trend == 'UP' else '↓'
                price_fmt = f"${price:,.0f}" if price > 1000 else f"${price:,.2f}"
                print(f"\n  {sym}  {price_fmt}  |  {rec_icon}  |  Trend {trend_icon}  |  RSI {rsi:.1f}  |  Mom {mom:+.2f}%")
                print(f"  Entropy signal: {ent_sig}  |  Price signal: {prc_sig}")
                print(f"  MA20 {ma20:,.2f}  MA50 {ma50:,.2f}  |  Entropy {entr}  |  Position ${pos:,.0f}  |  As of {ts}")
            print()

        print("\n" + "=" * 60)
        print("📋 DAILY BRIEF - TOP NARRATIVES")
        print("=" * 60 + "\n")

        for i, narrative in enumerate(narratives, 1):
            entropy_level = "🟢 LOW" if narrative.entropy_risk <= 3 else \
                           "🟡 MEDIUM" if narrative.entropy_risk <= 7 else "🔴 HIGH"

            print(f"[{i}] {narrative.title}")
            print(f"    Entropy Risk: {entropy_level} ({narrative.entropy_risk}/10)")
            print(f"    💡 Hypothesis: {narrative.hypothesis}")
            print(f"    📝 Rationale: {narrative.rationale}")
            print(f"    📅 Catalysts: {', '.join(narrative.catalysts)}")
            if narrative.bear_case:
                print(f"    🐻 Bear Case: {narrative.bear_case}")
            if narrative.conviction_adjustment:
                print(f"    📊 Conviction: {narrative.conviction_adjustment}")
            print()


# ============================================================================
# CLI INTERFACE
# ============================================================================

def main():
    """Command-line interface for the aggregator"""

    import argparse

    parser = argparse.ArgumentParser(
        description='RedHood Systems - AI-Powered Market Intelligence'
    )
    parser.add_argument(
        '--hours',
        type=float,
        default=round(10/60, 4),
        help='Hours of history to fetch, accepts decimals e.g. 0.1667 for 10 minutes (default: 0.1667)'
    )
    parser.add_argument(
        '--api-key',
        type=str,
        help='Anthropic API key (or set ANTHROPIC_API_KEY env var)'
    )
    parser.add_argument(
        '--trading-json',
        type=str,
        default=None,
        help='Path to latest_trading.json produced by run.ps1'
    )
    parser.add_argument(
        '--edition',
        type=str,
        default=None,
        help=f'Masthead edition label in the report topbar (default: {RedHoodAggregator.DEFAULT_EDITION})'
    )

    args = parser.parse_args()

    # Auto-detect latest_trading.json if --trading-json not provided
    if not args.trading_json:
        default_trading = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       'data', 'latest_trading.json')
        if os.path.exists(default_trading):
            args.trading_json = default_trading

    # Override API key if provided
    if args.api_key:
        os.environ['ANTHROPIC_API_KEY'] = args.api_key

    # Check for required API key
    if not os.getenv('ANTHROPIC_API_KEY'):
        print("❌ Error: ANTHROPIC_API_KEY not set")
        print("\nPlease set your API key:")
        print("  export ANTHROPIC_API_KEY='your-key-here'")
        print("  python redhood_aggregator.py --api-key your-key-here")
        return

    # Run aggregator
    aggregator = RedHoodAggregator(edition=args.edition)
    results = aggregator.run(hours_back=args.hours, trading_json=args.trading_json)

    print("\n✅ Pipeline complete!")
    print(f"   Feeds processed: {len(results['feeds'])}")
    print(f"   Narratives extracted: {len(results['narratives'])}")


if __name__ == '__main__':
    main()
