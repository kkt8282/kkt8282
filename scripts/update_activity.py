#!/usr/bin/env python3
"""Regenerate the contribution cards shown in README.md.

Reads the contribution calendar of a GitHub user and writes six SVG tiles to
assets/ (overview, weekly chart and weekday chart, each in a light and a dark
variant). Standard library only, so it runs on a stock Actions runner:

    GH_LOGIN=<user> GH_TOKEN=<token> python3 scripts/update_activity.py

GH_TOKEN is optional. Without it, or when the API call fails, the calendar is
read from the public profile page instead. If neither source works the script
exits non-zero and leaves the existing cards untouched.

Text is set from the Inter outlines in scripts/inter.json, so the tiles look
the same on every platform and match the rest of the artwork in assets/.
"""
import datetime as dt
import html
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ASSETS = HERE.parent / "assets"
FONT = json.loads((HERE / "inter.json").read_text(encoding="utf-8"))
USER_AGENT = "profile-activity-cards"
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
WEEKDAYS = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")
WIDTH, PAD = 410, 24

# Same neutrals and the one blue used by the other tiles in assets/.
THEMES = {
    "light": dict(tile="#f5f5f7", ink="#1d1d1f", mute="#6e6e73", hair="#d2d2d7", bar="#8e8e93", accent="#002fa7"),
    "dark": dict(tile="#161a21", ink="#f5f5f7", mute="#98989d", hair="#30343c", bar="#6b7180", accent="#6f8dff"),
}

QUERY = """query($login: String!) {
  user(login: $login) {
    contributionsCollection {
      contributionCalendar {
        totalContributions
        weeks { contributionDays { date contributionCount } }
      }
    }
  }
}"""


# ---------------------------------------------------------------- data

