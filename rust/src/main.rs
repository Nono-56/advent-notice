use chrono::{DateTime, Datelike, NaiveDate, NaiveDateTime, TimeZone, Timelike, Utc};
use chrono_tz::Tz;
use fs2::FileExt;
use regex::Regex;
use reqwest::{
    Url,
    blocking::{Client, Response},
    redirect::Policy,
};
use roxmltree::Node;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    env,
    error::Error,
    fs::{self, File, OpenOptions},
    io::{Read, Write},
    path::PathBuf,
    sync::LazyLock,
    thread,
    time::Duration,
};

type Result<T> = std::result::Result<T, Box<dyn Error>>;
const MAX: usize = 4 * 1024 * 1024;
const AGENT: &str = "advent-notice/1.0";
static QIITA: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^/advent-calendar/(\d{4})/[^/]+(?:/feed(?:\.atom)?)?/?$").unwrap()
});
static FEED: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"/feed(?:\.atom)?/?$").unwrap());
const QIITA_ITEM: &str = "tag:qiita.com,2012:Public::AdventCalendar::CalendarItem/";
static QIITA_STORE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?s)<script\b[^>]*\bdata-js-react-on-rails-store="AppStoreWithReactOnRails"[^>]*>(.*?)</script\s*>"#).unwrap()
});
static HOOK: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^/api/(?:v\d+/)?webhooks/\d+/[A-Za-z0-9_-]+/?$").unwrap());
static ROLE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^[0-9]{17,20}$").unwrap());
static TOKENS: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\{\{\s*(\w+)\s*\}\}").unwrap());

