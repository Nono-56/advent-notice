"""Outbound-only Atom/RSS notifier. Python standard library only."""
import argparse
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from email.utils import parsedate_to_datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request, urlopen
from xml.etree import ElementTree as XML
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

LOG = logging.getLogger("advent-notice")
QIITA = re.compile(r"/advent-calendar/(\d{4})/[^/]+(?:/feed(?:\.atom)?)?/?")
QIITA_ITEM = "tag:qiita.com,2012:Public::AdventCalendar::CalendarItem/"
QIITA_STORE = re.compile(
    r'<script\b[^>]*\bdata-js-react-on-rails-store="AppStoreWithReactOnRails"[^>]*>(.*?)</script\s*>',
    re.DOTALL,
)
TOKEN = re.compile(r"\{\{\s*(\w+)\s*\}\}")
ROLE = re.compile(r"[0-9]{17,20}")
DEFAULT = '{"content":"📅 {{date}} ｜ {{title}}\\n{{url}}"}'
LIMIT = 4 * 1024 * 1024
VARIABLES = ("title", "url", "author", "date", "day", "published", "feed_title",
             "source_url", "feed_url", "role_id", "role_mention", "role_mention_line", "daily_headline")


def weburl(value):
    try:
        u = urlsplit(value)
        if u.scheme in {"http", "https"} and u.hostname and not (u.username or u.password):
            return u
    except ValueError:
        pass
    return None


def clock(value):
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("times must be HH:MM")
    h, m = map(int, value.split(":"))
    return h * 60 + m


@dataclass(frozen=True)
class Config:
    source: str
    feed: str
    qiita_year: int | None
    zone: ZoneInfo
    first: date
    last: date
    send: int
    interval: int
    webhook: str
    role: str
    template: dict
    headlines: dict
    state: Path
    timeout: int

    @classmethod
    def load(cls, env, live=True):
        source = env.get("SOURCE_URL", "").strip()
        parts = weburl(source)
        if not parts:
            raise ValueError("SOURCE_URL must be an HTTP(S) calendar or XML feed URL")
        match = QIITA.fullmatch(parts.path) if parts.hostname == "qiita.com" else None
        override = env.get("FEED_URL", "").strip()
        feed = source
        if match and not re.search(r"/feed(?:\.atom)?/?$", parts.path):
            feed = parts._replace(path=parts.path.rstrip("/") + "/feed.atom", fragment="").geturl()
        feed = override or feed
        if not weburl(feed):
            raise ValueError("FEED_URL must be HTTP(S)")
        tz = ZoneInfo(env.get("APP_TIMEZONE", "Asia/Tokyo"))
        try:
            first = date.fromisoformat(env.get("ACTIVE_START_DATE", ""))
            last = date.fromisoformat(env.get("ACTIVE_END_DATE", ""))
        except ValueError:
            raise ValueError("set ACTIVE_START_DATE and ACTIVE_END_DATE (YYYY-MM-DD)") from None
        send = clock(env.get("SEND_TIME", "12:00"))
        interval = int(env.get("POLL_INTERVAL_MINUTES", "5"))
        timeout = int(env.get("HTTP_TIMEOUT_SECONDS", "12"))
        if not first <= last or not 1 <= interval <= 180 or not 1 <= timeout <= 30:
            raise ValueError("invalid date/time window, interval (1–180 min) or timeout (1–30 sec)")
        webhook = env.get("DISCORD_WEBHOOK_URL", "").strip()
        if live or webhook:
            u = weburl(webhook)
            if (not u or u.scheme != "https" or u.netloc != "discord.com" or u.fragment
                    or not re.fullmatch(r"/api/(?:v\d+/)?webhooks/\d+/[A-Za-z0-9_-]+/?", u.path)):
                raise ValueError("DISCORD_WEBHOOK_URL must be an official Discord HTTPS webhook")
            webhook = u._replace(query=urlencode({**dict(parse_qsl(u.query)), "wait": "true"})).geturl()
        role = env.get("DISCORD_ROLE_ID", "").strip()
        if role and not ROLE.fullmatch(role):
            raise ValueError("DISCORD_ROLE_ID must be a numeric Discord role ID")
        try:
            template = json.loads(env.get("DISCORD_PAYLOAD_JSON") or DEFAULT)
        except (ValueError, RecursionError):
            raise ValueError("DISCORD_PAYLOAD_JSON must be valid JSON") from None
        if not isinstance(template, dict):
            raise ValueError("DISCORD_PAYLOAD_JSON must be a JSON object")
        try:
            headlines = json.loads(env.get("DAILY_HEADLINES_JSON", "").strip() or "{}")
            if not isinstance(headlines, dict) or any(
                date.fromisoformat(k).isoformat() != k or not isinstance(v, str)
                or not v.strip() or "\r" in v or "\n" in v
                for k, v in headlines.items()
            ):
                raise ValueError
        except (ValueError, RecursionError):
            raise ValueError("DAILY_HEADLINES_JSON requires YYYY-MM-DD dates and non-empty single lines") from None
        cfg = cls(source, feed, int(match[1]) if match else None, tz, first, last,
                  send, interval, webhook, role, template, headlines,
                  Path(env.get("STATE_DIR", "./state")), timeout)
        cfg.payload(Entry("Sample title", "https://example.com/article", "Author", first,
                          "", "Calendar"))
        return cfg

    def payload(self, entry):
        mention = f"<@&{self.role}>" if self.role else ""
        day_key = entry.day.isoformat()
        mention_line = f"{mention}\n" if mention else ""
        vals = dict(zip(VARIABLES, (entry.title, entry.url, entry.author, day_key,
                                  str(entry.day.day), entry.published, entry.feed_title,
                                  self.source, self.feed, self.role, mention, mention_line,
                                  self.headlines.get(day_key, day_key)), strict=True))

        def render(obj):
            if isinstance(obj, str):
                def substitute(m):
                    token = m[1]
                    if token not in vals:
                        raise ValueError("unknown JSON template placeholder")
                    value = vals[token]
                    if token in {"title", "author", "feed_title"}:
                        value = " ".join(value.split()).replace("@", "@\u200b")
                    return value
                return TOKEN.sub(substitute, obj)
            if isinstance(obj, list):
                return [render(v) for v in obj]
            if isinstance(obj, dict):
                return {k: render(v) for k, v in obj.items()}
            return obj

        result = render(self.template)
        # The role setting is the only source of allowed pings.
        result["allowed_mentions"] = {"parse": [], "roles": [self.role] if self.role else []}
        content = result.get("content", "")
        embeds = result.get("embeds", [])
        if not isinstance(content, str) or not isinstance(embeds, list):
            raise ValueError("Discord content must be a string and embeds must be an array")
        if len(content.encode("utf-16-le")) // 2 > 2000 or len(embeds) > 10 or not (content.strip() or embeds):
            raise ValueError("Discord requires non-empty content (≤2000 chars) or embeds (≤10)")
        return result