def http(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as res:
        return res.read().decode("utf-8")


def parse_graphql(payload):
    """Return ([(date, count), ...], total) from a GraphQL response body."""
    if payload.get("errors"):
        raise ValueError(payload["errors"][0].get("message", "GraphQL error"))
    cal = payload["data"]["user"]["contributionsCollection"]["contributionCalendar"]
    days = [(dt.date.fromisoformat(d["date"]), int(d["contributionCount"]))
            for week in cal["weeks"] for d in week["contributionDays"]]
    return days, int(cal["totalContributions"])


def fetch_graphql(login, token):
    body = json.dumps({"query": QUERY, "variables": {"login": login}}).encode()
    raw = http("https://api.github.com/graphql", body,
               {"Authorization": f"bearer {token}", "Content-Type": "application/json"})
    return parse_graphql(json.loads(raw))


def parse_profile_html(page):
    """Return ([(date, count), ...], total) from github.com/users/<login>/contributions."""
    counts = {}
    for cell_id, tip in re.findall(r'<tool-tip[^>]*\bfor="([^"]+)"[^>]*>([^<]*)</tool-tip>', page):
        m = re.match(r"\s*([\d,]+)\s+contribution", tip)
        counts[cell_id] = int(m.group(1).replace(",", "")) if m else 0
    days = []
    for tag in re.findall(r"<td\b[^>]*\bdata-date=[^>]*>", page):
        date = re.search(r'data-date="(\d{4}-\d{2}-\d{2})"', tag)
        cell = re.search(r'\bid="([^"]+)"', tag)
        if date and cell and cell.group(1) in counts:
            days.append((dt.date.fromisoformat(date.group(1)), counts[cell.group(1)]))
    m = re.search(r"([\d,]+)\s+contributions?\s+in the last year", page)
    total = int(m.group(1).replace(",", "")) if m else sum(c for _, c in days)
    return days, total


def fetch_profile_html(login):
    return parse_profile_html(http(f"https://github.com/users/{login}/contributions",
                                   headers={"X-Requested-With": "XMLHttpRequest"}))


def load_calendar(login, token):
    sources = ([("GraphQL API", lambda: fetch_graphql(login, token))] if token else [])
    sources.append(("profile page", lambda: fetch_profile_html(login)))
    for name, fetch in sources:
        try:
            days, total = fetch()
            if len(days) < 7:
                raise ValueError(f"only {len(days)} days returned")
            print(f"calendar: {len(days)} days from the {name}")
            return sorted(days), total
        except Exception as exc:  # noqa: BLE001 - any failure means "try the next source"
            print(f"warning: {name} failed: {exc}", file=sys.stderr)
    sys.exit("error: could not read the contribution calendar; cards left unchanged")


def sunday_index(date):
    """0 for Sunday .. 6 for Saturday, the order GitHub draws the calendar in."""
    return (date.weekday() + 1) % 7


def summarize(days, total):
    """Reduce the day list to the figures the cards show."""
    weeks, weekdays = {}, [0] * 7
    for date, count in days:
        sunday = date - dt.timedelta(days=sunday_index(date))
        weeks[sunday] = weeks.get(sunday, 0) + count
        weekdays[sunday_index(date)] += count
    longest = run = 0
    for _, count in days:
        run = run + 1 if count else 0
        longest = max(longest, run)
    # The last day is still in progress, so an empty "today" does not break the streak.
    tail = days[:-1] if days[-1][1] == 0 else days
    current = 0
    for _, count in reversed(tail):
        if not count:
            break
        current += 1
    best_date, best_count = max(days, key=lambda d: (d[1], d[0]))
    return dict(
        total=total,
        weeks=sorted(weeks.items()),
        weekdays=weekdays,
        current=current,
        longest=longest,
        best=(best_date, best_count),
        active=sum(1 for _, c in days if c),
        span=len(days),
        per_week=total / (len(days) / 7),
    )


# ---------------------------------------------------------------- drawing

def plural(n, word):
    return f"{n:,} {word}" if n == 1 else f"{n:,} {word}s"


def measure(string, face, size, tracking=0.0):
    """Advance width of `string` in px, the same sum Tile.text() makes."""
    glyphs = FONT["faces"][face]
    units = sum((glyphs.get(ch) or glyphs["?"])[0] for ch in string) + tracking * FONT["upm"] * max(len(string) - 1, 0)
    return units * size / FONT["upm"]


def bar_path(x, y, w, base, radius):
    """A column with a rounded data end and a square foot on the baseline."""
    r = min(radius, w / 2, base - y)
    return (f"M{x:.2f} {base}V{y + r:.2f}Q{x:.2f} {y:.2f} {x + r:.2f} {y:.2f}H{x + w - r:.2f}"
            f"Q{x + w:.2f} {y:.2f} {x + w:.2f} {y + r:.2f}V{base}Z")


class Tile:
    """One 410px tile: a heading, an optional note on its right, then whatever the card draws."""

    CSS = (".bar{transform-box:fill-box;transform-origin:bottom;animation:grow .9s cubic-bezier(.16,1,.3,1) backwards}"
           "@keyframes grow{from{transform:scaleY(0)}}"
           ".fade{animation:fade .8s ease-out 1s backwards}@keyframes fade{from{opacity:0}}"
           ".meter{transform-box:fill-box;transform-origin:left center;animation:meter 1.2s cubic-bezier(.16,1,.3,1) .3s backwards}"
           "@keyframes meter{from{transform:scaleX(0)}}"
           ".roll{animation:roll 1.6s cubic-bezier(.16,1,.3,1) backwards}@keyframes roll{from{transform:translateY(0)}}"
           "@media (prefers-reduced-motion:reduce){*{animation:none!important}}")

    def __init__(self, theme, height, title, desc, heading, note=""):
        self.theme, self.height, self.title, self.desc = theme, height, title, desc
        self.used, self.clips, self.body = {}, [], []
        self.text(heading, "display", 20, PAD, 43, theme["ink"], tracking=-0.022)
        if note:
            self.text(note, "text", 13, WIDTH - PAD, 43, theme["mute"], anchor="end")

    def glyph(self, face, ch):
        """Register one glyph; returns (advance in font units, <use> reference or None)."""
        advance, outline = FONT["faces"][face].get(ch) or FONT["faces"][face]["?"]
        if not outline:
            return advance, None
        ref = f"{face[0]}{ord(ch):x}"
        self.used[ref] = outline
        return advance, ref

    def text(self, string, face, size, x, y, fill, anchor="start", tracking=0.0, cls=""):
        """Set `string` with its baseline at (x, y); returns the advance width in px."""
        upm = FONT["upm"]
        uses, pen = [], 0.0
        for ch in string:
            advance, ref = self.glyph(face, ch)
            if ref:
                uses.append(f'<use href="#{ref}"' + (f' x="{pen:.0f}"' if pen else "") + "/>")
            pen += advance + tracking * upm
        scale = size / upm
        width = (pen - tracking * upm) * scale if string else 0.0
        x -= width if anchor == "end" else width / 2 if anchor == "middle" else 0
        attr = f' class="{cls}"' if cls else ""
        self.body.append(f'<g{attr} transform="translate({x:.2f} {y:.2f}) scale({scale:.5f})" fill="{fill}">{"".join(uses)}</g>')
        return width

    def odometer(self, string, size, x, y, fill, tracking=0.0):
        """Like text(), but every digit rolls up from 0 to its value when the image loads."""
        upm, scale, line = FONT["upm"], size / FONT["upm"], size * 1.12
        pen = 0.0
        for i, ch in enumerate(string):
            advance, ref = self.glyph("display", ch)
            gx = x + pen * scale
            if ch.isdigit():
                clip = f"o{len(self.clips)}"
                self.clips.append(f'<clipPath id="{clip}"><rect x="{gx - 4:.2f}" y="{y - size * 0.86:.2f}" '
                                  f'width="{advance * scale + 8:.2f}" height="{size * 1.04:.2f}"/></clipPath>')
                column = []
                for step in range(int(ch) + 1):
                    _, step_ref = self.glyph("display", str(step))
                    column.append(f'<g transform="translate({gx:.2f} {y + step * line:.2f}) scale({scale:.5f})">'
                                  f'<use href="#{step_ref}"/></g>')
                self.body.append(f'<g clip-path="url(#{clip})" fill="{fill}"><g class="roll" style="transform:translateY('
                                 f'{-int(ch) * line:.2f}px);animation-delay:{i * 70}ms">{"".join(column)}</g></g>')
            elif ref:
                self.body.append(f'<g transform="translate({gx:.2f} {y:.2f}) scale({scale:.5f})" fill="{fill}"><use href="#{ref}"/></g>')
            pen += advance + tracking * upm

    def rule(self, y, x1=PAD, x2=WIDTH - PAD):
        self.body.append(f'<path d="M{x1} {y}H{x2}" stroke="{self.theme["hair"]}"/>')

    def add(self, fragment):
        self.body.append(fragment)

    def svg(self):
        defs = "".join(f'<path id="{ref}" d="{d}"/>' for ref, d in self.used.items()) + "".join(self.clips)
        return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{self.height}" viewBox="0 0 {WIDTH} {self.height}" '
                f'role="img" aria-labelledby="t d"><title id="t">{html.escape(self.title)}</title>'
                f'<desc id="d">{html.escape(self.desc)}</desc><style>{self.CSS}</style><defs>{defs}</defs>'
                f'<rect width="{WIDTH}" height="{self.height}" rx="26" fill="{self.theme["tile"]}"/>{"".join(self.body)}</svg>')


