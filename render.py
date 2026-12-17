"""Calçadão: HTML for the daily news email.

Design notes (Impeccable / frontend-design / Taste Skill, adapted to what Gmail renders):
- A Read surface: the frame carries the world, the reading column stays calm.
- World: Rio. The masthead is the Copacabana promenade's black-and-white wave (wave.png, built
  here with the standard library); topics are Metrô-style numbered lines, one colour each, and
  the colour means "which topic", never decoration.
- Pure black on white, Georgia for headlines, the platform sans for reading, 16px body at a
  ~65-character measure. No cards, eyebrows, all-caps labels, emoji or arrows.
- Inline styles for Gmail; the <style> block only adds hover and phone tweaks.
"""
import html
import math
import struct
import zlib
from pathlib import Path

LINE_COLOURS = ["#00843D", "#C04E00", "#0060A9", "#C8102E", "#00706F", "#7A5C00"]
SERIF = "Georgia,'Times New Roman',serif"
SANS = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
INK, BODY, MUTED, RULE = "#000000", "#222222", "#555555", "#E2E2E2"
WAVE_CID = "calcadao-wave"


def e(s):
    return html.escape(str(s or ""), quote=True)


# ---------- the masthead wave (a PNG, standard library only) ----------

def make_wave_png(path, w=1200, h=140, bands=5, wavelength=380.0, amplitude=26.0, ss=3):
    """Copacabana-style waves: alternating black and white bands bent by one sine."""
    bw = h / bands
    xs = [((i + 0.5) / ss) for i in range(w * ss)]
    shift = [amplitude * math.sin(2 * math.pi * x / wavelength) for x in xs]
    rows = bytearray()
    for y in range(h):
        rows.append(0)
        sub_y = [y + (j + 0.5) / ss for j in range(ss)]
        for x in range(w):
            black = 0
            for i in range(ss):
                s = shift[x * ss + i]
                for yy in sub_y:
                    if int((yy + s + amplitude) // bw) % 2 == 0:
                        black += 1
            rows.append(255 - round(255 * black / (ss * ss)))

    def chunk(kind, data):
        c = struct.pack(">I", len(data)) + kind + data
        return c + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b""))
    Path(path).write_bytes(png)


# ---------- pieces ----------

def badge(num, colour, size=26):
    return (f'<span style="display:inline-block;width:{size}px;height:{size}px;line-height:{size}px;'
            f'border-radius:50%;background:{colour};color:#FFFFFF;text-align:center;font-family:{SANS};'
            f'font-size:{round(size * 0.52)}px;font-weight:700;vertical-align:middle">{num}</span>')


def image(src, alt, radius=6):
    if not src:
        return ""
    return (f'<img src="{e(src)}" alt="{e(alt)}" width="552" style="display:block;width:100%;max-width:100%;'
            f'height:auto;border:0;border-radius:{radius}px;margin:0 0 16px;background:#EDEDED">')


def story(s, colour, lead, show_image=False):
    size = 24 if lead else 20
    why = (f'<p style="margin:10px 0 0;font-family:{SANS};font-size:15px;line-height:1.55;color:{BODY}">'
           f'<strong style="color:{colour}">Why it matters to you.</strong> {e(s["why"])}</p>') if s.get("why") else ""
    return (
        (image(s.get("image"), s["headline"]) if show_image else "")
        + f'<h3 style="margin:0;font-family:{SERIF};font-size:{size}px;line-height:1.25;font-weight:700;'
          f'letter-spacing:-0.01em"><a class="h" href="{e(s["url"])}" style="color:{INK};text-decoration:none">'
          f'{e(s["headline"])}</a></h3>'
        + f'<p style="margin:8px 0 0;font-family:{SANS};font-size:16px;line-height:1.6;color:{BODY}">{e(s.get("summary"))}</p>'
        + why
        + f'<p style="margin:12px 0 0;font-family:{SANS};font-size:14px;line-height:1.4">'
          f'<a class="u" href="{e(s["url"])}" style="color:{colour};font-weight:700;text-decoration:underline;'
          f'text-underline-offset:3px">Read on {e(s.get("source") or "the source")}</a></p>'
    )


def spacer(px):
    return f'<div style="height:{px}px;line-height:{px}px;font-size:1px">&nbsp;</div>'


def rule(top=26, bottom=26, colour=RULE, weight=1):
    return f'<div style="margin:{top}px 0 {bottom}px;border-top:{weight}px solid {colour};font-size:1px;line-height:1px">&nbsp;</div>'


# ---------- the page ----------