@dataclass(frozen=True)
class Entry:
    title: str
    url: str
    author: str
    day: date
    published: str
    feed_title: str


def localname(tag):
    return tag.rsplit("}", 1)[-1]


def child(node, key):
    return next((e for e in node if localname(e.tag) == key), None)


def value(node, key):
    e = child(node, key)
    return "".join(e.itertext()).strip() if e is not None else ""


def timestamp(raw, zone):
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(raw)
        except (ValueError, TypeError, OverflowError):
            return None
    return parsed.replace(tzinfo=zone) if parsed.tzinfo is None else parsed.astimezone(zone)


def parse_feed(body, cfg, now, base_url=None, target=None, slots=None):
    target = target or now.date()
    root = XML.fromstring(body)
    kind = localname(root.tag).lower()
    if kind not in {"feed", "rss", "rdf"}:
        raise ValueError("source did not return an Atom/RSS feed")
    channel = child(root, "channel")
    feed_title = value(channel if channel is not None else root, "title")
    nodes = channel if kind == "rss" and channel is not None else root
    found = []
    for item in nodes:
        if localname(item.tag) not in {"entry", "item"}:
            continue
        raw = value(item, "published") or value(item, "pubDate") or value(item, "date")
        published = timestamp(raw, cfg.zone) if raw else None
        rank = item.findtext("{http://purl.org/atompub/rank/1.0}rank", "").strip()
        link = next((e for e in item if localname(e.tag) == "link"
                     and e.get("rel", "alternate") == "alternate"), None)
        if link is None:
            continue
        url = urljoin(base_url or cfg.feed, (link.get("href") or link.text or "").strip())
        title = value(item, "title")
        if not weburl(url) or not title or not (link.get("href") or (link.text or "").strip()):
            continue
        if cfg.qiita_year and rank:
            if not rank.isdecimal() or not 1 <= int(rank) <= 25:
                continue
            day = date(cfg.qiita_year, 12, int(rank))
        elif cfg.qiita_year and value(item, "id").startswith(QIITA_ITEM):
            # Native Qiita feeds can omit rank and put a late post on the wrong day.
            day = (slots or {}).get(url)
        else:
            day = published.date() if published else None
        if day != target or (published and published > now):
            continue
        author_el = child(item, "author")
        author = value(author_el, "name") if author_el is not None else ""
        author = author or value(item, "author") or value(item, "creator")
        found.append((published or datetime.combine(day, time.min, cfg.zone),
                      Entry(title, url, author, day, raw, feed_title)))
    # One message per date. When several are eligible, choose latest publication.
    return max(found, key=lambda pair: (pair[0], pair[1].url))[1] if found else None