struct Config {
    src: Url,
    feed: Url,
    webhook: Option<Url>,
    year: Option<i32>,
    role: String,
    template: Value,
    headlines: HashMap<String, String>,
    first: NaiveDate,
    last: NaiveDate,
    zone: Tz,
    send: u32,
    interval: u32,
    timeout: u64,
    state: PathBuf,
}
fn web(raw: &str) -> Result<Url> {
    let u = Url::parse(raw).map_err(|_| "invalid HTTP(S) URL")?;
    if !matches!(u.scheme(), "https" | "http")
        || u.host_str().is_none()
        || !u.username().is_empty()
        || u.password().is_some()
    {
        return Err("invalid HTTP(S) URL".into());
    }
    Ok(u)
}
fn clock(raw: &str) -> Result<u32> {
    if raw.len() != 5
        || raw.as_bytes()[2] != b':'
        || !raw
            .bytes()
            .enumerate()
            .all(|(i, b)| i == 2 || b.is_ascii_digit())
    {
        return Err("time must be HH:MM".into());
    }
    let h: u32 = raw[..2].parse()?;
    let m: u32 = raw[3..].parse()?;
    if h > 23 || m > 59 {
        return Err("time must be HH:MM".into());
    }
    Ok(h * 60 + m)
}
fn day(raw: &str) -> Result<NaiveDate> {
    let d = NaiveDate::parse_from_str(raw, "%Y-%m-%d")?;
    if raw.len() != 10 || d.to_string() != raw {
        return Err("date must be YYYY-MM-DD".into());
    }
    Ok(d)
}
impl Config {
    fn load(get: impl Fn(&str) -> Option<String>, live: bool) -> Result<Self> {
        let val = |key, default: &str| {
            get(key)
                .map(|v| v.trim().to_string())
                .filter(|v| !v.is_empty())
                .unwrap_or_else(|| default.to_string())
        };
        let src = web(&val("SOURCE_URL", ""))?;
        let year = if src.host_str() == Some("qiita.com") {
            QIITA.captures(src.path()).and_then(|m| m[1].parse().ok())
        } else {
            None
        };
        let feed = match get("FEED_URL").filter(|v| !v.trim().is_empty()) {
            Some(v) => web(v.trim())?,
            None => {
                let mut feed = src.clone();
                if year.is_some() && !FEED.is_match(feed.path()) {
                    let path = format!("{}/feed.atom", feed.path().trim_end_matches('/'));
                    feed.set_path(&path);
                    feed.set_fragment(None);
                }
                feed
            }
        };
        let first = day(&val("ACTIVE_START_DATE", ""))?;
        let last = day(&val("ACTIVE_END_DATE", ""))?;
        let send = clock(&val("SEND_TIME", "12:00"))?;
        let interval: u32 = val("POLL_INTERVAL_MINUTES", "5").parse()?;
        let timeout: u64 = val("HTTP_TIMEOUT_SECONDS", "12").parse()?;
        if first > last
            || !(1..=180).contains(&interval)
            || !(1..=30).contains(&timeout)
        {
            return Err(
                "invalid date/time window, interval (1–180 min) or timeout (1–30 sec)".into(),
            );
        }
        let role = val("DISCORD_ROLE_ID", "");
        if !role.is_empty() && !ROLE.is_match(&role) {
            return Err("invalid Discord role ID".into());
        }
        let hb = val("DISCORD_WEBHOOK_URL", "");
        let webhook = if live || !hb.is_empty() {
            let mut u = web(&hb).map_err(|_| "invalid Discord webhook URL")?;
            if u.scheme() != "https"
                || u.host_str() != Some("discord.com")
                || u.port().is_some()
                || u.fragment().is_some()
                || !HOOK.is_match(u.path())
            {
                return Err("invalid Discord webhook URL".into());
            }
            let q: Vec<_> = u
                .query_pairs()
                .into_owned()
                .filter(|(k, _)| k != "wait")
                .collect();
            u.query_pairs_mut()
                .clear()
                .extend_pairs(q)
                .append_pair("wait", "true");
            Some(u)
        } else {
            None
        };
        let template = serde_json::from_str(&val(
            "DISCORD_PAYLOAD_JSON",
            r#"{"content":"📅 {{date}} ｜ {{title}}\n{{url}}"}"#,
        ))
        .map_err(|_| "invalid DISCORD_PAYLOAD_JSON")?;
        let headlines: HashMap<String, String> =
            serde_json::from_str(&val("DAILY_HEADLINES_JSON", "{}"))
                .map_err(|_| "DAILY_HEADLINES_JSON must map dates to strings")?;
        if headlines.iter().any(|(key, line)| {
            day(key).is_err() || line.trim().is_empty() || line.contains(['\n', '\r'])
        }) {
            return Err("daily headlines require YYYY-MM-DD dates and non-empty single lines".into());
        }
        let cfg = Self {
            src,
            feed,
            webhook,
            year,
            role,
            template,
            headlines,
            first,
            last,
            send,
            interval,
            timeout,
            zone: val("APP_TIMEZONE", "Asia/Tokyo")
                .parse()
                .map_err(|_| "unknown APP_TIMEZONE")?,
            state: val("STATE_DIR", "./state").into(),
        };
        payload(
            &cfg,
            &Entry {
                title: "Example".into(),
                url: "https://example.com/article".into(),
                author: "".into(),
                date: cfg.first,
                published: "".into(),
                feed_title: "Feed".into(),
            },
        )?;
        Ok(cfg)
    }
    fn eligible_dates(&self, now: DateTime<Tz>) -> impl Iterator<Item = NaiveDate> {
        let latest = if minute(now) >= self.send {
            Some(now.date_naive())
        } else {
            now.date_naive().pred_opt()
        };
        let first = self.first;
        std::iter::successors(latest.map(|day| day.min(self.last)), move |day| {
            day.pred_opt()
        })
        .take_while(move |day| *day >= first)
    }

