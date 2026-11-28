import asyncio
import logging
import math
import os
import io
import json
import platform
import re
import socket
import textwrap
import threading
import time as time_module
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import partial
from html import escape as html_escape, unescape
from zoneinfo import ZoneInfo
from urllib.parse import urljoin, urlparse
import xml.etree.ElementTree as ET

import anthropic
import requests
from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import RetryAfter
from telegram.ext import ApplicationBuilder, CallbackQueryHandler, CommandHandler, ContextTypes

try:  # Chrome TLS/HTTP2 fingerprint; optional, see browser_request()
    from curl_cffi import requests as browser_requests
except ImportError:
    browser_requests = None

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("bot")

CNN_API_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
CRYPTO_API_URL = "https://api.alternative.me/fng/?limit=8"
YAHOO_QUOTE_URL = "https://query2.finance.yahoo.com/v7/finance/quote"
YAHOO_SPARK_URL = "https://query1.finance.yahoo.com/v7/finance/spark"
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
YAHOO_CHART_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
# Futures sources besides Yahoo/Stooq. CNBC answers {"code", "symbol"} only for
# symbols it does not know (@ES.1/@ES/ES.1 did that in v5.8.0); @SP.1 is the
# S&P 500 futures symbol on CNBC's own pre-markets page (live since v5.9.0).
CNBC_ES_FUTURES_SYMBOLS = ("@SP.1",)
TRADINGVIEW_SCAN_URL = "https://scanner.tradingview.com/{market}/scan"
TRADINGVIEW_ES_TICKER = "CME_MINI:ES1!"
TRADINGVIEW_SCAN_MARKETS = ("futures", "global")
# E-mini S&P 500 lists quarterly contracts; ES=F / @SP.1 / ES1! all follow the
# front one. CME's roll date (volume moves to the next quarter) is the Thursday
# 8 days before expiry; expiry is the 3rd Friday of the contract month.
ES_QUARTER_CODES = {3: "H", 6: "M", 9: "U", 12: "Z"}
ES_ROLL_DAYS_BEFORE_EXPIRY = 8
CME_TZ = ZoneInfo("America/Chicago")
COINGECKO_BTC_URL = "https://api.coingecko.com/api/v3/simple/price"
COINBASE_BTC_URL = "https://api.coinbase.com/v2/prices/spot"
# Stooq /q/l/ answers 404 without the full field spec (f=...&e=csv).
STOOQ_SPX_CSV_URL = "https://stooq.com/q/l/?s=%5Espx&f=sd2t2ohlcv&h&e=csv"
STOOQ_ES_FUTURES_CSV_URL = "https://stooq.com/q/l/?s=es.f&f=sd2t2ohlcv&h&e=csv"
STOOQ_DAILY_URL = "https://stooq.com/q/d/l/"
FRED_SPX_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=SP500"
FRANKFURTER_LATEST_URL = "https://api.frankfurter.app/latest"
OPEN_ER_API_URL = "https://open.er-api.com/v6/latest/EUR"
STOOQ_EURUSD_CSV_URL = "https://stooq.com/q/l/?s=eurusd&f=sd2t2ohlcv&h&e=csv"
STOOQ_EURRUB_CSV_URL = "https://stooq.com/q/l/?s=eurrub&f=sd2t2ohlcv&h&e=csv"
WDD_RESERVOIRS_PAGE_URL = (
    "https://www.moa.gov.cy/moa/wdd/Wdd.nsf/page18_en/page18_en?opendocument"
)
# Fragmata aggregates the same WDD weekly reports and exposes them as JSON
# (open API, no auth; docs: github.com/vbougay/fragmata.info API.md). The old
# WDD Lotus Notes page stopped serving UK.xlsx after the gov.cy migration.
FRAGMATA_SUMMARY_URL = "https://fragmata.info/api/v1/summary/"
# Candidate sources for /dam debug probe: the old Lotus Notes WDD site is being
# phased out in favour of the new MOA portal and the Cyprus Dams Monitor, so
# probe all of them from production (which has open egress) to pick a new source.
DAM_DEBUG_PROBE_URLS: list[str] = [
    FRAGMATA_SUMMARY_URL,
    WDD_RESERVOIRS_PAGE_URL,
    "https://www.moi.gov.cy/moa/wdd/wdd.nsf/page18_en/page18_en?opendocument",
    "https://moa.gov.cy/sectors/water-resources/water-development-department/?lang=en",
    "https://www.gov.cy/moa-wdd/en/",
    "https://dams.wdd.moa.gov.cy/",
    "https://dams.wdd.moa.gov.cy/api/dams",
    "https://cyprus-water.appspot.com/api",
    "https://fragmata.info/",
]
OPENAI_CHAT_COMPLETIONS_URL = "https://api.openai.com/v1/chat/completions"
DEEPSEEK_CHAT_COMPLETIONS_URL = "https://api.deepseek.com/chat/completions"
ANTHROPIC_DEFAULT_MODEL = "claude-opus-5-5"
AI_PROVIDERS = ("claude", "openai", "deepseek")
NEWS_HISTORY_FILE = "news_history.json"
NEWS_HISTORY_HOURS = 72
BOT_STATE_FILE = "bot_state.json"
BOT_VERSION = "v5.11.1"
BOT_STARTED_AT = datetime.now(timezone.utc)

# Env markers the common hosting platforms inject; lets /status answer
# "where is this bot actually running?".
HOSTING_ENV_MARKERS = [
    ("RENDER_SERVICE_NAME", "Render"),
    ("RENDER", "Render"),
    ("RAILWAY_PROJECT_NAME", "Railway"),
    ("RAILWAY_ENVIRONMENT", "Railway"),
    ("DYNO", "Heroku"),
    ("FLY_APP_NAME", "Fly.io"),
    ("KOYEB_APP_NAME", "Koyeb"),
    ("PYTHONANYWHERE_DOMAIN", "PythonAnywhere"),
    ("WEBSITE_SITE_NAME", "Azure App Service"),
    ("K_SERVICE", "Google Cloud Run"),
    ("AWS_EXECUTION_ENV", "AWS"),
]


def detect_hosting() -> str:
    hits: dict[str, str] = {}
    for var, label in HOSTING_ENV_MARKERS:
        value = os.getenv(var, "").strip()
        if value and label not in hits:
            hits[label] = f"{label} ({var}={value})"
    if hits:
        return "; ".join(hits.values())
    return "no PaaS markers (plain VM/desktop?)"
REQUEST_HEADERS_CNN = {
    # CNN often blocks non-browser default clients (python-requests).
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
    "Referer": "https://edition.cnn.com/markets/fear-and-greed",
}
REQUEST_HEADERS_GENERIC = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
}
LAST_BTC_PRICE: float | None = None
LAST_SPX_PRICE: float | None = None
ALLOWED_USER_ID: int | None = None
CYPRUS_TZ = ZoneInfo("Europe/Nicosia")
SCHEDULER_STATUS = "not-initialized"
NEWS_CACHE: dict[str, object] = {}
NEWS_TARGETS: list[tuple[str, int]] = [
    ("ai", 10),
    ("agentpay", 5),
    ("finance", 8),
    ("robotics", 7),
]
NEWS_CATEGORY_LABELS = {
    "ai": "AI",
    "agentpay": "AI Payments",
    "finance": "Finance",
    "robotics": "Robotics",
}
# Feeds for agentpay are broad fintech/payments streams, so items must also
# match this topical filter to qualify as AI-agent-payments news.
AGENTPAY_KEYWORD_RE = re.compile(
    r"agentic\s+(commerce|payments?|checkout|shopping|transactions?|spending|banking)"
    r"|agent\s+payments?\s+protocol|\bAP2\b|\bx402\b|agentic\s+commerce\s+protocol|\bACP\b"
    r"|\b(ai|autonomous|shopping)\s+agents?\b.{0,60}\b(pay(s|ment|ments)?|purchas\w+|buy(s|ing)?|"
    r"checkout|commerce|transactions?|wallets?|stablecoins?|credit\s+cards?)\b"
    r"|\b(pay(ment|ments)?|commerce|checkout|wallets?|stablecoins?|banks?|banking|fintech)\b"
    r".{0,60}\b(ai|autonomous)\s+agents?\b",
    re.IGNORECASE,
)
AGENTPAY_WINDOW_HOURS = 48  # niche topic: a 24h window often yields too few items
# Categories whose candidates are scored for relevance by the AI before the
# digest is assembled. We oversample the feeds, ask the model for a 0-10
# relevance score per item, keep those >= min_score, and remember rejects in
# the history file so they are not re-scored on the next run.
NEWS_AI_FILTERS: dict[str, dict[str, object]] = {
    "finance": {
        "oversample": 3,
        "min_score": 6,
        "criteria": (
            "Relevant (7-10): financial markets (stocks, bonds, FX, commodities, "
            "crypto), central banks and monetary policy, macroeconomics (GDP, "
            "inflation, jobs, trade), public companies (earnings, M&A, guidance, "
            "major corporate moves), banking and fintech, EU/Cyprus economy. "
            "Irrelevant (0-3): lifestyle, dating, careers advice, personal "
            "finance tips, housing/consumer human-interest stories, celebrity, "
            "sports business, local UK consumer affairs, opinion columns "
            "without market impact."
        ),
    },
}
MAX_TELEGRAM_MESSAGE_LEN = 3900
HTTP_TIMEOUT_SHORT = 15  # market/FX APIs
HTTP_TIMEOUT_LONG = 30  # RSS feeds, XLSX downloads
# Finance = markets/economy/company news; deliberately no MarketWatch-style
# personal-finance feeds (tax tips, retirement advice for US consumers).
# BBC Business was dropped: a general-audience feed full of lifestyle and
# consumer stories. Finance candidates also pass the AI relevance filter
# (NEWS_AI_FILTERS) before they reach the digest.
NEWS_RSS_FEEDS: dict[str, list[str]] = {
    "ai": [
        "https://techcrunch.com/category/artificial-intelligence/feed/",
        "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
        "https://venturebeat.com/category/ai/feed/",
        "https://news.mit.edu/rss/topic/artificial-intelligence2",
    ],
    "finance": [
        "https://www.cnbc.com/id/100003114/device/rss/rss.html",  # CNBC Top News
        "https://feeds.content.dowjones.io/public/rss/RSSMarketsMain",  # WSJ Markets
        "https://www.cnbc.com/id/10000664/device/rss/rss.html",  # CNBC Finance
        "https://www.cnbc.com/id/10001147/device/rss/rss.html",  # CNBC Economy
        "https://www.theguardian.com/uk/business/rss",
    ],
    "robotics": [
        "https://spectrum.ieee.org/feeds/topic/robotics.rss",
        "https://www.therobotreport.com/feed/",
        "https://techcrunch.com/tag/robotics/feed/",
        "https://news.mit.edu/rss/topic/robotics",
    ],
    "agentpay": [
        "https://hnrss.org/newest?q=%22agentic+commerce%22+OR+%22agentic+payments%22+OR+%22agent+payments%22+OR+x402+OR+AP2",
        "https://www.pymnts.com/feed/",
        "https://thefintechtimes.com/feed/",
        "https://techcrunch.com/category/fintech/feed/",
    ],
}

# ── /hot: most-discussed stories ─────────────────────────────────────────────
# "Discussed" = covered by many distinct outlets: similar headlines from
# different feeds are clustered, clusters ranked by distinct source count.
# Wider feed pool than /news so the coverage signal has something to measure.
HOT_RSS_FEEDS: dict[str, list[str]] = {
    "ai": [
        "https://techcrunch.com/category/artificial-intelligence/feed/",
        "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
        "https://venturebeat.com/category/ai/feed/",
        "https://news.mit.edu/rss/topic/artificial-intelligence2",
        "https://feeds.arstechnica.com/arstechnica/technology-lab",
        "https://www.wired.com/feed/tag/ai/latest/rss",
    ],
    "finance": [
        "https://feeds.bbci.co.uk/news/business/rss.xml",
        "https://www.cnbc.com/id/100003114/device/rss/rss.html",
        "https://www.theguardian.com/uk/business/rss",
        "https://fortune.com/feed/",
        "https://finance.yahoo.com/news/rssindex",
    ],
    "robotics": [
        "https://spectrum.ieee.org/feeds/topic/robotics.rss",
        "https://www.therobotreport.com/feed/",
        "https://techcrunch.com/tag/robotics/feed/",
        "https://news.mit.edu/rss/topic/robotics",
        "https://robohub.org/feed/",
    ],
}
HOT_WINDOW_HOURS = 24
HOT_TARGET_COUNT = 10

# ── /ideas: Smart Money (13F funds + analyst consensus) ─────────────────────
# Universe of candidates = fresh buys/adds from respected funds' 13F filings
# (SEC EDGAR, free); the live layer = analyst strong-buy consensus per ticker
# (Finnhub, free API key). CUSIP→ticker resolved via OpenFIGI (free, key optional).
IDEAS_UNIVERSE_FILE = "ideas_universe.json"
# Smart Money Ideas go out with the morning digest on these weekdays only
# (0 = Monday); 13F data changes quarterly, daily repeats are noise.
IDEAS_SCHEDULE_WEEKDAYS = frozenset(
    int(d) for d in os.getenv("IDEAS_SCHEDULE_WEEKDAYS", "0,3").split(",") if d.strip().isdigit()
)
IDEAS_UNIVERSE_MAX_AGE_DAYS = 30
# 13F is due 45 days after the quarter end (next business day if that is a
# weekend). From the day after the deadline the universe is rebuilt at most
# once per IDEAS_UNIVERSE_RETRY_HOURS until every tracked fund shows the new
# quarter, for up to IDEAS_13F_CATCHUP_DAYS (late filers); without this the
# 30-day max age kept the old quarter for weeks (built 12 Nov, Q3 due 16 Nov).
IDEAS_13F_DEADLINE_DAYS = 45
IDEAS_UNIVERSE_RETRY_HOURS = 20
IDEAS_13F_CATCHUP_DAYS = 14
EDGAR_TZ = ZoneInfo("America/New_York")
IDEAS_TARGET_COUNT = 10
IDEAS_MAX_ANALYST_LOOKUPS = 25  # Finnhub free tier is 60 req/min
IDEAS_MIN_COVERAGE = 5  # analysts covering; below this the rating is noise
IDEAS_CHANGE_PCT = 20.0  # shares +/-20% counts as increased/decreased
IDEAS_CACHE: dict[str, object] = {}
# Universe file layout version; a cached file with another version is rebuilt.
IDEAS_UNIVERSE_SCHEMA = 5
# Smart-money scoring knobs. A position of this share of the fund's reported
# portfolio (or more) counts as a full-conviction bet.
IDEAS_FULL_WEIGHT_PCT = 5.0
# Price move since the 13F period end -> points. Run-up: you are no longer
# buying at the fund's price, so the penalty is convex (piecewise-linear
# through these (pct, -points) knots; flat beyond the last one). Drawdown: a
# modest dip is a better entry (+3 at -15%), a deep one may mean the thesis
# broke, so the bonus stops growing and the line gets a warning.
IDEAS_PRICE_PENALTY_CURVE: list[tuple[float, float]] = [
    (10.0, 0.0), (20.0, 2.0), (30.0, 5.0), (40.0, 8.0), (50.0, 10.0),
]
IDEAS_DRAWDOWN_BONUS_START_PCT = -5.0
IDEAS_DRAWDOWN_BONUS_FULL_PCT = -15.0
IDEAS_DRAWDOWN_BONUS_MAX = 3.0
IDEAS_DRAWDOWN_WARN_PCT = -30.0
# A fund whose latest 13F period is this much older than the newest period
# among the funds (e.g. Scion stopped filing after Q3 2025) is dropped: its
# "moves" are stale and its "since 13F" price would span a year.
IDEAS_STALE_FILING_DAYS = 100
# Whale divergence: another tracked fund cut/exited the same name in the
# same quarter. Points off per such fund, capped.
IDEAS_DIVERGENCE_PENALTY_PER_FUND = 4.0
IDEAS_DIVERGENCE_PENALTY_MAX = 8.0
# A 13F whose total reported value is below this is taken to be in thousands
# of dollars (some filers never switched to whole dollars); no real 13F
# filer manages less than $100M.
IDEAS_THOUSANDS_THRESHOLD_USD = 20e6
# Analyst sample-size shrinkage: score x n / (n + IDEAS_ANALYST_SHRINK_N).
IDEAS_ANALYST_SHRINK_N = 15
# Hand-curated context for moves that are not ordinary open-market buys.
# Key: (fund CIK, normalized issuer). factor scales the 13F points.
IDEAS_ACTION_FLAGS: dict[tuple[str, str], dict[str, object]] = {
    # Alphabet sold Berkshire Class A and C shares in a June 2026 private
    # placement (Alphabet 10-Q for Q2 2026); not a market accumulation signal.
    ("0001067983", "ALPHABET"): {"label": "strategic/private placement", "factor": 0.5},
}
# Per-fund significance multiplier (CIK -> coef). Start neutral; portfolio
# weight already favours concentrated funds, so tune these only after the
# backtest shows a fund's picks deserve more or less trust.
IDEAS_FUND_COEF: dict[str, float] = {
    "0001067983": 1.0,  # Berkshire Hathaway
    "0001336528": 1.0,  # Pershing Square
    "0001040273": 1.0,  # Third Point
    "0001656456": 1.0,  # Appaloosa
    "0001061768": 1.0,  # Baupost Group
    "0001649339": 1.0,  # Scion Asset Management
}
EDGAR_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
EDGAR_ARCHIVES_URL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc}/"
OPENFIGI_MAPPING_URL = "https://api.openfigi.com/v3/mapping"
FINNHUB_RECO_URL = "https://finnhub.io/api/v1/stock/recommendation"
FINNHUB_TARGET_URL = "https://finnhub.io/api/v1/stock/price-target"
FINNHUB_QUOTE_URL = "https://finnhub.io/api/v1/quote"
ALPHAVANTAGE_URL = "https://www.alphavantage.co/query"
# Analyst targets are fetched for the top-N ideas only (Alpha Vantage free
# tier: 25 requests/day) and cached on disk for a day.
IDEAS_TARGET_LOOKUPS = 12
IDEAS_TARGETS_FILE = "ideas_targets.json"
IDEAS_TARGET_TTL_SECONDS = 24 * 3600
YAHOO_CRUMB_URL = "https://query2.finance.yahoo.com/v1/test/getcrumb"
YAHOO_QUOTE_SUMMARY_URL = "https://query2.finance.yahoo.com/v10/finance/quoteSummary/{symbol}"
# Analyst price-target bonus: +10 at >= IDEAS_TARGET_FULL_UPSIDE_PCT upside to
# the median target, 0 at zero upside, down to -5 when price is >= 10% above it.
IDEAS_TARGET_FULL_UPSIDE_PCT = 20.0
IDEAS_TARGET_BONUS_MAX = 10.0
IDEAS_TARGET_PENALTY_MAX = 5.0
# CIK -> fallback label; the display name is taken from EDGAR's own response.
IDEAS_FUNDS: dict[str, str] = {
    "0001067983": "Berkshire Hathaway",
    "0001336528": "Pershing Square",
    "0001040273": "Third Point",
    "0001656456": "Appaloosa",
    "0001061768": "Baupost Group",
    "0001649339": "Scion Asset Management",
}
HOT_CATEGORY_ICONS = {"ai": "🤖", "finance": "💹", "robotics": "🦾"}
HOT_TITLE_STOPWORDS = frozenset(
    "the and for with that this from are was were has have had been will would "
    "could should say says said after amid over under about into more than "
    "new live update updates report reports news its his her their our your "
    "who what when where why how not out off all can may might just also "
    "against between during before because while still being".split()
)

# ── Digest V2 ────────────────────────────────────────────────────────────────
DIGEST_SOURCE_RATINGS_FILE = "source_ratings.json"
DIGEST_SENT_FILE = "sent_digests.json"
DIGEST_SENT_HOURS = 72
DIGEST_TARGET_COUNT = 12
DIGEST_NEW_SOURCE_RATIO = 0.33
DIGEST_MAX_AGE_HOURS = 48
DIGEST_SCORE_MAX_ITEMS = 100  # cap AI scoring cost: only the freshest N go to OpenAI
DIGEST_REACTION_DELTAS = {"fire": 10, "like": 5, "dislike": -3, "poop": -5}
DIGEST_CATEGORY_ICONS = {
    "ai": "🤖", "investments": "💰", "payments": "💳", "vibecoding": "🛠️",
    "tech": "⚡", "business": "💼", "other": "📰",
}
DIGEST_RSS_FEEDS: dict[str, list[str]] = {
    "ai": [
        "https://techcrunch.com/category/artificial-intelligence/feed/",
        "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
        "https://feeds.arstechnica.com/arstechnica/technology-lab",
        "https://venturebeat.com/category/ai/feed/",
        "https://news.mit.edu/rss/topic/artificial-intelligence2",
    ],
    "payments": [
        "https://hnrss.org/newest?q=AI+agent+payment+OR+stablecoin+agent+OR+agentic+commerce",
        "https://www.pymnts.com/feed/",
        "https://thefintechtimes.com/feed/",
    ],
    "vibecoding": [
        "https://hnrss.org/newest?q=AI+coding+OR+copilot+OR+cursor+OR+claude",
        "https://dev.to/feed/tag/ai",
        "https://simonwillison.net/atom/everything/",
    ],
    "tech": [
        "https://techcrunch.com/feed/",
        "https://www.theverge.com/rss/index.xml",
        "https://feeds.arstechnica.com/arstechnica/index",
    ],
    "business": [
        "https://feeds.bbci.co.uk/news/business/rss.xml",
        "https://www.cnbc.com/id/100003114/device/rss/rss.html",
    ],
    "investments": [
        "https://www.marketwatch.com/rss/topstories",
    ],
}


# Serializes read-modify-write cycles on the JSON state files: scheduled jobs
# and user commands render in separate executor threads and may overlap.
STATE_LOCK = threading.RLock()


class NewsFetchError(Exception):
    def __init__(self, message: str, debug_logs: list[str] | None = None):
        super().__init__(message)
        self.debug_logs = debug_logs or []


def atomic_write_json(path: str, data: object, indent: int | None = None) -> None:
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=indent)
    os.replace(tmp_path, path)


def source_name_from_url(url: str) -> str:
    try:
        host = urlparse(url).netloc
    except ValueError:
        return ""
    return host.lower().split(":")[0].removeprefix("www.")


class RichStr(str):
    """Plain/HTML text that also carries a Bot API rich-message payload
    (InputRichMessage). Senders try sendRichMessage first and fall back to the
    text when the payload is missing or rejected."""

    rich: dict | None = None


def with_rich(text: str, rich: dict | None) -> str:
    if not rich:
        return text
    out = RichStr(text)
    out.rich = rich
    return out


def with_version(text: str) -> str:
    versioned = f"[{BOT_VERSION}]\n{text}"
    rich = getattr(text, "rich", None)
    if rich:
        blocks = [{"type": "paragraph", "text": f"[{BOT_VERSION}]"}] + list(rich.get("blocks", []))
        return with_rich(versioned, {**rich, "blocks": blocks})
    return versioned


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return default


def split_telegram_text(text: str, max_len: int = MAX_TELEGRAM_MESSAGE_LEN) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    current = ""
    for block in text.split("\n\n"):
        candidate = block if not current else f"{current}\n\n{block}"
        if len(candidate) <= max_len:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        if len(block) <= max_len:
            current = block
            continue
        # Hard-split very long blocks.
        start = 0
        while start < len(block):
            end = start + max_len
            chunks.append(block[start:end])
            start = end
    if current:
        chunks.append(current)
    return chunks


async def reply_long_text(update: Update, text: str) -> None:
    message = update.effective_message
    if message is None:
        return
    for chunk in split_telegram_text(text):
        await message.reply_text(chunk)


async def send_long_text_to_chat(context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str) -> None:
    for chunk in split_telegram_text(text):
        await context.bot.send_message(chat_id=chat_id, text=chunk)


async def send_long_text_to_chat_html(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str
) -> None:
    for chunk in split_telegram_text(text):
        await context.bot.send_message(
            chat_id=chat_id,
            text=chunk,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )


async def reply_long_text_html(update: Update, text: str) -> None:
    message = update.effective_message
    if message is None:
        return
    for chunk in split_telegram_text(text):
        await message.reply_text(chunk, parse_mode="HTML", disable_web_page_preview=True)


def render_block(
    block_name: str,
    *,
    include_version: bool = False,
    force_refresh: bool = False,
    debug_mode: bool = False,
    news_spoilers: bool = True,
    news_provider: str | None = None,
) -> tuple[str, bool]:
    html_mode = False
    if block_name == "fg":
        text = build_fear_greed_block()
    elif block_name == "st":
        text = build_st_block()
    elif block_name == "fx":
        text = build_fx_block()
    elif block_name == "dam":
        text = build_dam_block()
    elif block_name == "news":
        html_mode = news_spoilers and not debug_mode
        text = build_news_block(
            force_refresh=force_refresh,
            debug_mode=debug_mode,
            use_spoilers=html_mode,
            summary_provider=news_provider,
        )
    elif block_name == "hot":
        html_mode = news_spoilers and not debug_mode
        text = build_hot_news_block(force_refresh=force_refresh, use_spoilers=html_mode)
    elif block_name == "ideas":
        text = build_ideas_block(force_refresh=force_refresh)
    else:
        raise ValueError(f"Unknown block: {block_name}")

    if include_version:
        text = with_version(text)
    return text, html_mode