def qiita_slots(html, year):
    match = QIITA_STORE.search(html)
    if not match:
        raise ValueError("Qiita slot data missing")
    data = json.loads(match[1])
    try:
        tables = data["adventCalendars"]["tableAdventCalendars"]
        if not isinstance(tables, list) or not tables:
            raise ValueError("Qiita calendar tables missing")
        slots = {}
        for table in tables:
            for item in table["items"]:
                url, day = item.get("url"), item.get("day")
                if (item.get("isRevealed") is not True or not isinstance(url, str)
                        or not weburl(url) or type(day) is not int or not 1 <= day <= 25):
                    continue
                slot = date(year, 12, day)
                slots[url] = slot if url not in slots or slots[url] == slot else None
        return slots
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("invalid Qiita slot data") from exc


def fetch_slots(cfg, data):
    if not cfg.qiita_year or QIITA_ITEM.encode() not in data:
        return {}
    u = urlsplit(cfg.source)
    path = re.sub(r"/feed(?:\.atom)?/?$", "", u.path)
    req = Request(u._replace(path=path, fragment="").geturl(), headers={"User-Agent": "advent-notice/1.0"})
    with urlopen(req, timeout=cfg.timeout) as response:
        html = response.read(LIMIT + 1)
    if len(html) > LIMIT:
        raise ValueError("Qiita page exceeds 4 MiB")
    return qiita_slots(html.decode("utf-8"), cfg.qiita_year)


def fetch_snapshot(cfg):
    req = Request(cfg.feed, headers={
        "User-Agent": "advent-notice/1.0",
        "Accept": "application/atom+xml, application/rss+xml, application/xml, text/xml",
    })
    with urlopen(req, timeout=cfg.timeout) as response:
        data = response.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError("feed exceeds 4 MiB")
        return data, response.geturl()


def fetch(cfg, now, target=None):
    data, base = fetch_snapshot(cfg)
    return parse_feed(data, cfg, now, base, target, fetch_slots(cfg, data))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def deliver(cfg, payload):
    req = Request(cfg.webhook, method="POST", data=json.dumps(payload, ensure_ascii=False).encode(),
                  headers={"Content-Type": "application/json", "User-Agent": "advent-notice/1.0"})
    try:
        with build_opener(NoRedirect()).open(req, timeout=cfg.timeout) as response:
            # wait=true makes a successful response confirmation of a saved message.
            return ("sent", 0) if response.status == 200 else ("uncertain", 0)
    except HTTPError as err:
        with err:
            if err.code == 429:
                try:
                    seconds = min(86400., max(1., float(json.loads(err.read(8192))["retry_after"])))
                except (ValueError, TypeError, KeyError):
                    try:
                        seconds = min(86400., max(1., float(err.headers.get("Retry-After", "60"))))
                    except ValueError:
                        seconds = 60.
                return "retry", seconds
            LOG.error("Discord HTTP %s (webhook URL omitted)", err.code)
            return ("rejected" if 300 <= err.code < 500 else "uncertain", 0)
    except (URLError, TimeoutError, OSError):
        return "uncertain", 0


class Journal:
    def __init__(self, cfg):
        cfg.state.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(cfg.state / "notice.sqlite3", isolation_level=None)
        self.db.execute("""CREATE TABLE IF NOT EXISTS delivery (
            feed TEXT, day TEXT, status TEXT, retry_at REAL DEFAULT 0, PRIMARY KEY(feed, day))""")
        self.feed = hashlib.sha256(cfg.feed.encode()).hexdigest()

    def get(self, day):
        return self.db.execute("SELECT status,retry_at FROM delivery WHERE feed=? AND day=?",
                               (self.feed, day.isoformat())).fetchone()

    def reserve(self, now, day=None):
        day = day or now.date()
        return bool(self.db.execute("""INSERT INTO delivery(feed,day,status)
            VALUES (?,?,'sending')
            ON CONFLICT(feed,day) DO UPDATE SET status='sending',retry_at=0
            WHERE status='retry' AND retry_at <= ?""",
            (self.feed, day.isoformat(), now.timestamp())).rowcount)

    def set(self, day, status, retry_at=0):
        self.db.execute("UPDATE delivery SET status=?,retry_at=? WHERE feed=? AND day=?",
                        (status, retry_at, self.feed, day.isoformat()))

    def reset(self, day):
        return self.db.execute("DELETE FROM delivery WHERE feed=? AND day=?",
                               (self.feed, day.isoformat())).rowcount


