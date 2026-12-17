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
import time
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


# ---------- AI ----------
# Two ways to run the AI step (config "ai_provider"):
#   "ollama":  a local model through Ollama's HTTP API, one call per topic plus one for the top three.
#              Small models do much better with short prompts and a fixed JSON schema.
#   "command": any CLI that reads the prompt on stdin and prints the answer (claude -p, llm, ...),
#              one call for everything. Also the fallback when Ollama fails, if "fallback_to_command" is true.
# Either way the model refers to articles by their number in the list, never by URL: models garble
# long URLs, and a number can be checked.

STORY_FIELDS = {"item": {"type": "integer"}, "headline": {"type": "string"},
                "summary": {"type": "string"}, "why": {"type": "string"}}
STORY_SCHEMA = {"type": "object", "properties": STORY_FIELDS, "required": list(STORY_FIELDS)}


def write_in(language):
    if CONFIG.get("keep_article_language"):
        return "Write each story in the same language as its article (do not translate)."
    return f"Write everything in natural, fluent {language}, translating from the article's language if needed."


def rules(language):
    return [
        write_in(language),
        "Keep only articles that match my stated interests. When several cover the same story, keep the best one.",
        "At most 6 stories per topic, most important first. Follow any per-topic count in my interests. "
        "An empty list is fine when nothing is relevant.",
        "item: the article's number in the candidate list.",
        "headline: short and clear, max 12 words, in your own words.",
        "summary: max 60 words: what happened, plus the context my interests ask for "
        "(who a person is, what a law or case is about).",
        "why: one sentence, max 25 words, on the concrete effect on me or on the place or field involved. "
        "Never start with 'This is important' or 'This matters'.",
        "Never invent facts, names or numbers that are not in the article.",
    ]


def candidates_text(t, items, excerpt=400):
    lines = [f"# TOPIC: {t['name']}", f"My interests: {t['interests']}", "Candidates:"]
    if not items:
        lines.append("(none)")
    for i, it in enumerate(items, 1):
        when = it["date"].strftime("%Y-%m-%d %H:%M UTC") if it["date"] else "unknown date"
        lines.append(f"{i}. {it['title']} | {it['source']} | {when}\n   {it['summary'][:excerpt]}")
    return "\n".join(lines)


def topic_prompt(t, items, today, language):
    return "\n".join([f"You are writing one section of my personal news digest for {today:%A, %d %B %Y}.", "",
                      "Rules:", *("- " + r for r in rules(language)), "",
                      'Reply with JSON only: {"stories": [{"item": 3, "headline": "...", "summary": "...", "why": "..."}]}',
                      "", candidates_text(t, items, excerpt=220), "",
                      "Remember: pick only what matches my interests above. " + write_in(language)])


def top_prompt(chosen, today, language):
    listing = "\n".join(f"{i}. [{c['topic']}] {c['headline']}: {c['summary']}" for i, c in enumerate(chosen, 1))
    return "\n".join([
        f"These are today's stories ({today:%A, %d %B %Y}) in my personal news digest.",
        "Pick the three most important overall (by their numbers), and write one friendly sentence in "
        f"{language} that sums up the day's news (max 45 words).",
        'Reply with JSON only: {"intro": "...", "top3": [4, 1, 9]}', "", listing])


def full_prompt(topics, by_topic, today, language):
    return "\n".join([f"You are writing my personal morning news digest for {today:%A, %d %B %Y}.",
                      "Below are my topics, what I care about in each, and numbered candidate articles.", "",
                      "Rules:", *("- " + r for r in rules(language)),
                      "- top3: the three most important stories of the day overall (topic name and item number).",
                      "- intro: one friendly sentence summing up the day's news.", "",
                      "Reply with ONLY a JSON object, no code fences, in this shape:",
                      '{"intro": "...", "top3": [{"topic": "<topic name>", "item": 3}], "topics": [{"name": "<topic name as given>",'
                      ' "stories": [{"item": 3, "headline": "...", "summary": "...", "why": "..."}]}]}', "",
                      *(candidates_text(t, by_topic[t["name"]]) + "\n" for t in topics)])


def parse_json(text):
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise RuntimeError(f"no JSON in the AI reply: {text[:300]}")
    return json.loads(text[start:end + 1])


def run_command(prompt):
    cmd = CONFIG.get("ai_command") or ["claude", "-p", "--output-format", "text"]
    exe = shutil.which(cmd[0])
    if not exe:
        raise RuntimeError(f"AI command '{cmd[0]}' not found on PATH (check ai_command in config.json)")
    r = subprocess.run([exe, *cmd[1:]], input=prompt, capture_output=True, text=True, encoding="utf-8",
                       timeout=CONFIG.get("ai_timeout_seconds", 900), creationflags=NO_WINDOW)
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError(f"{cmd[0]} failed (exit {r.returncode}): {r.stderr.strip()[:500]}")
    return parse_json(r.stdout)


def ollama_settings():
    o = CONFIG.get("ollama", {})
    return o.get("url", "http://localhost:11434").rstrip("/"), o.get("model", "qwen3:4b"), o


