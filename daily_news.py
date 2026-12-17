"""Daily news digest: RSS feeds -> your AI tool -> an HTML email.

Settings: config.json and topics.md next to this file.
Standard library only. Usage: python daily_news.py [--force] [--dry-run] [--no-email] [--preview] [--rerender]
  --force     rebuild today's digest even if already sent
  --dry-run   fetch feeds and print counts only (no Claude, no email)
  --no-email  build everything but don't send
  --preview   open the HTML in the browser after building
  --rerender  redraw today's email from the cached stories (no new Claude call)
"""
import datetime as dt
import email.utils
import gzip
import html
import json
import re
import shutil
import smtplib
import subprocess
import sys
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I mode leaves the script dir off the path
import render  # noqa: E402

HERE = Path(__file__).resolve().parent
CONFIG_FILE = HERE / "config.json"
if not CONFIG_FILE.exists():
    sys.exit("config.json not found: copy config.example.json to config.json and fill it in (see README.md).")
CONFIG = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
TOPICS_FILE = HERE / "topics.md"
TOPICS_EXAMPLE = HERE / "topics.example.md"
HTML_DIR = HERE / "sent"
STATE_FILE = HERE / "seen.json"
LOG_FILE = HERE / "run.log"

LOOKBACK_HOURS = 36
MAX_ITEMS_PER_FEED = 25
SEEN_KEEP_DAYS = 14
KEEP_SENT_DAYS = 7  # local copies of sent emails
UA = "Mozilla/5.0 (personal RSS digest)"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # no console popups when scheduled
WAVE_PNG = HERE / "wave.png"


def log(msg):
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


# ---------- topics & feeds ----------

def parse_topics(text):
    topics, cur = [], None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("## "):
            cur = {"name": line[3:].strip(), "interests": [], "feeds": []}
            topics.append(cur)
        elif cur is None:
            continue
        elif re.match(r"^- https?://", line):
            cur["feeds"].append(line[2:].strip())
        elif line:
            cur["interests"].append(line)
    for t in topics:
        t["interests"] = " ".join(t["interests"])
    return [t for t in topics if t["feeds"]]


def strip_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def parse_date(s):
    if not s:
        return None
    s = s.strip()
    try:
        d = email.utils.parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def local(tag):
    return tag.rsplit("}", 1)[-1]


def child_text(el, *names):
    for c in el:
        if local(c.tag) in names and (c.text or "").strip():
            return c.text
    return ""


def download(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read()
    except Exception as e:
        curl = shutil.which("curl")
        if not curl:
            raise
        # Windows curl uses the system certificate store, which fixes some SSL failures.
        r = subprocess.run([curl, "-sSfL", "--max-time", "20", "-A", UA, url],
                           capture_output=True, creationflags=NO_WINDOW)
        if r.returncode != 0:
            raise RuntimeError(f"{e} / curl: {r.stderr.decode(errors='replace').strip()}")
        return r.stdout


IMG_EXT = re.compile(r"\.(jpe?g|png|webp|gif)(\?|$)", re.I)


def find_image(el):
    """Largest image an item offers: media:content/thumbnail, enclosure, else the first <img> in its HTML."""
    best, best_w = "", -1
    for c in el.iter():
        n, url = local(c.tag), (c.get("url") or "").strip()
        if not url:
            continue
        kind = (c.get("type") or "") + (c.get("medium") or "")
        if n in ("content", "thumbnail") and ("image" in kind or n == "thumbnail" or IMG_EXT.search(url)) \
                or n == "enclosure" and "image" in kind:
            try:
                w = int(c.get("width") or 0)
            except ValueError:
                w = 0
            if w > best_w:
                best, best_w = url, w
    if not best:
        raw = " ".join(c.text or "" for c in el if local(c.tag) in ("description", "summary", "encoded", "content"))
        m = re.search(r"<img[^>]+src=[\"']([^\"']+)", html.unescape(raw))
        best = m.group(1) if m else ""
    if "ichef.bbci.co.uk" in best:  # BBC serves 240px thumbnails; ask for 800px
        best = re.sub(r"/(standard|news)/\d{2,4}/", r"/\1/800/", best)
    return best if best.startswith("https://") else ""


def fetch_feed(url):
    data = download(url)
    if data[:2] == b"\x1f\x8b":  # some sites (G1) send gzip even when not asked
        data = gzip.decompress(data)
    root = ET.fromstring(data)
    feed_title, items = "", []
    for el in root.iter():
        name = local(el.tag)
        if name in ("channel", "feed") and not feed_title:
            feed_title = strip_html(child_text(el, "title"))
        if name not in ("item", "entry"):
            continue
        link = ""
        for c in el:
            if local(c.tag) == "link":
                link = (c.text or "").strip() or c.get("href", "")
                if c.get("rel", "alternate") == "alternate" and link:
                    break
        items.append({
            "title": strip_html(child_text(el, "title")),
            "link": link,
            "date": parse_date(child_text(el, "pubDate", "published", "updated", "date")),
            "summary": strip_html(child_text(el, "description", "summary", "content"))[:400],
            "image": find_image(el),
        })
    for it in items:
        it["source"] = feed_title or url
    return items[:MAX_ITEMS_PER_FEED]


def safe_fetch(url):
    try:
        return fetch_feed(url)
    except Exception as e:  # one broken feed must not stop the digest
        log(f"feed failed: {url} ({e.__class__.__name__}: {e})")
        return []


def load_seen():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_seen(seen):
    cutoff = (dt.date.today() - dt.timedelta(days=SEEN_KEEP_DAYS)).isoformat()
    STATE_FILE.write_text(json.dumps({k: v for k, v in seen.items() if v >= cutoff}), encoding="utf-8")


def collect(topics, seen, today):
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=LOOKBACK_HOURS)
    jobs = [(t["name"], url) for t in topics for url in t["feeds"]]
    by_topic = {t["name"]: [] for t in topics}
    links = set()
    with ThreadPoolExecutor(max_workers=8) as pool:
        for (topic, _), items in zip(jobs, pool.map(lambda j: safe_fetch(j[1]), jobs)):
            for it in items:
                link = it["link"]
                # skip items shown on earlier days (same-day reruns keep the same pool)
                if not link or link in links or seen.get(link, today) < today:
                    continue
                if it["date"] and it["date"] < since:
                    continue
                links.add(link)
                by_topic[topic].append(it)
    return by_topic