async def render_block_async(**kwargs) -> tuple[str, bool]:
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(None, partial(render_block, **kwargs))
    except Exception as exc:
        block_name = kwargs.get("block_name", "?")
        logger.exception("render_block(%s) crashed", block_name)
        text = f"Блок {block_name}: временно недоступен ({exc})"
        if kwargs.get("include_version"):
            text = with_version(text)
        return text, False


# After Telegram rejects sendRichMessage (old Bot API server, bad payload),
# stop trying for a while and use the HTML layout.
_RICH_DISABLED_UNTIL = 0.0


async def try_send_rich(bot, chat_id: int, text: str) -> bool:
    """Send `text`'s rich payload via sendRichMessage. True on success."""
    global _RICH_DISABLED_UNTIL
    rich = getattr(text, "rich", None)
    if not rich or not env_flag("NEWS_RICH_MESSAGES", True):
        return False
    now_ts = datetime.now(timezone.utc).timestamp()
    if _RICH_DISABLED_UNTIL > now_ts:
        return False
    try:
        await bot.do_api_request(
            "sendRichMessage",
            api_kwargs={"chat_id": chat_id, "rich_message": rich},
        )
        return True
    except Exception as exc:
        _RICH_DISABLED_UNTIL = now_ts + 6 * 3600
        logger.warning("sendRichMessage failed, falling back to HTML for 6h: %s", exc)
        return False


async def send_rendered_update(update: Update, text: str, html_mode: bool) -> None:
    chat = update.effective_chat
    if chat is not None and await try_send_rich(update.get_bot(), chat.id, text):
        return
    if html_mode:
        await reply_long_text_html(update, text)
    else:
        await reply_long_text(update, text)


async def send_rendered_chat(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str, html_mode: bool
) -> None:
    if await try_send_rich(context.bot, chat_id, text):
        return
    if html_mode:
        await send_long_text_to_chat_html(context, chat_id, text)
    else:
        await send_long_text_to_chat(context, chat_id, text)


def parse_timestamp_utc(timestamp_raw: object) -> datetime:
    """
    CNN may return timestamp as int/float/string.
    Supports unix seconds, unix milliseconds and ISO datetime strings.
    """
    raw = str(timestamp_raw).strip()
    try:
        ts = float(raw)
        if ts > 1e12:
            ts = ts / 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    except ValueError:
        # Example: 2026-02-09T20:08:11+00:00 or ...Z
        iso = raw.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc)
        return dt.replace(tzinfo=timezone.utc)


def format_cyprus_time(dt_utc: datetime) -> str:
    dt_cy = dt_utc.astimezone(CYPRUS_TZ)
    return f"{dt_cy.day} {dt_cy.strftime('%b %H:%M')}"


def format_cyprus_date(dt_utc: datetime) -> str:
    dt_cy = dt_utc.astimezone(CYPRUS_TZ)
    return f"{dt_cy.day} {dt_cy.strftime('%b')}"


def parse_stooq_csv_line(csv_text: str) -> tuple[float, str]:
    """
    Parse Stooq CSV text and return (close_price, source_label).
    Supports payloads with or without a header row.
    """
    lines = [line.strip() for line in csv_text.splitlines() if line.strip()]
    if not lines:
        raise ValueError("stooq empty response")

    data_line = None
    for line in lines:
        if line.lower().startswith("symbol,"):
            continue
        data_line = line
        break
    if data_line is None:
        raise ValueError("stooq rows missing")

    parts = [p.strip() for p in data_line.split(",")]
    if len(parts) < 7:
        raise ValueError("stooq row malformed")
    close_raw = parts[6]
    if close_raw in {"", "N/D"}:
        raise ValueError("stooq close missing")

    price = float(close_raw)
    date_raw = parts[1] if len(parts) > 1 else ""
    time_raw = parts[2] if len(parts) > 2 else ""
    source = "Stooq"
    if date_raw and time_raw and len(date_raw) == 8 and len(time_raw) >= 4:
        source = (
            f"{source}, {int(date_raw[6:8])} "
            f"{datetime.strptime(date_raw[4:6], '%m').strftime('%b')} "
            f"{time_raw[:2]}:{time_raw[2:4]}"
        )
    return price, source


def get_token() -> str:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if token:
        return token
    raise RuntimeError("Set TELEGRAM_BOT_TOKEN in environment or .env file.")


def get_url_text(url: str, headers: dict[str, str] | None = None) -> str:
    req_headers = headers or REQUEST_HEADERS_GENERIC
    response = requests.get(url, headers=req_headers, timeout=HTTP_TIMEOUT_LONG)
    response.raise_for_status()
    return response.text


def get_url_bytes(url: str, headers: dict[str, str] | None = None) -> bytes:
    req_headers = headers or REQUEST_HEADERS_GENERIC
    response = requests.get(url, headers=req_headers, timeout=HTTP_TIMEOUT_LONG)
    response.raise_for_status()
    return response.content


def strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text or "")


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", strip_html(text)).strip()


def col_from_ref(cell_ref: str) -> str:
    return "".join(ch for ch in cell_ref if ch.isalpha())


def parse_wdd_report_date(text: str) -> str:
    # Usually in URL/file name: 18-FEB-2026 (or with spaces/underscores)
    match = re.search(r"(\d{1,2})[-_ ]([A-Z]{3})[-_ ](\d{4})", text, flags=re.I)
    if not match:
        return "n/a"
    day, mon, year = match.groups()
    dt = datetime.strptime(f"{day} {mon.upper()} {year}", "%d %b %Y").replace(
        tzinfo=timezone.utc
    )
    return f"{dt.day} {dt.strftime('%b %Y')}"


def read_xlsx_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    strings: list[str] = []
    for si in root.findall(f"{ns}si"):
        parts = [t.text or "" for t in si.iter(f"{ns}t")]
        strings.append("".join(parts))
    return strings


def read_xlsx_first_sheet_rows(xlsx_bytes: bytes) -> dict[int, dict[str, object]]:
    ns_main = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    ns_rel = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as zf:
        shared = read_xlsx_shared_strings(zf)
        workbook = ET.fromstring(zf.read("xl/workbook.xml"))
        rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        rel_map = {rel.attrib["Id"]: rel.attrib["Target"] for rel in rels}
        first_sheet = workbook.find(f"{ns_main}sheets/{ns_main}sheet")
        if first_sheet is None:
            raise ValueError("No worksheet in WDD xlsx")
        rel_id = first_sheet.attrib[f"{ns_rel}id"]
        sheet_target = rel_map[rel_id]
        sheet_xml = ET.fromstring(zf.read(f"xl/{sheet_target}"))

        rows_data: dict[int, dict[str, object]] = {}
        for row in sheet_xml.findall(f".//{ns_main}row"):
            row_num = int(row.attrib["r"])
            values: dict[str, object] = {}
            for cell in row.findall(f"{ns_main}c"):
                ref = cell.attrib.get("r")
                if not ref:
                    continue
                col = col_from_ref(ref)
                cell_type = cell.attrib.get("t")
                value_node = cell.find(f"{ns_main}v")
                inline_node = cell.find(f"{ns_main}is")
                if value_node is not None and value_node.text is not None:
                    raw = value_node.text
                    if cell_type == "s":
                        values[col] = shared[int(raw)]
                    else:
                        try:
                            values[col] = float(raw)
                        except ValueError:
                            values[col] = raw
                elif inline_node is not None:
                    text_node = inline_node.find(f".//{ns_main}t")
                    if text_node is not None and text_node.text is not None:
                        values[col] = text_node.text
            if values:
                rows_data[row_num] = values
        return rows_data


def fetch_cyprus_reservoirs_fragmata() -> str:
    response = requests.get(
        FRAGMATA_SUMMARY_URL,
        headers=REQUEST_HEADERS_GENERIC,
        timeout=HTTP_TIMEOUT_SHORT,
    )
    response.raise_for_status()
    data = response.json()

    inflow_24h = float(data["inflowLast24h"])
    inflow_since = float(data["inflowSinceOctober"])
    current_mcm = float(data["totalStorage"])
    current_pct = float(data["totalStoragePercent"])
    last_year_mcm = float(data["lastYearStorage"])
    last_year_pct = float(data["lastYearStoragePercent"])
    report_date = parse_wdd_report_date(str(data.get("reportDate", "")))

    return (
        "Cyprus reservoirs:\n"
        f"Inflow: +{inflow_24h:.3f} MCM (24h), +{inflow_since:.3f} MCM (since 1 Oct)\n"
        f"Now: {current_mcm:.3f} MCM ({current_pct:.2f}%)\n"
        f"Last year: {last_year_mcm:.3f} MCM ({last_year_pct:.2f}%)\n"
        f"Report date: {report_date}\n"
        "Source: fragmata.info (WDD weekly data)"
    )


def fetch_cyprus_reservoirs_wdd_xlsx() -> str:
    html = get_url_text(WDD_RESERVOIRS_PAGE_URL)

    # WDD sometimes serves mixed href casing/quoting/URL styles.
    href_matches = re.findall(
        r"""href\s*=\s*(['"])(.*?)\1""",
        html,
        flags=re.IGNORECASE,
    )
    xlsx_candidates = []
    for _, href in href_matches:
        low = href.lower()
        if ".xlsx" not in low:
            continue
        if "uk.xlsx" in low and "graphs" not in low:
            xlsx_candidates.append(href)
    if not xlsx_candidates:
        raise ValueError("WDD latest UK.xlsx link not found")

    xlsx_url = urljoin(WDD_RESERVOIRS_PAGE_URL, xlsx_candidates[0])
    report_date = parse_wdd_report_date(xlsx_url)
    xlsx_bytes = get_url_bytes(xlsx_url)
    rows = read_xlsx_first_sheet_rows(xlsx_bytes)

    grand_total_row = None
    for row_num, row_values in rows.items():
        if str(row_values.get("B", "")).strip() == "GRAND TOTAL":
            grand_total_row = row_values
            break
    if grand_total_row is None:
        raise ValueError("GRAND TOTAL row not found in WDD xlsx")

    since_from = str(rows.get(15, {}).get("G", "n/a"))
    inflow_24h = float(grand_total_row["F"])
    inflow_since = float(grand_total_row["G"])
    current_mcm = float(grand_total_row["H"])
    current_pct = float(grand_total_row["I"])
    last_year_mcm = float(grand_total_row["J"])
    last_year_pct = float(grand_total_row["K"])

    return (
        "Cyprus reservoirs:\n"
        f"Inflow: +{inflow_24h:.3f} MCM (24h), +{inflow_since:.3f} MCM (since {since_from})\n"
        f"Now: {current_mcm:.3f} MCM ({current_pct:.2f}%)\n"
        f"Last year: {last_year_mcm:.3f} MCM ({last_year_pct:.2f}%)\n"
        f"Report date: {report_date}"
    )


def fetch_fear_and_greed() -> tuple[float, str, str, float | None]:
    """Return (score, rating, updated_at, prev_1_week_score_or_None)."""
    response = requests.get(CNN_API_URL, headers=REQUEST_HEADERS_CNN, timeout=HTTP_TIMEOUT_SHORT)
    response.raise_for_status()
    data = response.json()

    fg = data["fear_and_greed"]
    score = float(fg["score"])
    rating = str(fg["rating"])
    dt_utc = parse_timestamp_utc(fg["timestamp"])
    updated_at = format_cyprus_time(dt_utc)

    prev_week_raw = fg.get("previous_1_week")
    prev_week: float | None = None
    if prev_week_raw is not None:
        try:
            prev_week = float(prev_week_raw)
        except (TypeError, ValueError):
            prev_week = None

    return score, rating, updated_at, prev_week


def fetch_crypto_fear_and_greed() -> tuple[int, str, str, int | None]:
    """Return (score, rating, updated_at, score_7d_ago_or_None). API returns newest first."""
    response = requests.get(CRYPTO_API_URL, timeout=HTTP_TIMEOUT_SHORT)
    response.raise_for_status()
    rows = response.json().get("data", [])
    if not rows:
        raise ValueError("crypto FG: empty data")

    latest = rows[0]
    score = int(latest["value"])
    rating = str(latest["value_classification"])
    dt_utc = parse_timestamp_utc(latest["timestamp"])
    updated_at = format_cyprus_time(dt_utc)

    prev_week: int | None = None
    if len(rows) >= 8:
        try:
            prev_week = int(rows[7]["value"])
        except (KeyError, TypeError, ValueError):
            prev_week = None

    return score, rating, updated_at, prev_week


CNBC_QUOTE_URL = "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol"


def _try_source(label: str, fetch):
    """Call fetch() and log failures without raising. Returns None on error."""
    try:
        return fetch()
    except Exception as exc:
        logger.warning("market source %s failed: %s", label, exc)
        return None


def browser_request(method: str, url: str, **kwargs):
    """HTTP request with a real Chrome TLS/HTTP2 fingerprint (curl_cffi).

    Yahoo answers 429 "Too Many Requests" to the python-requests fingerprint
    no matter how rare the requests are (same reason yfinance moved to
    curl_cffi). curl_cffi sets
    Chrome's own headers, so ours are only used by the plain-requests fallback
    when curl_cffi is not installed.
    """
    kwargs.setdefault("timeout", HTTP_TIMEOUT_SHORT)
    if browser_requests is not None:
        kwargs.pop("headers", None)
        return browser_requests.request(method, url, impersonate="chrome", **kwargs)
    kwargs.setdefault("headers", REQUEST_HEADERS_GENERIC)
    return requests.request(method, url, **kwargs)


def browser_client_label() -> str:
    if browser_requests is None:
        return "python-requests (curl_cffi not installed)"
    try:
        import curl_cffi

        return f"curl_cffi {curl_cffi.__version__} (chrome)"
    except Exception:
        return "curl_cffi (chrome)"


def _fetch_yahoo_btc_spx() -> tuple[float | None, float | None, float | None, str | None]:
    """Return (btc, spx_cash, spx_futures, futures_name). ES=F trades ~23/5, so it
    doubles as the pre-/after-market proxy for S&P 500 — much more accurate than
    SPY×10. futures_name ("E-Mini S&P 500 Dec 26") names the contract month."""
    response = browser_request(
        "GET", YAHOO_QUOTE_URL, params={"symbols": "BTC-USD,^GSPC,ES=F"}
    )
    response.raise_for_status()
    btc = spx = futures = None
    futures_name: str | None = None
    for item in response.json()["quoteResponse"]["result"]:
        price = item.get("regularMarketPrice")
        if price is None:
            continue
        sym = item.get("symbol")
        if sym == "BTC-USD":
            btc = float(price)
        elif sym == "^GSPC":
            spx = float(price)
        elif sym == "ES=F":
            futures = float(price)
            futures_name = item.get("shortName") or item.get("longName")
    return btc, spx, futures, futures_name


def _fetch_yahoo_week_ago_prices() -> tuple[float | None, float | None]:
    """Return (btc_week_ago, spx_week_ago) — closes from ~7 days ago.

    Uses Yahoo spark endpoint which batches multiple symbols. range=10d with
    interval=1d gives ~10 points for BTC (24/7) and ~6-7 points for ^GSPC
    (weekdays only); we pick the close whose timestamp is nearest to 7 days
    ago (falling back to the oldest close if timestamps are missing).
    """
    response = browser_request(
        "GET",
        YAHOO_SPARK_URL,
        params={"symbols": "BTC-USD,^GSPC", "range": "10d", "interval": "1d"},
    )
    response.raise_for_status()
    target_ts = datetime.now(timezone.utc).timestamp() - 7 * 86400
    btc_wk = spx_wk = None
    for entry in response.json().get("spark", {}).get("result", []):
        symbol = entry.get("symbol")
        responses = entry.get("response", [])
        if not responses:
            continue
        indicators = responses[0].get("indicators", {}).get("quote", [{}])
        closes = (indicators[0] if indicators else {}).get("close", [])
        timestamps = responses[0].get("timestamp", [])
        pairs = [
            (float(ts), float(close))
            for ts, close in zip(timestamps, closes)
            if ts is not None and close is not None
        ]
        if len(pairs) >= 2:
            week_ago = min(pairs, key=lambda p: abs(p[0] - target_ts))[1]
        else:
            valid_closes = [c for c in closes if c is not None]
            if len(valid_closes) < 2:
                continue
            week_ago = float(valid_closes[0])
        if symbol == "BTC-USD":
            btc_wk = week_ago
        elif symbol == "^GSPC":
            spx_wk = week_ago
    return btc_wk, spx_wk


def _fetch_stooq_daily_oldest_close(symbol: str, days: int = 12) -> float:
    """Fetch daily OHLC CSV from Stooq over the last `days`; return earliest close.

    Stooq path is /q/d/l/?s=SYMBOL&d1=YYYYMMDD&d2=YYYYMMDD&i=d. Symbol examples:
    btcusd, ^spx. CSV header: Date,Open,High,Low,Close,Volume — we want col 4 (Close).
    """
    today = datetime.now(timezone.utc).date()
    params = {
        "s": symbol,
        "d1": (today - timedelta(days=days)).strftime("%Y%m%d"),
        "d2": today.strftime("%Y%m%d"),
        "i": "d",
    }
    response = requests.get(STOOQ_DAILY_URL, params=params, timeout=HTTP_TIMEOUT_SHORT)
    response.raise_for_status()
    body = response.text
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if not lines:
        raise ValueError(f"stooq daily: empty response for {symbol}")
    start = 1 if lines[0].lower().startswith("date") else 0
    for row in lines[start:]:
        parts = [p.strip() for p in row.split(",")]
        if len(parts) >= 5 and parts[4] not in {"", "N/D"}:
            return float(parts[4])
    snippet = body[:140].replace("\n", " | ")
    raise ValueError(f"stooq daily: no numeric close for {symbol}; body: {snippet!r}")


def _fetch_coingecko_btc_week_ago() -> float:
    """CoinGecko market_chart — 7-day BTC history; return oldest price.

    For days<=90 CoinGecko returns hourly data, the first entry is ~7 days old.
    """
    response = requests.get(
        "https://api.coingecko.com/api/v3/coins/bitcoin/market_chart",
        params={"vs_currency": "usd", "days": "7"},
        timeout=HTTP_TIMEOUT_SHORT,
    )
    response.raise_for_status()
    prices = response.json().get("prices", [])
    if not prices:
        raise ValueError("coingecko history: empty prices")
    return float(prices[0][1])


def _fetch_fred_spx_week_ago() -> float:
    """FRED SP500 daily series — last close on or before (today - 7 days).

    FRED returns ascending CSV (DATE,SP500); close-less days appear as '.' or ''.
    """
    response = requests.get(FRED_SPX_CSV_URL, timeout=HTTP_TIMEOUT_SHORT)
    response.raise_for_status()
    rows = [line.strip() for line in response.text.splitlines() if line.strip()]
    if len(rows) < 2:
        raise ValueError("FRED: empty response")
    target = datetime.now(timezone.utc).date() - timedelta(days=7)
    best: float | None = None
    for line in rows[1:]:
        parts = line.split(",")
        if len(parts) < 2 or parts[1] in {"", "."}:
            continue
        try:
            row_date = datetime.strptime(parts[0], "%Y-%m-%d").date()
        except ValueError:
            continue
        if row_date <= target:
            best = float(parts[1])
        else:
            break  # rows are ascending; past target now
    if best is None:
        raise ValueError("FRED: no row on or before 7 days ago")
    return best


def _fetch_week_ago_prices() -> tuple[float | None, float | None]:
    """Return (btc_week_ago, spx_week_ago). Tries Yahoo spark (batched) first,
    then per-symbol fallbacks: CoinGecko for BTC; Stooq daily → FRED daily for ^SPX."""
    btc_wk: float | None = None
    spx_wk: float | None = None

    yahoo = _try_source("yahoo_spark", _fetch_yahoo_week_ago_prices)
    if yahoo:
        btc_wk, spx_wk = yahoo

    if btc_wk is None:
        btc_wk = _try_source("coingecko_hist", _fetch_coingecko_btc_week_ago)
    if spx_wk is None:
        spx_wk = _try_source(
            "stooq_daily_spx",
            lambda: _fetch_stooq_daily_oldest_close("^spx"),
        )
    if spx_wk is None:
        spx_wk = _try_source("fred_spx_wk", _fetch_fred_spx_week_ago)
    return btc_wk, spx_wk


def _fetch_cnbc_spx() -> float:
    """CNBC .SPX real-time — fallback for S&P cash when Yahoo is rate-limited."""
    return _fetch_cnbc_quote_last(".SPX")


def _fetch_cnbc_futures() -> tuple[float, str | None]:
    """CNBC S&P 500 front-month futures: (price, contract name). Every symbol in
    CNBC_ES_FUTURES_SYMBOLS goes in one request, first one with a price wins.

    Bare 'ES' is never a candidate: it collides with NYSE:ES (Eversource
    Energy stock, ~$70) — in v2.7.2 that surfaced as a '-99% vs cash' reading.
    """
    errors = []
    try:
        entries = _fetch_cnbc_entries(CNBC_ES_FUTURES_SYMBOLS)
    except Exception as exc:
        entries = {}
        errors.append(f"batch: {str(exc)[:80]}")
    for sym in CNBC_ES_FUTURES_SYMBOLS:
        try:
            if sym not in entries:  # batch failed or dropped it: ask alone
                entries.update(_fetch_cnbc_entries([sym]))
            price = _cnbc_entry_price(entries, sym)
        except Exception as exc:
            errors.append(str(exc)[:80])
            continue
        entry = entries[sym]
        names = [
            str(entry[key])
            for key in ("name", "shortName", "altName", "onAirName")
            if entry.get(key)
        ]
        return price, " | ".join(names) or None
    raise ValueError("CNBC futures: " + "; ".join(errors))


def _fetch_yahoo_chart_meta(symbol: str) -> dict:
    """Yahoo v8 chart meta (price, names, times) — crumb-free endpoint that
    keeps working when the v7 quote API answers 401 (Invalid Crumb). For ES=F
    the meta price is live nearly 24/5, which is what makes the futures line
    usable as the pre-/after-market proxy. Tries query1, then query2."""
    errors = []
    for host in YAHOO_CHART_HOSTS:
        url = YAHOO_CHART_URL.format(symbol=symbol).replace(
            "query1.finance.yahoo.com", host
        )
        try:
            response = browser_request(
                "GET", url, params={"range": "1d", "interval": "5m"}
            )
            if response.status_code != 200:
                raise ValueError(f"HTTP {response.status_code}")
            meta = response.json()["chart"]["result"][0].get("meta") or {}
            if meta.get("regularMarketPrice") is None:
                raise ValueError("no meta price")
            return meta
        except Exception as exc:
            errors.append(f"{host.split('.')[0]}: {str(exc)[:80]}")
    raise ValueError(f"yahoo chart {symbol}: " + "; ".join(errors))


def _fetch_yahoo_chart_price(symbol: str) -> float:
    return float(_fetch_yahoo_chart_meta(symbol)["regularMarketPrice"])


def _fetch_yahoo_es_futures() -> tuple[float, str | None]:
    """ES=F via the v8 chart: (price, contract name like "E-Mini S&P 500 Dec 26")."""
    meta = _fetch_yahoo_chart_meta("ES=F")
    name = meta.get("shortName") or meta.get("longName")
    return float(meta["regularMarketPrice"]), name


def _fetch_cnbc_entries(symbols) -> dict[str, dict]:
    """CNBC quote service for one or more symbols ('|'-joined), keyed by symbol."""
    response = requests.get(
        CNBC_QUOTE_URL,
        params={
            "symbols": "|".join(symbols),
            "requestMethod": "itv",
            "noBody": "1",
            "partnerId": "2",
            "fund": "1",
            "output": "json",
        },
        headers=REQUEST_HEADERS_GENERIC,
        timeout=HTTP_TIMEOUT_SHORT,
    )
    response.raise_for_status()
    quotes = response.json().get("FormattedQuoteResult", {}).get("FormattedQuote", [])
    if isinstance(quotes, dict):  # a single quote can arrive unwrapped
        quotes = [quotes]
    return {q.get("symbol"): q for q in quotes if isinstance(q, dict)}


def _cnbc_entry_price(entries: dict[str, dict], symbol: str) -> float:
    entry = entries.get(symbol)
    if entry is None:
        raise ValueError(f"CNBC: {symbol!r} not in response (got {list(entries)[:5]})")
    # Off-session the price moves out of "last" into the extended-market quote
    # (that's why the futures line vanished exactly when it was needed).
    extended = entry.get("ExtendedMktQuote") or {}
    for raw in (entry.get("last"), extended.get("last"), entry.get("previous_day_closing")):
        if raw in (None, ""):
            continue
        try:
            return float(str(raw).replace(",", ""))
        except ValueError:
            continue
    if set(entry) <= {"code", "symbol"}:
        raise ValueError(f"CNBC: {symbol!r} unknown symbol (code={entry.get('code')})")
    raise ValueError(
        f"CNBC: {symbol!r} present but no price fields (keys: {sorted(entry)[:10]})"
    )