def ensure_ollama(url):
    """Start `ollama serve` if nothing answers (e.g. right after sign-in, before the Ollama app is up)."""
    try:
        urllib.request.urlopen(url + "/api/version", timeout=5).read()
        return
    except Exception:
        exe = shutil.which("ollama")
        if not exe:
            raise RuntimeError("Ollama is not running and the ollama command was not found")
        subprocess.Popen([exe, "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
    for _ in range(30):
        time.sleep(2)
        try:
            urllib.request.urlopen(url + "/api/version", timeout=5).read()
            return
        except Exception:
            pass
    raise RuntimeError("Ollama did not start")


def ollama_json(prompt, schema):
    url, model, o = ollama_settings()
    body = {"model": model, "prompt": prompt, "stream": False, "think": False, "format": schema,
            "keep_alive": "2m", "options": {"num_ctx": int(o.get("num_ctx", 24576)), "temperature": 0.3}}
    req = urllib.request.Request(url + "/api/generate", data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=CONFIG.get("ai_timeout_seconds", 900)) as r:
        return json.loads(json.load(r)["response"])


def ask_ollama(topics, by_topic, today, language):
    url, model, _ = ollama_settings()
    ensure_ollama(url)
    schema = {"type": "object", "properties": {"stories": {"type": "array", "items": STORY_SCHEMA}}, "required": ["stories"]}
    cap = int(CONFIG.get("ollama", {}).get("max_candidates_per_topic", 40))
    oldest = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    for t in topics:  # newest first, one feed at a time, so a busy feed can't crowd out the others
        feeds = {}
        for it in sorted(by_topic[t["name"]], key=lambda it: it["date"] or oldest, reverse=True):
            feeds.setdefault(it["source"], []).append(it)
        mixed = [f[i] for i in range(max(map(len, feeds.values()), default=0)) for f in feeds.values() if i < len(f)]
        by_topic[t["name"]][:] = mixed[:cap]  # by_topic is reused below to map item numbers
    out_topics = []
    for t in topics:
        items = by_topic[t["name"]]
        stories = ollama_json(topic_prompt(t, items, today, language), schema)["stories"] if items else []
        out_topics.append({"name": t["name"], "stories": stories})
        log(f"{model}: {t['name']}: {len(stories)} stories")
    chosen = [{"topic": t["name"], **s} for t in out_topics for s in t["stories"]
              if isinstance(s.get("item"), int) and 1 <= s["item"] <= len(by_topic[t["name"]])]
    top = {"intro": "", "top3": []}
    if chosen:
        top = ollama_json(top_prompt(chosen, today, language), {"type": "object", "properties": {
            "intro": {"type": "string"}, "top3": {"type": "array", "items": {"type": "integer"}}}, "required": ["intro", "top3"]})
    top3 = [{"topic": chosen[n - 1]["topic"], "item": chosen[n - 1]["item"]}
            for n in top.get("top3", []) if isinstance(n, int) and 1 <= n <= len(chosen)]
    return {"intro": top.get("intro", ""), "top3": top3, "topics": out_topics}


def ask_ai(topics, by_topic, today):
    language = CONFIG.get("language", "English")
    if CONFIG.get("ai_provider", "command") == "ollama":
        try:
            return ask_ollama(topics, by_topic, today, language), "ollama"
        except Exception as ex:
            if not CONFIG.get("fallback_to_command"):
                raise
            log(f"ollama failed ({ex.__class__.__name__}: {ex}); falling back to {CONFIG.get('ai_command', ['claude'])[0]}")
    return run_command(full_prompt(topics, by_topic, today, language)), "command"


def short_source(name):
    """'Folha de S.Paulo - Poder - Principal' -> 'Folha de S.Paulo'; 'g1 > Rio de Janeiro' -> 'g1'."""
    return re.split(r"\s+[-|>:–—]\s+|:\s", name or "")[0].strip() or name


def same_story(a, b):
    wa, wb = (set(re.findall(r"\w{4,}", x.lower())) for x in (a, b))
    return bool(wa and wb) and len(wa & wb) / min(len(wa), len(wb)) >= 0.5


def clean_digest(data, topics, by_topic):
    """Turn item numbers into real articles; drop anything that doesn't point at a real candidate."""
    out_topics, used = [], set()
    got = {t.get("name"): t.get("stories") or [] for t in data.get("topics", [])}
    for t in topics:
        items, stories = by_topic[t["name"]], []
        for s in got.get(t["name"], []):
            n = s.get("item")
            if not (isinstance(n, int) and 1 <= n <= len(items)) or (t["name"], n) in used or not s.get("headline"):
                continue
            if any(same_story(s["headline"], x["headline"]) for x in stories):
                continue
            used.add((t["name"], n))
            it = items[n - 1]
            stories.append({"headline": s["headline"].strip(), "summary": (s.get("summary") or "").strip(),
                            "why": (s.get("why") or "").strip(), "url": it["link"],
                            "source": short_source(it["source"]), "image": it.get("image", ""), "item": n})
        out_topics.append({"name": t["name"], "stories": stories})
    by_key = {(t["name"], s["item"]): s for t in out_topics for s in t["stories"]}
    top3 = []
    for x in data.get("top3", []):
        s = by_key.get((x.get("topic"), x.get("item")))
        if s and s["url"] not in {y["url"] for y in top3}:
            top3.append({"headline": s["headline"], "url": s["url"], "topic": x["topic"]})
    return {"intro": data.get("intro", ""), "top3": top3[:3], "topics": out_topics}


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
    data, used = ask_ai(topics, by_topic, today)
    digest = clean_digest(data, topics, by_topic)
    digest["scanned"] = scanned
    digest["written_by"] = CONFIG.get("ollama", {}).get("model") if used == "ollama" else (CONFIG.get("ai_command") or ["claude"])[0]
    log(f"written by {digest['written_by']}: " + ", ".join(f"{t['name']}={len(t['stories'])}" for t in digest["topics"]))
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