# ---------- Claude ----------

def build_prompt(topics, by_topic, today, language):
    parts = [
        f"You are writing my personal morning news digest for {today:%A, %d %B %Y}, in {language}.",
        "Below are my topics (with what I care about) and candidate articles from RSS feeds.",
        "",
        "Rules:",
        "- Some sources are in Portuguese; write everything in the digest language anyway.",
        "- Keep only items that match my stated interests. Merge items covering the same story (use the best URL).",
        "- Per topic at most 6 stories, most important first. Follow any per-topic count given in my interests. An empty list is fine if nothing is relevant.",
        "- headline: short and clear (max ~12 words), your own words.",
        "- summary: at most 60 words: what happened, plus the context my interests ask for. Be brief.",
        "- why: one short sentence (max 25 words) on why it matters to me specifically.",
        "- url must be copied exactly from the candidates. Never invent facts, numbers or links.",
        "- top3: the three most important stories of the day overall, each also listed in its topic.",
        "- intro: one friendly sentence summing up the day's news.",
        "",
        "Reply with ONLY a JSON object, no code fences, in this shape:",
        '{"intro": "...", "top3": [{"headline": "...", "url": "...", "topic": "..."}],'
        ' "topics": [{"name": "<topic name as given>", "stories": [{"headline": "...", "summary": "...",'
        ' "why": "...", "url": "...", "source": "<publication name>"}]}]}',
        "",
    ]
    for t in topics:
        parts.append(f"# TOPIC: {t['name']}\nInterests: {t['interests']}\nCandidates:")
        items = by_topic[t["name"]]
        if not items:
            parts.append("(none)")
        for i, it in enumerate(items, 1):
            when = it["date"].strftime("%Y-%m-%d %H:%M UTC") if it["date"] else "unknown date"
            parts.append(f"{i}. {it['title']} | {it['source']} | {when}\n   {it['link']}\n   {it['summary']}")
        parts.append("")
    return "\n".join(parts)


def ask_ai(prompt):
    """Run the configured AI command (prompt on stdin, answer on stdout) and parse its JSON reply."""
    cmd = CONFIG.get("ai_command") or ["claude", "-p", "--output-format", "text"]
    exe = shutil.which(cmd[0])
    if not exe:
        raise RuntimeError(f"AI command '{cmd[0]}' not found on PATH (check ai_command in config.json)")
    r = subprocess.run([exe, *cmd[1:]], input=prompt, capture_output=True, text=True, encoding="utf-8",
                       timeout=CONFIG.get("ai_timeout_seconds", 900), creationflags=NO_WINDOW)
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError(f"{cmd[0]} failed (exit {r.returncode}): {r.stderr.strip()[:500]}")
    out = r.stdout.strip()
    start, end = out.find("{"), out.rfind("}")
    if start < 0 or end < start:
        raise RuntimeError(f"no JSON in the AI reply: {out[:300]}")
    return json.loads(out[start:end + 1])


def clean_digest(data, topics, valid_links):
    """Keep only stories whose links really came from the feeds, in the configured topic order."""
    names = [t["name"] for t in topics]
    got = {t.get("name"): t.get("stories") or [] for t in data.get("topics", [])}
    out_topics = []
    for name in names:
        stories = [s for s in got.get(name, []) if s.get("url") in valid_links and s.get("headline")]
        out_topics.append({"name": name, "stories": stories})
    kept = {s["url"] for t in out_topics for s in t["stories"]}
    top3 = [s for s in data.get("top3", []) if s.get("url") in kept][:3]
    return {"intro": data.get("intro", ""), "top3": top3, "topics": out_topics}