def _fetch_cnbc_quote_last(symbol: str) -> float:
    return _cnbc_entry_price(_fetch_cnbc_entries([symbol]), symbol)


def _fetch_tradingview_es_futures() -> tuple[float, str | None]:
    """TradingView public scanner, CME_MINI:ES1! (continuous E-mini front
    month). No key; quotes are delayed for anonymous use, which is fine for a
    pre-/after-market direction signal."""
    payload = {
        "symbols": {"tickers": [TRADINGVIEW_ES_TICKER], "query": {"types": []}},
        "columns": ["close"],
    }
    errors = []
    for market in TRADINGVIEW_SCAN_MARKETS:
        try:
            response = browser_request(
                "POST", TRADINGVIEW_SCAN_URL.format(market=market), json=payload
            )
            if response.status_code != 200:
                raise ValueError(f"HTTP {response.status_code}")
            for row in response.json().get("data") or []:
                values = row.get("d") or []
                if values and values[0] is not None:
                    return float(values[0]), None
            raise ValueError(f"no close (body: {normalize_text(response.text)[:80]})")
        except Exception as exc:
            errors.append(f"{market}: {str(exc)[:80]}")
    raise ValueError("TradingView ES1!: " + "; ".join(errors))


def _fetch_coinbase_btc() -> float:
    response = requests.get(
        COINBASE_BTC_URL, params={"currency": "USD"}, timeout=HTTP_TIMEOUT_SHORT
    )
    response.raise_for_status()
    return float(response.json()["data"]["amount"])


def _fetch_coingecko_btc() -> float:
    response = requests.get(
        COINGECKO_BTC_URL,
        params={"ids": "bitcoin", "vs_currencies": "usd"},
        timeout=HTTP_TIMEOUT_SHORT,
    )
    response.raise_for_status()
    return float(response.json()["bitcoin"]["usd"])


def _fetch_stooq_spx() -> float:
    response = requests.get(STOOQ_SPX_CSV_URL, timeout=HTTP_TIMEOUT_SHORT)
    response.raise_for_status()
    price, _ = parse_stooq_csv_line(response.text)
    return price


def _fetch_stooq_es_futures() -> tuple[float, str | None]:
    """Stooq continuous E-mini S&P 500 futures (es.f) — last-resort futures
    source for when Yahoo is rate-limited and CNBC misbehaves. The ±10%%
    vs-cash sanity check in fetch_market_prices guards against this symbol
    ever resolving to a different instrument."""
    response = requests.get(STOOQ_ES_FUTURES_CSV_URL, timeout=HTTP_TIMEOUT_SHORT)
    response.raise_for_status()
    price, _ = parse_stooq_csv_line(response.text)
    return price, None


def _fetch_fred_spx() -> float:
    # FRED daily S&P500 series, CSV columns: DATE,SP500. Walk backwards for latest numeric.
    response = requests.get(FRED_SPX_CSV_URL, timeout=HTTP_TIMEOUT_SHORT)
    response.raise_for_status()
    rows = [line.strip() for line in response.text.splitlines() if line.strip()]
    for line in reversed(rows[1:]):
        parts = line.split(",")
        if len(parts) >= 2 and parts[1] not in {"", "."}:
            return float(parts[1])
    raise ValueError("FRED: no numeric row")


_MONTH_NAMES = (
    ("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"),
    ("may", "may"), ("jun", "june"), ("jul", "july"), ("aug", "august"),
    ("sep", "september"), ("oct", "october"), ("nov", "november"), ("dec", "december"),
)
_MONTH_BY_NAME = {
    name: index + 1 for index, pair in enumerate(_MONTH_NAMES) for name in pair
}
_MONTH_BY_NAME["sept"] = 9
_CONTRACT_MONTH_RE = re.compile(
    r"\b(" + "|".join(sorted(_MONTH_BY_NAME, key=len, reverse=True)) + r")\b"
    r"\.?\s*['\u2019]?\s*(\d{4}|\d{2})\b",
    re.IGNORECASE,
)


def _third_friday(year: int, month: int):
    first = datetime(year, month, 1).date()
    return first + timedelta(days=(4 - first.weekday()) % 7 + 14)


def es_front_contract(today=None) -> tuple[int, int]:
    """(year, month) of the E-mini quarter that carries the volume on `today`
    (CME calendar): switches to the next quarter on the roll date."""
    today = today or datetime.now(CME_TZ).date()
    year, month = today.year, (today.month + 2) // 3 * 3
    while today >= _third_friday(year, month) - timedelta(days=ES_ROLL_DAYS_BEFORE_EXPIRY):
        month += 3
        if month > 12:
            year, month = year + 1, month - 12
    return year, month


def parse_contract_month(text: str | None, today=None) -> tuple[int, int] | None:
    """Quarterly contract month named in a source's instrument name
    ("E-Mini S&P 500 Dec 26", "S&P 500 Fut (Dec'26)"), if it is plausible:
    not expired, at most ~2 quarters ahead."""
    today = today or datetime.now(CME_TZ).date()
    for match in _CONTRACT_MONTH_RE.finditer(text or ""):
        month = _MONTH_BY_NAME[match.group(1).lower()]
        if month not in ES_QUARTER_CODES:
            continue
        year = int(match.group(2))
        year += 2000 if year < 100 else 0
        expiry = _third_friday(year, month)
        if today <= expiry <= today + timedelta(days=200):
            return year, month
    return None


def es_contract_label(source_name: str | None = None, today=None) -> str:
    """'ESZ26, до 18 Dec': contract month from the source's own name when it
    gives one, else from the CME roll calendar (around the roll date the
    calendar can be a few days ahead of a source that rolls late)."""
    year, month = parse_contract_month(source_name, today) or es_front_contract(today)
    expiry = _third_friday(year, month)
    return f"ES{ES_QUARTER_CODES[month]}{year % 100:02d}, до {expiry.day} {expiry:%b}"


def fetch_market_prices() -> tuple[float, float, float | None, str | None]:
    """Return (btc_price, spx_price, spx_futures_or_None, futures_name_or_None).

    futures_name is the source's instrument name (names the contract month)
    when the source gives one; feed it to es_contract_label().

    spx_futures is the ES=F E-mini S&P 500 futures price when available; during
    regular hours it tracks the cash index with small basis, off-hours it acts
    as the pre-/after-market proxy.
    """
    global LAST_BTC_PRICE, LAST_SPX_PRICE

    btc_price: float | None = None
    spx_price: float | None = None
    spx_futures: float | None = None
    futures_name: str | None = None

    yahoo = _try_source("yahoo", _fetch_yahoo_btc_spx)
    if yahoo:
        btc_price, spx_price, spx_futures, futures_name = yahoo

    for label, fetch in (
        ("yahoo_chart_es", _fetch_yahoo_es_futures),
        ("cnbc_es", _fetch_cnbc_futures),
        ("tradingview_es", _fetch_tradingview_es_futures),
        ("stooq_es", _fetch_stooq_es_futures),
    ):
        if spx_futures is not None:
            break
        got = _try_source(label, fetch)
        if got:
            spx_futures, futures_name = got
    if spx_price is None:
        spx_price = _try_source("cnbc", _fetch_cnbc_spx)
    if spx_price is None:
        spx_price = _try_source(
            "yahoo_chart_spx", lambda: _fetch_yahoo_chart_price("^GSPC")
        )
    if btc_price is None:
        btc_price = _try_source("coinbase", _fetch_coinbase_btc)
    if btc_price is None:
        btc_price = _try_source("coingecko", _fetch_coingecko_btc)
    if spx_price is None:
        spx_price = _try_source("stooq", _fetch_stooq_spx)
    if spx_price is None:
        spx_price = _try_source("fred", _fetch_fred_spx)

    # Last-resort: last successful values in memory.
    if btc_price is None:
        btc_price = LAST_BTC_PRICE
    if spx_price is None:
        spx_price = LAST_SPX_PRICE

    if btc_price is None or spx_price is None:
        raise ValueError("не удалось получить цены BTC/S&P ни из одного источника")

    LAST_BTC_PRICE = btc_price
    LAST_SPX_PRICE = spx_price

    # Sanity: ES front-month should track cash S&P within a few %. Anything
    # further off is almost certainly a wrong symbol (ticker collision or
    # API returning a different instrument).
    if spx_futures is not None and not (0.9 * spx_price <= spx_futures <= 1.1 * spx_price):
        logger.warning(
            "spx_futures=%.2f discarded (far from spx=%.2f, likely wrong symbol)",
            spx_futures, spx_price,
        )
        spx_futures = futures_name = None

    return btc_price, spx_price, spx_futures, futures_name


def build_st_debug_block() -> str:
    """Probe every market data source with raw values/errors — shows why the
    futures (pre-/after-market) line is missing when it is."""
    lines = ["Market sources probe:", f"• http client (Yahoo/TradingView): {browser_client_label()}"]

    try:
        response = browser_request(
            "GET", YAHOO_QUOTE_URL, params={"symbols": "BTC-USD,^GSPC,ES=F"}
        )
        lines.append(f"• yahoo v7 quote: HTTP {response.status_code}")
        if response.ok:
            results = response.json().get("quoteResponse", {}).get("result", [])
            if not results:
                lines.append("  (empty result list)")
            for item in results:
                parts = [f"  {item.get('symbol')}: state={item.get('marketState', '?')}"]
                for field in ("regularMarketPrice", "preMarketPrice", "postMarketPrice"):
                    value = item.get(field)
                    if value is not None:
                        parts.append(f"{field}={value}")
                lines.append(" ".join(parts))
        else:
            lines.append(f"  body: {normalize_text(response.text)[:160]}")
    except Exception as exc:
        lines.append(f"• yahoo v7 quote FAILED {type(exc).__name__}: {exc}")

    for label, fetch in (
        ("yahoo v8 chart ^GSPC", lambda: _fetch_yahoo_chart_price("^GSPC")),
        ("yahoo v8 chart ES=F", _fetch_yahoo_es_futures),
        ("cnbc .SPX", _fetch_cnbc_spx),
        ("cnbc futures " + "|".join(CNBC_ES_FUTURES_SYMBOLS), _fetch_cnbc_futures),
        ("tradingview " + TRADINGVIEW_ES_TICKER, _fetch_tradingview_es_futures),
        ("stooq es.f", _fetch_stooq_es_futures),
        ("coinbase BTC", _fetch_coinbase_btc),
        ("coingecko BTC", _fetch_coingecko_btc),
        ("stooq ^SPX", _fetch_stooq_spx),
        ("fred SP500", _fetch_fred_spx),
    ):
        try:
            result = fetch()
            if isinstance(result, tuple):  # futures: (price, contract name)
                price, name = result
                contract = es_contract_label(name)
                source = repr(name) if name else "no name, calendar"
                lines.append(f"• {label}: {price:,.2f} [{source} → {contract}]")
            else:
                lines.append(f"• {label}: {result:,.2f}")
        except Exception as exc:
            lines.append(f"• {label} FAILED {type(exc).__name__}: {str(exc)[:220]}")
    roll_year, roll_month = es_front_contract()
    roll_date = _third_friday(roll_year, roll_month) - timedelta(days=ES_ROLL_DAYS_BEFORE_EXPIRY)
    lines.append(
        f"• ES calendar: {es_contract_label()} (roll to next quarter {roll_date.day} {roll_date:%b})"
    )

    lines.append("")
    lines.append("Пришлите этот вывод — по нему чинится строка futures/pre-market в /st.")
    return "\n".join(lines)


def fetch_fx_yahoo() -> tuple[float, float, str]:
    response = requests.get(
        YAHOO_QUOTE_URL,
        params={"symbols": "EURUSD=X,EURRUB=X,RUB=X,USDRUB=X"},
        headers=REQUEST_HEADERS_GENERIC,
        timeout=HTTP_TIMEOUT_SHORT,
    )
    response.raise_for_status()
    data = response.json()
    results = data["quoteResponse"]["result"]
    eur_usd = None
    eur_rub_direct = None
    usd_rub = None
    market_time = None
    for item in results:
        symbol = item.get("symbol")
        price = item.get("regularMarketPrice")
        if symbol == "EURUSD=X" and price is not None:
            eur_usd = float(price)
            market_time = item.get("regularMarketTime", market_time)
        if symbol == "EURRUB=X" and price is not None:
            eur_rub_direct = float(price)
            market_time = item.get("regularMarketTime", market_time)
        if symbol == "RUB=X" and price is not None:
            usd_rub = float(price)
            market_time = item.get("regularMarketTime", market_time)
        if symbol == "USDRUB=X" and price is not None:
            usd_rub = float(price)
            market_time = item.get("regularMarketTime", market_time)

    if not eur_usd or eur_usd <= 0:
        raise ValueError("EURUSD not available")
    if eur_rub_direct and eur_rub_direct > 0:
        eur_rub = eur_rub_direct
        source = "Yahoo FX (direct EURRUB)"
    elif usd_rub and usd_rub > 0:
        eur_rub = eur_usd * usd_rub
        source = "Yahoo FX (EURUSD x USDRUB)"
    else:
        raise ValueError("EURRUB and USDRUB not available")

    if market_time:
        dt_utc = datetime.fromtimestamp(float(market_time), tz=timezone.utc)
        source = f"{source}, {format_cyprus_time(dt_utc)}"
    return eur_usd, eur_rub, source


def fetch_fx_stooq() -> tuple[float, float, str]:
    eur_usd, source_usd = parse_stooq_csv_line(get_url_text(STOOQ_EURUSD_CSV_URL))
    eur_rub, source_rub = parse_stooq_csv_line(get_url_text(STOOQ_EURRUB_CSV_URL))
    if eur_usd <= 0 or eur_rub <= 0:
        raise ValueError("invalid stooq values")
    # Prefer RUB timestamp for source label, fallback to EURUSD.
    source = source_rub if source_rub.startswith("Stooq,") else source_usd
    return eur_usd, eur_rub, source


def fetch_fx_frankfurter() -> tuple[float, float, str]:
    response = requests.get(
        FRANKFURTER_LATEST_URL,
        params={"from": "EUR", "to": "USD,RUB"},
        timeout=HTTP_TIMEOUT_SHORT,
    )
    response.raise_for_status()
    data = response.json()
    rates = data["rates"]
    eur_usd = float(rates["USD"])
    if "RUB" not in rates:
        raise ValueError("RUB not provided by Frankfurter")
    eur_rub = float(rates["RUB"])
    if eur_usd <= 0 or eur_rub <= 0:
        raise ValueError("invalid frankfurter values")
    date_raw = str(data.get("date", "")).strip()
    source = "Frankfurter/ECB"
    if date_raw:
        try:
            dt_utc = datetime.strptime(date_raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            source = f"{source}, {format_cyprus_date(dt_utc)}"
        except ValueError:
            source = f"{source}, {date_raw}"
    return eur_usd, eur_rub, source


def fetch_fx_open_er() -> tuple[float, float, str]:
    response = requests.get(OPEN_ER_API_URL, timeout=HTTP_TIMEOUT_SHORT)
    response.raise_for_status()
    data = response.json()
    rates = data["rates"]
    eur_usd = float(rates["USD"])
    eur_rub = float(rates["RUB"])
    if eur_usd <= 0 or eur_rub <= 0:
        raise ValueError("invalid open.er-api values")
    updated_raw = data.get("time_last_update_utc")
    source = "open.er-api"
    if updated_raw:
        try:
            dt_utc = datetime.strptime(
                str(updated_raw), "%a, %d %b %Y %H:%M:%S %z"
            ).astimezone(timezone.utc)
            source = f"{source}, {format_cyprus_time(dt_utc)}"
        except ValueError:
            source = f"{source}, {updated_raw}"
    return eur_usd, eur_rub, source


def fetch_fx_rates() -> tuple[float, float, str]:
    """
    Compact production mode for /fg:
    Stooq first (best current reliability), then fallbacks. Last source raises on failure.
    """
    for label, fetch in (
        ("stooq", fetch_fx_stooq),
        ("yahoo", fetch_fx_yahoo),
        ("frankfurter", fetch_fx_frankfurter),
    ):
        result = _try_source(f"fx:{label}", fetch)
        if result is not None:
            return result
    return fetch_fx_open_er()


def load_news_history() -> dict[str, float]:
    try:
        with open(NEWS_HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            out: dict[str, float] = {}
            for key, value in data.items():
                try:
                    out[str(key)] = float(value)
                except (TypeError, ValueError):
                    continue
            return out
    except FileNotFoundError:
        return {}
    except Exception as exc:
        logger.warning("load_news_history failed: %s", exc)
        return {}
    return {}


def save_news_history(history: dict[str, float]) -> None:
    atomic_write_json(NEWS_HISTORY_FILE, history)


def load_bot_state() -> dict[str, object]:
    try:
        with open(BOT_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        return {}
    except Exception as exc:
        logger.warning("load_bot_state failed: %s", exc)
        return {}
    return {}


def save_bot_state(state: dict[str, object]) -> None:
    atomic_write_json(BOT_STATE_FILE, state)


def format_state_saved_time(saved_at: object) -> str:
    raw = normalize_text(str(saved_at))
    if not raw:
        return "n/a"
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return format_cyprus_time(dt.astimezone(timezone.utc))
    except Exception as exc:
        logger.debug("format_state_saved_time fallback for %r: %s", raw, exc)
        return raw


def trend_icon(current_value: float, previous_value: float) -> str:
    if current_value > previous_value:
        return "🟢"
    if current_value < previous_value:
        return "🔴"
    return "⚫"


def prune_news_history(history: dict[str, float], now_ts: float) -> dict[str, float]:
    cutoff = now_ts - (NEWS_HISTORY_HOURS * 3600)
    return {k: ts for k, ts in history.items() if ts >= cutoff}


def news_item_fingerprint(item: dict[str, str]) -> str:
    url = normalize_text(item.get("url", ""))
    if url:
        return url.lower()
    source = normalize_text(item.get("source", "")).lower()
    title = normalize_text(item.get("headline_en", "")).lower()
    return f"{source}|{title}"


def parse_feed_datetime(raw: str) -> datetime | None:
    text = normalize_text(raw)
    if not text:
        return None
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    candidates = [
        text,
        text.replace("Z", "+00:00"),
    ]
    for candidate in candidates:
        try:
            dt = datetime.fromisoformat(candidate)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue
    return None


ATOM_NS = "{http://www.w3.org/2005/Atom}"
DC_DATE_TAG = "{http://purl.org/dc/elements/1.1/}date"


def _build_feed_item(
    category: str,
    title: str,
    link: str,
    source: str,
    details: str,
    published_dt: datetime | None,
) -> dict[str, str] | None:
    if not title or not link or not published_dt:
        return None
    return {
        "category": category,
        "headline_en": title,
        "headline_ru": title,
        "source": source,
        "published_at": format_cyprus_time(published_dt),
        "details_en": details or "Details are not available in feed.",
        "details_ru": "",
        "url": link,
        "_published_dt": published_dt.isoformat(),
    }


def _atom_pick_link(node) -> str:
    link = ""
    for link_node in node.findall(f"{ATOM_NS}link"):
        href = normalize_text(link_node.attrib.get("href", ""))
        rel = normalize_text(link_node.attrib.get("rel", "alternate")).lower()
        if href and rel in {"", "alternate"}:
            return href
        if href and not link:
            link = href
    return link


def parse_news_feed_items(
    xml_text: str, category: str, feed_url: str = ""
) -> list[dict[str, str]]:
    root = ET.fromstring(xml_text)
    out: list[dict[str, str]] = []
    # Feeds almost never carry the optional <source> tag, so derive the source
    # name from the article domain (works for aggregators like hnrss too),
    # falling back to the feed's own domain. A literal "RSS" bucket would
    # collapse all sources into one rating entry.
    feed_source = source_name_from_url(feed_url)

    # RSS format: channel/item
    for node in root.findall(".//channel/item"):
        title = normalize_text(unescape(node.findtext("title", default="")))
        link = normalize_text(node.findtext("link", default=""))
        source = (
            normalize_text(node.findtext("source", default=""))
            or source_name_from_url(link)
            or feed_source
            or "RSS"
        )
        details = normalize_text(unescape(node.findtext("description", default="")))
        published_raw = (
            node.findtext("pubDate", default="")
            or node.findtext("date", default="")
            or node.findtext(DC_DATE_TAG, default="")
        )
        item = _build_feed_item(
            category, title, link, source, details, parse_feed_datetime(published_raw)
        )
        if item:
            out.append(item)

    # Atom format: entry with XML namespace.
    for node in root.findall(f".//{ATOM_NS}entry"):
        title = normalize_text(unescape(node.findtext(f"{ATOM_NS}title", default="")))
        details = normalize_text(unescape(node.findtext(f"{ATOM_NS}summary", default="")))
        if not details:
            details = normalize_text(unescape(node.findtext(f"{ATOM_NS}content", default="")))
        link = _atom_pick_link(node)
        source = source_name_from_url(link) or feed_source or "RSS"
        published_raw = (
            node.findtext(f"{ATOM_NS}updated", default="")
            or node.findtext(f"{ATOM_NS}published", default="")
        )
        item = _build_feed_item(
            category, title, link, source, details, parse_feed_datetime(published_raw)
        )
        if item:
            out.append(item)

    return out


def parse_json_payload(text: str) -> object:
    payload = text.strip()
    if payload.startswith("```"):
        payload = re.sub(r"^```[a-zA-Z0-9]*\n?", "", payload)
        payload = re.sub(r"\n?```$", "", payload).strip()
    return json.loads(payload)


def fetch_article_text(url: str) -> str:
    """Best-effort extraction of the article body for AI summarization."""
    max_chars = int(os.getenv("NEWS_ARTICLE_MAX_CHARS", "4000"))
    timeout_seconds = int(os.getenv("NEWS_ARTICLE_FETCH_TIMEOUT_SECONDS", "8"))
    try:
        response = requests.get(
            url, headers=REQUEST_HEADERS_GENERIC, timeout=timeout_seconds
        )
        response.raise_for_status()
        html = response.text
    except Exception as exc:
        logger.debug("fetch_article_text failed for %s: %s", url, exc)
        return ""
    html = re.sub(r"(?is)<(script|style|noscript|svg|form)[^>]*>.*?</\1>", " ", html)
    chunks: list[str] = []
    total = 0
    for paragraph in re.findall(r"(?is)<p[^>]*>(.*?)</p>", html):
        text = normalize_text(unescape(re.sub(r"(?s)<[^>]+>", " ", paragraph)))
        # Short fragments are almost always menus, captions or cookie banners.
        if len(text) < 60:
            continue
        chunks.append(text)
        total += len(text)
        if total >= max_chars:
            break
    return " ".join(chunks)[:max_chars]


def attach_article_texts(items: list[dict[str, str]]) -> int:
    """Fetch article bodies concurrently into item['_article_en']. Returns hit count."""
    if os.getenv("NEWS_SUMMARY_FETCH_ARTICLES", "1").strip() != "1":
        return 0
    targets = [item for item in items if item.get("url") and not item.get("_article_en")]
    if not targets:
        return 0
    workers = max(1, min(int(os.getenv("NEWS_ARTICLE_FETCH_WORKERS", "6")), 12))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        texts = list(pool.map(lambda item: fetch_article_text(item["url"]), targets))
    fetched = 0
    for item, text in zip(targets, texts):
        if text:
            item["_article_en"] = text
            fetched += 1
    return fetched


def summarize_news_best_effort(
    items: list[dict[str, str]],
    debug_logs: list[str] | None = None,
    provider: str | None = None,
) -> str | None:
    """Translate/summarize items in place. Returns the provider that actually
    produced translations, or None when every provider failed (the digest
    then ships in English)."""
    # A provider picked explicitly (/news ds, /news cl) whose key is missing
    # falls back to OpenAI instead of shipping an untranslated digest.
    provider = resolve_ai_provider(provider)
    key_var = {"claude": "ANTHROPIC_API_KEY", "deepseek": "DEEPSEEK_API_KEY"}.get(provider)
    if key_var and not os.getenv(key_var, "").strip():
        logger.warning("news summary: %s is not set, falling back to openai", key_var)
        if debug_logs is not None:
            debug_logs.append(f"Summary: {key_var} missing, fallback to openai")
        provider = "openai"
    if provider == "openai" and not os.getenv("OPENAI_API_KEY", "").strip():
        if debug_logs is not None:
            debug_logs.append("Summary: skipped (no OPENAI_API_KEY)")
        return None
    if not items:
        if debug_logs is not None:
            debug_logs.append("Summary: skipped (empty list)")
        return None
    if debug_logs is not None:
        debug_logs.append(f"Summary provider: {provider}")
    fetched = attach_article_texts(items)
    if debug_logs is not None:
        debug_logs.append(f"Article fetch: {fetched}/{len(items)} bodies")
    batch_size = int(os.getenv("NEWS_TRANSLATE_BATCH_SIZE", "5"))
    batch_size = max(1, min(batch_size, 10))

    def summarize_ids(ids: list[int], batch_provider: str, stage_label: str) -> list[dict]:
        payload_items = [
            {
                "id": idx,
                "headline_en": items[idx]["headline_en"],
                "details_en": items[idx]["details_en"],
                "article_en": items[idx].get("_article_en", ""),
            }
            for idx in ids
        ]
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a news editor. For each item write a Russian summary "
                    "based on article_en (the article body). "
                    "Return strict JSON only with schema: "
                    '{"items":[{"id":0,"headline_ru":"","details_ru":""}]}. '
                    "headline_ru: short natural Russian headline. "
                    "details_ru: a factual retelling of the story in Russian, 3-6 short "
                    "lines separated by newline characters, covering the concrete facts "
                    "(who, what, where, when, numbers) from article_en. "
                    "Use only facts stated in the provided fields. Never invent details "
                    "and never pad with generic filler sentences. If article_en is empty, "
                    "translate headline_en and details_en as-is; details_ru may then be "
                    "1-2 lines. Do not add markdown."
                ),
            },
            {
                "role": "user",
                "content": json.dumps({"items": payload_items}, ensure_ascii=False),
            },
        ]
        text = call_openai_chat(
            messages,
            temperature=0.0,
            stage_label=stage_label,
            provider=batch_provider,
        )
        raw = parse_json_payload(text)
        if not isinstance(raw, dict):
            return []
        rows = raw.get("items", [])
        return rows if isinstance(rows, list) else []

    def apply_rows(rows: list[dict], allowed: set[int]) -> set[int]:
        """Write translations into items; return ids that got a Russian headline."""
        done: set[int] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                idx = int(row.get("id"))
            except (TypeError, ValueError):
                continue
            if idx not in allowed:
                continue
            headline_ru = normalize_text(str(row.get("headline_ru", "")))
            details_ru_raw = str(row.get("details_ru", ""))
            details_ru_lines = [normalize_text(x) for x in details_ru_raw.splitlines()]
            details_ru = "\n".join([line for line in details_ru_lines if line]).strip()
            if headline_ru:
                items[idx]["headline_ru"] = headline_ru
                done.add(idx)
            if details_ru:
                items[idx]["details_ru"] = details_ru
        return done

    # A single bad answer (e.g. Claude returning malformed JSON) used to leave
    # that whole batch in English while the other batches were translated,
    # giving a mixed-language digest. Each batch now retries its untranslated
    # items once on the same provider, then once via OpenAI.
    attempt_providers = [provider, provider]
    if provider != "openai" and os.getenv("OPENAI_API_KEY", "").strip():
        attempt_providers.append("openai")

    def run_batch(start: int) -> list[str]:
        """Translate one batch; return the providers that produced translations."""
        batch_no = start // batch_size + 1
        pending = list(range(start, min(start + batch_size, len(items))))
        used: list[str] = []
        for attempt, attempt_provider in enumerate(attempt_providers, 1):
            label = f"news summary batch {batch_no} try {attempt}"
            try:
                rows = summarize_ids(pending, attempt_provider, label)
            except Exception as exc:
                # Always log: silent per-batch failures are exactly how the
                # digest ships in English with no trace in Render logs.
                logger.warning("%s (provider=%s) failed: %s", label, attempt_provider, exc)
                if debug_logs is not None:
                    debug_logs.append(f"Summary {label} ({attempt_provider}) failed ({exc})")
                continue
            done = apply_rows(rows, set(pending))
            if done:
                used.append(attempt_provider)
            pending = [idx for idx in pending if idx not in done]
            if not pending:
                break
            logger.warning(
                "%s (provider=%s): %d item(s) still untranslated", label, attempt_provider, len(pending)
            )
            if debug_logs is not None:
                debug_logs.append(f"Summary {label} ({attempt_provider}): {len(pending)} untranslated")
        if pending:
            logger.warning("news summary batch %d: %d item(s) left in English", batch_no, len(pending))
        return used

    # Batches are independent (each writes its own item indices), so run them
    # concurrently: with slower models (DeepSeek v4-pro) a sequential loop was
    # taking minutes; parallel runs collapse it to roughly one batch's latency.
    starts = list(range(0, len(items), batch_size))
    workers = max(1, min(int(os.getenv("NEWS_SUMMARY_WORKERS", "3")), 6, len(starts)))
    used_providers: set[str] = set()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for used in pool.map(run_batch, starts):
            used_providers.update(used)
    if not used_providers:
        logger.warning("news summary (provider=%s): no batch produced translations", provider)
        if debug_logs is not None:
            debug_logs.append("Summary: failed")
        return None
    # Footer label: "claude", "openai" (full fallback) or "claude+openai".
    result = "+".join(p for p in [provider, "openai"] if p in used_providers)
    if debug_logs is not None:
        debug_logs.append(f"Summary: done via {result}")
    return result