def render_overview(s, theme):
    best_date, best_count = s["best"]
    best = f"{best_count:,} on {MONTHS[best_date.month - 1]} {best_date.day}" if best_count else "–"
    if measure(best, "display", 15) > WIDTH - 2 * PAD - 244:  # the third column is the narrow one
        best = f"{best_count:,}"
    stats = (
        ("Current streak", plural(s["current"], "day")),
        ("Longest streak", plural(s["longest"], "day")),
        ("Best day", best),
    )
    sub = f'{s["per_week"]:,.1f} per week on average'
    share = s["active"] / s["span"]
    percent = "<1%" if 0 < share < 0.005 else f"{share:.0%}"
    days_line = f'{s["active"]:,} of {s["span"]:,} days'
    desc = (f'{s["total"]:,} contributions in the last year, {sub}. Active on {days_line} ({percent}). '
            + ". ".join(f"{label}: {value}" for label, value in stats) + ".")
    tile = Tile(theme, 236, "Contributions in the last year", desc, "Contributions", "last 12 months")
    # The figure shrinks rather than run into the meter beside it.
    figure = f'{s["total"]:,}'
    size = min(58, 58 * (256 - PAD - 18) / measure(figure, "display", 58, -0.035))
    tile.odometer(figure, round(size, 1), PAD - 3, 121, theme["ink"], tracking=-0.035)
    tile.text(sub, "text", 13, PAD, 148, theme["mute"])
    # Active days as a meter: one thin track, filled to the share of days with a contribution.
    mx, mw = 256, WIDTH - PAD - 256
    tile.text("Active days", "text", 13, mx, 94, theme["mute"])
    tile.text(percent, "display", 13, mx + mw, 94, theme["ink"], anchor="end")
    tile.add(f'<rect x="{mx}" y="105" width="{mw}" height="4" rx="2" fill="{theme["hair"]}"/>')
    if share:
        tile.add(f'<rect class="meter" x="{mx}" y="105" width="{max(mw * share, 4):.1f}" height="4" rx="2" fill="{theme["accent"]}"/>')
    tile.text(days_line, "text", 12, mx, 128, theme["mute"])
    tile.rule(168.5)
    for i, (label, value) in enumerate(stats):
        x = PAD + i * 122
        tile.text(label, "text", 12, x, 192, theme["mute"])
        tile.text(value, "display", 15, x, 214, theme["ink"])
    return tile.svg()