# ---------- rendering ----------

def render_text(d, today):
    out = [f"Your news for {today:%A, %d %B %Y}", "", d.get("intro", ""), ""]
    for t in d["topics"]:
        out += [t["name"].upper(), ""]
        for s in t["stories"]:
            out += [f"* {s['headline']}", f"  {s.get('summary', '')}", f"  {s['url']}", ""]
    return "\n".join(out)


# ---------- email ----------

def send_email(digest, scanned, today):
    mail = CONFIG["email"]
    pw_file = HERE / mail.get("password_file", "email_password.txt")
    if not pw_file.exists():
        log(f"email skipped: {pw_file.name} not found (see README.md)")
        return False
    password = pw_file.read_text(encoding="utf-8").strip().replace(" ", "")
    name = CONFIG.get("digest_name", "Calçadão")
    html_body = render.render_html(digest, today, scanned, f"cid:{render.WAVE_CID}", name)
    msg = EmailMessage()
    lead = digest["top3"][0]["headline"] if digest["top3"] else f"{today:%A %d %B}"
    msg["Subject"] = f"{name}: {lead}"
    msg["From"] = f"{name} <{mail['username']}>"
    msg["To"] = mail["to"]
    msg.set_content(render_text(digest, today))
    msg.add_alternative(html_body, subtype="html")
    msg.get_payload()[1].add_related(WAVE_PNG.read_bytes(), maintype="image", subtype="png",
                                     cid=f"<{render.WAVE_CID}>", filename="wave.png", disposition="inline")
    host, port = mail.get("smtp_host", "smtp.gmail.com"), int(mail.get("smtp_port", 465))
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, timeout=60)
    else:
        server = smtplib.SMTP(host, port, timeout=60)
        server.starttls()
    with server as smtp:
        smtp.login(mail["username"], password)
        smtp.send_message(msg)
    log(f"email sent to {mail['to']}")
    return True


# ---------- main ----------

def build_digest(today, iso):
    if not TOPICS_FILE.exists():
        shutil.copy(TOPICS_EXAMPLE, TOPICS_FILE)
        log("created topics.md from topics.example.md")
    topics = parse_topics(TOPICS_FILE.read_text(encoding="utf-8"))
    if not topics:
        raise RuntimeError(f"no topics with feeds in {TOPICS_FILE}")
    seen = load_seen()
    by_topic = collect(topics, seen, iso)
    scanned = sum(len(v) for v in by_topic.values())
    log(f"collected {scanned} new items: " + ", ".join(f"{k}={len(v)}" for k, v in by_topic.items()))
    if "--dry-run" in sys.argv:
        return None, scanned
    images = {it["link"]: it["image"] for items in by_topic.values() for it in items if it.get("image")}
    digest = clean_digest(ask_ai(build_prompt(topics, by_topic, today, CONFIG.get("language", "English"))),
                          topics, set(images) | {it["link"] for v in by_topic.values() for it in v})
    for t in digest["topics"]:
        for st in t["stories"]:
            st["image"] = images.get(st["url"], "")
    digest["scanned"] = scanned
    for items in by_topic.values():
        for it in items:
            seen.setdefault(it["link"], iso)
    save_seen(seen)
    return digest, scanned


def main():
    args = set(sys.argv[1:])
    today = dt.date.today()
    iso = today.isoformat()
    HTML_DIR.mkdir(exist_ok=True)
    html_file, json_file = HTML_DIR / f"{iso}.html", HTML_DIR / f"{iso}.json"
    if html_file.exists() and not ({"--force", "--dry-run", "--rerender"} & args):
        log(f"already done: {html_file.name}")
        return
    if dt.datetime.now().hour < int(CONFIG.get("earliest_hour", 0)) and not args & {"--force", "--rerender", "--dry-run"}:
        return  # too early today; an hourly scheduler will try again
    if not WAVE_PNG.exists():
        render.make_wave_png(WAVE_PNG)

    if "--rerender" in args and json_file.exists():
        digest = json.loads(json_file.read_text(encoding="utf-8"))
        scanned = digest.get("scanned", 0)
    else:
        digest, scanned = build_digest(today, iso)
        if digest is None:
            return
        json_file.write_text(json.dumps(digest, ensure_ascii=False, indent=1), encoding="utf-8")

    html_file.write_text(render.render_html(digest, today, scanned, "../wave.png", CONFIG.get("digest_name", "Calçadão")), encoding="utf-8")
    for old in sorted(HTML_DIR.glob("*.html"))[:-KEEP_SENT_DAYS] + sorted(HTML_DIR.glob("*.json"))[:-KEEP_SENT_DAYS]:
        old.unlink()
    log(f"built {html_file.name}")

    if "--preview" in args:
        webbrowser.open(html_file.as_uri())
    if "--no-email" not in args:
        send_email(digest, scanned, today)


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:
        log(f"ERROR: {ex.__class__.__name__}: {ex}")
        sys.exit(1)