def minute(now):
    return now.hour * 60 + now.minute


def eligible_dates(cfg, now):
    latest = now.date()
    if minute(now) < cfg.send:
        if latest <= cfg.first:
            return
        latest -= timedelta(days=1)
    day = min(cfg.last, latest)
    while day >= cfg.first:
        yield day
        if day == cfg.first:
            break
        day -= timedelta(days=1)


def scheduled(cfg, now):
    # Use the same cadence day and night, but always check the send minute.
    return (next(eligible_dates(cfg, now), None) is not None
            and (minute(now) == cfg.send or minute(now) % cfg.interval == 0))


def suppressed(state, now):
    return state and (state[0] != "retry" or now.timestamp() < state[1])


def tick(cfg, journal, now, read=fetch, post=deliver, target=None):
    target = target or now.date()
    if not cfg.first <= target <= min(cfg.last, now.date()):
        return "closed"
    if target == now.date() and minute(now) < cfg.send:
        return "waiting-send-time"
    state = journal.get(target)
    if suppressed(state, now):
        return state[0]
    try:
        article = read(cfg, now, target)
    except HTTPError as err:
        LOG.warning("feed HTTP %s", err.code)
        err.close()
        return "feed-error"
    except (OSError, ValueError, XML.ParseError) as err:
        LOG.warning("feed read failed: %s", type(err).__name__)
        return "feed-error"
    if article is None:
        return "not-found"
    try:
        payload = cfg.payload(article)
    except ValueError as err:
        LOG.error("Discord template cannot render this article: %s", err)
        return "payload-error"
    if not journal.reserve(now, target):
        return "already-reserved"
    status, delay = post(cfg, payload)
    journal.set(target, status, now.timestamp() + cfg.timeout + delay if delay else 0)
    if status in {"uncertain", "rejected"}:
        LOG.error("delivery %s for %s; not retrying automatically; see README", status, target)
    else:
        LOG.info("delivery %s for %s", status, target)
    return status


def run_scheduled(cfg, journal, now, read=None, post=deliver):
    if not scheduled(cfg, now):
        return []
    pending = [day for day in eligible_dates(cfg, now)
               if not suppressed(journal.get(day), now)]
    if not pending:
        return []
    if read is None:
        try:
            data, base = fetch_snapshot(cfg)
            slots = fetch_slots(cfg, data)
        except HTTPError as err:
            LOG.warning("feed HTTP %s", err.code)
            err.close()
            return [(pending[0], "feed-error")]
        except (OSError, ValueError) as err:
            LOG.warning("feed read failed: %s", type(err).__name__)
            return [(pending[0], "feed-error")]

        def read(config, clock_now, target):
            return parse_feed(data, config, clock_now, base, target, slots)

    return [(day, tick(cfg, journal, now, read, post, target=day)) for day in pending]


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cli = argparse.ArgumentParser(description=__doc__)
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="perform one cron tick and exit")
    mode.add_argument("--check-config", action="store_true")
    mode.add_argument("--dry-run", action="store_true", help="read the feed, never send or mutate state")
    mode.add_argument("--reset-date", type=date.fromisoformat, metavar="YYYY-MM-DD",
                      help="delete this feed/date's state (operator recovery only)")
    cli.add_argument("--date", type=date.fromisoformat, help="inspect a feed date (dry-run only)")
    args = cli.parse_args()
    if args.date and not args.dry_run:
        cli.error("--date requires --dry-run")
    try:
        cfg = Config.load(os.environ, live=not (args.dry_run or args.reset_date))
        if args.check_config:
            print("Configuration OK")
        elif args.dry_run:
            now = datetime.now(cfg.zone)
            target = args.date or now.date()
            article = fetch(cfg, now, target)
            print(json.dumps(cfg.payload(article) if article else {"status": "no-article",
                              "date": target.isoformat()}, indent=2, ensure_ascii=False))
        elif args.reset_date or scheduled(cfg, now := datetime.now(cfg.zone)):
            journal = Journal(cfg)
            if args.reset_date:
                print(f"Rows reset: {journal.reset(args.reset_date)}")
            else:
                results = run_scheduled(cfg, journal, now)
                for target, result in results:
                    LOG.info("%s %s", target, result)
                return int(any(result in {"feed-error", "payload-error", "uncertain", "rejected", "sending"}
                               for _, result in results))
    except HTTPError as err:
        LOG.error("feed HTTP %s", err.code)
        return 1
    except (URLError, OSError, sqlite3.Error, XML.ParseError, ZoneInfoNotFoundError) as err:
        LOG.error("operation failed: %s", type(err).__name__)
        return 1
    except ValueError as err:
        LOG.error("invalid configuration or source: %s", err)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