def render_html(d, today, scanned, wave_src, digest_name="Calçadão"):
    topics = d["topics"]
    colour = {t["name"]: LINE_COLOURS[i % len(LINE_COLOURS)] for i, t in enumerate(topics)}
    number = {t["name"]: i + 1 for i, t in enumerate(topics)}
    n = sum(len(t["stories"]) for t in topics)
    words = sum(len((s.get("summary", "") + " " + s.get("why", "")).split()) for t in topics for s in t["stories"])
    minutes = max(1, round(words / 200))
    story_by_url = {s["url"]: (t["name"], s) for t in topics for s in t["stories"]}

    # line map: what's inside, Metrô-style
    line_map = "".join(
        f'<tr><td style="padding:5px 10px 5px 0;width:26px">{badge(number[t["name"]], colour[t["name"]])}</td>'
        f'<td style="padding:5px 0;font-family:{SANS};font-size:15px;color:{INK}">{e(t["name"])}'
        f'<span style="color:{MUTED}">&nbsp;&nbsp;{len(t["stories"]) or "no"} {"story" if len(t["stories"]) == 1 else "stories"}</span></td></tr>'
        for t in topics)

    # top three: the first leads with its photograph, the next two follow smaller
    top = ""
    for i, ts in enumerate(d["top3"]):
        name, s = story_by_url.get(ts["url"], (ts.get("topic"), ts))
        c = colour.get(name, LINE_COLOURS[0])
        tag = (f'<p style="margin:0 0 8px;font-family:{SANS};font-size:13px;color:{MUTED}">'
               f'{badge(number.get(name, ""), c, 20)}&nbsp; {e(name)}</p>')
        if i == 0:
            top += (image(s.get("image"), s["headline"]) + tag
                    + f'<h2 class="lead-h" style="margin:0;font-family:{SERIF};font-size:30px;line-height:1.18;'
                      f'font-weight:700;letter-spacing:-0.015em"><a class="h" href="{e(s["url"])}" '
                      f'style="color:{INK};text-decoration:none">{e(s["headline"])}</a></h2>')
        else:
            top += (rule(22, 18) + tag
                    + f'<h3 style="margin:0;font-family:{SERIF};font-size:20px;line-height:1.3;font-weight:700">'
                      f'<a class="h" href="{e(s["url"])}" style="color:{INK};text-decoration:none">{e(s["headline"])}</a></h3>')

    used = {story_by_url[ts["url"]][1].get("image") for ts in d["top3"][:1] if ts["url"] in story_by_url}
    sections = ""
    for t in topics:
        c, num = colour[t["name"]], number[t["name"]]
        sections += (
            spacer(44)
            + f'<div style="height:6px;background:{c};border-radius:3px;font-size:1px;line-height:6px">&nbsp;</div>'
            + f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin:16px 0 22px;border-collapse:collapse"><tr>'
              f'<td style="padding-right:12px;vertical-align:middle">{badge(num, c, 34)}</td>'
              f'<td style="vertical-align:middle"><h2 style="margin:0;font-family:{SERIF};font-size:28px;line-height:1.15;'
              f'font-weight:700;letter-spacing:-0.015em;color:{INK}">{e(t["name"])}</h2></td></tr></table>'
        )
        if not t["stories"]:
            sections += (f'<p style="margin:0;font-family:{SANS};font-size:16px;color:{MUTED}">'
                         f'Nothing worth your time on this line today.</p>')
        pic = next((s["url"] for s in t["stories"] if s.get("image") and s["image"] not in used), None)
        for i, s in enumerate(t["stories"]):
            if i:
                sections += rule(26, 24)
            sections += story(s, c, lead=(i == 0), show_image=(s["url"] == pic))

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light only"><meta name="supported-color-schemes" content="light">
<title>{e(digest_name)}, {today:%d %B %Y}</title>
<style>
  a.h:hover {{ text-decoration: underline !important; text-underline-offset: 4px; }}
  a.u:hover {{ text-decoration-thickness: 2px !important; }}
  ::selection {{ background: #00843D; color: #FFFFFF; }}
  @media (max-width: 620px) {{
    .wrap {{ padding-left: 18px !important; padding-right: 18px !important; }}
    .title {{ font-size: 40px !important; }}
    .lead-h {{ font-size: 26px !important; }}
  }}
</style></head>
<body style="margin:0;padding:0;background:#FFFFFF;-webkit-text-size-adjust:100%">
<div style="display:none;max-height:0;overflow:hidden;opacity:0">{e(d.get("intro"))}</div>
<div style="max-width:600px;margin:0 auto;background:#FFFFFF">
  <img src="{e(wave_src)}" alt="" width="600" style="display:block;width:100%;height:auto;border:0">
  <div class="wrap" style="padding:0 24px 8px">
    <h1 class="title" style="margin:30px 0 0;font-family:{SERIF};font-size:48px;line-height:1;font-weight:700;letter-spacing:-0.025em;color:{INK}">{e(digest_name)}</h1>
    <p style="margin:10px 0 0;font-family:{SANS};font-size:15px;line-height:1.5;color:{MUTED}">{today:%A %d %B %Y}. {n} stories, about {minutes} minutes, picked from {scanned} articles.</p>
    <p style="margin:22px 0 0;font-family:{SERIF};font-size:20px;line-height:1.5;color:{INK}">{e(d.get("intro"))}</p>
    <table role="presentation" cellpadding="0" cellspacing="0" style="margin:22px 0 0;border-collapse:collapse">{line_map}</table>
    {rule(30, 30, INK, 2)}
    {top}
    {sections}
    {spacer(48)}
  </div>
  <img src="{e(wave_src)}" alt="" width="600" style="display:block;width:100%;height:auto;border:0">
  <div class="wrap" style="padding:22px 24px 40px">
    <p style="margin:0;font-family:{SANS};font-size:13px;line-height:1.6;color:{MUTED}">That's the whole walk for today. An AI picked and summarized these from your news feeds; every link goes to the original article. To change what you get, edit <strong style="color:{INK}">topics.md</strong>.{(' Written by ' + e(d.get('written_by')) + '.') if d.get('written_by') else ''}</p>
  </div>
</div></body></html>"""