    fn scheduled(&self, now: DateTime<Tz>) -> bool {
        let m = minute(now);
        (m == self.send || m.is_multiple_of(self.interval))
            && self.eligible_dates(now).next().is_some()
    }

}
fn minute(now: DateTime<Tz>) -> u32 {
    now.hour() * 60 + now.minute()
}
struct Entry {
    title: String,
    url: String,
    author: String,
    date: NaiveDate,
    published: String,
    feed_title: String,
}
fn child<'a, 'b>(node: Node<'a, 'b>, field: &str) -> Option<Node<'a, 'b>> {
    node.children()
        .find(|n| n.has_tag_name(field) || n.is_element() && n.tag_name().name() == field)
}
fn txt(node: Node<'_, '_>, field: &str) -> String {
    child(node, field)
        .map(|n| {
            n.descendants()
                .filter(|n| n.is_text())
                .filter_map(|n| n.text())
                .collect::<String>()
                .trim()
                .to_owned()
        })
        .unwrap_or_default()
}
fn getdate(raw: &str, zone: Tz) -> Option<DateTime<Tz>> {
    DateTime::parse_from_rfc3339(raw)
        .or_else(|_| DateTime::parse_from_rfc2822(raw))
        .map(|d| d.with_timezone(&zone))
        .ok()
        .or_else(|| {
            NaiveDateTime::parse_from_str(raw, "%Y-%m-%dT%H:%M:%S%.f")
                .ok()
                .or_else(|| day(raw).ok()?.and_hms_opt(0, 0, 0))
                .and_then(|v| zone.from_local_datetime(&v).earliest())
        })
}
#[cfg(test)]
fn parse_feed(body: &str, cfg: &Config, now: DateTime<Tz>, base: &Url) -> Result<Option<Entry>> {
    parse_for_date(body, cfg, now, now.date_naive(), base, &HashMap::new())
}
fn parse_for_date(
    body: &str,
    cfg: &Config,
    now: DateTime<Tz>,
    target: NaiveDate,
    base: &Url,
    slots: &HashMap<String, Option<NaiveDate>>,
) -> Result<Option<Entry>> {
    let doc = roxmltree::Document::parse(body).map_err(|_| "invalid feed XML")?;
    let root = doc.root_element();
    let kind = root.tag_name().name().to_ascii_lowercase();
    if !matches!(kind.as_str(), "feed" | "rss" | "rdf") {
        return Err("expected RSS/Atom XML".into());
    }
    let chan = child(root, "channel").unwrap_or(root);
    let feed_title = txt(chan, "title");
    let nodes = if kind == "rss" { chan } else { root };
    let mut best: Option<(Option<DateTime<Tz>>, Entry)> = None;
    for item in nodes
        .children()
        .filter(|n| n.is_element() && matches!(n.tag_name().name(), "entry" | "item"))
    {
        let raw = ["published", "pubDate", "date"]
            .iter()
            .map(|tag| txt(item, tag))
            .find(|s| !s.is_empty())
            .unwrap_or_default();
        let published = getdate(&raw, cfg.zone);
        let rank = item
            .children()
            .find(|n| n.has_tag_name(("http://purl.org/atompub/rank/1.0", "rank")))
            .and_then(|n| n.text())
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let href = item
            .children()
            .find(|n| {
                n.is_element()
                    && n.tag_name().name() == "link"
                    && n.attribute("rel").unwrap_or("alternate") == "alternate"
            })
            .and_then(|n| n.attribute("href").or_else(|| n.text()))
            .map(str::trim);
        let Some(href) = href.filter(|v| !v.is_empty()) else {
            continue;
        };
        let Some(url) = base
            .join(href)
            .ok()
            .filter(|x| web(x.as_str()).is_ok())
            .map(|u| u.to_string())
        else {
            continue;
        };
        let slot = match (cfg.year, rank) {
            (Some(y), Some(d)) => d
                .parse::<u32>()
                .ok()
                .filter(|d| (1..=25).contains(d))
                .and_then(|d| NaiveDate::from_ymd_opt(y, 12, d)),
            (Some(_), None) if txt(item, "id").starts_with(QIITA_ITEM) => {
                slots.get(&url).copied().flatten()
            }
            _ => published.map(|d| d.date_naive()),
        };
        if slot != Some(target) || published.is_some_and(|d| d > now) {
            continue;
        }
        let title = txt(item, "title");
        if title.is_empty() {
            continue;
        }
        let author = child(item, "author")
            .map(|n| txt(n, "name"))
            .filter(|a| !a.is_empty())
            .unwrap_or_else(|| {
                let a = txt(item, "author");
                if a.is_empty() {
                    txt(item, "creator")
                } else {
                    a
                }
            });
        if best
            .as_ref()
            .is_none_or(|(d, e)| (published, &url) > (*d, &e.url))
        {
            best = Some((
                published,
                Entry {
                    title,
                    url,
                    author,
                    date: target,
                    published: raw,
                    feed_title: feed_title.clone(),
                },
            ));
        }
    }
    Ok(best.map(|(_, e)| e))
}
fn payload(cfg: &Config, item: &Entry) -> Result<Value> {
    let clean = |v: &str| {
        v.split_whitespace()
            .collect::<Vec<_>>()
            .join(" ")
            .replace('@', "@\u{200b}")
    };
    let date = item.date.to_string();
    let mention = if cfg.role.is_empty() {
        String::new()
    } else {
        format!("<@&{}>", cfg.role)
    };
    let mention_line = if mention.is_empty() {
        String::new()
    } else {
        format!("{mention}\n")
    };
    let vals = HashMap::from([
        ("title", clean(&item.title)),
        ("author", clean(&item.author)),
        ("url", item.url.clone()),
        ("daily_headline", cfg.headlines.get(&date).cloned().unwrap_or_else(|| date.clone())),
        ("date", date),
        ("day", item.date.day().to_string()),
        ("published", item.published.clone()),
        ("feed_title", clean(&item.feed_title)),
        ("source_url", cfg.src.to_string()),
        ("feed_url", cfg.feed.to_string()),
        ("role_id", cfg.role.clone()),
        ("role_mention", mention),
        ("role_mention_line", mention_line),
    ]);
    fn render(value: &mut Value, vals: &HashMap<&str, String>) -> Result<()> {
        match value {
            Value::String(s) => {
                if TOKENS.captures_iter(s).any(|m| !vals.contains_key(&m[1])) {
                    return Err("unknown Discord template placeholder".into());
                }
                *s = TOKENS
                    .replace_all(s, |m: &regex::Captures<'_>| vals[&m[1]].clone())
                    .into_owned();
            }
            Value::Array(xs) => {
                for x in xs {
                    render(x, vals)?;
                }
            }
            Value::Object(o) => {
                for x in o.values_mut() {
                    render(x, vals)?;
                }
            }
            _ => {}
        }
        Ok(())
    }
    let mut data = cfg.template.clone();
    render(&mut data, &vals)?;
    let o = data
        .as_object_mut()
        .ok_or("Discord template must be a JSON object")?;
    let content = o
        .get("content")
        .map_or(Ok(""), |v| v.as_str().ok_or("content must be a string"))?;
    let embeds = o.get("embeds").map_or(Ok(0), |v| {
        v.as_array().map(Vec::len).ok_or("embeds must be an array")
    })?;
    if (content.trim().is_empty() && embeds == 0)
        || content.encode_utf16().count() > 2000
        || embeds > 10
    {
        return Err("invalid Discord content or embeds".into());
    }
    o.insert(
        "allowed_mentions".into(),
        json!({"parse":[], "roles":if cfg.role.is_empty(){vec![]}else{vec![&cfg.role]}}),
    );
    Ok(data)
}

fn read_response(response: Response, limit: usize) -> Result<String> {
    let mut body = Vec::new();
    response.take((limit + 1) as u64).read_to_end(&mut body)?;
    if body.len() > limit {
        return Err("response exceeds size limit".into());
    }
    Ok(String::from_utf8(body)?)
}
type QiitaSlots = HashMap<String, Option<NaiveDate>>;

fn qiita_slots(html: &str, year: i32) -> Result<QiitaSlots> {
    let captures = QIITA_STORE.captures(html).ok_or("Qiita slot data missing")?;
    let store: Value = serde_json::from_str(&captures[1]).map_err(|_| "invalid Qiita slot data")?;
    let tables = store["adventCalendars"]["tableAdventCalendars"]
        .as_array().filter(|tables| !tables.is_empty()).ok_or("Qiita calendar tables missing")?;
    let mut slots = QiitaSlots::new();
    for table in tables {
        let items = table["items"].as_array().ok_or("invalid Qiita calendar items")?;
        for item in items {
            if item["isRevealed"].as_bool() != Some(true) {
                continue;
            }
            let Some(url) = item["url"].as_str().and_then(|url| web(url).ok()) else { continue };
            let Some(day) = item["day"].as_u64().filter(|d| (1..=25).contains(d)) else { continue };
            let slot = NaiveDate::from_ymd_opt(year, 12, day as u32);
            slots.entry(url.to_string()).and_modify(|prev| {
                if *prev != slot { *prev = None; }
            }).or_insert(slot);
        }
    }
    Ok(slots)
}

struct FeedSnapshot {
    body: String,
    base: Url,
    slots: QiitaSlots,
}
impl FeedSnapshot {
    fn article(&self, cfg: &Config, now: DateTime<Tz>, target: NaiveDate) -> Result<Option<Entry>> {
        parse_for_date(&self.body, cfg, now, target, &self.base, &self.slots)
    }
}
fn fetch_snapshot(client: &Client, cfg: &Config) -> Result<FeedSnapshot> {
    let response = client
        .get(cfg.feed.clone())
        .header(
            "Accept",
            "application/atom+xml, application/rss+xml, application/xml, text/xml",
        )
        .send()
        .map_err(|_| "feed request failed")?;
    if !response.status().is_success() {
        return Err(format!("feed HTTP {}", response.status().as_u16()).into());
    }
    let base = response.url().clone();
    let body = read_response(response, MAX)?;
    let slots = match cfg.year {
        Some(year) if body.contains(QIITA_ITEM) => {
            let mut calendar = cfg.src.clone();
            let path = FEED.replace(calendar.path(), "").into_owned();
            calendar.set_path(&path);
            calendar.set_fragment(None);
            let page = client.get(calendar).send().map_err(|_| "Qiita calendar request failed")?;
            if !page.status().is_success() {
                return Err(format!("Qiita calendar HTTP {}", page.status().as_u16()).into());
            }
            qiita_slots(&read_response(page, MAX)?, year)?
        }
        _ => QiitaSlots::new(),
    };
    Ok(FeedSnapshot { body, base, slots })
}
#[derive(Default, Serialize, Deserialize)]
struct State {
    status: String,
    retry_at: i64,
}
struct Journal {
    dir: PathBuf,
}
impl Journal {
    fn new(cfg: &Config) -> Result<Self> {
        let dir = cfg.state.join(format!(
            "{:x}",
            Sha256::digest(cfg.feed.as_str().as_bytes())
        ));
        fs::create_dir_all(&dir)?;
        Ok(Self { dir })
    }
    fn lock(&self) -> Result<File> {
        let f = OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(self.dir.join("lock"))?;
        FileExt::lock_exclusive(&f)?;
        Ok(f)
    }
    fn read(&self, date: NaiveDate) -> Result<State> {
        match fs::read(self.dir.join(format!("{date}.json"))) {
            Ok(bytes) => Ok(serde_json::from_slice(&bytes)?),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(State::default()),
            Err(e) => Err(e.into()),
        }
    }
    fn write(&self, date: NaiveDate, status: &str, retry_at: i64) -> Result<()> {
        let tmp = self.dir.join(format!(".{date}.tmp"));
        let mut f = File::create(&tmp)?;
        f.write_all(&serde_json::to_vec(&State {
            status: status.into(),
            retry_at,
        })?)?;
        f.sync_all()?;
        fs::rename(tmp, self.dir.join(format!("{date}.json")))?;
        File::open(&self.dir)?.sync_all()?;
        Ok(())
    }
    fn reset(&self, date: NaiveDate) -> Result<()> {
        let _lock = self.lock()?;
        match fs::remove_file(self.dir.join(format!("{date}.json"))) {
            Ok(()) => {
                File::open(&self.dir)?.sync_all()?;
                println!("Rows reset: 1");
                Ok(())
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                println!("Rows reset: 0");
                Ok(())
            }
            Err(e) => Err(e.into()),
        }
    }
}
fn deliver(client: &Client, cfg: &Config, data: &Value) -> (&'static str, i64) {
    let Ok(res) = client
        .post(cfg.webhook.as_ref().expect("validated").clone())
        .json(data)
        .send()
    else {
        return ("uncertain", 0);
    };
    match res.status().as_u16() {
        200 => ("sent", 0),
        429 => {
            let header = res
                .headers()
                .get("Retry-After")
                .and_then(|v| v.to_str().ok())
                .and_then(|v| v.parse::<f64>().ok());
            let body = read_response(res, 8192)
                .ok()
                .and_then(|s| serde_json::from_str::<Value>(&s).ok());
            let seconds = body
                .and_then(|v| v["retry_after"].as_f64())
                .or(header)
                .filter(|n| n.is_finite())
                .unwrap_or(60.)
                .clamp(1., 86400.)
                .ceil() as i64;
            ("retry", Utc::now().timestamp() + seconds)
        }
        code @ 300..=499 => {
            eprintln!("Discord HTTP {code}");
            ("rejected", 0)
        }
        code => {
            eprintln!("Discord HTTP {code}");
            ("uncertain", 0)
        }
    }
}
fn suppressed(state: &State, now: DateTime<Tz>) -> bool {
    !state.status.is_empty() && (state.status != "retry" || state.retry_at > now.timestamp())
}
fn pending_dates(cfg: &Config, journal: &Journal, now: DateTime<Tz>) -> Result<Vec<NaiveDate>> {
    let mut pending = Vec::new();
    for date in cfg.eligible_dates(now) {
        if !suppressed(&journal.read(date)?, now) {
            pending.push(date);
        }
    }
    Ok(pending)
}

fn tick(
    cfg: &Config,
    journal: &Journal,
    discord: &Client,
    now: DateTime<Tz>,
    date: NaiveDate,
    snapshot: &FeedSnapshot,
) -> Result<()> {
    let article = match snapshot.article(cfg, now, date) {
        Ok(item) => item,
        Err(err) => {
            eprintln!("{date} feed-error: {err}");
            return Ok(());
        }
    };
    let Some(article) = article else {
        eprintln!("{date} not-found");
        return Ok(());
    };
    let data = match payload(cfg, &article) {
        Ok(v) => v,
        Err(err) => {
            eprintln!("{date} payload-error: {err}");
            return Ok(());
        }
    };
    let _lock = journal.lock()?;
    if suppressed(&journal.read(date)?, now) {
        return Ok(());
    }
    journal.write(date, "sending", 0)?;
    let (status, retry_at) = deliver(discord, cfg, &data);
    journal.write(date, status, retry_at)?;
    eprintln!("{date} {status}");
    Ok(())
}
fn run() -> Result<()> {
    let args = env::args().skip(1).collect::<Vec<_>>();
    let [mode, rest @ ..] = args.as_slice() else {
        return daemon(Config::load(|k| env::var(k).ok(), true)?);
    };
    let cfg = |live| Config::load(|k| env::var(k).ok(), live);
    match (mode.as_str(), rest) {
        ("--check-config", []) => {
            cfg(true)?;
            println!("Configuration OK");
        }
        ("--dry-run", rest) => {
            let cfg = cfg(false)?;
            let now = Utc::now().with_timezone(&cfg.zone);
            let target = match rest {
                [] => now.date_naive(),
                [flag, date] if flag == "--date" => day(date)?,
                _ => return Err("usage: --dry-run [--date YYYY-MM-DD]".into()),
            };
            let feed = Client::builder()
                .user_agent(AGENT)
                .timeout(Duration::from_secs(cfg.timeout))
                .build()?;
            let snapshot = fetch_snapshot(&feed, &cfg)?;
            let data = match snapshot.article(&cfg, now, target)? {
                Some(v) => payload(&cfg, &v)?,
                None => json!({"status":"no-article", "date":target.to_string()}),
            };
            println!("{}", serde_json::to_string_pretty(&data)?);
        }
        ("--reset-date", [date]) => Journal::new(&cfg(false)?)?.reset(day(date)?)?,
        ("--help", []) => println!(
            "advent-notice [--check-config | --dry-run [--date YYYY-MM-DD] | --reset-date YYYY-MM-DD]"
        ),
        _ => return Err("unknown arguments; see --help".into()),
    }
    Ok(())
}
fn daemon(cfg: Config) -> Result<()> {
    let builder = || {
        Client::builder()
            .user_agent(AGENT)
            .timeout(Duration::from_secs(cfg.timeout))
    };
    let feed = builder().build()?;
    let discord = builder().redirect(Policy::none()).build()?;
    let journal = Journal::new(&cfg)?;
    eprintln!(
        "started; active {} through {}, timezone {}, no inbound listener",
        cfg.first, cfg.last, cfg.zone
    );
    let mut first = true;
    let mut last_slot = None;
    loop {
        let now = Utc::now().with_timezone(&cfg.zone);
        let slot = now.timestamp().div_euclid(60);
        if last_slot != Some(slot) && (first || cfg.scheduled(now)) {
            let pending = pending_dates(&cfg, &journal, now)?;
            if !pending.is_empty() {
                match fetch_snapshot(&feed, &cfg) {
                    Ok(snapshot) => {
                        for date in pending {
                            tick(&cfg, &journal, &discord, now, date, &snapshot)?;
                        }
                    }
                    Err(err) => eprintln!("{} feed-error: {err}", now.date_naive()),
                }
            }
        }
        first = false;
        last_slot = Some(slot);
        let now_ms = Utc::now().timestamp_millis();
        thread::sleep(Duration::from_millis(
            (60_000 - now_ms.rem_euclid(60_000)) as u64,
        ));
    }
}
fn main() {
    if let Err(err) = run() {
        eprintln!("advent-notice: {err}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    const CAL: &str = include_str!("../../tests/fixtures/calendar.atom");
    const RSS: &str = include_str!("../../tests/fixtures/rss.xml");
    fn settings(name: &str) -> Option<String> {
        Some(
            match name {
                "SOURCE_URL" => "https://qiita.com/advent-calendar/2026/shibalab",
                "ACTIVE_START_DATE" => "2026-12-01",
                "ACTIVE_END_DATE" => "2026-12-25",
                "DISCORD_ROLE_ID" => "123456789012345678",
                "DISCORD_PAYLOAD_JSON" => {
                    r#"{"content":"{{role_mention}} {{title}}","embeds":[{"url":"{{url}}"}]}"#
                }
                _ => return None,
            }
            .into(),
        )
    }
    fn at(c: &Config, h: u32, m: u32, d: u32) -> DateTime<Tz> {
        c.zone
            .with_ymd_and_hms(2026, 12, d, h, m, 0)
            .single()
            .unwrap()
    }
    #[test]
    fn qiita_slot_not_old_publication_date_and_no_unintended_mentions() {
        let c = Config::load(settings, false).unwrap();
        assert_eq!(
            c.feed.as_str(),
            "https://qiita.com/advent-calendar/2026/shibalab/feed.atom"
        );
        let article = parse_feed(CAL, &c, at(&c, 12, 0, 1), &c.feed)
            .unwrap()
            .unwrap();
        assert_eq!(article.url, "https://zenn.dev/example/articles/sample");
        assert_eq!(article.author, "著者");
        let p = payload(&c, &article).unwrap();
        assert_eq!(
            p["allowed_mentions"],
            json!({"parse":[], "roles":["123456789012345678"]})
        );
        assert!(p["content"].as_str().unwrap().contains("@\u{200b}everyone"));
    }
    #[test]
    fn shibalab_sample_all_days_and_top_role() {
        let sample: HashMap<_, _> = include_str!("../../.env.example")
            .lines()
            .filter(|l| !l.starts_with('#'))
            .filter_map(|l| l.split_once('='))
            .map(|(key, val)| (key, val.trim_matches('\'')))
            .collect();
        for role in ["", "123456789012345678"] {
            let c = Config::load(
                |key| if key == "DISCORD_ROLE_ID" { Some(role.into()) } else {
                    sample.get(key).map(|value| value.to_string())
                },
                false,
            ).unwrap();
            assert_eq!(c.headlines.len(), 25);
            assert_eq!(c.headlines["2026-12-02"], "12/2(水) 日本人宇宙飛行記念日です");
            for n in 1..=25 {
                let d = at(&c, 12, 0, n).date_naive();
                let item = Entry {
                    title: "タイトル".into(),
                    url: "https://example.org/article".into(),
                    author: String::new(),
                    date: d,
                    published: String::new(),
                    feed_title: String::new(),
                };
                let p = payload(&c, &item).unwrap();
                let prefix = if role.is_empty() { String::new() } else { format!("<@&{role}>\n") };
                assert_eq!(p["content"], format!(
                    "{prefix}{}\n🎄ShibaLab Advent Calendar 2026🎄 day{n}\nタイトル\nhttps://example.org/article",
                    c.headlines[&d.to_string()]
                ));
                assert_eq!(p["allowed_mentions"],
                    json!({"parse": [], "roles": if role.is_empty() { vec![] } else { vec![role] }}));
            }
        }
    }

    #[test]
    fn invalid_daily_headline_and_fallback() {
        for invalid in [r#"[]"#, r#"{"2026-12-32":"line"}"#, r#"{"2026-12-01":7}"#,
                        r#"{"2026-12-01":"line\nnext"}"#] {
            assert!(Config::load(|k| {
                if k == "DAILY_HEADLINES_JSON" { Some(invalid.into()) } else { settings(k) }
            }, false).is_err(), "{invalid}");
        }
        let c = Config::load(|k| {
            if k == "DISCORD_PAYLOAD_JSON" {
                Some(r#"{"content":"{{daily_headline}}"}"#.into())
            } else { settings(k) }
        }, false).unwrap();
        let item = parse_feed(CAL, &c, at(&c, 12, 0, 1), &c.feed).unwrap().unwrap();
        assert_eq!(payload(&c, &item).unwrap()["content"], "2026-12-01");
    }

    #[test]
    fn rss_uses_local_publication_date() {
        let c = Config::load(
            |k| {
                if k == "SOURCE_URL" {
                    Some("https://example.com/rss.xml".into())
                } else {
                    settings(k)
                }
            },
            false,
        )
        .unwrap();
        assert_eq!(
            parse_feed(RSS, &c, at(&c, 12, 0, 1), &c.feed)
                .unwrap()
                .unwrap()
                .title,
            "Today & useful"
        );
        assert!(parse_feed("<html/>", &c, at(&c, 12, 0, 1), &c.feed).is_err());
    }
    #[test]
    fn schedule_adds_each_date_at_send_time_and_keeps_all_older_dates() {
        let c = Config::load(
            |k| match k {
                "POLL_INTERVAL_MINUTES" => Some("7".into()),
                "SEND_TIME" => Some("12:02".into()),
                _ => settings(k),
            },
            false,
        )
        .unwrap();
        assert!(!c.scheduled(at(&c, 11, 54, 1)));
        assert!(c.scheduled(at(&c, 12, 2, 1)));
        assert!(c.scheduled(at(&c, 0, 0, 3)));
        let dec1 = day("2026-12-01").unwrap();
        let dec2 = day("2026-12-02").unwrap();
        let dec3 = day("2026-12-03").unwrap();
        assert_eq!(c.eligible_dates(at(&c, 11, 59, 3)).collect::<Vec<_>>(), [dec2, dec1]);
        assert_eq!(c.eligible_dates(at(&c, 12, 2, 3)).collect::<Vec<_>>(), [dec3, dec2, dec1]);
        assert_eq!(c.eligible_dates(at(&c, 12, 2, 27)).count(), 25);
    }

    #[test]
    fn existing_sent_date_does_not_block_unposted_older_dates() {
        let mut c = Config::load(settings, false).unwrap();
        c.state = std::env::temp_dir().join(format!("advent-pending-{}", std::process::id()));
        let journal = Journal::new(&c).unwrap();
        let dec3 = day("2026-12-03").unwrap();
        let dec2 = day("2026-12-02").unwrap();
        let dec1 = day("2026-12-01").unwrap();
        journal.write(dec3, "sent", 0).unwrap();
        assert_eq!(pending_dates(&c, &journal, at(&c, 12, 5, 3)).unwrap(), [dec2, dec1]);
        journal.write(dec2, "uncertain", 0).unwrap();
        assert_eq!(pending_dates(&c, &journal, at(&c, 0, 5, 4)).unwrap(), [dec1]);
        std::fs::remove_dir_all(&c.state).unwrap();
    }

    #[test]
    fn native_qiita_rankless_feed_uses_calendar_slots() {
        let cfg = Config::load(settings, false).unwrap();
        let body = include_str!("../../tests/fixtures/qiita-rankless.atom");
        let html = include_str!("../../tests/fixtures/qiita-slots.html");
        let slots = qiita_slots(html, 2026).unwrap();
        let now = at(&cfg, 12, 0, 12);
        let dec11 = day("2026-12-11").unwrap();
        assert!(parse_for_date(body, &cfg, now, dec11, &cfg.feed, &HashMap::new()).unwrap().is_none());
        assert_eq!(parse_for_date(body, &cfg, now, dec11, &cfg.feed, &slots).unwrap().unwrap().title,
                   "Late day 11");
        assert_eq!(parse_for_date(body, &cfg, now, now.date_naive(), &cfg.feed, &slots)
                   .unwrap().unwrap().title, "Day 12");
    }

    #[test]
    fn late_qiita_entry_uses_previous_slot_and_real_publication_time() {
        let c = Config::load(settings, false).unwrap();
        let body = r#"<feed xmlns:a="http://purl.org/atompub/rank/1.0">
            <entry><a:rank>1</a:rank><title>Late</title>
            <published>2026-12-02T00:05:00+09:00</published>
            <link href="https://example.com/late"/></entry></feed>"#;
        let prev = at(&c, 0, 0, 1).date_naive();
        assert!(parse_for_date(body, &c, at(&c, 0, 4, 2), prev, &c.feed, &HashMap::new()).unwrap().is_none());
        assert!(parse_feed(body, &c, at(&c, 0, 5, 2), &c.feed).unwrap().is_none());
        let item = parse_for_date(body, &c, at(&c, 0, 5, 2), prev, &c.feed, &HashMap::new()).unwrap().unwrap();
        assert_eq!(item.date, prev);
        assert_eq!(item.title, "Late");
    }

    #[test]
    fn restart_retains_reservation_and_retry_deadline() {
        let state = std::env::temp_dir().join(format!(
            "advent-test-{}-{}",
            std::process::id(),
            Utc::now().timestamp_nanos_opt().unwrap()
        ));
        let c = Config::load(
            |k| {
                if k == "STATE_DIR" {
                    Some(state.to_string_lossy().into())
                } else {
                    settings(k)
                }
            },
            false,
        )
        .unwrap();
        let n = at(&c, 12, 0, 1);
        let d = n.date_naive();
        let j = Journal::new(&c).unwrap();
        {
            let _lock = j.lock().unwrap();
            assert!(!suppressed(&j.read(d).unwrap(), n));
            j.write(d, "sending", 0).unwrap();
        }
        let reopened = Journal::new(&c).unwrap();
        let _lock = reopened.lock().unwrap();
        assert!(suppressed(&reopened.read(d).unwrap(), n));
        reopened.write(d, "retry", n.timestamp() + 400).unwrap();
        assert!(suppressed(&reopened.read(d).unwrap(), at(&c, 12, 5, 1)));
        assert!(!suppressed(&reopened.read(d).unwrap(), at(&c, 12, 10, 1)));
        reopened.write(d, "sent", 0).unwrap();
        assert!(suppressed(&reopened.read(d).unwrap(), at(&c, 12, 15, 1)));
        std::fs::remove_dir_all(state).unwrap();
    }
}