def render_weekly(s, theme):
    weeks = s["weeks"]
    left, right, top, base = PAD, WIDTH - PAD, 100, 190
    peak = max(count for _, count in weeks)
    peak_i = max(range(len(weeks)), key=lambda i: (weeks[i][1], i))
    pitch = (right - left) / len(weeks)
    bar_w = max(pitch - 2, 1)  # 2px of surface between neighbouring bars
    desc = ("Contributions per week over the last year, oldest first: "
            + ", ".join(str(c) for _, c in weeks)
            + f". Busiest week: {peak} (week of {MONTHS[weeks[peak_i][0].month - 1]} {weeks[peak_i][0].day}).")
    tile = Tile(theme, 236, "Weekly contributions", desc, "By week", plural(len(weeks), "week"))
    for i, (_, count) in enumerate(weeks):
        if count:
            y = min(base - (base - top) * count / peak, base - 2)
            tile.add(f'<path class="bar" style="animation-delay:{i * 14}ms" d="{bar_path(left + i * pitch + 1, y, bar_w, base, 2)}" '
                     f'fill="{theme["accent"] if i == peak_i else theme["bar"]}"/>')
    tile.rule(base + 0.5)
    if peak:  # one direct label: the busiest week
        px = min(max(left + peak_i * pitch + 1 + bar_w / 2, left + 12), right - 12)
        tile.text(f"{peak:,}", "display", 12, px, top - 8, theme["ink"], anchor="middle", cls="fade")
    # Month ticks: every other month, at the first week that starts in it.
    starts = [i for i in range(1, len(weeks)) if weeks[i][0].month != weeks[i - 1][0].month]
    for i in starts[::2]:
        x = left + i * pitch + 1
        if x <= right - 20:
            tile.text(MONTHS[weeks[i][0].month - 1], "text", 11, x, 212, theme["mute"])
    return tile.svg()


def render_weekday(s, theme):
    totals = s["weekdays"]
    left, right, top, base = PAD, WIDTH - PAD, 92, 168
    peak = max(totals)
    top_i = max(range(7), key=lambda i: (totals[i], -i))
    slot, bar_w = (right - left) / 7, 26
    desc = ("Contributions by day of the week over the last year: "
            + ", ".join(f"{WEEKDAYS[i]} {totals[i]:,}" for i in range(7)) + ".")
    tile = Tile(theme, 214, "Contributions by weekday", desc, "By weekday", f"busiest on {WEEKDAYS[top_i]}" if peak else "")
    for i, total in enumerate(totals):
        cx = left + slot * i + slot / 2
        lead = peak > 0 and i == top_i
        if total:
            y = min(base - (base - top) * total / peak, base - 2)
            tile.add(f'<path class="bar" style="animation-delay:{i * 70}ms" d="{bar_path(cx - bar_w / 2, y, bar_w, base, 4)}" '
                     f'fill="{theme["accent"] if lead else theme["bar"]}"/>')
            tile.text(f"{total:,}", "display" if lead else "text", 11.5 if lead else 11, cx, y - 7,
                      theme["ink"] if lead else theme["mute"], anchor="middle", cls="fade")
        tile.text(WEEKDAYS[i], "display" if lead else "text", 12, cx, 192, theme["ink"] if lead else theme["mute"], anchor="middle")
    tile.rule(base + 0.5)
    return tile.svg()


CARDS = {"overview": render_overview, "weekly": render_weekly, "weekday": render_weekday}


def main():
    login = os.environ.get("GH_LOGIN") or os.environ.get("GITHUB_REPOSITORY_OWNER") or "kkt8282"
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    days, total = load_calendar(login, token)
    s = summarize(days, total)
    ASSETS.mkdir(exist_ok=True)
    for theme_name, theme in THEMES.items():
        for card, render in CARDS.items():
            (ASSETS / f"activity-{card}-{theme_name}.svg").write_text(render(s, theme), encoding="utf-8", newline="\n")
    best_date, best_count = s["best"]
    print(f'{login}: {s["total"]:,} contributions, streak {s["current"]} (longest {s["longest"]}), '
          f'best day {best_count} on {best_date}, {len(s["weeks"])} weeks')


if __name__ == "__main__":
    main()