def format_expanded_details(item: dict[str, str]) -> str:
    raw = item.get("details_ru") or item.get("details_en") or ""
    text = raw.strip()
    if not text:
        return "Подробности недоступны."

    if "\n" in text:
        lines = [normalize_text(line) for line in text.splitlines() if normalize_text(line)]
    else:
        lines: list[str] = []
        for sentence in re.split(r"(?<=[.!?])\s+", normalize_text(text)):
            if not sentence:
                continue
            lines.extend(
                textwrap.wrap(
                    sentence,
                    width=72,
                    break_long_words=False,
                    break_on_hyphens=False,
                )
            )
            if len(lines) >= 10:
                break
        if len(lines) < 8:
            lines = textwrap.wrap(
                normalize_text(text),
                width=56,
                break_long_words=False,
                break_on_hyphens=False,
            )
    return "\n".join(lines[:10]) if lines else "Подробности недоступны."

_AI_PROVIDER_WARNED = False


def default_ai_provider() -> str:
    """Provider for every news/digest AI call unless a command picks one.

    NEWS_AI_PROVIDER (claude | openai | deepseek), default claude. Falls back
    to OpenAI when the chosen provider's key is missing so digests keep going.
    """
    global _AI_PROVIDER_WARNED
    wanted = os.getenv("NEWS_AI_PROVIDER", "claude").strip().lower() or "claude"
    if wanted not in AI_PROVIDERS:
        wanted = "claude"
    key_var = {"claude": "ANTHROPIC_API_KEY", "deepseek": "DEEPSEEK_API_KEY", "openai": "OPENAI_API_KEY"}[wanted]
    if wanted != "openai" and not os.getenv(key_var, "").strip() and os.getenv("OPENAI_API_KEY", "").strip():
        if not _AI_PROVIDER_WARNED:
            _AI_PROVIDER_WARNED = True
            logger.warning("NEWS_AI_PROVIDER=%s but %s is not set; using OpenAI", wanted, key_var)
        return "openai"
    return wanted


def resolve_ai_provider(provider: str | None) -> str:
    return provider if provider in AI_PROVIDERS else default_ai_provider()


def _split_chat_messages(messages: list[dict[str, str]]) -> tuple[str, list[dict[str, str]]]:
    """OpenAI-style [{role, content}] -> (system text, Claude messages)."""
    system_parts = [m["content"] for m in messages if m.get("role") == "system"]
    chat = [
        {"role": "assistant" if m.get("role") == "assistant" else "user", "content": m["content"]}
        for m in messages
        if m.get("role") != "system"
    ]
    if not chat:
        chat = [{"role": "user", "content": "Proceed."}]
    return "\n\n".join(system_parts), chat


def call_claude_chat(messages: list[dict[str, str]], stage_label: str = "request") -> str:
    api_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    if not api_key:
        raise ValueError("ANTHROPIC_API_KEY is not set")
    model = os.getenv("ANTHROPIC_MODEL", ANTHROPIC_DEFAULT_MODEL).strip() or ANTHROPIC_DEFAULT_MODEL
    # Summaries/translations are routine work: low effort keeps the hidden
    # thinking (billed as output) small. Raise via ANTHROPIC_EFFORT if needed.
    effort = os.getenv("ANTHROPIC_EFFORT", "low").strip() or "low"
    max_tokens = int(os.getenv("ANTHROPIC_MAX_TOKENS", "16000"))
    timeout_seconds = float(os.getenv("ANTHROPIC_TIMEOUT_SECONDS", "150"))
    system_text, chat = _split_chat_messages(messages)

    # Org-level keys (not created inside a workspace) are rejected with 400
    # unless every request names the workspace; workspace-scoped keys must
    # NOT send the header. ANTHROPIC_WORKSPACE_ID covers the first case.
    workspace_id = os.getenv("ANTHROPIC_WORKSPACE_ID", "").strip()
    default_headers = {"anthropic-workspace-id": workspace_id} if workspace_id else None
    client = anthropic.Anthropic(
        api_key=api_key, timeout=timeout_seconds, max_retries=3, default_headers=default_headers
    )
    request: dict[str, object] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": chat,
        "output_config": {"effort": effort},
    }
    if system_text:
        request["system"] = system_text
    # Server-side refusal fallback: if a safety classifier declines a batch
    # (news text can trip them), the API re-runs it on a fallback model inside
    # the same call. Not supported on Haiku. ANTHROPIC_FALLBACK=0 disables.
    use_fallback = env_flag("ANTHROPIC_FALLBACK", True) and "haiku" not in model
    try:
        if use_fallback:
            response = client.beta.messages.create(
                betas=["server-side-fallback-2026-07-01"], fallbacks="default", **request
            )
        else:
            response = client.messages.create(**request)
    except anthropic.RateLimitError as exc:
        raise ValueError(f"Claude 429 at {stage_label}: {exc.message}") from exc
    except anthropic.APIStatusError as exc:
        hint = ""
        if "workspace" in str(exc.message).lower():
            hint = " [set ANTHROPIC_WORKSPACE_ID or use a key created inside a workspace]"
        raise ValueError(f"Claude {exc.status_code} at {stage_label}: {exc.message[:220]}{hint}") from exc
    except anthropic.APITimeoutError as exc:
        raise ValueError(f"Claude timeout at {stage_label} ({timeout_seconds:.0f}s): {exc}") from exc
    except anthropic.APIConnectionError as exc:
        raise ValueError(f"Claude connection error at {stage_label}: {exc}") from exc

    if response.stop_reason == "refusal":
        details = getattr(response, "stop_details", None)
        category = getattr(details, "category", None) if details else None
        raise ValueError(f"Claude refused at {stage_label} (category={category})")
    if response.stop_reason == "max_tokens":
        logger.warning("Claude response truncated by max_tokens (%d) at %s", max_tokens, stage_label)
    if getattr(response, "model", None) and response.model != model:
        logger.info("Claude fallback served %s by %s", stage_label, response.model)
    text = "".join(block.text for block in response.content if block.type == "text").strip()
    if not text:
        raise ValueError(f"Claude returned no text at {stage_label} (stop_reason={response.stop_reason})")
    return text


def call_openai_chat(
    messages: list[dict[str, str]],
    temperature: float = 0.2,
    stage_label: str = "request",
    provider: str | None = None,
) -> str:
    provider = resolve_ai_provider(provider)
    if provider == "claude":
        return call_claude_chat(messages, stage_label=stage_label)
    if provider == "deepseek":
        api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
        if not api_key:
            raise ValueError("DEEPSEEK_API_KEY is not set")
        api_url = DEEPSEEK_CHAT_COMPLETIONS_URL
        model = os.getenv("DEEPSEEK_MODEL", "deepseek-v4-flash")
        provider_label = "DeepSeek"
    else:
        api_key = os.getenv("OPENAI_API_KEY", "").strip()
        if not api_key:
            raise ValueError("OPENAI_API_KEY is not set")
        api_url = OPENAI_CHAT_COMPLETIONS_URL
        model = os.getenv("OPENAI_MODEL", "gpt-5.6-terra")
        provider_label = "OpenAI"
    is_openai_reasoning = provider != "deepseek" and model.startswith(
        ("gpt-6", "gpt-5", "o1", "o3", "o4")
    )
    timeout_seconds = int(os.getenv("OPENAI_TIMEOUT_SECONDS", "40"))
    if is_openai_reasoning:
        # gpt-5.6/gpt-6 think before answering; a summary batch can take well
        # over the 40s that was tuned for gpt-4o-mini.
        timeout_seconds = max(timeout_seconds, 120)
    if provider == "deepseek":
        # DeepSeek v4-pro regularly needs over a minute per summary batch;
        # the OpenAI-sized timeout made every batch die and ship English text.
        timeout_seconds = int(os.getenv("DEEPSEEK_TIMEOUT_SECONDS", str(max(timeout_seconds, 150))))
    max_attempts = int(os.getenv("OPENAI_MAX_RETRIES", "3"))
    max_attempts = max(1, min(max_attempts, 5))
    # Reasoning models spend part of the budget on hidden thinking, so give
    # them more room than the 2200 tokens that fit gpt-4o-mini's visible JSON.
    max_tokens = int(os.getenv("OPENAI_MAX_TOKENS", "6000" if is_openai_reasoning else "2200"))
    if provider == "deepseek":
        # V4 models think by default (effort high): hidden reasoning ate the
        # 2200-token budget, truncating the JSON mid-string. Our calls are
        # summarize/score tasks that don't need thinking, so turn it off and
        # give the visible answer a larger budget.
        max_tokens = int(os.getenv("DEEPSEEK_MAX_TOKENS", "4000"))
    payload = {
        "model": model,
        "messages": messages,
    }
    if provider == "deepseek":
        payload["temperature"] = temperature
        payload["max_tokens"] = max_tokens
        if env_flag("DEEPSEEK_THINKING", False):
            payload["thinking"] = {"type": "enabled"}
        else:
            payload["thinking"] = {"type": "disabled"}
    # Reasoning models (gpt-6*, gpt-5*, o1/o3/o4*) reject "max_tokens" and any
    # temperature other than the default, and part of their token budget
    # goes to hidden reasoning before the visible answer.
    elif is_openai_reasoning:
        payload["max_completion_tokens"] = max_tokens
        reasoning_effort = os.getenv("OPENAI_REASONING_EFFORT", "low").strip()
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
    else:
        payload["temperature"] = temperature
        payload["max_tokens"] = max_tokens

    for attempt in range(max_attempts):
        try:
            response = requests.post(
                api_url,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=timeout_seconds,
            )
        except requests.exceptions.Timeout as exc:
            if attempt < (max_attempts - 1):
                time_module.sleep(1.5 * (attempt + 1))
                continue
            raise ValueError(
                f"{provider_label} timeout at {stage_label} after {max_attempts} attempts "
                f"({timeout_seconds}s each): {exc}"
            ) from exc
        except requests.exceptions.RequestException as exc:
            if attempt < (max_attempts - 1):
                time_module.sleep(1.5 * (attempt + 1))
                continue
            raise ValueError(f"{provider_label} request error at {stage_label}: {exc}") from exc

        if response.status_code == 429:
            retry_after_raw = response.headers.get("Retry-After", "").strip()
            try:
                retry_after = float(retry_after_raw) if retry_after_raw else 0.0
            except ValueError:
                retry_after = 0.0
            if attempt < (max_attempts - 1):
                wait_seconds = max(retry_after, 2.0 * (attempt + 1))
                time_module.sleep(wait_seconds)
                continue
            raise ValueError(f"{provider_label} 429 at {stage_label}: {response.text[:220]}")

        if not response.ok:
            raise ValueError(
                f"{provider_label} {response.status_code} at {stage_label}: {response.text[:220]}"
            )

        data = response.json()
        choice = data["choices"][0]
        if choice.get("finish_reason") == "length":
            logger.warning(
                "%s response truncated by max_tokens (%d) at %s",
                provider_label,
                max_tokens,
                stage_label,
            )
        return choice["message"]["content"].strip()

    raise ValueError(f"{provider_label} request failed after retries")


def filter_items_by_relevance(
    category: str,
    items: list[dict[str, str]],
    count: int,
    provider: str | None,
    debug_logs: list[str] | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Score candidates with the AI and keep the `count` most relevant.

    Returns (kept, rejected). On any AI failure falls back to the `count`
    freshest items (the pre-filter behaviour) and rejects nothing.
    """
    cfg = NEWS_AI_FILTERS.get(category)
    if not cfg or len(items) <= 0:
        return items[:count], []
    min_score = int(cfg.get("min_score", 6))
    payload = [
        {
            "id": idx,
            "headline": item.get("headline_en", ""),
            "summary": str(item.get("details_en", ""))[:300],
            "source": item.get("source", ""),
        }
        for idx, item in enumerate(items)
    ]
    messages = [
        {
            "role": "system",
            "content": (
                f"You curate the '{category}' section of a daily news digest for an "
                "investor. Score each item 0-10 for relevance. "
                f"{cfg['criteria']} "
                'Return strict JSON only: {"items":[{"id":0,"score":7}]}. '
                "Score every id exactly once. No markdown."
            ),
        },
        {"role": "user", "content": json.dumps({"items": payload}, ensure_ascii=False)},
    ]
    try:
        text = call_openai_chat(
            messages, temperature=0.0, stage_label=f"{category} relevance filter", provider=provider
        )
        raw = parse_json_payload(text)
        rows = raw.get("items", []) if isinstance(raw, dict) else []
        scores: dict[int, float] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                scores[int(row["id"])] = float(row["score"])
            except (KeyError, TypeError, ValueError):
                continue
        if not scores:
            raise ValueError("no scores in response")
    except Exception as exc:
        logger.warning("news %s relevance filter failed, keeping freshest: %s", category, exc)
        if debug_logs is not None:
            debug_logs.append(f"Filter {category}: failed ({exc}), kept freshest {count}")
        return items[:count], []

    # Unscored items count as neutral (min_score) so a partial answer does not
    # silently drop them; ties keep feed order (freshest first).
    ranked = sorted(
        enumerate(items), key=lambda pair: (-scores.get(pair[0], float(min_score)), pair[0])
    )
    kept = [item for idx, item in ranked if scores.get(idx, min_score) >= min_score][:count]
    kept_ids = {id(item) for item in kept}
    rejected = [item for item in items if id(item) not in kept_ids]
    if debug_logs is not None:
        debug_logs.append(
            f"Filter {category}: scored {len(scores)}/{len(items)}, kept {len(kept)}, "
            f"rejected {len(rejected)} (min {min_score})"
        )
        for idx, item in enumerate(items):
            mark = "+" if id(item) in kept_ids else "-"
            debug_logs.append(
                f"  {mark} {scores.get(idx, '?')}: {str(item.get('headline_en', ''))[:80]}"
            )
    return kept, rejected


def fetch_news_items_via_ai(
    debug_mode: bool = False, summary_provider: str | None = None
) -> tuple[list[dict[str, str]], list[str], str | None]:
    now_utc_dt = datetime.now(timezone.utc)
    now_utc = now_utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    now_ts = now_utc_dt.timestamp()
    history = prune_news_history(load_news_history(), now_ts)
    by_category: dict[str, list[dict[str, str]]] = {k: [] for k, _ in NEWS_TARGETS}
    seen: set[str] = set()
    debug_logs: list[str] = []
    if debug_mode:
        debug_logs.append(f"UTC now: {now_utc}")
        debug_logs.append(f"History: {len(history)} items in last {NEWS_HISTORY_HOURS}h")
        debug_logs.append("Cache: miss (forced live fetch)")
    # Niche agentpay goes first: its stories also appear in the broad AI feeds,
    # and whichever category collects an item first wins via the dedup set.
    fetch_order = sorted(NEWS_TARGETS, key=lambda t: t[0] != "agentpay")
    rejected_items: list[dict[str, str]] = []
    for category, count in fetch_order:
        window_hours = AGENTPAY_WINDOW_HOURS if category == "agentpay" else 24
        cutoff = now_ts - window_hours * 3600
        filter_cfg = NEWS_AI_FILTERS.get(category)
        # Filtered categories collect up to `count` per feed and `oversample`x
        # overall, so the AI has a real choice instead of the freshest N.
        collect_target = count * int(filter_cfg.get("oversample", 3)) if filter_cfg else count
        per_feed_cap = count if filter_cfg else collect_target
        if debug_mode:
            debug_logs.append(
                f"RSS: category {category} target {count} window {window_hours}h"
                + (f" (AI filter, collecting up to {collect_target})" if filter_cfg else "")
            )
        feeds = NEWS_RSS_FEEDS.get(category, [])
        collected: list[dict[str, str]] = []
        for feed_url in feeds:
            if len(collected) >= collect_target:
                break
            taken_from_feed = 0
            try:
                xml_text = get_url_text(feed_url)
                feed_items = parse_news_feed_items(xml_text, category, feed_url)
                if category == "agentpay":
                    feed_items = [
                        item
                        for item in feed_items
                        if AGENTPAY_KEYWORD_RE.search(
                            f"{item['headline_en']} {item['details_en']}"
                        )
                    ]
                fresh_items: list[dict[str, str]] = []
                for item in feed_items:
                    published_raw = item.pop("_published_dt", "")
                    published_dt = parse_feed_datetime(published_raw)
                    if not published_dt:
                        continue
                    if published_dt.timestamp() < cutoff:
                        continue
                    fp = news_item_fingerprint(item)
                    if fp in seen or fp in history:
                        continue
                    seen.add(fp)
                    item["_ts"] = str(published_dt.timestamp())
                    fresh_items.append(item)
                fresh_items.sort(key=lambda x: float(x.get("_ts", "0")), reverse=True)
                for item in fresh_items:
                    if len(collected) >= collect_target or taken_from_feed >= per_feed_cap:
                        break
                    item.pop("_ts", None)
                    collected.append(item)
                    taken_from_feed += 1
                if debug_mode:
                    debug_logs.append(
                        f"RSS: {category} from {feed_url} +{len(fresh_items)} "
                        f"(have={len(collected)}/{collect_target})"
                    )
            except Exception as exc:
                if debug_mode:
                    debug_logs.append(f"RSS: {category} source failed {feed_url} ({exc})")
                continue
        if filter_cfg and collected:
            kept, rejected = filter_items_by_relevance(
                category, collected, count, summary_provider, debug_logs if debug_mode else None
            )
            rejected_items.extend(rejected)
            by_category[category] = kept
        else:
            by_category[category] = collected[:count]

    final_items: list[dict[str, str]] = []
    for category, count in NEWS_TARGETS:
        final_items.extend(by_category[category][:count])

    used_provider = summarize_news_best_effort(
        final_items, debug_logs if debug_mode else None, provider=summary_provider
    )

    if debug_mode:
        counts = ", ".join(f"{cat}={len(by_category[cat])}" for cat, _ in NEWS_TARGETS)
        debug_logs.append(f"Final items: {counts}, total={len(final_items)}")

    if not final_items:
        raise NewsFetchError("No fresh RSS items from last 24h", debug_logs)

    with STATE_LOCK:
        history = prune_news_history(load_news_history(), now_ts)
        for item in final_items + rejected_items:
            history[news_item_fingerprint(item)] = now_ts
        save_news_history(history)

    return final_items, debug_logs, used_provider


RICH_MAX_TEXT_CHARS = 30000  # Bot API limit is 32,768; keep headroom
RICH_MAX_BLOCKS = 480  # Bot API limit is 500 incl. nested


def _detail_paragraphs(item: dict[str, str]) -> list[str]:
    """The story retelling as natural paragraphs (no hard wrapping)."""
    raw = str(item.get("details_ru") or item.get("details_en") or "").strip()
    if not raw:
        return ["Подробности недоступны."]
    parts = [normalize_text(line) for line in raw.splitlines()]
    return [p for p in parts if p][:10] or ["Подробности недоступны."]


def build_news_rich(items: list[dict[str, str]], footer: str) -> dict | None:
    """InputRichMessage for the digest: a heading per category and one
    collapsible `details` block per story (headline visible, retelling and
    link inside). None when it would exceed the rich-message limits."""
    blocks: list[dict] = [{"type": "heading", "size": 2, "text": "📰 Новости"}]
    block_count = 1
    text_chars = len("📰 Новости")
    current_cat = None
    for item in items:
        raw_cat = item.get("category", "news")
        cat = NEWS_CATEGORY_LABELS.get(raw_cat, raw_cat.capitalize())
        if cat != current_cat:
            blocks.append({"type": "heading", "size": 3, "text": cat})
            block_count += 1
            text_chars += len(cat)
            current_cat = cat
        headline = str(item.get("headline_ru") or item.get("headline_en") or "").strip()
        meta = f" · {item.get('source', '')}, {item.get('published_at', '')}"
        inner = [{"type": "paragraph", "text": para} for para in _detail_paragraphs(item)]
        inner.append(
            {"type": "paragraph", "text": [{"type": "url", "text": "Источник ↗", "url": item["url"]}]}
        )
        blocks.append(
            {
                "type": "details",
                "summary": [{"type": "bold", "text": headline}, meta],
                "blocks": inner,
            }
        )
        block_count += 1 + len(inner)
        text_chars += len(headline) + len(meta) + sum(len(b["text"]) for b in inner[:-1]) + 10
    blocks.append({"type": "footer", "text": footer})
    block_count += 1
    text_chars += len(footer)
    if block_count > RICH_MAX_BLOCKS or text_chars > RICH_MAX_TEXT_CHARS:
        logger.warning("news rich payload too big (%d blocks, %d chars), HTML only", block_count, text_chars)
        return None
    return {"blocks": blocks, "skip_entity_detection": True}


def build_news_block(
    force_refresh: bool = False,
    debug_mode: bool = False,
    use_spoilers: bool = False,
    summary_provider: str | None = None,
) -> str:
    ttl = int(os.getenv("NEWS_CACHE_TTL_SECONDS", "300"))
    fallback_ttl = int(os.getenv("NEWS_FALLBACK_CACHE_TTL_SECONDS", "120"))
    now_ts = datetime.now(timezone.utc).timestamp()
    mode_key = "html" if (use_spoilers and not debug_mode) else "plain"
    # Provider is part of the key so the 20:00 DeepSeek run never reuses a
    # digest summarized by OpenAI minutes earlier (and vice versa).
    summary_provider = resolve_ai_provider(summary_provider)
    cache_key = f"{mode_key}:{summary_provider}"
    cached_entry = NEWS_CACHE.get(cache_key)
    if (
        not force_refresh
        and isinstance(cached_entry, dict)
        and cached_entry.get("content")
        and float(cached_entry.get("expires_at", 0.0)) > now_ts
    ):
        cached = str(cached_entry["content"])
        if debug_mode:
            return f"News service (debug):\n- Cache: hit\n\n{cached}"
        return with_rich(cached, cached_entry.get("rich"))

    try:
        ai_items, debug_logs, used_provider = fetch_news_items_via_ai(
            debug_mode=debug_mode, summary_provider=summary_provider
        )
        # Footer shows who actually translated, not who was asked.
        if used_provider is None:
            ai_label = f"none ({summary_provider} failed, untranslated)"
        elif "+" in used_provider:
            ai_label = f"{used_provider} (partial fallback)"
        elif used_provider != summary_provider:
            ai_label = f"{used_provider} (fallback, {summary_provider} failed)"
        else:
            ai_label = used_provider
        if debug_mode:
            lines = ["News service (debug):"]
            for log in debug_logs:
                lines.append(f"- {log}")
            lines.append("")
            lines.append("News digest:")
        else:
            lines = ["News digest:"]
        max_items = sum(count for _, count in NEWS_TARGETS)
        for item in ai_items[:max_items]:
            raw_cat = item.get("category", "news")
            cat = NEWS_CATEGORY_LABELS.get(raw_cat, raw_cat.capitalize())
            expanded_details = format_expanded_details(item)
            if use_spoilers and not debug_mode:
                lines.append(
                    f"• <b>[{html_escape(cat)}] {html_escape(item['headline_ru'])}</b> "
                    f"({html_escape(item['source'])}, {html_escape(item['published_at'])})"
                )
                lines.append(
                    f"<blockquote expandable>{html_escape(expanded_details)}</blockquote>"
                )
                safe_url = html_escape(item["url"], quote=True)
                lines.append(f'<a href="{safe_url}">Source link</a>')
            else:
                lines.append(
                    f"- [{cat}] {item['headline_ru']} ({item['source']}, {item['published_at']})"
                )
                lines.append(expanded_details)
                lines.append(item["url"])
            lines.append("")

        footer = f"Updated: {format_cyprus_time(datetime.now(timezone.utc))} | AI: {ai_label}"
        lines.append("")
        lines.append(footer)
        content = "\n".join(lines)
        rich = (
            build_news_rich(ai_items[:max_items], footer)
            if use_spoilers and not debug_mode and ai_items
            else None
        )
        NEWS_CACHE[cache_key] = {
            "content": content,
            "rich": rich,
            "expires_at": now_ts + max(ttl, 60),
            "updated_at": now_ts,
        }
        return with_rich(content, rich)
    except Exception as exc:
        lines = [f"News AI: fallback ({exc})"]
        if isinstance(exc, NewsFetchError) and debug_mode and exc.debug_logs:
            lines.append("")
            lines.append("News service (debug):")
            for log in exc.debug_logs:
                lines.append(f"- {log}")
        lines.append("")
        lines.append(f"Updated: {format_cyprus_time(datetime.now(timezone.utc))}")
        content = "\n".join(lines)
        NEWS_CACHE[cache_key] = {
            "content": content,
            "expires_at": now_ts + max(fallback_ttl, 30),
            "updated_at": now_ts,
        }
        return content


# ── /hot: most-discussed stories ─────────────────────────────────────────────


def ru_plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    if 11 <= n <= 14:
        return many
    d = n % 10
    if d == 1:
        return one
    if 2 <= d <= 4:
        return few
    return many


def _title_tokens(title: str) -> set[str]:
    words = re.findall(r"[a-z0-9']+", title.lower())
    return {w for w in words if len(w) >= 3 and w not in HOT_TITLE_STOPWORDS}


def _same_story(tokens_a: set[str], tokens_b: set[str]) -> bool:
    if not tokens_a or not tokens_b:
        return False
    inter = len(tokens_a & tokens_b)
    overlap = inter / min(len(tokens_a), len(tokens_b))
    # Different outlets word the same event differently; 3+ shared significant
    # words (or 2+ covering most of the shorter headline) is a solid match.
    return inter >= 3 or (inter >= 2 and overlap >= 0.6)


def _fetch_hot_feed(category: str, feed_url: str) -> list[dict[str, str]]:
    try:
        xml_text = get_url_text(feed_url)
        return parse_news_feed_items(xml_text, category, feed_url)
    except Exception as exc:
        logger.warning("hot feed %s failed: %s", feed_url, exc)
        return []


def collect_hot_items() -> list[dict[str, str]]:
    cutoff = datetime.now(timezone.utc).timestamp() - HOT_WINDOW_HOURS * 3600
    tasks = [(cat, url) for cat, urls in HOT_RSS_FEEDS.items() for url in urls]
    items: list[dict[str, str]] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        for feed_items in pool.map(lambda t: _fetch_hot_feed(*t), tasks):
            items.extend(feed_items)

    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for item in items:
        pub_raw = item.pop("_published_dt", "")
        pub_dt = parse_feed_datetime(pub_raw)
        if not pub_dt or pub_dt.timestamp() < cutoff:
            continue
        fp = news_item_fingerprint(item)
        if fp in seen:
            continue
        seen.add(fp)
        item["_ts"] = str(pub_dt.timestamp())
        out.append(item)
    return out


def cluster_hot_items(items: list[dict[str, str]]) -> list[dict]:
    """Group items into story clusters by headline token similarity."""
    clusters: list[dict] = []
    for item in items:
        tokens = _title_tokens(item.get("headline_en", ""))
        target = None
        for cluster in clusters:
            if any(_same_story(tokens, member) for member in cluster["token_sets"]):
                target = cluster
                break
        if target is None:
            target = {"items": [], "token_sets": []}
            clusters.append(target)
        target["items"].append(item)
        target["token_sets"].append(tokens)

    for cluster in clusters:
        cluster["sources"] = {i.get("source", "") for i in cluster["items"]}
        cluster["newest_ts"] = max(float(i.get("_ts", "0")) for i in cluster["items"])
    return clusters


def build_hot_news_block(force_refresh: bool = False, use_spoilers: bool = False) -> str:
    ttl = int(os.getenv("NEWS_CACHE_TTL_SECONDS", "300"))
    fallback_ttl = int(os.getenv("NEWS_FALLBACK_CACHE_TTL_SECONDS", "120"))
    now_ts = datetime.now(timezone.utc).timestamp()
    cache_key = "hot_html" if use_spoilers else "hot_plain"
    cached_entry = NEWS_CACHE.get(cache_key)
    if (
        not force_refresh
        and isinstance(cached_entry, dict)
        and cached_entry.get("content")
        and float(cached_entry.get("expires_at", 0.0)) > now_ts
    ):
        return str(cached_entry["content"])

    try:
        items = collect_hot_items()
        if not items:
            raise NewsFetchError(f"нет свежих новостей за последние {HOT_WINDOW_HOURS}ч")

        clusters = cluster_hot_items(items)
        clusters.sort(
            key=lambda c: (len(c["sources"]), len(c["items"]), c["newest_ts"]),
            reverse=True,
        )
        top = clusters[:HOT_TARGET_COUNT]

        # One representative (freshest item) per cluster; translated as a batch.
        reps = [
            max(c["items"], key=lambda x: float(x.get("_ts", "0"))) for c in top
        ]
        summarize_news_best_effort(reps)

        lines = [f"🔥 Самые обсуждаемые ({HOT_WINDOW_HOURS}ч):", ""]
        for idx, (cluster, rep) in enumerate(zip(top, reps), 1):
            n_src = len(cluster["sources"])
            icon = HOT_CATEGORY_ICONS.get(rep.get("category", ""), "📰")
            headline = rep.get("headline_ru") or rep.get("headline_en", "")
            src_label = f"{n_src} {ru_plural(n_src, 'источник', 'источника', 'источников')}"
            details = format_expanded_details(rep)

            # Newest link per distinct source, capped to keep messages compact.
            newest_per_source: dict[str, dict[str, str]] = {}
            for member in sorted(
                cluster["items"], key=lambda x: float(x.get("_ts", "0")), reverse=True
            ):
                newest_per_source.setdefault(member.get("source", ""), member)
            link_items = list(newest_per_source.items())[:4]

            if use_spoilers:
                lines.append(f"{idx}. {icon} <b>{html_escape(headline)}</b> — {src_label}")
                lines.append(f"<blockquote expandable>{html_escape(details)}</blockquote>")
                lines.append(
                    " · ".join(
                        f'<a href="{html_escape(member["url"], quote=True)}">{html_escape(source)}</a>'
                        for source, member in link_items
                    )
                )
            else:
                lines.append(f"{idx}. {icon} {headline} — {src_label}")
                lines.append(details)
                for source, member in link_items:
                    lines.append(f"{source}: {member['url']}")
            lines.append("")

        lines.append(f"Updated: {format_cyprus_time(datetime.now(timezone.utc))}")
        content = "\n".join(lines)
        NEWS_CACHE[cache_key] = {
            "content": content,
            "expires_at": now_ts + max(ttl, 60),
            "updated_at": now_ts,
        }
        return content
    except Exception as exc:
        content = (
            f"Обсуждаемые новости: временно недоступно ({exc})\n\n"
            f"Updated: {format_cyprus_time(datetime.now(timezone.utc))}"
        )
        NEWS_CACHE[cache_key] = {
            "content": content,
            "expires_at": now_ts + max(fallback_ttl, 30),
            "updated_at": now_ts,
        }
        return content


# ── /ideas: Smart Money (13F + analysts) ────────────────────────────────────


_EDGAR_UA_WARNED = False


def _edgar_headers() -> dict[str, str]:
    # SEC's fair-access policy: User-Agent must name the app and a contact
    # e-mail ("App Name admin@example.com"). A URL instead of an e-mail is
    # rejected with 403 "Undeclared Automated Tool", which is what the old
    # default (GitHub link) started getting in late Sept 2026.
    global _EDGAR_UA_WARNED
    ua = os.getenv("EDGAR_USER_AGENT", "").strip() or "fear-greed-telegram-bot/1.0 contact@example.com"
    if "@" not in ua and not _EDGAR_UA_WARNED:
        _EDGAR_UA_WARNED = True
        logger.warning("EDGAR_USER_AGENT has no contact e-mail; SEC may answer 403: %r", ua)
    return {
        "User-Agent": ua,
        "Accept": "application/json,text/xml,*/*",
        "Accept-Encoding": "gzip, deflate",
    }


def _edgar_get(url: str) -> requests.Response:
    time_module.sleep(0.15)  # stay far below SEC's 10 req/s limit
    response = requests.get(url, headers=_edgar_headers(), timeout=HTTP_TIMEOUT_LONG)
    if response.status_code == 403:
        # SEC's 403 page says *why* (undeclared tool vs. edge/IP block);
        # surface a snippet so /ideas and the logs show the real cause.
        snippet = re.sub(r"<[^>]+>", " ", response.text or "")
        snippet = re.sub(r"\s+", " ", snippet).strip()[:160]
        raise ValueError(f"SEC 403 for {url}: {snippet or 'empty body'}")
    response.raise_for_status()
    return response


def _fund_latest_13f_filings(cik: str) -> tuple[str, list[dict[str, str]]]:
    """Return (fund_name, [latest filing, previous-period filing]).

    Amendments (13F-HR/A) share the period with the original; per period we
    keep the most recently filed document.
    """
    data = _edgar_get(EDGAR_SUBMISSIONS_URL.format(cik=cik)).json()
    name = str(data.get("name") or IDEAS_FUNDS.get(cik, cik)).title()
    recent = data.get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    rows = []
    for i in range(len(forms)):
        if not str(forms[i]).startswith("13F-HR"):
            continue
        filed = str(recent["filingDate"][i])
        period = str(recent["reportDate"][i] or "").strip()
        if not period:
            # EDGAR sometimes publishes the newest filing without reportDate;
            # a 13F always covers the quarter that ended before it was filed.
            period = _quarter_end_before(filed)
        rows.append({"acc": recent["accessionNumber"][i], "period": period, "filed": filed})
    by_period: dict[str, dict[str, str]] = {}
    for row in rows:  # rows come newest-filed first
        by_period.setdefault(row["period"], row)
    periods = sorted(by_period, reverse=True)[:2]
    return name, [by_period[p] for p in periods]


def _quarter_end_before(iso_date: str) -> str:
    """Last calendar quarter end strictly before the given date."""
    d = datetime.strptime(iso_date, "%Y-%m-%d").date()
    quarter_ends = [(3, 31), (6, 30), (9, 30), (12, 31)]
    candidates = [datetime(d.year, m, day).date() for m, day in quarter_ends]
    candidates.append(datetime(d.year - 1, 12, 31).date())
    return max(q for q in candidates if q < d).isoformat()


def _13f_deadline(period_end: str):
    """Filing deadline for a 13F covering `period_end` (weekends roll forward;
    US holidays are not modelled, the catch-up window absorbs them)."""
    deadline = datetime.strptime(period_end, "%Y-%m-%d").date() + timedelta(days=IDEAS_13F_DEADLINE_DAYS)
    while deadline.weekday() >= 5:
        deadline += timedelta(days=1)
    return deadline


def _latest_due_13f_period(today=None) -> tuple[str, object]:
    """(period, deadline) of the newest quarter whose 13F deadline is over.

    "Over" starts the day after the deadline: EDGAR dates filings sent after
    17:30 ET with the next business day."""
    today = today or datetime.now(EDGAR_TZ).date()
    period = _quarter_end_before(today.isoformat())
    while today <= _13f_deadline(period):
        period = _quarter_end_before(period)
    return period, _13f_deadline(period)


def _pending_13f_period(newest: str, today=None) -> tuple[str, object] | None:
    """(period, deadline) of a quarter newer than `newest` whose 13F is still
    within its filing window, if any."""
    today = today or datetime.now(EDGAR_TZ).date()
    period = _quarter_end_before(today.isoformat())
    if period > newest and today <= _13f_deadline(period):
        return period, _13f_deadline(period)
    return None


def _ideas_universe_refresh_reason(universe: dict | None, now_ts: float, today=None) -> str | None:
    """Why the 13F universe should be rebuilt now, or None to keep it."""
    if universe is None:
        return "no universe yet"
    age_s = now_ts - float(universe.get("built_at", 0))
    if age_s > IDEAS_UNIVERSE_MAX_AGE_DAYS * 86400:
        return f"older than {IDEAS_UNIVERSE_MAX_AGE_DAYS} days"
    if age_s < IDEAS_UNIVERSE_RETRY_HOURS * 3600:
        return None
    today = today or datetime.now(EDGAR_TZ).date()
    due, deadline = _latest_due_13f_period(today)
    if (today - deadline).days > IDEAS_13F_CATCHUP_DAYS:
        return None
    funds = universe.get("funds") or []
    behind = [str(f.get("name", "?")) for f in funds if str(f.get("period", "")) < due]
    if behind or not funds:
        return f"13F for {due} was due {deadline}; old quarter: {', '.join(behind) or 'all'}"
    return None


def _fix_13f_units(holdings: dict[str, dict[str, object]], label: str) -> dict[str, dict[str, object]]:
    """Rescale a filing reported in thousands of dollars to whole dollars."""
    total = sum(float(e.get("value") or 0.0) for e in holdings.values())
    if holdings and 0 < total < IDEAS_THOUSANDS_THRESHOLD_USD:
        logger.info("ideas: %s 13F total %.0f looks like thousands, rescaling x1000", label, total)
        for e in holdings.values():
            e["value"] = float(e.get("value") or 0.0) * 1000.0
    return holdings


def _parse_13f_infotable(xml_text: str) -> dict[str, dict[str, object]]:
    """Aggregate a 13F information table into {cusip: {issuer, value, shares}}.

    Namespace-agnostic (funds use different xmlns prefixes); derivative rows
    (putCall) are skipped; multiple rows per CUSIP (split voting authority)
    are summed.
    """
    root = ET.fromstring(xml_text)
    holdings: dict[str, dict[str, object]] = {}
    for table in root.iter():
        if not table.tag.lower().endswith("infotable"):
            continue
        fields: dict[str, str] = {}
        for child in table.iter():
            tag = child.tag.rsplit("}", 1)[-1].lower()
            if child.text and child.text.strip() and tag not in fields:
                fields[tag] = child.text.strip()
        if fields.get("putcall"):
            continue
        cusip = fields.get("cusip", "").upper()
        if not cusip:
            continue
        try:
            value = float(fields.get("value", "0"))
        except ValueError:
            value = 0.0
        try:
            shares = float(fields.get("sshprnamt", "0"))
        except ValueError:
            shares = 0.0
        entry = holdings.setdefault(
            cusip, {"issuer": fields.get("nameofissuer", cusip), "value": 0.0, "shares": 0.0}
        )
        entry["value"] = float(entry["value"]) + value
        entry["shares"] = float(entry["shares"]) + shares
    return holdings


def _fetch_13f_holdings(cik: str, acc: str) -> dict[str, dict[str, object]]:
    base = EDGAR_ARCHIVES_URL.format(cik_int=str(int(cik)), acc=acc.replace("-", ""))
    index = _edgar_get(base + "index.json").json()
    xml_name = None
    for item in index.get("directory", {}).get("item", []):
        low = str(item.get("name", "")).lower()
        if not low.endswith(".xml") or "primary_doc" in low:
            continue
        xml_name = item["name"]
        if "infotable" in low or "form13f" in low:
            break
    if not xml_name:
        raise ValueError(f"13F info table xml not found in {base}")
    return _parse_13f_infotable(_edgar_get(base + xml_name).text)


def _diff_13f(
    cur: dict[str, dict[str, object]], prev: dict[str, dict[str, object]]
) -> tuple[list[dict], list[dict]]:
    buys: list[dict] = []
    sells: list[dict] = []
    for cusip, cur_e in cur.items():
        prev_e = prev.get(cusip)
        if prev_e is None:
            buys.append({"cusip": cusip, **cur_e, "action": "new", "pct": None})
            continue
        prev_shares = float(prev_e.get("shares", 0.0))
        if prev_shares <= 0:
            continue
        pct = (float(cur_e["shares"]) - prev_shares) / prev_shares * 100
        if pct >= IDEAS_CHANGE_PCT:
            buys.append({"cusip": cusip, **cur_e, "action": "increased", "pct": pct})
        elif pct <= -IDEAS_CHANGE_PCT:
            sells.append({"cusip": cusip, **cur_e, "action": "decreased", "pct": pct})
    for cusip, prev_e in prev.items():
        if cusip not in cur:
            sells.append({"cusip": cusip, **prev_e, "action": "exited", "pct": None})
    return buys, sells


def _map_cusips_to_tickers(cusips: list[str]) -> dict[str, str]:
    api_key = os.getenv("OPENFIGI_API_KEY", "").strip()
    headers = {"Content-Type": "application/json"}
    batch_size = 100 if api_key else 8
    if api_key:
        headers["X-OPENFIGI-APIKEY"] = api_key
    out: dict[str, str] = {}
    for start in range(0, len(cusips), batch_size):
        chunk = cusips[start : start + batch_size]
        jobs = [{"idType": "ID_CUSIP", "idValue": c, "exchCode": "US"} for c in chunk]
        try:
            response = requests.post(
                OPENFIGI_MAPPING_URL, json=jobs, headers=headers, timeout=HTTP_TIMEOUT_SHORT
            )
            if response.status_code == 429:
                time_module.sleep(15)
                response = requests.post(
                    OPENFIGI_MAPPING_URL, json=jobs, headers=headers, timeout=HTTP_TIMEOUT_SHORT
                )
            response.raise_for_status()
            for cusip, result in zip(chunk, response.json()):
                rows = result.get("data") or []
                ticker = str(rows[0].get("ticker", "")).strip() if rows else ""
                if ticker:
                    out[cusip] = ticker
        except Exception as exc:
            logger.warning("openfigi batch %d failed: %s", start // batch_size + 1, exc)
        time_module.sleep(0.3 if api_key else 3.0)  # free tier: 25 req/min
    return out


_ISSUER_NOISE_RE = re.compile(
    r"\b(CL|CLASS|SER|SERIES)\s*[A-C]\b|\b(COM|COMMON|NEW|SHS|ORD|ADR|ADS|STK|INC|CORP|CO|LTD|PLC|HLDGS?|HOLDINGS?|THE)\b"
    r"|[^A-Z0-9 ]"
)


def _normalize_issuer(name: str) -> str:
    """'ALPHABET INC CL C' -> 'ALPHABET'; used to fold share classes together."""
    cleaned = _ISSUER_NOISE_RE.sub(" ", name.upper())
    return " ".join(cleaned.split())


def _merge_share_classes(candidates: dict[str, dict]) -> dict[str, dict]:
    """Fold GOOG/GOOGL-style share classes into one economic idea.

    Candidates with the same normalized issuer are merged under the CUSIP of
    the biggest position; a fund present in several classes contributes one
    action with summed value/weight, so it is not double-counted."""
    by_issuer: dict[str, list[str]] = {}
    for cusip, entry in candidates.items():
        key = _normalize_issuer(str(entry.get("issuer", ""))) or cusip
        by_issuer.setdefault(key, []).append(cusip)

    def _total(cusip: str) -> float:
        return sum(float(a.get("value") or 0.0) for a in candidates[cusip]["actions"])

    merged: dict[str, dict] = {}
    for cusips in by_issuer.values():
        if len(cusips) == 1:
            merged[cusips[0]] = candidates[cusips[0]]
            continue
        cusips = sorted(cusips, key=_total, reverse=True)
        main = dict(candidates[cusips[0]])
        main["tickers"] = [str(candidates[c].get("ticker") or "") for c in cusips if candidates[c].get("ticker")]
        by_fund: dict[str, dict] = {}
        for c in cusips:
            for a in candidates[c]["actions"]:
                key = str(a.get("cik") or a.get("fund"))
                if key not in by_fund:
                    by_fund[key] = dict(a)
                    continue
                kept = by_fund[key]
                for field in ("value", "weight", "prev_weight"):
                    kept[field] = float(kept.get(field) or 0.0) + float(a.get(field) or 0.0)
                # NEW in one class + increase in another: it is an increase of
                # an existing Alphabet stake, report it that way.
                if "increased" in (kept.get("action"), a.get("action")):
                    kept["action"] = "increased"
                    kept["pct"] = kept.get("pct") if kept.get("pct") is not None else a.get("pct")
        main["actions"] = sorted(by_fund.values(), key=lambda a: -float(a.get("value") or 0.0))
        merged[cusips[0]] = main
    return merged


def build_ideas_universe() -> dict:
    """Rebuild the candidate universe from the funds' two latest 13F filings."""
    candidates: dict[str, dict] = {}
    exits: dict[str, dict] = {}
    funds_meta: list[dict[str, str]] = []
    last_error: Exception | None = None
    fund_rows: list[tuple[str, str, str, list[dict[str, str]]]] = []
    for cik, label in IDEAS_FUNDS.items():
        try:
            name, filings = _fund_latest_13f_filings(cik)
            if len(filings) < 2:
                logger.warning("ideas: %s has <2 13F periods, skipped", label)
                continue
            fund_rows.append((cik, label, name, filings))
        except Exception as exc:
            last_error = exc
            logger.warning("ideas: fund %s (CIK %s) failed: %s", label, cik, exc)

    # Drop funds whose latest 13F is a quarter (or more) behind the pack.
    newest = max((f[3][0]["period"] for f in fund_rows), default="")
    stale_funds: list[dict[str, str]] = []
    active_rows = []
    for cik, label, name, filings in fund_rows:
        try:
            gap_days = (
                datetime.strptime(newest, "%Y-%m-%d") - datetime.strptime(filings[0]["period"], "%Y-%m-%d")
            ).days
        except ValueError:
            gap_days = 0
        if gap_days > IDEAS_STALE_FILING_DAYS:
            logger.warning(
                "ideas: %s latest 13F is %s (newest %s), excluded as stale", label, filings[0]["period"], newest
            )
            stale_funds.append({"name": name, "cik": cik, "period": filings[0]["period"]})
            continue
        active_rows.append((cik, label, name, filings))

    for cik, label, name, filings in active_rows:
        try:
            cur = _fix_13f_units(_fetch_13f_holdings(cik, filings[0]["acc"]), label)
            prev = _fix_13f_units(_fetch_13f_holdings(cik, filings[1]["acc"]), label)
            buys, sells = _diff_13f(cur, prev)
            # Portfolio weight = position value / total reported long value.
            cur_total = sum(float(e.get("value") or 0.0) for e in cur.values()) or 0.0
            prev_total = sum(float(e.get("value") or 0.0) for e in prev.values()) or 0.0
            period, filed = filings[0]["period"], filings[0]["filed"]
            funds_meta.append(
                {"name": name, "cik": cik, "period": period, "filed": filed, "total_value": cur_total}
            )

            def _weight(cusip: str, holdings: dict, total: float) -> float:
                if total <= 0 or cusip not in holdings:
                    return 0.0
                return float(holdings[cusip].get("value") or 0.0) / total * 100.0

            for row in buys:
                c = candidates.setdefault(
                    row["cusip"], {"issuer": row["issuer"], "actions": []}
                )
                flag = IDEAS_ACTION_FLAGS.get((cik, _normalize_issuer(str(row["issuer"]))))
                c["actions"].append(
                    {
                        "fund": name,
                        "cik": cik,
                        "action": row["action"],
                        "pct": row["pct"],
                        "value": row["value"],
                        "shares": row.get("shares"),
                        "flag": str(flag["label"]) if flag else None,
                        "flag_factor": float(flag["factor"]) if flag else 1.0,
                        # 13F values are period-end market value, so value /
                        # shares is the close on the report date: no price
                        # history source needed for "since 13F" moves.
                        "period_price": (
                            float(row["value"]) / float(row["shares"])
                            if float(row.get("shares") or 0.0) > 0 and float(row.get("value") or 0.0) > 0
                            else None
                        ),
                        "weight": _weight(row["cusip"], cur, cur_total),
                        "prev_weight": _weight(row["cusip"], prev, prev_total),
                        "period": period,
                        "filed": filed,
                    }
                )
            for row in sells:
                e = exits.setdefault(row["cusip"], {"issuer": row["issuer"], "actions": []})
                e["actions"].append(
                    {
                        "fund": name,
                        "cik": cik,
                        "action": row["action"],
                        "pct": row["pct"],
                        "prev_weight": _weight(row["cusip"], prev, prev_total),
                        "period": period,
                        "filed": filed,
                    }
                )
        except Exception as exc:
            last_error = exc
            logger.warning("ideas: fund %s (CIK %s) failed: %s", label, cik, exc)
    if not candidates:
        raise ValueError(
            f"13F: не удалось собрать покупки ни одного фонда; "
            f"последняя ошибка: {type(last_error).__name__}: {str(last_error)[:180]}"
        )

    tickers = _map_cusips_to_tickers(list(candidates) + [c for c in exits if c not in candidates])
    for cusip, entry in list(candidates.items()) + list(exits.items()):
        entry["ticker"] = tickers.get(cusip, "")
    candidates = _merge_share_classes(candidates)
    # Whale divergence: a tracked fund cut or exited a name another one bought.
    exits_by_issuer: dict[str, list[dict]] = {}
    for cusip, e in exits.items():
        key = _normalize_issuer(str(e.get("issuer", ""))) or cusip
        exits_by_issuer.setdefault(key, []).extend(e["actions"])
    for cusip, entry in candidates.items():
        key = _normalize_issuer(str(entry.get("issuer", ""))) or cusip
        buyers = {str(a.get("cik") or a.get("fund")) for a in entry["actions"]}
        entry["conflicts"] = [
            a for a in exits_by_issuer.get(key, []) if str(a.get("cik") or a.get("fund")) not in buyers
        ]

    universe = {
        "schema": IDEAS_UNIVERSE_SCHEMA,
        "built_at": datetime.now(timezone.utc).timestamp(),
        "funds": funds_meta,
        "stale_funds": stale_funds,
        "candidates": candidates,
        "exits": exits,
    }
    with STATE_LOCK:
        atomic_write_json(IDEAS_UNIVERSE_FILE, universe)
    return universe


def load_ideas_universe() -> dict | None:
    try:
        with open(IDEAS_UNIVERSE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not data.get("candidates"):
            return None
        if int(data.get("schema", 1)) != IDEAS_UNIVERSE_SCHEMA:
            logger.info("ideas: universe file has old schema, rebuilding")
            return None
        return data
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def _fetch_finnhub_recommendation(ticker: str) -> dict | None:
    api_key = os.getenv("FINNHUB_API_KEY", "").strip()
    if not api_key:
        return None
    response = requests.get(
        FINNHUB_RECO_URL,
        params={"symbol": ticker, "token": api_key},
        timeout=HTTP_TIMEOUT_SHORT,
    )
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list) or not rows:
        return None
    latest = rows[0]
    baseline = rows[3] if len(rows) > 3 else rows[-1]

    def _n(row: dict, key: str) -> int:
        return int(row.get(key) or 0)

    sb = _n(latest, "strongBuy")
    return {
        "strong_buy": sb,
        "buy": _n(latest, "buy"),
        "hold": _n(latest, "hold"),
        "sell": _n(latest, "sell") + _n(latest, "strongSell"),
        "momentum": sb - _n(baseline, "strongBuy"),
        "delta_buy": _n(latest, "buy") - _n(baseline, "buy"),
        "delta_hold": _n(latest, "hold") - _n(baseline, "hold"),
        "delta_sell": (_n(latest, "sell") + _n(latest, "strongSell"))
        - (_n(baseline, "sell") + _n(baseline, "strongSell")),
    }


def _fetch_finnhub_price_target(ticker: str) -> dict | None:
    """Consensus 12-month target from Finnhub: mean/median/high/low."""
    api_key = os.getenv("FINNHUB_API_KEY", "").strip()
    if not api_key:
        return None
    response = requests.get(
        FINNHUB_TARGET_URL, params={"symbol": ticker, "token": api_key}, timeout=HTTP_TIMEOUT_SHORT
    )
    if response.status_code == 403:
        raise ValueError("finnhub price-target: 403 (premium endpoint on this plan)")
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        return None
    mean = float(data.get("targetMean") or 0.0)
    median = float(data.get("targetMedian") or 0.0)
    if mean <= 0 and median <= 0:
        return None
    return {
        "mean": mean or None,
        "median": median or None,
        "high": float(data.get("targetHigh") or 0.0) or None,
        "low": float(data.get("targetLow") or 0.0) or None,
        "count": None,
        "source": "finnhub",
    }


_YAHOO_SESSION: dict[str, object] = {}


def _yahoo_crumb() -> tuple[requests.Session, str]:
    """Yahoo's quoteSummary wants a session cookie plus a matching crumb."""
    now_ts = datetime.now(timezone.utc).timestamp()
    sess = _YAHOO_SESSION.get("session")
    if isinstance(sess, requests.Session) and float(_YAHOO_SESSION.get("expires_at", 0.0)) > now_ts:
        return sess, str(_YAHOO_SESSION["crumb"])
    if float(_YAHOO_SESSION.get("blocked_until", 0.0)) > now_ts:
        raise ValueError("yahoo: skipped (rate-limited earlier this hour)")
    sess = requests.Session()
    sess.headers.update(REQUEST_HEADERS_GENERIC)
    sess.get("https://fc.yahoo.com", timeout=HTTP_TIMEOUT_SHORT, allow_redirects=True)
    crumb_resp = sess.get(YAHOO_CRUMB_URL, timeout=HTTP_TIMEOUT_SHORT)
    if crumb_resp.status_code == 429:
        _YAHOO_SESSION["blocked_until"] = now_ts + 3600
        raise ValueError("yahoo: 429 Too Many Requests (cloud IP rate-limited)")
    crumb = crumb_resp.text.strip()
    if not crumb or "<" in crumb or " " in crumb or len(crumb) > 40:
        raise ValueError(f"yahoo: could not obtain crumb ({crumb[:40]!r})")
    _YAHOO_SESSION.update({"session": sess, "crumb": crumb, "expires_at": now_ts + 3600})
    return sess, crumb


def _fetch_yahoo_price_target(ticker: str) -> dict | None:
    """Consensus target from Yahoo Finance quoteSummary/financialData (unofficial)."""
    sess, crumb = _yahoo_crumb()
    response = sess.get(
        YAHOO_QUOTE_SUMMARY_URL.format(symbol=ticker.upper().replace(".", "-")),
        params={"modules": "financialData", "crumb": crumb},
        timeout=HTTP_TIMEOUT_SHORT,
    )
    response.raise_for_status()
    data = response.json()
    result = ((data.get("quoteSummary") or {}).get("result")) or []
    if not result:
        raise ValueError(f"yahoo {ticker}: no financialData")
    fin = result[0].get("financialData") or {}

    def _raw(key: str) -> float | None:
        value = fin.get(key)
        if isinstance(value, dict):
            value = value.get("raw")
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    mean, median = _raw("targetMeanPrice"), _raw("targetMedianPrice")
    if not mean and not median:
        return None
    count = _raw("numberOfAnalystOpinions")
    return {
        "mean": mean,
        "median": median,
        "high": _raw("targetHighPrice"),
        "low": _raw("targetLowPrice"),
        "count": int(count) if count else None,
        "source": "yahoo",
    }


_TARGET_SOURCE_BLOCKED: dict[str, float] = {}  # source -> unix ts until which it is skipped


def _fetch_alphavantage_target(ticker: str) -> dict | None:
    """Mean analyst target + rating counts from Alpha Vantage OVERVIEW (free
    tier: 25 requests/day). No median on this endpoint."""
    api_key = os.getenv("ALPHAVANTAGE_API_KEY", "").strip()
    if not api_key:
        raise ValueError("ALPHAVANTAGE_API_KEY is not set")
    response = requests.get(
        ALPHAVANTAGE_URL,
        params={"function": "OVERVIEW", "symbol": ticker, "apikey": api_key},
        timeout=HTTP_TIMEOUT_SHORT,
    )
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError(f"alphavantage {ticker}: unexpected body")
    note = data.get("Information") or data.get("Note") or data.get("Error Message")
    if note:
        text = str(note)
        if "per day" in text or "rate limit" in text.lower() or "premium" in text.lower():
            # Quota is per calendar day (UTC); stop asking until tomorrow.
            tomorrow = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            _TARGET_SOURCE_BLOCKED["alphavantage"] = tomorrow.timestamp() + 86400
            raise ValueError(f"alphavantage: daily quota reached ({text[:80]})")
        raise ValueError(f"alphavantage {ticker}: {text[:120]}")

    def _num(key: str) -> float | None:
        raw = data.get(key)
        if raw in (None, "", "None", "-"):
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    mean = _num("AnalystTargetPrice")
    if not mean or mean <= 0:
        return None
    counts = [
        _num("AnalystRatingStrongBuy"), _num("AnalystRatingBuy"), _num("AnalystRatingHold"),
        _num("AnalystRatingSell"), _num("AnalystRatingStrongSell"),
    ]
    count = int(sum(c for c in counts if c)) or None
    return {"mean": mean, "median": None, "high": None, "low": None, "count": count, "source": "alphavantage"}


def _load_targets_cache() -> dict[str, dict]:
    try:
        with open(IDEAS_TARGETS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _price_target(ticker: str) -> dict | None:
    """Consensus target: Finnhub, then Alpha Vantage, then Yahoo. Results
    (including \"no data\") are cached on disk for IDEAS_TARGET_TTL_SECONDS so
    restarts do not burn the daily quotas. None when no source answers."""
    if not ticker:
        return None
    now_ts = datetime.now(timezone.utc).timestamp()
    with STATE_LOCK:
        cache = _load_targets_cache()
    hit = cache.get(ticker)
    if isinstance(hit, dict) and float(hit.get("expires_at", 0.0)) > now_ts:
        return hit.get("data")
    data = None
    errors: list[str] = []
    for source, fetcher in (
        ("finnhub", _fetch_finnhub_price_target),
        ("alphavantage", _fetch_alphavantage_target),
        ("yahoo", _fetch_yahoo_price_target),
    ):
        if float(_TARGET_SOURCE_BLOCKED.get(source, 0.0)) > now_ts:
            continue
        try:
            data = fetcher(ticker)
            if data:
                break
        except Exception as exc:
            msg = str(exc)
            errors.append(f"{source}: {msg[:120]}")
            if source == "finnhub" and "premium" in msg:
                _TARGET_SOURCE_BLOCKED["finnhub"] = now_ts + 86400
            if source == "yahoo" and "429" in msg:
                _TARGET_SOURCE_BLOCKED["yahoo"] = now_ts + 3600
    if data is None and errors:
        logger.warning("ideas: price target for %s failed: %s", ticker, "; ".join(errors))
    # Do not cache a miss caused only by quota/blocks: retry next run.
    quota_miss = data is None and errors and all(
        ("quota" in e or "429" in e or "premium" in e or "not set" in e) for e in errors
    )
    if not quota_miss:
        with STATE_LOCK:
            cache = _load_targets_cache()
            cache[ticker] = {"data": data, "expires_at": now_ts + IDEAS_TARGET_TTL_SECONDS}
            atomic_write_json(IDEAS_TARGETS_FILE, cache)
    return data


def _target_upside_pct(target: dict | None, last_close: float | None) -> float | None:
    """% distance from the latest close to the median (else mean) target."""
    if not target or not last_close or last_close <= 0:
        return None
    goal = target.get("median") or target.get("mean")
    if not goal:
        return None
    return (float(goal) / float(last_close) - 1.0) * 100.0


def _target_bonus(upside_pct: float | None) -> float:
    """+10 at >= 20% upside, linear to 0 at no upside, down to -5 when price
    sits >= 10% above the target."""
    if upside_pct is None:
        return 0.0
    if upside_pct >= 0:
        return min(upside_pct / IDEAS_TARGET_FULL_UPSIDE_PCT, 1.0) * IDEAS_TARGET_BONUS_MAX
    return -min(-upside_pct / 10.0, 1.0) * IDEAS_TARGET_PENALTY_MAX


def _divergence_penalty(conflicts: list[dict] | None) -> float:
    funds = {str(a.get("cik") or a.get("fund")) for a in (conflicts or [])}
    return min(len(funds) * IDEAS_DIVERGENCE_PENALTY_PER_FUND, IDEAS_DIVERGENCE_PENALTY_MAX)


def _score_smart_money(actions: list[dict], conflicts: list[dict] | None = None) -> float:
    """13F half of the score, 0-50.

    Per fund action: 30 x kind x weight x fund_coef, where kind is 1.0 for a
    NEW position and 0.5-1.0 for an increase (scaled by % added), weight maps
    the position's share of the fund's portfolio onto 0.15-1.0 (full at
    IDEAS_FULL_WEIGHT_PCT), fund_coef comes from IDEAS_FUND_COEF. Several
    independent funds buying the same name multiply the sum by 1.25 per extra
    fund (cap 1.5). Capped at 50.
    """
    total = 0.0
    funds: set[str] = set()
    for action in actions:
        kind = action.get("action")
        if kind == "new":
            kind_factor = 1.0
        elif kind == "increased":
            pct = float(action.get("pct") or 0.0)
            kind_factor = 0.5 + 0.5 * max(0.0, min(pct / 100.0, 1.0))
        else:
            continue
        weight = float(action.get("weight") or 0.0)
        weight_factor = 0.15 + 0.85 * max(0.0, min(weight / IDEAS_FULL_WEIGHT_PCT, 1.0))
        coef = float(IDEAS_FUND_COEF.get(str(action.get("cik", "")), 1.0))
        coef *= float(action.get("flag_factor") or 1.0)
        total += 30.0 * kind_factor * weight_factor * coef
        funds.add(str(action.get("fund") or action.get("cik") or len(funds)))
    if len(funds) > 1:
        total *= min(1.0 + 0.25 * (len(funds) - 1), 1.5)
    total -= _divergence_penalty(conflicts)
    return max(0.0, min(total, 50.0))


def _analyst_dispersion(reco: dict) -> float:
    """Normalised entropy of the strongBuy/buy/hold/sell split, 0 (consensus)
    to 1 (opinions spread evenly)."""
    buckets = [reco["strong_buy"], reco["buy"], reco["hold"], reco["sell"]]
    coverage = sum(buckets)
    if coverage <= 0:
        return 0.0
    entropy = 0.0
    for n in buckets:
        if n > 0:
            share = n / coverage
            entropy -= share * math.log(share)
    return entropy / math.log(len(buckets))


def _analyst_breakdown(reco: dict | None) -> dict | None:
    """Analyst half, 0-50, with its components.

    level     = strongBuy share x 25            (what they think now)
    momentum  = 3-month rating migration x 25   (how it is changing; weighted
                2*dSB + dBuy - dHold - 2*dSell, relative to coverage, full at 30%)
    dispersion: hold+sell share > 25% -> -2, > 40% -> -5
    shrink    = n / (n + 15): 19 analysts count for ~56%, 70 for ~82%.
    """
    if not reco:
        return None
    coverage = reco["strong_buy"] + reco["buy"] + reco["hold"] + reco["sell"]
    if coverage < IDEAS_MIN_COVERAGE:
        return {"coverage": coverage, "score": 0.0, "ratio": None, "thin": True}
    ratio = reco["strong_buy"] / coverage
    migration = (
        2 * reco.get("momentum", 0)
        + reco.get("delta_buy", 0)
        - reco.get("delta_hold", 0)
        - 2 * reco.get("delta_sell", 0)
    ) / coverage
    momentum = max(-1.0, min(migration / 0.3, 1.0))
    bearish_share = (reco["hold"] + reco["sell"]) / coverage
    if bearish_share <= 0.25:
        dispersion_penalty = 0.0
    elif bearish_share >= 0.40:
        dispersion_penalty = 5.0
    else:
        dispersion_penalty = 2.0 + (bearish_share - 0.25) / 0.15 * 3.0
    shrink = coverage / (coverage + IDEAS_ANALYST_SHRINK_N)
    raw = ratio * 25.0 + momentum * 25.0 - dispersion_penalty
    score = max(0.0, min(raw, 50.0)) * shrink
    return {
        "coverage": coverage,
        "ratio": ratio,
        "level_pts": ratio * 25.0,
        "momentum": momentum,
        "momentum_pts": momentum * 25.0,
        "bearish_share": bearish_share,
        "dispersion_penalty": dispersion_penalty,
        "shrink": shrink,
        "score": score,
        "thin": False,
    }


def _score_analysts(reco: dict | None) -> tuple[float, float | None, float]:
    """Analyst half, 0-50. Returns (score, strong_buy_ratio_or_None, bearish_share)."""
    b = _analyst_breakdown(reco)
    if not b or b.get("thin"):
        return 0.0, None, 0.0
    return float(b["score"]), b["ratio"], float(b["bearish_share"])


def _price_penalty(price_change_pct: float | None) -> float:
    """Points taken off for a run-up since the 13F period end (convex curve)."""
    if price_change_pct is None:
        return 0.0
    knots = IDEAS_PRICE_PENALTY_CURVE
    if price_change_pct <= knots[0][0]:
        return 0.0
    if price_change_pct >= knots[-1][0]:
        return knots[-1][1]
    for (x0, y0), (x1, y1) in zip(knots, knots[1:]):
        if x0 <= price_change_pct <= x1:
            return y0 + (y1 - y0) * (price_change_pct - x0) / (x1 - x0)
    return 0.0


def _drawdown_bonus(price_change_pct: float | None) -> float:
    """Small bonus for a dip since the 13F period end; capped, since a deep
    fall may mean the thesis broke rather than a better entry."""
    if price_change_pct is None or price_change_pct >= IDEAS_DRAWDOWN_BONUS_START_PCT:
        return 0.0
    span = IDEAS_DRAWDOWN_BONUS_START_PCT - IDEAS_DRAWDOWN_BONUS_FULL_PCT
    frac = min((IDEAS_DRAWDOWN_BONUS_START_PCT - price_change_pct) / span, 1.0)
    return frac * IDEAS_DRAWDOWN_BONUS_MAX


def _price_points(price_change_pct: float | None) -> float:
    return _drawdown_bonus(price_change_pct) - _price_penalty(price_change_pct)


def _score_idea(
    actions: list[dict],
    reco: dict | None,
    price_change_pct: float | None = None,
    target_upside_pct: float | None = None,
    conflicts: list[dict] | None = None,
) -> tuple[int, float | None]:
    """Return (score 0-100, strong_buy_ratio_or_None)."""
    analyst_score, ratio, _ = _score_analysts(reco)
    total = (
        _score_smart_money(actions, conflicts)
        + analyst_score
        + _price_points(price_change_pct)
        + _target_bonus(target_upside_pct)
    )
    return round(max(0.0, min(total, 100.0))), ratio


def _fetch_finnhub_quote(ticker: str) -> float:
    """Current price from Finnhub /quote (free tier)."""
    api_key = os.getenv("FINNHUB_API_KEY", "").strip()
    if not api_key:
        raise ValueError("FINNHUB_API_KEY is not set")
    response = requests.get(
        FINNHUB_QUOTE_URL, params={"symbol": ticker, "token": api_key}, timeout=HTTP_TIMEOUT_SHORT
    )
    response.raise_for_status()
    data = response.json()
    price = float((data or {}).get("c") or 0.0) if isinstance(data, dict) else 0.0
    if price <= 0:
        raise ValueError(f"finnhub quote {ticker}: no price ({str(data)[:80]})")
    return price


def _current_price(ticker: str) -> float | None:
    """Latest price: Finnhub quote, then CNBC quote (both reachable from Render,
    unlike Stooq/Yahoo). Cached 6h. None when neither answers."""
    if not ticker:
        return None
    cache = IDEAS_CACHE.setdefault("quotes", {})
    assert isinstance(cache, dict)
    now_ts = datetime.now(timezone.utc).timestamp()
    hit = cache.get(ticker)
    if isinstance(hit, dict) and float(hit.get("expires_at", 0.0)) > now_ts:
        return hit.get("price")
    price = None
    errors: list[str] = []
    for label, fetcher in (("finnhub", _fetch_finnhub_quote), ("cnbc", _fetch_cnbc_quote_last)):
        try:
            price = float(fetcher(ticker))
            if price > 0:
                break
            price = None
        except Exception as exc:
            errors.append(f"{label}: {str(exc)[:100]}")
    if price is None and errors:
        logger.warning("ideas: current price for %s failed: %s", ticker, "; ".join(errors))
    cache[ticker] = {"price": price, "expires_at": now_ts + 6 * 3600}
    return price


def _price_change_since(ticker: str, period: str, period_price: float | None) -> dict | None:
    """Move from the 13F period-end price (value / shares from the filing) to
    the latest quote. None when either side is missing."""
    if not ticker or not period or not period_price or period_price <= 0:
        return None
    last = _current_price(ticker)
    if not last:
        return None
    start = float(period_price)
    # Filings before 2023 reported values in thousands of dollars; if the
    # implied price is off by ~1000x against today's quote, rescale.
    if start * 1000.0 / last > 0.3 and start / last < 0.003:
        start *= 1000.0
    return {
        "pct": (last - start) / start * 100.0,
        "start_date": period,
        "start_close": start,
        "last_date": datetime.now(timezone.utc).date().isoformat(),
        "last_close": last,
    }


def _fmt_price_target(target: dict, upside_pct: float | None) -> str:
    """`🎯 цель: медиана $205 (+14%), средняя $210 · 18 аналитиков`."""
    parts = []
    upside_part = (
        f" ({'+' if upside_pct >= 0 else ''}{upside_pct:.0f}%)" if upside_pct is not None else ""
    )
    if target.get("median"):
        # Upside is measured against the median when there is one.
        parts.append(f"медиана ${float(target['median']):,.0f}{upside_part}")
        upside_part = ""
    if target.get("mean"):
        parts.append(f"средняя ${float(target['mean']):,.0f}{upside_part}")
    line = "🎯 цель: " + ", ".join(parts)
    if target.get("count"):
        line += f" · {target['count']} аналитиков"
    bonus = _target_bonus(upside_pct)
    if bonus >= 1:
        line += f" · +{bonus:.0f}"
    elif bonus <= -1:
        line += f" · −{-bonus:.0f}"
    return line


def _fmt_move_short(action: dict) -> str:
    """NEW / +489% / −58% / вышел."""
    kind = action.get("action")
    if kind == "new":
        return "NEW"
    if kind == "exited":
        return "вышел"
    pct = float(action.get("pct") or 0.0)
    return f"{'+' if pct >= 0 else ''}{pct:.0f}%"


def _fmt_short_date(iso_date: str) -> str:
    """2026-06-30 -> 30 Jun; a past year is spelled out (30 Sep 2025)."""
    try:
        d = datetime.strptime(iso_date, "%Y-%m-%d")
    except (TypeError, ValueError):
        return str(iso_date or "?")
    out = d.strftime("%d %b").lstrip("0")
    if d.year != datetime.now(timezone.utc).year:
        out += f" {d.year}"
    return out


def _fmt_usd(value: float) -> str:
    if value >= 1e9:
        return f"${value / 1e9:.1f}B"
    if value >= 1e6:
        return f"${value / 1e6:.0f}M"
    return f"${value:,.0f}"


def _fmt_fund_action(action: dict) -> str:
    """One fund's move with context: `Fund: NEW · 4.2% портфеля (~$2.1B) · 13F 30 Jun`."""
    fund = action.get("fund", "?")
    kind = action.get("action")
    pct = action.get("pct")
    value = float(action.get("value") or 0.0)
    weight = action.get("weight")
    if kind == "new":
        label = "NEW"
    elif kind == "increased":
        label = f"+{pct:.0f}%"
    elif kind == "decreased":
        label = f"{pct:.0f}%"
    else:
        label = "вышел"
    parts = [label]
    if kind in {"new", "increased"} and weight is not None:
        weight_part = f"{float(weight):.1f}% портфеля"
        if value > 0:
            weight_part += f" (~{_fmt_usd(value)})"
        parts.append(weight_part)
    elif value > 0 and kind in {"new", "increased"}:
        parts.append(f"~{_fmt_usd(value)}")
    if action.get("period"):
        parts.append(f"13F {_fmt_short_date(str(action['period']))}")
    if action.get("flag"):
        parts.append(f"⚑ {action['flag']}")
    return f"{fund}: " + " · ".join(parts)


def build_ideas_block(force_refresh: bool = False, rebuild: bool = False) -> str:
    ttl = int(os.getenv("IDEAS_CACHE_TTL_SECONDS", "21600"))
    now_ts = datetime.now(timezone.utc).timestamp()
    cached_entry = IDEAS_CACHE.get("block")
    if (
        not force_refresh
        and not rebuild
        and isinstance(cached_entry, dict)
        and cached_entry.get("content")
        and float(cached_entry.get("expires_at", 0.0)) > now_ts
    ):
        return str(cached_entry["content"])

    try:
        universe = None if rebuild else load_ideas_universe()
        reason = "rebuild requested" if rebuild else _ideas_universe_refresh_reason(universe, now_ts)
        retry_at = float(IDEAS_CACHE.get("universe_retry_at", 0.0))
        if reason and (universe is None or now_ts >= retry_at):
            logger.info("ideas: rebuilding universe (%s)", reason)
            try:
                universe = build_ideas_universe()
            except Exception:
                if universe is None:
                    raise
                # Keep serving the previous quarter; try EDGAR again in an hour.
                IDEAS_CACHE["universe_retry_at"] = now_ts + 3600
                logger.exception("ideas: universe rebuild failed, keeping the previous one")

        candidates = universe.get("candidates", {})
        exits = universe.get("exits", {})

        # Rank every candidate by the 13F half first; only the top N get the
        # paid-for lookups (Finnhub free tier, Stooq politeness).
        # Ideas without a ticker cannot get a price, analysts or a target:
        # they are shown separately instead of taking a Top-10 slot.
        unmapped = [e for e in candidates.values() if not e.get("ticker")]
        ranked = sorted(
            ((c, e) for c, e in candidates.items() if e.get("ticker")),
            key=lambda kv: _score_smart_money(kv[1]["actions"], kv[1].get("conflicts")),
            reverse=True,
        )[:IDEAS_MAX_ANALYST_LOOKUPS]
        suspicious: list[tuple[str, str]] = []
        finnhub_on = bool(os.getenv("FINNHUB_API_KEY", "").strip())
        scored = []
        for cusip, entry in ranked:
            ticker = str(entry.get("ticker", ""))
            reco = None
            if ticker and finnhub_on:
                try:
                    reco = _fetch_finnhub_recommendation(ticker)
                except Exception as exc:
                    logger.warning("finnhub %s failed: %s", ticker, exc)
                time_module.sleep(1.05)  # 60 req/min free limit
            period = str(entry["actions"][0].get("period", "")) if entry["actions"] else ""
            period_price = next(
                (float(a["period_price"]) for a in entry["actions"] if a.get("period_price")), None
            )
            price = _price_change_since(ticker, period, period_price) if ticker else None
            if ticker and finnhub_on:
                time_module.sleep(1.05)  # Finnhub quote call
            if price and not 0.1 <= float(price["start_close"]) / float(price["last_close"]) <= 10.0:
                # Implied 13F price and today's quote disagree by >10x: units
                # or mapping problem, not a trade. Keep it out of the ranking.
                suspicious.append((ticker, f"13F ${price['start_close']:,.0f} vs quote ${price['last_close']:,.0f}"))
                continue
            price_pct = float(price["pct"]) if price else None
            score, ratio = _score_idea(entry["actions"], reco, price_pct, None, entry.get("conflicts"))
            scored.append([score, ratio, ticker, entry, reco, price, None, None])
        scored.sort(key=lambda x: x[0], reverse=True)

        # Analyst targets only for the leaders: the free sources are quota-
        # bound (Alpha Vantage 25/day), and a target cannot lift a laggard by
        # more than 10 points anyway.
        for row in scored[:IDEAS_TARGET_LOOKUPS]:
            score, ratio, ticker, entry, reco, price, _, _ = row
            if not ticker:
                continue
            target = _price_target(ticker)
            upside = _target_upside_pct(target, price.get("last_close") if price else None)
            row[0], _ = _score_idea(
                entry["actions"], reco, float(price["pct"]) if price else None, upside, entry.get("conflicts")
            )
            row[6], row[7] = target, upside
        scored.sort(key=lambda x: x[0], reverse=True)

        lines = ["💡 Smart Money Ideas (13F китов + аналитики):", ""]
        for idx, (score, ratio, ticker, entry, reco, price, target, upside) in enumerate(
            scored[:IDEAS_TARGET_COUNT], 1
        ):
            name = ticker or str(entry.get("issuer", "?")).title()
            extra_classes = [t for t in (entry.get("tickers") or []) if t and t != ticker]
            if extra_classes:
                name += f" (+{'/'.join(extra_classes)})"
            icon = "🤝" if (ratio is not None and ratio >= 0.4) else "🐋"
            price_pts = _price_points(float(price["pct"])) if price else 0.0
            sm_pts = _score_smart_money(entry["actions"], entry.get("conflicts"))
            an_pts, _, _ = _score_analysts(reco)
            tg_pts = _target_bonus(upside)
            lines.append(
                f"{idx}. {icon} {name} — {score} = Whale {sm_pts:.0f} + Analyst {an_pts:.0f}"
                f" + Price {price_pts:+.0f} + Target {tg_pts:+.0f}"
            )
            if price:
                pct = float(price["pct"])
                price_line = (
                    f"   {'📈' if pct >= 0 else '📉'} акция {'+' if pct >= 0 else ''}{pct:.0f}% "
                    f"с {_fmt_short_date(price['start_date'])} (${price['start_close']:,.0f} → ${price['last_close']:,.0f})"
                )
                if pct <= IDEAS_DRAWDOWN_WARN_PCT:
                    price_line += " ⚠️ проверить тезис"
                lines.append(price_line)
            for action in entry["actions"][:3]:
                lines.append(f"   🐋 {_fmt_fund_action(action)}")
            conflicts = entry.get("conflicts") or []
            if conflicts:
                moves = [f"{a.get('fund')} {_fmt_move_short(a)}" for a in entry["actions"][:2]]
                moves += [f"{a.get('fund')} {_fmt_move_short(a)}" for a in conflicts[:2]]
                lines.append(
                    f"   ⚠ whale divergence: {', '.join(moves)} (−{_divergence_penalty(conflicts):.0f})"
                )
            if reco:
                b = _analyst_breakdown(reco) or {}
                coverage = int(b.get("coverage", 0))
                mom = reco["momentum"]
                mom_part = f" · {'+' if mom >= 0 else ''}{mom} SB за 3 мес" if mom else ""
                if not b.get("thin"):
                    parts = [
                        f"   🧑‍💼 {reco['strong_buy']} SB / {reco['buy']} buy / "
                        f"{reco['hold']} hold / {reco['sell']} sell{mom_part}"
                    ]
                    parts.append(f"уровень {b['level_pts']:+.0f}")
                    parts.append(f"динамика {b['momentum_pts']:+.0f}")
                    if b["dispersion_penalty"]:
                        parts.append(f"hold+sell {b['bearish_share'] * 100:.0f}% −{b['dispersion_penalty']:.0f}")
                    parts.append(f"{coverage} аналитиков ×{b['shrink']:.2f}")
                    lines.append(" · ".join(parts))
                else:
                    lines.append(f"   🧑‍💼 мало покрытия ({coverage} аналитиков)")
            elif not finnhub_on:
                lines.append("   🧑‍💼 аналитика выкл (нет FINNHUB_API_KEY)")
            if target:
                lines.append("   " + _fmt_price_target(target, upside))
            lines.append("")

        side_rows = []
        for entry in sorted(unmapped, key=lambda e: -_score_smart_money(e["actions"], e.get("conflicts"))):
            sm = _score_smart_money(entry["actions"], entry.get("conflicts"))
            if sm < 10:
                continue
            first = entry["actions"][0]
            side_rows.append(f"{str(entry.get('issuer', '?')).title()} (Whale {sm:.0f}; {_fmt_fund_action(first)})")
        for ticker_, reason in suspicious:
            side_rows.append(f"{ticker_} (данные не сходятся: {reason})")
        if side_rows:
            lines.append("⚠ Без тикера / не проверено (в рейтинг не входят): " + "; ".join(side_rows[:4]))
            lines.append("")

        exit_rows = []
        for entry in exits.values():
            name = str(entry.get("ticker") or "") or str(entry.get("issuer", "?")).title()
            first = entry["actions"][0]
            exit_rows.append(f"{name} ({_fmt_fund_action(first)})")
        if exit_rows:
            lines.append("⚠️ Киты сокращают/выходят: " + "; ".join(exit_rows[:3]))
            lines.append("")

        funds = universe.get("funds") or []
        period = max((str(f.get("period", "")) for f in funds), default="") or "?"
        fund_names = ", ".join(f["name"] for f in funds)
        built = format_cyprus_date(
            datetime.fromtimestamp(float(universe.get("built_at", now_ts)), tz=timezone.utc)
        )
        lines.append(f"13F за {period}, вселенная обновлена {built}. Фонды: {fund_names}")
        behind = [f for f in funds if str(f.get("period", "")) < period]
        if behind:
            lines.append(
                "Ещё без нового 13F: "
                + "; ".join(f"{f['name']} ({_fmt_short_date(str(f['period']))})" for f in behind)
            )
        pending = _pending_13f_period(period) if period != "?" else None
        if pending:
            lines.append(
                f"Следующие 13F (за {_fmt_short_date(pending[0])}) — до {_fmt_short_date(pending[1].isoformat())}, "
                "бот подхватит их сам."
            )
        stale = universe.get("stale_funds") or []
        if stale:
            lines.append(
                "Исключены (устаревший 13F): "
                + "; ".join(f"{f['name']} ({_fmt_short_date(f['period'])})" for f in stale)
            )
        lines.append(
            "Score 0-100: Whale до 50 (NEW/рост × доля в портфеле × число фондов, −4 за каждого кита-продавца), "
            "до 50 за аналитиков (уровень + динамика − разброс, × поправка на выборку), "
            "цена с конца квартала от −10 (рост 50%+) до +3 (просадка 15%), "
            "от −5 до +10 за апсайд к цели аналитиков."
        )
        lines.append("Не инвестиционная рекомендация.")
        content = "\n".join(lines)
        IDEAS_CACHE["block"] = {"content": content, "expires_at": now_ts + max(ttl, 300)}
        return content
    except Exception as exc:
        logger.exception("ideas block failed")
        return f"Smart Money Ideas: временно недоступно ({exc})"


def build_ideas_debug_block() -> str:
    lines = ["Ideas sources probe:"]
    universe = load_ideas_universe()
    if universe:
        age_h = (datetime.now(timezone.utc).timestamp() - float(universe.get("built_at", 0))) / 3600
        lines.append(
            f"• universe: {len(universe.get('candidates', {}))} candidates, "
            f"{len(universe.get('exits', {}))} exits, age {age_h:.0f}h"
        )
    else:
        lines.append("• universe: not built yet")
    due, deadline = _latest_due_13f_period()
    reason = _ideas_universe_refresh_reason(universe, datetime.now(timezone.utc).timestamp())
    lines.append(f"• 13F due: {due} (deadline {deadline}); auto-rebuild: {reason or 'not needed'}")
    first_cik = next(iter(IDEAS_FUNDS))
    try:
        name, filings = _fund_latest_13f_filings(first_cik)
        lines.append(f"• EDGAR {name}: OK, periods {[f['period'] for f in filings]}")
    except Exception as exc:
        lines.append(f"• EDGAR FAILED {type(exc).__name__}: {str(exc)[:140]}")
    try:
        mapped = _map_cusips_to_tickers(["037833100"])  # Apple Inc
        lines.append(f"• OpenFIGI: {mapped or 'empty (check rate limit)'}")
    except Exception as exc:
        lines.append(f"• OpenFIGI FAILED {type(exc).__name__}: {str(exc)[:140]}")
    if os.getenv("FINNHUB_API_KEY", "").strip():
        try:
            lines.append(f"• Finnhub AAPL: {_fetch_finnhub_recommendation('AAPL')}")
        except Exception as exc:
            lines.append(f"• Finnhub FAILED {type(exc).__name__}: {str(exc)[:140]}")
        try:
            lines.append(f"• Finnhub target AAPL: {_fetch_finnhub_price_target('AAPL')}")
        except Exception as exc:
            lines.append(f"• Finnhub target FAILED {type(exc).__name__}: {str(exc)[:140]}")
    if os.getenv("ALPHAVANTAGE_API_KEY", "").strip():
        try:
            lines.append(f"• Alpha Vantage target AAPL: {_fetch_alphavantage_target('AAPL')}")
        except Exception as exc:
            lines.append(f"• Alpha Vantage target FAILED {type(exc).__name__}: {str(exc)[:140]}")
    else:
        lines.append("• Alpha Vantage: ALPHAVANTAGE_API_KEY не задан (целевые цены выключены)")
    try:
        lines.append(f"• Yahoo target AAPL: {_fetch_yahoo_price_target('AAPL')}")
    except Exception as exc:
        lines.append(f"• Yahoo target FAILED {type(exc).__name__}: {str(exc)[:140]}")
    else:
        lines.append("• Finnhub: FINNHUB_API_KEY не задан (аналитический слой выключен)")
    for label, fetcher in (
        ("Finnhub quote AAPL", _fetch_finnhub_quote),
        ("CNBC quote AAPL", _fetch_cnbc_quote_last),
    ):
        try:
            lines.append(f"• {label}: {fetcher('AAPL'):.2f}")
        except Exception as exc:
            lines.append(f"• {label} FAILED {type(exc).__name__}: {str(exc)[:160]}")
    return "\n".join(lines)


# ── Digest V2: source ratings ────────────────────────────────────────────────


def load_source_ratings() -> dict[str, dict]:
    try:
        with open(DIGEST_SOURCE_RATINGS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_source_ratings(ratings: dict[str, dict]) -> None:
    atomic_write_json(DIGEST_SOURCE_RATINGS_FILE, ratings, indent=2)


def get_source_rating_score(ratings: dict, source: str) -> float:
    entry = ratings.get(source.lower().strip(), {})
    return float(entry.get("score", 0))


def is_proven_source(ratings: dict, source: str) -> bool:
    entry = ratings.get(source.lower().strip(), {})
    return int(entry.get("count", 0)) >= 3


def update_source_rating(source: str, delta: float) -> None:
    with STATE_LOCK:
        ratings = load_source_ratings()
        key = source.lower().strip()
        entry = ratings.get(key, {"score": 0, "count": 0})
        entry["score"] = float(entry.get("score", 0)) + delta
        entry["count"] = int(entry.get("count", 0)) + 1
        entry["updated_at"] = datetime.now(timezone.utc).isoformat()
        ratings[key] = entry
        save_source_ratings(ratings)


def reaction_callback_data(reaction: str, source: str) -> str:
    """Build callback_data carrying the source name itself (Telegram limit: 64 bytes).

    Source names are feed/article domains, so they fit; an in-memory hash map
    would forget sources on restart and pollute ratings with hash keys.
    """
    safe_source = source.encode("utf-8")[:40].decode("utf-8", "ignore").strip() or "rss"
    return f"dr2:{reaction}:{safe_source}"


DIGEST_BACKUP_CAPTION = "#digest_ratings_backup"


async def restore_ratings_from_telegram(bot) -> bool:
    """Download source_ratings.json from pinned message on startup."""
    chat_id = get_target_chat_id()
    if not chat_id:
        return False
    try:
        chat = await bot.get_chat(chat_id)
        pinned = chat.pinned_message
        if not pinned or not pinned.document:
            return False
        if not pinned.caption or DIGEST_BACKUP_CAPTION not in pinned.caption:
            return False
        tg_file = await bot.get_file(pinned.document.file_id)
        raw = await tg_file.download_as_bytearray()
        data = json.loads(raw.decode("utf-8"))
        if isinstance(data, dict):
            save_source_ratings(data)
            return True
    except Exception as exc:
        logger.warning("restore_ratings_from_telegram failed: %s", exc)
    return False


async def backup_ratings_to_telegram(bot) -> None:
    """Upload source_ratings.json as pinned document."""
    chat_id = get_target_chat_id()
    if not chat_id:
        return
    ratings = load_source_ratings()
    if not ratings:
        return
    try:
        content = json.dumps(ratings, ensure_ascii=False, indent=2).encode("utf-8")
        doc = io.BytesIO(content)
        doc.name = "source_ratings.json"
        msg = await bot.send_document(
            chat_id=chat_id,
            document=doc,
            caption=DIGEST_BACKUP_CAPTION,
        )
        await bot.pin_chat_message(
            chat_id=chat_id,
            message_id=msg.message_id,
            disable_notification=True,
        )
        # Drop the previous backup message so pins/documents don't pile up.
        with STATE_LOCK:
            state = load_bot_state()
            prev_msg_id = state.get("ratings_backup_msg_id")
            state["ratings_backup_msg_id"] = msg.message_id
            save_bot_state(state)
        if isinstance(prev_msg_id, int) and prev_msg_id != msg.message_id:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=prev_msg_id)
            except Exception as exc:
                logger.debug("old ratings backup delete failed: %s", exc)
    except Exception as exc:
        logger.warning("backup_ratings_to_telegram failed: %s", exc)


# ── Digest V2: sent history ─────────────────────────────────────────────────


def load_sent_digests() -> list[dict]:
    try:
        with open(DIGEST_SENT_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def save_sent_digests(digests: list[dict]) -> None:
    atomic_write_json(DIGEST_SENT_FILE, digests)


def record_sent_digests(items: list[dict[str, str]]) -> None:
    """Mark items as sent — call only after they were actually delivered."""
    now_ts = datetime.now(timezone.utc).timestamp()
    with STATE_LOCK:
        digests = prune_sent_digests(load_sent_digests(), now_ts)
        for item in items:
            digests.append({"fingerprint": news_item_fingerprint(item), "sent_at": now_ts})
        save_sent_digests(digests)


def prune_sent_digests(digests: list[dict], now_ts: float) -> list[dict]:
    cutoff = now_ts - DIGEST_SENT_HOURS * 3600
    return [d for d in digests if float(d.get("sent_at", 0)) >= cutoff]


def is_already_sent(digests: list[dict], fingerprint: str) -> bool:
    return any(d.get("fingerprint") == fingerprint for d in digests)


# ── Digest V2: AI scoring ───────────────────────────────────────────────────


def score_digest_items_via_ai(items: list[dict[str, str]]) -> list[dict[str, str]]:
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        for item in items:
            item["ai_score"] = "0"
        return items

    payload = [
        {
            "id": i,
            "title": item.get("headline_en", "")[:120],
            "source": item.get("source", ""),
            "published_at": item.get("published_at", ""),
            "summary": item.get("details_en", "")[:200],
        }
        for i, item in enumerate(items)
    ]

    # Process in batches of 25 to stay within token limits.
    batch_size = 25
    for start in range(0, len(payload), batch_size):
        batch = payload[start : start + batch_size]
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a tech news curator. Score each item 0-100.\n\n"
                    "Scoring:\n"
                    "- Event importance (0-40): 35-40 breakthroughs/major, 25-34 significant, "
                    "15-24 trends, 5-14 minor\n"
                    "- Topic priority (0-30): AI=30, Investments=27, AI Payment Agents=23, "
                    "Vibe coding tools=18, Tech=12, Business=6, Other=1\n"
                    "- Source quality (0-20): Top tier=20, Good=15, Average=10, Unknown=5\n"
                    "- Freshness (0-10): <6h=10, 6-24h=7, 24-48h=3\n\n"
                    "Return strict JSON only:\n"
                    '{"items":[{"id":0,"score":85,"category":"ai",'
                    '"headline_ru":"заголовок","details_ru":"описание 2-3 предложения"}]}\n\n'
                    "Categories: ai, investments, payments, vibecoding, tech, business, other\n"
                    "headline_ru and details_ru must be in Russian."
                ),
            },
            {
                "role": "user",
                "content": json.dumps({"items": batch}, ensure_ascii=False),
            },
        ]
        try:
            text = call_openai_chat(
                messages, temperature=0.1, stage_label=f"digest scoring batch {start // batch_size + 1}"
            )
            result = parse_json_payload(text)
            if not isinstance(result, dict):
                continue
            scored = result.get("items", [])
            if not isinstance(scored, list):
                continue
            for s in scored:
                if not isinstance(s, dict):
                    continue
                try:
                    idx = int(s["id"])
                except (KeyError, TypeError, ValueError):
                    continue
                if idx < 0 or idx >= len(items):
                    continue
                items[idx]["ai_score"] = str(float(s.get("score", 0)))
                items[idx]["ai_category"] = str(s.get("category", items[idx].get("category", "other")))
                headline_ru = normalize_text(str(s.get("headline_ru", "")))
                details_ru = normalize_text(str(s.get("details_ru", "")))
                if headline_ru:
                    items[idx]["headline_ru"] = headline_ru
                if details_ru:
                    items[idx]["details_ru"] = details_ru
        except Exception as exc:
            logger.warning("digest scoring batch %d failed: %s", start // batch_size + 1, exc)
            continue

    return items


# ── Digest V2: selection ─────────────────────────────────────────────────────


def select_digest_items(
    items: list[dict[str, str]], source_ratings: dict
) -> list[dict[str, str]]:
    target = DIGEST_TARGET_COUNT

    proven = [i for i in items if is_proven_source(source_ratings, i.get("source", ""))]
    new = [i for i in items if not is_proven_source(source_ratings, i.get("source", ""))]

    proven.sort(key=lambda x: float(x.get("ai_score", "0")), reverse=True)
    new.sort(key=lambda x: float(x.get("ai_score", "0")), reverse=True)

    new_count = max(1, int(target * DIGEST_NEW_SOURCE_RATIO))
    proven_count = target - new_count

    selected = proven[:proven_count] + new[:new_count]

    if len(selected) < target:
        remaining = proven[proven_count:] + new[new_count:]
        remaining.sort(key=lambda x: float(x.get("ai_score", "0")), reverse=True)
        selected.extend(remaining[: target - len(selected)])

    selected.sort(key=lambda x: float(x.get("ai_score", "0")), reverse=True)
    return selected[:target]


# ── Digest V2: build ─────────────────────────────────────────────────────────


def build_digest_v2() -> tuple[list[dict[str, str]], str]:
    now_utc = datetime.now(timezone.utc)
    cutoff_ts = now_utc.timestamp() - DIGEST_MAX_AGE_HOURS * 3600

    source_ratings = load_source_ratings()
    sent_digests = prune_sent_digests(load_sent_digests(), now_utc.timestamp())

    all_items: list[dict[str, str]] = []
    seen_fps: set[str] = set()

    for category, feeds in DIGEST_RSS_FEEDS.items():
        for feed_url in feeds:
            try:
                xml_text = get_url_text(feed_url)
                feed_items = parse_news_feed_items(xml_text, category, feed_url)
                for item in feed_items:
                    pub_raw = item.pop("_published_dt", "")
                    pub_dt = parse_feed_datetime(pub_raw)
                    if not pub_dt or pub_dt.timestamp() < cutoff_ts:
                        continue
                    fp = news_item_fingerprint(item)
                    if fp in seen_fps or is_already_sent(sent_digests, fp):
                        continue
                    seen_fps.add(fp)
                    # Skip sources with very negative rating.
                    src = item.get("source", "")
                    if get_source_rating_score(source_ratings, src) < -5:
                        continue
                    item["_ts"] = str(pub_dt.timestamp())
                    all_items.append(item)
            except Exception as exc:
                logger.warning("digest feed %s failed: %s", feed_url, exc)
                continue

    if not all_items:
        return [], "Нет свежих новостей за последние 48ч."

    all_items.sort(key=lambda x: float(x.get("_ts", "0")), reverse=True)
    if len(all_items) > DIGEST_SCORE_MAX_ITEMS:
        logger.info(
            "digest: capped %d items to %d freshest before AI scoring",
            len(all_items), DIGEST_SCORE_MAX_ITEMS,
        )
        all_items = all_items[:DIGEST_SCORE_MAX_ITEMS]
    for item in all_items:
        item.pop("_ts", None)

    all_items = score_digest_items_via_ai(all_items)

    # Add source rating bonus to AI score.
    for item in all_items:
        bonus = max(-5.0, min(get_source_rating_score(source_ratings, item.get("source", "")), 10.0))
        item["ai_score"] = str(float(item.get("ai_score", "0")) + bonus)

    selected = select_digest_items(all_items, source_ratings)

    # Sent fingerprints are recorded by the caller (record_sent_digests) only
    # for items that were actually delivered — otherwise a failed send would
    # lose those news forever.
    return selected, ""


def _format_week_delta(current: float, prev_week: float) -> str:
    """Format '(-5 vs 1wk)' with sign and arrow emoji."""
    delta = current - prev_week
    if abs(delta) < 0.5:
        arrow = "⚫"
    elif delta > 0:
        arrow = "🟢"
    else:
        arrow = "🔴"
    sign = "+" if delta >= 0 else ""
    return f"{arrow}({sign}{delta:.0f} vs 1wk)"


def _format_week_pct(current: float, week_ago: float) -> str:
    """Format '(+2.53% vs 1wk)' with sign and arrow emoji for price movers."""
    if not week_ago:
        return ""
    pct = (current - week_ago) / week_ago * 100
    if abs(pct) < 0.05:
        arrow = "⚫"
    elif pct > 0:
        arrow = "🟢"
    else:
        arrow = "🔴"
    sign = "+" if pct >= 0 else ""
    return f"{arrow}({sign}{pct:.2f}% vs 1wk)"


def build_fear_greed_block() -> str:
    state = load_bot_state()
    prev_fg = state.get("fg")
    prev_fg_dict = prev_fg if isinstance(prev_fg, dict) else {}
    next_fg: dict[str, object] = dict(prev_fg_dict)
    state_dirty = False

    score: float | None = None
    c_score: int | None = None

    try:
        score, rating, updated_at, stock_prev_week = fetch_fear_and_greed()
        stock_block = f"Stock Fear & Greed (CNN): {score:.2f} {rating} {updated_at}"
        if stock_prev_week is not None:
            stock_block += f" {_format_week_delta(score, stock_prev_week)}"
        next_fg["stock_score"] = score
        next_fg["stock_rating"] = rating
        next_fg["stock_updated_at"] = updated_at
        state_dirty = True
    except Exception as exc:
        stock_block = f"Stock Fear & Greed (CNN): ошибка ({exc})"

    try:
        c_score, c_rating, c_updated_at, crypto_prev_week = fetch_crypto_fear_and_greed()
        crypto_block = f"Crypto Fear & Greed: {c_score} {c_rating} {c_updated_at}"
        if crypto_prev_week is not None:
            crypto_block += f" {_format_week_delta(float(c_score), float(crypto_prev_week))}"
        next_fg["crypto_score"] = c_score
        next_fg["crypto_rating"] = c_rating
        next_fg["crypto_updated_at"] = c_updated_at
        state_dirty = True
    except Exception as exc:
        crypto_block = f"Crypto Fear & Greed: ошибка ({exc})"

    try:
        if "stock_score" in prev_fg_dict:
            prev_stock_score = float(prev_fg_dict["stock_score"])
            icon = trend_icon(score, prev_stock_score) if score is not None else "⚫"
            stock_prev = (
                f"[{prev_stock_score:.2f} "
                f"{str(prev_fg_dict.get('stock_rating', 'n/a'))} "
                f"{str(prev_fg_dict.get('stock_updated_at', 'n/a'))}]"
            )
            if "ошибка" not in stock_block:
                stock_block = f"{stock_block} {icon} {stock_prev}"
    except Exception as exc:
        logger.debug("fg stock trend attach skipped: %s", exc)

    try:
        if "crypto_score" in prev_fg_dict:
            prev_crypto_score = int(float(prev_fg_dict["crypto_score"]))
            icon = trend_icon(float(c_score), float(prev_crypto_score)) if c_score is not None else "⚫"
            crypto_prev = (
                "["
                f"{prev_crypto_score} "
                f"{str(prev_fg_dict.get('crypto_rating', 'n/a'))} "
                f"{str(prev_fg_dict.get('crypto_updated_at', 'n/a'))}]"
            )
            if "ошибка" not in crypto_block:
                crypto_block = f"{crypto_block} {icon} {crypto_prev}"
    except Exception as exc:
        logger.debug("fg crypto trend attach skipped: %s", exc)

    if state_dirty:
        next_fg["saved_at"] = datetime.now(timezone.utc).isoformat()
        with STATE_LOCK:
            state = load_bot_state()
            state["fg"] = next_fg
            save_bot_state(state)

    return f"{stock_block}\n{crypto_block}"


def build_st_block() -> str:
    state = load_bot_state()
    prev_st = state.get("st")
    prev_st_dict = prev_st if isinstance(prev_st, dict) else {}
    try:
        btc_price, spx_price, spx_futures, futures_name = fetch_market_prices()
        btc_line = f"Bitcoin (BTC-USD): ${btc_price:,.2f}"
        spx_line = f"S&P 500 (^GSPC): {spx_price:,.2f}"
        if spx_futures is not None:
            pct = (spx_futures - spx_price) / spx_price * 100
            sign = "+" if pct >= 0 else ""
            futures_line = (
                f"\nS&P 500 Futures ({es_contract_label(futures_name)}): "
                f"{spx_futures:,.2f} ({sign}{pct:.2f}% vs cash)"
            )
        else:
            # Surface the failure instead of silently dropping the line: the
            # futures price is the pre-/after-market signal for S&P 500.
            futures_line = (
                f"\nS&P 500 Futures ({es_contract_label()}): "
                "n/a (источники недоступны, детали: /st debug)"
            )

        btc_wk, spx_wk = _fetch_week_ago_prices()
        if btc_wk:
            btc_line = f"{btc_line} {_format_week_pct(btc_price, btc_wk)}"
        if spx_wk:
            spx_line = f"{spx_line} {_format_week_pct(spx_price, spx_wk)}"
        next_st: dict[str, object] = dict(prev_st_dict)
        next_st["btc_price"] = btc_price
        next_st["spx_price"] = spx_price
        next_st["saved_at"] = datetime.now(timezone.utc).isoformat()
        with STATE_LOCK:
            state = load_bot_state()
            state["st"] = next_st
            save_bot_state(state)

        try:
            prev_time = format_state_saved_time(prev_st_dict.get("saved_at", ""))
            if "btc_price" in prev_st_dict:
                prev_btc = float(prev_st_dict["btc_price"])
                icon = trend_icon(btc_price, prev_btc)
                btc_line = (
                    f"{btc_line} "
                    f"{icon} [${prev_btc:,.2f} {prev_time}]"
                )
            if "spx_price" in prev_st_dict:
                prev_spx = float(prev_st_dict["spx_price"])
                icon = trend_icon(spx_price, prev_spx)
                spx_line = (
                    f"{spx_line} "
                    f"{icon} [{prev_spx:,.2f} {prev_time}]"
                )
        except Exception as exc:
            logger.debug("st trend attach skipped: %s", exc)
        return f"{btc_line}\n{spx_line}{futures_line}"
    except Exception as exc:
        return f"Рыночные цены: временно недоступны ({exc})"


def build_fx_block() -> str:
    try:
        eur_usd, eur_rub, fx_source = fetch_fx_rates()
        return (
            f"EUR/USD: {eur_usd:.5f}\n"
            f"EUR/RUB: {eur_rub:.5f}\n"
            f"FX source: {fx_source}"
        )
    except Exception as exc:
        return f"FX курсы: временно недоступны ({exc})"


def build_dam_block() -> str:
    result = _try_source("fragmata", fetch_cyprus_reservoirs_fragmata)
    if result is not None:
        return result
    # Legacy WDD xlsx scrape — dead since the gov.cy migration, kept as a
    # cheap last resort in case Fragmata goes away and the page comes back.
    try:
        return fetch_cyprus_reservoirs_wdd_xlsx()
    except Exception as exc:
        return f"Cyprus reservoirs: временно недоступно ({exc})"


def build_dam_debug_block() -> str:
    """Probe candidate WDD data sources and report raw HTTP diagnostics.

    /dam relies on scraping; when the site moves, this probe (run from the
    deployment, which has open egress) shows which URL still serves usable data.
    """
    lines = [f"Cyprus reservoirs probe ({len(DAM_DEBUG_PROBE_URLS)} URLs):"]
    for url in DAM_DEBUG_PROBE_URLS:
        try:
            response = requests.get(
                url, headers=REQUEST_HEADERS_GENERIC, timeout=HTTP_TIMEOUT_SHORT
            )
            ctype = response.headers.get("Content-Type", "?").split(";")[0].strip()
            body = ""
            if any(t in ctype for t in ("text", "json", "xml")):
                body = response.text
            xlsx_refs = len(re.findall(r"\.xlsx", body, flags=re.I))
            note = f"xlsx_refs={xlsx_refs}"
            if "json" in ctype and body:
                note = f"body: {normalize_text(body)[:180]}"
            final_url = ""
            if response.url.rstrip("/") != url.rstrip("/"):
                final_url = f"\n  -> {response.url}"
            lines.append(
                f"• {url}{final_url}\n"
                f"  {response.status_code} {ctype} {len(response.content)}B {note}"
            )
        except Exception as exc:
            lines.append(f"• {url}\n  FAILED {type(exc).__name__}: {exc}")
    lines.append("")
    lines.append("Пришлите этот вывод — по нему выбирается рабочий источник для /dam.")
    return "\n".join(lines)


def get_target_chat_id() -> int | None:
    raw = os.getenv("TELEGRAM_TARGET_CHAT_ID", "").strip()
    if not raw:
        return None
    return int(raw)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _check_access(update):
        return
    message = update.effective_message
    if message is None:
        return
    await message.reply_text(
        with_version(
            "Привет! Я показываю Fear & Greed Index.\n"
            "Команды:\n"
            "/fg - Fear & Greed блок\n"
            "/st - Bitcoin и S&P\n"
            "/fx - валюты\n"
            "/dam - Cyprus reservoirs\n"
            "/news - новостной дайджест (v1); /news ds - саммари через DeepSeek\n"
            "/hot - самые обсуждаемые новости (по охвату в СМИ)\n"
            "/digest - tech-дайджест с ИИ-скорингом\n"
            "/ideas - Smart Money: покупки фондов (13F) + strong buy аналитиков\n"
            "/all - все блоки\n\n"
            "Авто-отправка в 08:00 и 20:00 (Кипр) отправляет /all, если в Render задана "
            "переменная TELEGRAM_TARGET_CHAT_ID."
        )
    )


async def fg(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _check_access(update):
        return
    text, html_mode = await render_block_async(block_name="fg", include_version=True)
    await send_rendered_update(update, text, html_mode)


async def fx(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _check_access(update):
        return
    text, html_mode = await render_block_async(block_name="fx", include_version=True)
    await send_rendered_update(update, text, html_mode)


async def st(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _check_access(update):
        return
    if context.args and context.args[0].strip().lower() in {"debug", "dbg", "probe"}:
        loop = asyncio.get_running_loop()
        try:
            text = await loop.run_in_executor(None, build_st_debug_block)
        except Exception as exc:
            logger.exception("st debug probe crashed")
            text = f"Market sources probe: ошибка ({exc})"
        await reply_long_text(update, with_version(text))
        return
    text, html_mode = await render_block_async(block_name="st", include_version=True)
    await send_rendered_update(update, text, html_mode)


async def dam(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _check_access(update):
        return
    if context.args and context.args[0].strip().lower() in {"debug", "dbg", "probe"}:
        loop = asyncio.get_running_loop()
        try:
            text = await loop.run_in_executor(None, build_dam_debug_block)
        except Exception as exc:
            logger.exception("dam debug probe crashed")
            text = f"Cyprus reservoirs probe: ошибка ({exc})"
        await reply_long_text(update, with_version(text))
        return
    text, html_mode = await render_block_async(block_name="dam", include_version=True)
    await send_rendered_update(update, text, html_mode)


async def news(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _check_access(update):
        return
    force_refresh = False
    debug_mode = False
    news_provider: str | None = None
    for arg in context.args or []:
        token = arg.strip().lower()
        if token in {"refresh", "r", "now", "new"}:
            force_refresh = True
        elif token in {"debug", "dbg", "trace"}:
            debug_mode = True
        elif token in {"ds", "deepseek"}:
            news_provider = "deepseek"
        elif token in {"oa", "openai", "gpt"}:
            news_provider = "openai"
        elif token in {"cl", "claude"}:
            news_provider = "claude"
    news_provider = resolve_ai_provider(news_provider)
    if debug_mode:
        force_refresh = True
    message = update.effective_message
    progress_msg = None
    if message is not None:
        try:
            progress_msg = await message.reply_text(f"⏳ Готовлю дайджест ({news_provider})...")
        except Exception as exc:
            logger.warning("news progress message failed: %s", exc)
    text, html_mode = await render_block_async(
        block_name="news",
        include_version=True,
        force_refresh=force_refresh,
        debug_mode=debug_mode,
        news_spoilers=True,
        news_provider=news_provider,
    )
    if progress_msg is not None:
        try:
            await progress_msg.delete()
        except Exception as exc:
            logger.warning("news progress message delete failed: %s", exc)
    await send_rendered_update(update, text, html_mode)


async def hot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _check_access(update):
        return
    force_refresh = bool(
        context.args and context.args[0].strip().lower() in {"refresh", "r", "now", "new"}
    )
    text, html_mode = await render_block_async(
        block_name="hot",
        include_version=True,
        force_refresh=force_refresh,
        news_spoilers=True,
    )
    await send_rendered_update(update, text, html_mode)


async def ideas(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _check_access(update):
        return
    arg = context.args[0].strip().lower() if context.args else ""
    loop = asyncio.get_running_loop()
    if arg in {"debug", "dbg", "probe"}:
        try:
            text = await loop.run_in_executor(None, build_ideas_debug_block)
        except Exception as exc:
            logger.exception("ideas debug probe crashed")
            text = f"Ideas sources probe: ошибка ({exc})"
        await reply_long_text(update, with_version(text))
        return
    message = update.effective_message
    wait_msg = None
    if message is not None and arg in {"rebuild", "refresh", "r"}:
        wait_msg = await message.reply_text("⏳ Собираю Smart Money Ideas...")
    text = await loop.run_in_executor(
        None,
        partial(
            build_ideas_block,
            force_refresh=arg in {"rebuild", "refresh", "r"},
            rebuild=arg == "rebuild",
        ),
    )
    if wait_msg is not None:
        try:
            await wait_msg.delete()
        except Exception as exc:
            logger.debug("ideas wait message delete failed: %s", exc)
    await reply_long_text(update, with_version(text))


async def all_report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _check_access(update):
        return
    block_order = ["fg", "st", "fx", "dam", "news", "ideas"]
    for idx, block_name in enumerate(block_order):
        text, html_mode = await render_block_async(
            block_name=block_name,
            include_version=(idx == 0),
            news_spoilers=True,
        )
        await send_rendered_update(update, text, html_mode)


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _check_access(update):
        return
    target_chat_id = os.getenv("TELEGRAM_TARGET_CHAT_ID", "(not set)")
    openai_key_set = "yes" if os.getenv("OPENAI_API_KEY", "").strip() else "no"
    openai_model = os.getenv("OPENAI_MODEL", "gpt-5.6-terra")
    anthropic_key_set = "yes" if os.getenv("ANTHROPIC_API_KEY", "").strip() else "no"
    anthropic_model = os.getenv("ANTHROPIC_MODEL", ANTHROPIC_DEFAULT_MODEL)
    ai_provider = default_ai_provider()
    deploy_notify = "yes" if env_flag("SEND_DEPLOY_NOTIFICATION", True) else "no"
    has_job_queue = "yes" if context.application.job_queue is not None else "no"
    jobs = context.application.job_queue.jobs() if context.application.job_queue else []
    job_names = ", ".join(job.name for job in jobs) if jobs else "(none)"
    uptime = datetime.now(timezone.utc) - BOT_STARTED_AT
    uptime_str = f"{uptime.days}d {uptime.seconds // 3600}h {(uptime.seconds % 3600) // 60}m"
    await update.effective_message.reply_text(
        with_version(
            "Статус бота:\n"
            f"- Host: {socket.gethostname()}\n"
            f"- OS: {platform.platform(terse=True)}\n"
            f"- Hosting: {detect_hosting()}\n"
            f"- Started: {format_cyprus_time(BOT_STARTED_AT)} (up {uptime_str})\n"
            f"- Scheduler: {SCHEDULER_STATUS}\n"
            f"- job_queue available: {has_job_queue}\n"
            f"- TELEGRAM_TARGET_CHAT_ID: {target_chat_id}\n"
            f"- AI provider (news/digest): {ai_provider}\n"
            f"- ANTHROPIC_API_KEY set: {anthropic_key_set}\n"
            f"- ANTHROPIC_MODEL: {anthropic_model}\n"
            f"- OPENAI_API_KEY set: {openai_key_set}\n"
            f"- OPENAI_MODEL: {openai_model}\n"
            f"- SEND_DEPLOY_NOTIFICATION: {deploy_notify}\n"
            f"- jobs: {job_names}"
        )
    )


def ideas_scheduled_now(job_name: str, now: datetime | None = None) -> bool:
    """Ideas ride only the morning digest, on IDEAS_SCHEDULE_WEEKDAYS (Mon, Thu)."""
    if "0800" not in job_name:
        return False
    local = (now or datetime.now(timezone.utc)).astimezone(CYPRUS_TZ)
    return local.weekday() in IDEAS_SCHEDULE_WEEKDAYS


async def scheduled_report(context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = context.job.data
    # Both digests use the default provider (NEWS_AI_PROVIDER, default Claude).
    news_provider = default_ai_provider()
    block_order = ["fg", "st", "fx", "dam", "news"]
    if ideas_scheduled_now(context.job.name or ""):
        block_order.append("ideas")
    for idx, block_name in enumerate(block_order):
        text, html_mode = await render_block_async(
            block_name=block_name,
            include_version=(idx == 0),
            news_spoilers=True,
            news_provider=news_provider,
        )
        await send_rendered_chat(context, chat_id, text, html_mode)


async def _reply_digest_item(message, text: str, keyboard: InlineKeyboardMarkup) -> bool:
    """Send one digest message, waiting out Telegram flood limits. Returns success."""
    for _ in range(3):
        try:
            await message.reply_text(
                text,
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=keyboard,
            )
            return True
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 0.5)
        except Exception as exc:
            logger.warning("digest item send failed: %s", exc)
            return False
    logger.warning("digest item send failed: flood limit persisted after retries")
    return False


async def digest_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _check_access(update):
        return
    message = update.effective_message
    if message is None:
        return
    msg = await message.reply_text("⏳ Собираю дайджест...")

    loop = asyncio.get_running_loop()
    selected, error = await loop.run_in_executor(None, build_digest_v2)

    if error:
        await msg.edit_text(with_version(error))
        return

    await msg.delete()

    sent_items: list[dict[str, str]] = []
    for item in selected:
        cat = item.get("ai_category", item.get("category", "other"))
        icon = DIGEST_CATEGORY_ICONS.get(cat, "📰")
        headline = item.get("headline_ru", item.get("headline_en", ""))
        details = item.get("details_ru", item.get("details_en", ""))
        source = item.get("source", "")
        url = item.get("url", "")
        score_val = int(float(item.get("ai_score", "0")))

        text = f"{icon} <b>{html_escape(headline)}</b>\n"
        if details:
            text += f"<blockquote expandable>{html_escape(details)}</blockquote>\n"
        text += f"📊 {score_val} | {html_escape(source)}\n"
        if url:
            text += f'<a href="{html_escape(url, quote=True)}">Читать →</a>'

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔥", callback_data=reaction_callback_data("fire", source)),
                    InlineKeyboardButton("👍", callback_data=reaction_callback_data("like", source)),
                    InlineKeyboardButton("👎", callback_data=reaction_callback_data("dislike", source)),
                    InlineKeyboardButton("💩", callback_data=reaction_callback_data("poop", source)),
                ]
            ]
        )

        if await _reply_digest_item(message, text, keyboard):
            sent_items.append(item)

    if sent_items:
        await loop.run_in_executor(None, record_sent_digests, sent_items)

    summary = f"Дайджест: {len(sent_items)} новостей"
    failed_count = len(selected) - len(sent_items)
    if failed_count:
        summary += f" ({failed_count} не отправлено)"
    await message.reply_text(
        with_version(f"{summary} | {format_cyprus_time(datetime.now(timezone.utc))}")
    )


async def _ratings_backup_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    await backup_ratings_to_telegram(context.bot)


async def digest_reaction_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    if not _check_access(update):
        await query.answer("⛔")
        return

    parts = query.data.split(":", 2)
    if len(parts) != 3 or parts[0] not in {"dr", "dr2"}:
        return

    tag, reaction, ref = parts
    delta = DIGEST_REACTION_DELTAS.get(reaction)
    if delta is None:
        await query.answer("?")
        return

    if tag == "dr":
        # Legacy buttons referenced an in-memory hash map that didn't survive
        # restarts; rating by hash would pollute source_ratings.json.
        await query.answer("⚠️ Кнопка устарела (бот перезапускался)")
        return

    source_name = ref
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, update_source_rating, source_name, delta)

    icons = {"fire": "🔥", "like": "👍", "dislike": "👎", "poop": "💩"}
    await query.answer(f"{icons.get(reaction, '✓')} {source_name}")

    # Backup ratings to Telegram so they survive redeploys. Debounce via
    # job_queue so a burst of reactions produces one upload, not N pins.
    job_queue = context.application.job_queue
    if job_queue is not None:
        for job in job_queue.get_jobs_by_name("ratings_backup"):
            job.schedule_removal()
        job_queue.run_once(_ratings_backup_job, when=60, name="ratings_backup")
    else:
        await backup_ratings_to_telegram(context.bot)


async def on_startup(app) -> None:
    global SCHEDULER_STATUS
    # Restore source ratings from Telegram backup.
    restored = await restore_ratings_from_telegram(app.bot)
    if restored:
        ratings = load_source_ratings()
        count = len(ratings)
        logger.info("digest: restored %d source ratings from Telegram backup", count)
    await app.bot.set_my_commands(
        [
            BotCommand("start", "помощь"),
            BotCommand("fg", "Fear & Greed блок"),
            BotCommand("st", "Bitcoin и S&P"),
            BotCommand("fx", "валюты"),
            BotCommand("dam", "Cyprus reservoirs"),
            BotCommand("news", "новостной дайджест (v1)"),
            BotCommand("hot", "самые обсуждаемые новости"),
            BotCommand("digest", "tech-дайджест с ИИ-скорингом"),
            BotCommand("ideas", "Smart Money: 13F + strong buy"),
            BotCommand("all", "все блоки"),
            BotCommand("status", "статус scheduler и env"),
        ]
    )
    target_chat_id = get_target_chat_id()
    if not target_chat_id:
        SCHEDULER_STATUS = "disabled: TELEGRAM_TARGET_CHAT_ID is not set"
        return
    if app.job_queue is None:
        SCHEDULER_STATUS = "disabled: job_queue unavailable (install ptb[job-queue])"
        return

    app.job_queue.run_daily(
        scheduled_report,
        time=time(hour=8, minute=0, tzinfo=CYPRUS_TZ),
        data=target_chat_id,
        name="daily_report_0800_cyprus",
    )
    app.job_queue.run_daily(
        scheduled_report,
        time=time(hour=20, minute=0, tzinfo=CYPRUS_TZ),
        data=target_chat_id,
        name="daily_report_2000_cyprus",
    )
    day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    ideas_days = ", ".join(day_names[d] for d in sorted(IDEAS_SCHEDULE_WEEKDAYS) if 0 <= d < 7) or "never"
    SCHEDULER_STATUS = (
        f"enabled: 08:00 and 20:00 Europe/Nicosia (news AI: {default_ai_provider()}; "
        f"ideas: {ideas_days} 08:00)"
    )

    if env_flag("SEND_DEPLOY_NOTIFICATION", True):
        try:
            await app.bot.send_message(
                chat_id=target_chat_id,
                text=with_version(
                    "Deploy: bot restarted successfully.\n"
                    f"Time: {format_cyprus_time(datetime.now(timezone.utc))}\n"
                    f"Scheduler: {SCHEDULER_STATUS}"
                ),
            )
        except Exception as exc:
            logger.warning("deploy notification failed: %s", exc)


def _check_access(update: Update) -> bool:
    if ALLOWED_USER_ID is None:
        return True
    user = update.effective_user
    return user is not None and user.id == ALLOWED_USER_ID


def main() -> None:
    global ALLOWED_USER_ID
    load_dotenv()
    token = get_token()
    raw_uid = os.getenv("ALLOWED_USER_ID", "").strip()
    if raw_uid:
        ALLOWED_USER_ID = int(raw_uid)
    else:
        logger.warning(
            "ALLOWED_USER_ID is not set — bot commands (including OpenAI-backed "
            "/digest and /news) are open to ANY Telegram user"
        )

    app = ApplicationBuilder().token(token).post_init(on_startup).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("fg", fg))
    app.add_handler(CommandHandler("st", st))
    app.add_handler(CommandHandler("fx", fx))
    app.add_handler(CommandHandler("dam", dam))
    app.add_handler(CommandHandler("news", news))
    app.add_handler(CommandHandler("hot", hot))
    app.add_handler(CommandHandler("digest", digest_cmd))
    app.add_handler(CommandHandler("ideas", ideas))
    app.add_handler(CommandHandler("all", all_report))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CallbackQueryHandler(digest_reaction_callback, pattern=r"^dr2?:"))

    app.run_polling()


if __name__ == "__main__":
    main()
