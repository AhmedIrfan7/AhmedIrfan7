#!/usr/bin/env python3
"""Render the SVG cards used by the profile README.

Live numbers come from the GitHub GraphQL API (token in GITHUB_TOKEN), the words come
from profile/config.json. Every card embeds WOFF2 subsets of Inter and JetBrains Mono,
so it renders the same on every OS.

    python profile/build.py --out dist
    python profile/build.py --out dist --data cache.json   # reuse a saved API snapshot
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import io
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from html import escape
from pathlib import Path

from fontTools import subset
from fontTools.ttLib import TTFont

HERE = Path(__file__).resolve().parent
FONT_DIR = HERE / "fonts"

FULL, HALF, THIRD, PAD = 830, 415, 276, 4

INK = {
    "text": "#e6edf3",
    "soft": "#b4c0d3",
    "muted": "#8b98ad",
    "dim": "#64718a",
    "cyan": "#22d3ee",
    "sky": "#38bdf8",
    "violet": "#a78bfa",
    "pink": "#f472b6",
    "green": "#34d399",
    "amber": "#fbbf24",
}

# Section titles sit on GitHub's own background, so they use mid tones that keep
# at least 4:1 contrast on both the light (#ffffff) and dark (#0d1117) themes.
TITLE_STOPS = ("#0284c7", "#8b5cf6", "#c026d3")
TITLE_META = "#6e7781"

ACCENTS = [
    ("cyan", "violet"),
    ("violet", "pink"),
    ("sky", "violet"),
    ("pink", "cyan"),
    ("cyan", "pink"),
    ("violet", "sky"),
]

FACES = {
    ("sans", 400): "inter-400.woff2",
    ("sans", 500): "inter-500.woff2",
    ("sans", 600): "inter-600.woff2",
    ("sans", 700): "inter-700.woff2",
    ("display", 800): "inter-display-800.woff2",
    ("mono", 400): "jbmono-400.woff2",
    ("mono", 500): "jbmono-500.woff2",
    ("mono", 700): "jbmono-700.woff2",
}

STACKS = {
    "sans": "'pf-sans','Segoe UI',Ubuntu,'Helvetica Neue',Arial,sans-serif",
    "display": "'pf-display','pf-sans','Segoe UI',Ubuntu,'Helvetica Neue',Arial,sans-serif",
    "mono": "'pf-mono',SFMono-Regular,Consolas,'Liberation Mono',Menlo,monospace",
}

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def num(v: float) -> str:
    if isinstance(v, int):
        return str(v)
    return f"{v:.2f}".rstrip("0").rstrip(".")


def compact(n: int) -> str:
    if n >= 1000:
        return f"{n / 1000:.1f}".rstrip("0").rstrip(".") + "k"
    return str(n)


def nice_date(d: dt.date) -> str:
    return f"{MONTHS[d.month - 1]} {d.day}, {d.year}"


# ---------------------------------------------------------------- fonts


class FontBank:
    def __init__(self) -> None:
        self.metrics: dict = {}

    def _load(self, key):
        if key not in self.metrics:
            font = TTFont(FONT_DIR / FACES[key])
            cmap = font.getBestCmap()
            self.metrics[key] = (cmap, font["hmtx"].metrics, font["head"].unitsPerEm)
        return self.metrics[key]

    def measure(self, text: str, family: str, weight: int, size: float, spacing: float = 0.0) -> float:
        cmap, hmtx, upm = self._load((family, weight))
        fallback = hmtx[cmap[ord("?")]][0]
        units = sum(hmtx[cmap[ord(ch)]][0] if ord(ch) in cmap else fallback for ch in text)
        return units * size / upm + spacing * len(text)

    def embed(self, key, chars: set[str]) -> str:
        font = TTFont(FONT_DIR / FACES[key])
        opts = subset.Options()
        opts.flavor = "woff2"
        opts.layout_features = ["kern", "liga", "calt", "ccmp", "locl", "mark", "mkmk", "tnum", "case", "zero"]
        opts.name_IDs = [0, 1, 2, 3, 4, 5, 6, 13, 14]
        opts.notdef_outline = True
        sub = subset.Subsetter(opts)
        sub.populate(text="".join(sorted(chars)) + " ")
        sub.subset(font)
        font.flavor = "woff2"
        buf = io.BytesIO()
        font.save(buf)
        return base64.b64encode(buf.getvalue()).decode("ascii")


FONTS = FontBank()


def measure(text, family="sans", weight=400, size=13.0, spacing=0.0):
    return FONTS.measure(text, family, weight, size, spacing)


def wrap(text, width, family="sans", weight=400, size=13.0, max_lines=3, label=""):
    lines: list[str] = []
    current = ""
    for word in text.split():
        trial = f"{current} {word}".strip()
        if not current or measure(trial, family, weight, size) <= width:
            current = trial
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    if len(lines) > max_lines:
        print(f"warning: text for {label or text[:30]!r} needs {len(lines)} lines, cut to {max_lines}", file=sys.stderr)
        lines = lines[:max_lines]
        lines[-1] = fit(lines[-1] + " …", width, family, weight, size)
    return lines


def fit(text, width, family="sans", weight=400, size=13.0, spacing=0.0):
    if measure(text, family, weight, size, spacing) <= width:
        return text
    words = text.rstrip(" …").split()
    while words:
        candidate = " ".join(words).rstrip(",;:·-—") + "…"
        if measure(candidate, family, weight, size, spacing) <= width:
            return candidate
        words.pop()
    return "…"


# ---------------------------------------------------------------- svg document


class Svg:
    def __init__(self, width: int, height: int, title: str, desc: str = "") -> None:
        self.width, self.height = width, height
        self.title, self.desc = title, desc
        self.defs: list[str] = []
        self.body: list[str] = []
        self.css: list[str] = []
        self.chars: dict = defaultdict(set)
        self.count = 0

    def uid(self, prefix: str) -> str:
        self.count += 1
        return f"{prefix}{self.count}"

    def add(self, *parts: str) -> None:
        self.body.extend(parts)

    def text(self, x, y, s, family="sans", weight=400, size=13.0, fill=INK["text"], anchor="start",
             spacing=0.0, opacity=None, extra="", cls="") -> str:
        self.chars[(family, weight)].update(s)
        classes = f"{family[0]} {cls}".strip()
        attrs = [f'x="{num(x)}"', f'y="{num(y)}"', f'class="{classes}"', f'font-weight="{weight}"',
                 f'font-size="{num(size)}"', f'fill="{fill}"']
        if anchor != "start":
            attrs.append(f'text-anchor="{anchor}"')
        if spacing:
            attrs.append(f'letter-spacing="{num(spacing)}"')
        if opacity is not None:
            attrs.append(f'opacity="{num(opacity)}"')
        if extra:
            attrs.append(extra)
        return f"<text {' '.join(attrs)}>{escape(s, quote=False)}</text>"

    def render(self) -> str:
        faces = []
        for key in sorted(self.chars):
            if self.chars[key]:
                family, weight = key
                faces.append(
                    f"@font-face{{font-family:'pf-{family}';font-weight:{weight};font-style:normal;"
                    f"src:url(data:font/woff2;base64,{FONTS.embed(key, self.chars[key])}) format('woff2')}}"
                )
        css = "".join(
            faces
            + [f".{name[0]}{{font-family:{stack}}}" for name, stack in STACKS.items()]
            + [".still{display:none}"]
            + self.css
            + ["@media (prefers-reduced-motion:reduce){*{animation:none!important}.motion{display:none}.still{display:inline}}"]
        )
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.width}" height="{self.height}" '
            f'viewBox="0 0 {self.width} {self.height}" role="img" aria-labelledby="title desc">'
            f'<title id="title">{escape(self.title)}</title><desc id="desc">{escape(self.desc or self.title)}</desc>'
            f"<style>{css}</style><defs>{''.join(self.defs)}</defs>{''.join(self.body)}</svg>\n"
        )


def panel(svg: Svg, x, y, w, h, a="cyan", b="violet", glow_a=(0.06, 0.0), glow_b=(0.96, 1.0), radius=14):
    bg, ga, gb, grid, clip, edge = (svg.uid(p) for p in ("bg", "ga", "gb", "grid", "clip", "edge"))
    svg.defs.append(
        f'<linearGradient id="{bg}" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0" stop-color="#0d1430"/><stop offset="1" stop-color="#080c1a"/></linearGradient>'
        f'<radialGradient id="{ga}" cx="{glow_a[0]}" cy="{glow_a[1]}" r="0.8">'
        f'<stop offset="0" stop-color="{INK[a]}" stop-opacity="0.2"/><stop offset="1" stop-color="{INK[a]}" stop-opacity="0"/></radialGradient>'
        f'<radialGradient id="{gb}" cx="{glow_b[0]}" cy="{glow_b[1]}" r="0.75">'
        f'<stop offset="0" stop-color="{INK[b]}" stop-opacity="0.17"/><stop offset="1" stop-color="{INK[b]}" stop-opacity="0"/></radialGradient>'
        f'<pattern id="{grid}" width="24" height="24" patternUnits="userSpaceOnUse">'
        f'<path d="M24 0H0V24" fill="none" stroke="#a5b4fc" stroke-opacity="0.045"/></pattern>'
        f'<clipPath id="{clip}"><rect x="{num(x)}" y="{num(y)}" width="{num(w)}" height="{num(h)}" rx="{radius}"/></clipPath>'
        f'<linearGradient id="{edge}" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0" stop-color="{INK[a]}" stop-opacity="0.55"/>'
        f'<stop offset="0.45" stop-color="#334155" stop-opacity="0.55"/>'
        f'<stop offset="1" stop-color="{INK[b]}" stop-opacity="0.5"/></linearGradient>'
    )
    box = f'x="{num(x)}" y="{num(y)}" width="{num(w)}" height="{num(h)}"'
    svg.add(
        f'<g clip-path="url(#{clip})"><rect {box} fill="url(#{bg})"/><rect {box} fill="url(#{grid})"/>'
        f'<rect {box} fill="url(#{ga})"/><rect {box} fill="url(#{gb})"/></g>',
        f'<rect x="{num(x + 0.5)}" y="{num(y + 0.5)}" width="{num(w - 1)}" height="{num(h - 1)}" '
        f'rx="{num(radius - 0.5)}" fill="none" stroke="url(#{edge})"/>',
    )


def neon_gradient(svg: Svg, stops=("#22d3ee", "#818cf8", "#f472b6"), x1=0, x2=1, units="") -> str:
    gid = svg.uid("neon")
    unit_attr = f' gradientUnits="{units}"' if units else ""
    parts = "".join(
        f'<stop offset="{num(i / (len(stops) - 1))}" stop-color="{c}"/>' for i, c in enumerate(stops)
    )
    svg.defs.append(f'<linearGradient id="{gid}" x1="{num(x1)}" y1="0" x2="{num(x2)}" y2="0"{unit_attr}>{parts}</linearGradient>')
    return gid


def lighten(hex_color: str, amount: float) -> str:
    h = hex_color.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    r, g, b = (round(c + (255 - c) * amount) for c in (r, g, b))
    return f"#{r:02x}{g:02x}{b:02x}"


def luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")

    def channel(c):
        c = int(c, 16) / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(h[i:i + 2]) for i in (0, 2, 4))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def readable(hex_color: str) -> str:
    """Lift dark language colours so they stay visible on the navy cards."""
    color = hex_color or "#8b98ad"
    while luminance(color) < 0.16:
        color = lighten(color, 0.18)
    return color


# ---------------------------------------------------------------- icons


def icon_repo(x, y, color):
    return (
        f'<g transform="translate({num(x)} {num(y)})" fill="none" stroke="{color}" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M3 2.5A1.5 1.5 0 0 1 4.5 1H14v11.5H4.5A1.5 1.5 0 0 0 3 14V2.5z"/>'
        '<path d="M3 14a1.5 1.5 0 0 0 1.5 1.5H14V12.5"/><path d="M6.5 4.5h4"/></g>'
    )


def icon_star(x, y, size, color):
    pts = []
    for i in range(10):
        r = size / 2 if i % 2 == 0 else size / 4.6
        a = -math.pi / 2 + i * math.pi / 5
        pts.append(f"{num(x + r * math.cos(a))},{num(y + r * math.sin(a))}")
    return f'<polygon points="{" ".join(pts)}" fill="{color}"/>'


def icon_fork(x, y, color):
    return (
        f'<g transform="translate({num(x)} {num(y)})" fill="none" stroke="{color}" stroke-width="1.4" stroke-linecap="round">'
        '<circle cx="3" cy="2.5" r="1.6"/><circle cx="10" cy="2.5" r="1.6"/><circle cx="6.5" cy="11.5" r="1.6"/>'
        '<path d="M3 4.1v1.4c0 1.4 1 2 2.2 2h2.6c1.2 0 2.2-.6 2.2-2V4.1M6.5 7.5v2.4"/></g>'
    )


def icon_diamond(x, y, color):
    return f'<path d="M{num(x)} {num(y - 4)}l4 4-4 4-4-4z" fill="{color}"/>'


def link_icon(kind, x, y):
    if kind == "globe":
        return (
            f'<g transform="translate({num(x)} {num(y)})" fill="none" stroke="{INK["cyan"]}" stroke-width="1.5">'
            '<circle cx="9" cy="9" r="7.5"/><ellipse cx="9" cy="9" rx="3.2" ry="7.5"/><path d="M1.5 9h15M3 5h12M3 13h12"/></g>'
        )
    if kind == "linkedin":
        return (
            f'<g transform="translate({num(x)} {num(y)})"><rect x="1" y="1" width="16" height="16" rx="3.5" fill="#0a66c2"/>'
            '<circle cx="5.4" cy="5.3" r="1.35" fill="#fff"/><path d="M4.3 7.6h2.2v6.2H4.3zM8.1 7.6h2.1v.9c.4-.7 1.2-1.1 2.2-1.1 1.7 0 2.4 1 2.4 2.9v3.5h-2.2v-3.2c0-.9-.3-1.4-1-1.4-.8 0-1.3.5-1.3 1.5v3.1H8.1z" fill="#fff"/></g>'
        )
    return (
        f'<g transform="translate({num(x)} {num(y)})" fill="none" stroke="{INK["cyan"]}" stroke-width="1.5" stroke-linejoin="round">'
        '<rect x="1.5" y="3.5" width="15" height="11" rx="2"/><path d="M2.5 5l6.5 5 6.5-5"/></g>'
    )


def icon_arrow(x, y, color):
    return (
        f'<g transform="translate({num(x)} {num(y)})" fill="none" stroke="{color}" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M1 9L9 1M3 1h6v6"/></g>'
    )


# ---------------------------------------------------------------- GitHub data


def gql(query: str, **variables):
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        sys.exit("GITHUB_TOKEN is not set")
    request = urllib.request.Request(
        "https://api.github.com/graphql",
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Authorization": f"bearer {token}", "Content-Type": "application/json", "User-Agent": "profile-cards"},
    )
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=40) as response:
                payload = json.load(response)
            break
        except (urllib.error.URLError, TimeoutError):
            if attempt == 3:
                raise
            time.sleep(5 * (attempt + 1))
    if payload.get("errors"):
        raise RuntimeError(json.dumps(payload["errors"])[:800])
    return payload["data"]


USER_QUERY = """
query($login: String!) {
  user(login: $login) {
    login name location createdAt
    followers { totalCount }
    repositories(first: 100, ownerAffiliations: OWNER, privacy: PUBLIC, isFork: false) {
      totalCount
      nodes {
        name stargazerCount forkCount
        languages(first: 20, orderBy: {field: SIZE, direction: DESC}) { edges { size node { name color } } }
      }
    }
    contributionsCollection {
      contributionYears
      contributionCalendar {
        totalContributions
        weeks { contributionDays { date weekday contributionCount contributionLevel } }
      }
    }
  }
}
"""

YEAR_QUERY = """
query($login: String!, $start: DateTime!, $end: DateTime!) {
  user(login: $login) {
    contributionsCollection(from: $start, to: $end) {
      contributionCalendar { weeks { contributionDays { date contributionCount } } }
    }
  }
}
"""

PR_QUERY = """
query($q: String!) {
  search(query: $q, type: ISSUE, first: 60) {
    nodes {
      ... on PullRequest {
        number title url state merged mergedAt createdAt additions deletions
        repository { nameWithOwner stargazerCount }
      }
    }
  }
}
"""

REPO_FRAGMENT = """
fragment R on Repository {
  name url stargazerCount forkCount
  primaryLanguage { name color }
  latestRelease { tagName }
  refs(refPrefix: "refs/tags/", first: 1, orderBy: {field: TAG_COMMIT_DATE, direction: DESC}) { nodes { name } }
}
"""


def collect(cfg: dict) -> dict:
    login = cfg["user"]
    user = gql(USER_QUERY, login=login)["user"]

    names = [item["repo"] for item in cfg["featured"] + cfg.get("more", [])]
    aliases = " ".join(f'r{i}: repository(owner: "{login}", name: "{name}") {{ ...R }}' for i, name in enumerate(names))
    found = gql(f"query {{ {aliases} }} {REPO_FRAGMENT}")
    repos = {}
    for i, name in enumerate(names):
        node = found.get(f"r{i}")
        if not node:
            raise RuntimeError(f"repository {login}/{name} not found")
        tag = (node.get("latestRelease") or {}).get("tagName") or next(iter(t["name"] for t in node["refs"]["nodes"]), None)
        repos[name] = {
            "name": node["name"],
            "stars": node["stargazerCount"],
            "forks": node["forkCount"],
            "language": (node.get("primaryLanguage") or {}).get("name"),
            "language_color": (node.get("primaryLanguage") or {}).get("color"),
            "version": tag,
        }

    created = dt.datetime.fromisoformat(user["createdAt"].replace("Z", "+00:00"))
    now = dt.datetime.now(dt.timezone.utc)
    days: dict[str, int] = {}
    for year in sorted(user["contributionsCollection"]["contributionYears"]):
        start = max(dt.datetime(year, 1, 1, tzinfo=dt.timezone.utc), created)
        end = min(dt.datetime(year, 12, 31, 23, 59, 59, tzinfo=dt.timezone.utc), now)
        if start >= end:
            continue
        cal = gql(YEAR_QUERY, login=login, start=start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                  end=end.strftime("%Y-%m-%dT%H:%M:%SZ"))["user"]["contributionsCollection"]["contributionCalendar"]
        for week in cal["weeks"]:
            for day in week["contributionDays"]:
                days[day["date"]] = day["contributionCount"]
    calendar = user["contributionsCollection"]["contributionCalendar"]
    for week in calendar["weeks"]:
        for day in week["contributionDays"]:
            days[day["date"]] = day["contributionCount"]

    prs = gql(PR_QUERY, q=f"is:pr author:{login} -user:{login}")["search"]["nodes"]
    prs = [p for p in prs if p and (p["merged"] or p["state"] == "OPEN")]

    return {
        "generated": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "login": user["login"],
        "location": user.get("location") or "",
        "followers": user["followers"]["totalCount"],
        "repo_count": user["repositories"]["totalCount"],
        "repo_nodes": user["repositories"]["nodes"],
        "calendar": calendar,
        "days": days,
        "repos": repos,
        "prs": prs,
    }


def summarize(cfg: dict, data: dict) -> dict:
    weeks = data["calendar"]["weeks"]
    last_year = [d for w in weeks for d in w["contributionDays"]]
    days = data["days"]
    dates = sorted(days)
    today = dt.date.fromisoformat(dates[-1])

    current = 0
    cursor = today if days.get(today.isoformat(), 0) > 0 else today - dt.timedelta(days=1)
    while days.get(cursor.isoformat(), 0) > 0:
        current += 1
        cursor -= dt.timedelta(days=1)

    longest = run = 0
    previous = None
    for iso in dates:
        day = dt.date.fromisoformat(iso)
        if days[iso] > 0:
            run = run + 1 if previous and (day - previous).days == 1 and days[previous.isoformat()] > 0 else 1
            longest = max(longest, run)
        previous = day

    best = max(last_year, key=lambda d: d["contributionCount"]) if last_year else None
    monthly: Counter = Counter()
    for d in last_year:
        monthly[d["date"][:7]] += d["contributionCount"]
    months = []
    year, month = today.year, today.month
    for _ in range(12):
        months.append((f"{year:04d}-{month:02d}", monthly.get(f"{year:04d}-{month:02d}", 0)))
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    months.reverse()
    active = sum(1 for d in last_year if d["contributionCount"] > 0)

    exclude = set(cfg.get("languages", {}).get("exclude", []))
    sizes: Counter = Counter()
    colors: dict = {}
    for repo in data["repo_nodes"]:
        for edge in repo["languages"]["edges"]:
            name = edge["node"]["name"]
            if name in exclude:
                continue
            sizes[name] += edge["size"]
            colors[name] = edge["node"]["color"]
    total = sum(sizes.values()) or 1
    top_n = cfg.get("languages", {}).get("top", 6)
    languages = [(name, size / total, readable(colors.get(name))) for name, size in sizes.most_common(top_n)]

    prs = sorted(
        data["prs"],
        key=lambda p: (0 if p["merged"] else 1, -dt.datetime.fromisoformat((p["mergedAt"] or p["createdAt"]).replace("Z", "+00:00")).timestamp()),
    )
    return {
        "total": data["calendar"]["totalContributions"],
        "active": active,
        "span": len(last_year),
        "best": best,
        "months": months,
        "current": current,
        "longest": longest,
        "stars": sum(r["stargazerCount"] for r in data["repo_nodes"]),
        "repos": data["repo_count"],
        "followers": data["followers"],
        "languages": languages,
        "prs": prs,
        "merged": sum(1 for p in data["prs"] if p["merged"]),
        "open": sum(1 for p in data["prs"] if not p["merged"]),
        "updated": dt.datetime.fromisoformat(data["generated"].replace("Z", "+00:00")).date(),
    }


# ---------------------------------------------------------------- hero


def typing_block(svg: Svg, x, y, lines, size=15.0):
    cw = 0.6 * size
    start = x + 2 * cw
    schedule = []
    clock = 0.0
    for line in lines:
        n = len(line)
        typed, hold, erased, gap = n * 0.055, 2.6, n * 0.02, 0.45
        schedule.append((clock, clock + typed, clock + typed + hold, clock + typed + hold + erased))
        clock += typed + hold + erased + gap
    total = clock

    def key_list(points):
        times = ";".join(num(round(t / total, 4)) for t, _ in points)
        values = ";".join(num(round(v, 2)) for _, v in points)
        return times, values

    caret_points = [(0.0, start)]
    out = []
    for index, (line, (t0, t1, t2, t3)) in enumerate(zip(lines, schedule)):
        n = len(line)
        points = [(0.0, 0.0)]
        for k in range(1, n + 1):
            points.append((t0 + (t1 - t0) * k / n, k * cw + 2))
            caret_points.append((t0 + (t1 - t0) * k / n, start + k * cw + 1))
        for k in range(1, n + 1):
            points.append((t2 + (t3 - t2) * k / n, (n - k) * cw + 2 if k < n else 0))
            caret_points.append((t2 + (t3 - t2) * k / n, start + (n - k) * cw + 1))
        if points[1][0] <= 0:
            points[1] = (0.0001 * total, points[1][1])
        times, values = key_list(points)
        clip = svg.uid("type")
        base_width = n * cw + 2 if index == 0 else 0
        svg.defs.append(
            f'<clipPath id="{clip}"><rect x="{num(start)}" y="{num(y - size)}" width="{num(base_width)}" height="{num(size * 1.6)}">'
            f'<animate attributeName="width" dur="{num(round(total, 2))}s" repeatCount="indefinite" calcMode="discrete" '
            f'keyTimes="{times}" values="{values}"/></rect></clipPath>'
        )
        out.append(svg.text(start, y, line, "mono", 500, size, INK["text"], extra=f'clip-path="url(#{clip})"'))
    caret_points.sort(key=lambda p: p[0])
    dedup = []
    for t, v in caret_points:
        if dedup and abs(dedup[-1][0] - t) < 1e-6:
            dedup[-1] = (t, v)
        else:
            dedup.append((t, v))
    times, values = key_list(dedup)
    first_end = start + len(lines[0]) * cw + 1
    svg.css.append("@keyframes blink{0%,49%{opacity:1}50%,100%{opacity:0}}.caret{animation:blink 1.05s steps(1) infinite}")
    caret = (
        f'<rect class="caret" x="{num(first_end)}" y="{num(y - size * 0.82)}" width="2" height="{num(size * 1.02)}" fill="{INK["cyan"]}">'
        f'<animate attributeName="x" dur="{num(round(total, 2))}s" repeatCount="indefinite" calcMode="discrete" '
        f'keyTimes="{times}" values="{values}"/></rect>'
    )
    prompt = svg.text(x, y, ">", "mono", 700, size, INK["pink"])
    still = svg.text(start, y, lines[0], "mono", 500, size, INK["text"])
    svg.add(prompt, f'<g class="motion">{"".join(out)}{caret}</g>', f'<g class="still">{still}</g>')


def agent_graph(svg: Svg, cx, cy):
    neon = neon_gradient(svg, x1=0, x2=1)
    spot = svg.uid("spot")
    svg.defs.append(
        f'<radialGradient id="{spot}"><stop offset="0" stop-color="#8b5cf6" stop-opacity="0.28"/>'
        f'<stop offset="0.6" stop-color="#22d3ee" stop-opacity="0.06"/><stop offset="1" stop-color="#22d3ee" stop-opacity="0"/></radialGradient>'
    )
    blur = svg.uid("blur")
    svg.defs.append(f'<filter id="{blur}" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="2.2"/></filter>')
    svg.add(f'<circle cx="{cx}" cy="{cy}" r="135" fill="url(#{spot})"/>')

    dx, dy, r_agent, r_ref = 82, 68, 19, 30
    agents = [
        ("planner", cx - dx, cy - dy, INK["cyan"], "top", '<path d="M-6-5h12M-6 0h8.5M-6 5h5"/>'),
        ("retriever", cx + dx, cy - dy, INK["sky"], "top", '<circle cx="-1.5" cy="-1.5" r="4.6"/><path d="M2 2l4.6 4.6"/>'),
        ("critic", cx - dx, cy + dy, INK["pink"], "bottom", '<path d="M0-6.5v7.5"/><circle cx="0" cy="5.6" r=".6"/>'),
        ("writer", cx + dx, cy + dy, INK["violet"], "bottom", '<path d="M-5.5 5.5l1.3-4.4 7.6-7.6 3.1 3.1-7.6 7.6z"/><path d="M1.2-4.3l3.1 3.1"/>'),
    ]

    argue = [
        (f"M{num(cx - dx - 14)} {num(cy - dy + 13)} Q{num(cx - dx - 50)} {cy} {num(cx - dx - 14)} {num(cy + dy - 13)}", INK["cyan"], INK["pink"]),
        (f"M{num(cx + dx + 14)} {num(cy - dy + 13)} Q{num(cx + dx + 50)} {cy} {num(cx + dx + 14)} {num(cy + dy - 13)}", INK["sky"], INK["violet"]),
    ]
    for path, *_ in argue:
        svg.add(f'<path d="{path}" fill="none" stroke="#2a3a5f" stroke-width="1.2" stroke-dasharray="2 5"/>')

    edges = []
    for name, ax, ay, color, _, _ in agents:
        length = math.hypot(cx - ax, cy - ay)
        ux, uy = (cx - ax) / length, (cy - ay) / length
        sx, sy = ax + ux * (r_agent + 4), ay + uy * (r_agent + 4)
        ex, ey = cx - ux * (r_ref + 6), cy - uy * (r_ref + 6)
        edges.append((f"M{num(sx)} {num(sy)} L{num(ex)} {num(ey)}", color))
        svg.add(f'<path d="M{num(sx)} {num(sy)} L{num(ex)} {num(ey)}" stroke="#22304f" stroke-width="1.4"/>')

    motion = []
    for path, color in edges:
        motion.append(
            f'<path d="{path}" stroke="{color}" stroke-opacity="0.7" stroke-width="1.4" stroke-dasharray="3 7">'
            f'<animate attributeName="stroke-dashoffset" values="20;0" dur="1.1s" repeatCount="indefinite"/></path>'
        )
    for i, (path, color) in enumerate(edges):
        begin = num(-round(i * 1.05, 2)) if i else "0"
        for radius, extra, peak in ((4.5, f' filter="url(#{blur})"', 0.9), (2.4, "", 1)):
            motion.append(
                f'<circle r="{radius}" fill="{color}"{extra} opacity="0">'
                f'<animateMotion dur="4.2s" begin="{begin}s" repeatCount="indefinite" keyPoints="0;1;1" keyTimes="0;0.42;1" calcMode="linear" path="{path}"/>'
                f'<animate attributeName="opacity" dur="4.2s" begin="{begin}s" repeatCount="indefinite" values="0;{peak};{peak};0;0" keyTimes="0;0.06;0.38;0.44;1"/></circle>'
            )
    for i, (path, c1, c2) in enumerate(argue):
        begin = -(0.6 + i * 1.3)
        for color, offset in ((c1, 0), (c2, 1.35)):
            motion.append(
                f'<circle r="2.6" fill="{color}">'
                f'<animateMotion dur="2.7s" begin="{num(begin - offset)}s" repeatCount="indefinite" '
                f'keyPoints="0;1;0" keyTimes="0;0.5;1" calcMode="spline" keySplines="0.45 0 0.55 1;0.45 0 0.55 1" path="{path}"/></circle>'
            )
    for begin in ("0s", "-1.05s"):
        motion.append(
            f'<circle cx="{cx}" cy="{cy}" r="{r_ref}" fill="none" stroke="{INK["cyan"]}" stroke-width="1.2" opacity="0">'
            f'<animate attributeName="r" values="{r_ref};{r_ref + 30}" dur="2.1s" begin="{begin}" repeatCount="indefinite"/>'
            f'<animate attributeName="opacity" values="0.55;0" dur="2.1s" begin="{begin}" repeatCount="indefinite"/></circle>'
        )
    svg.add(f'<g class="motion">{"".join(motion)}</g>')

    for name, ax, ay, color, side, glyph in agents:
        svg.add(
            f'<circle cx="{num(ax)}" cy="{num(ay)}" r="{r_agent}" fill="#0a1124" stroke="{color}" stroke-width="1.5"/>',
            f'<circle cx="{num(ax)}" cy="{num(ay)}" r="{r_agent + 5}" fill="none" stroke="{color}" stroke-opacity="0.16"/>',
            f'<g transform="translate({num(ax)} {num(ay)})" fill="none" stroke="{color}" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">{glyph}</g>',
        )
        label_y = ay - r_agent - 11 if side == "top" else ay + r_agent + 19
        svg.add(svg.text(ax, label_y, name, "mono", 500, 10.5, INK["muted"], "middle", 0.4))

    svg.add(
        f'<circle cx="{cx}" cy="{cy}" r="{r_ref + 7}" fill="none" stroke="{INK["cyan"]}" stroke-opacity="0.4" stroke-width="1" stroke-dasharray="2 6">'
        f'<animateTransform attributeName="transform" type="rotate" from="0 {cx} {cy}" to="360 {cx} {cy}" dur="16s" repeatCount="indefinite"/></circle>',
        f'<circle cx="{cx}" cy="{cy}" r="{r_ref}" fill="#0a1124" stroke="url(#{neon})" stroke-width="1.8"/>',
        f'<g transform="translate({cx} {cy})" fill="none" stroke="{INK["text"]}" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M0-11v19M-6 8h12M-12-5.5h24"/><circle cx="0" cy="-12" r="1.4" fill="#e6edf3" stroke="none"/>'
        f'<path d="M-12-5.5l-4.2 8.5h8.4z" stroke="{INK["cyan"]}"/><path d="M12-5.5l-4.2 8.5h8.4z" stroke="{INK["pink"]}"/></g>',
    )
    svg.add(svg.text(cx, cy + r_ref + 21, "referee", "mono", 700, 10.5, INK["cyan"], "middle", 0.6))


def hero(cfg: dict, data: dict) -> Svg:
    w, h = FULL, 300
    svg = Svg(w, h, f"{cfg['name']}, {cfg['role']}", f"{cfg['typing'][0]} {cfg['focus']}.")
    panel(svg, PAD, PAD, w - 2 * PAD, h - 2 * PAD, "cyan", "violet", (0.0, 0.0), (1.0, 1.0), 18)
    x = 42
    location = data.get("location") or ""
    kicker = f"@{data['login']}" + (f"  ·  {location}" if location else "")
    svg.add(f'<circle cx="{x + 3}" cy="52" r="3" fill="{INK["cyan"]}"/>')
    svg.add(svg.text(x + 14, 56, kicker, "mono", 500, 12, INK["cyan"], spacing=0.6))

    neon = neon_gradient(svg)
    glow = svg.uid("glow")
    svg.defs.append(f'<filter id="{glow}" x="-10%" y="-40%" width="120%" height="180%"><feGaussianBlur stdDeviation="9"/></filter>')
    svg.css.append("@keyframes breathe{0%,100%{opacity:.35}50%{opacity:.6}}.breathe{animation:breathe 5s ease-in-out infinite}")
    name_size = 60
    svg.add(
        svg.text(x - 2, 118, cfg["name"], "display", 800, name_size, f"url(#{neon})", spacing=-1.2, extra=f'filter="url(#{glow})"', cls="breathe"),
        svg.text(x - 2, 118, cfg["name"], "display", 800, name_size, f"url(#{neon})", spacing=-1.2),
    )
    svg.add(svg.text(x, 154, cfg["role"], "sans", 600, 20, INK["text"], spacing=-0.2))
    svg.add(svg.text(x, 179, cfg["focus"], "sans", 400, 14.5, INK["muted"]))
    typing_block(svg, x, 218, cfg["typing"], 15)

    px = x
    for pill in cfg.get("pills", []):
        tw = measure(pill["text"], "sans", 500, 12.5)
        dot = 14 if pill.get("dot") else 0
        pw = tw + 26 + dot
        svg.add(f'<rect x="{num(px)}" y="242" width="{num(pw)}" height="28" rx="14" fill="#ffffff" fill-opacity="0.04" stroke="#94a3b8" stroke-opacity="0.24"/>')
        if dot:
            color = INK[pill["dot"]]
            svg.add(
                f'<circle cx="{num(px + 16)}" cy="256" r="3.5" fill="{color}"/>',
                f'<g class="motion"><circle cx="{num(px + 16)}" cy="256" r="3.5" fill="none" stroke="{color}">'
                f'<animate attributeName="r" values="3.5;9" dur="1.8s" repeatCount="indefinite"/>'
                f'<animate attributeName="opacity" values="0.8;0" dur="1.8s" repeatCount="indefinite"/></circle></g>',
            )
        svg.add(svg.text(px + 13 + dot, 260.5, pill["text"], "sans", 500, 12.5, INK["soft"]))
        px += pw + 10

    agent_graph(svg, 676, 150)
    return svg


# ---------------------------------------------------------------- small pieces


def link_pill(link: dict) -> Svg:
    tw = measure(link["label"], "sans", 600, 13.5)
    w = math.ceil(46 + tw + 34)
    h = 40
    svg = Svg(w, h, link["label"])
    edge = neon_gradient(svg)
    svg.add(
        f'<rect x="0.75" y="0.75" width="{w - 1.5}" height="{h - 1.5}" rx="{(h - 1.5) / 2}" fill="#0b1124" stroke="url(#{edge})" stroke-width="1.5"/>',
        link_icon(link["icon"], 15, 11),
        svg.text(44, 25, link["label"], "sans", 600, 13.5, INK["text"]),
        icon_arrow(w - 27, 15.5, INK["cyan"]),
    )
    return svg


def section(index: int, title: str, meta: str) -> Svg:
    w, h = FULL, 44
    svg = Svg(w, h, f"{index:02d} {title}", meta)
    title_x = PAD + 36
    title_w = measure(title, "sans", 700, 20, -0.2)
    grad = neon_gradient(svg, TITLE_STOPS, PAD, title_x + title_w, "userSpaceOnUse")
    meta_w = measure(meta, "mono", 500, 11.5)
    line = neon_gradient(svg, (TITLE_STOPS[0], TITLE_STOPS[1]), title_x + title_w + 16, w - PAD - meta_w - 16, "userSpaceOnUse")
    svg.defs.append("")
    svg.add(
        svg.text(PAD + 2, 29, f"{index:02d}", "mono", 700, 13, f"url(#{grad})"),
        svg.text(title_x, 30, title, "sans", 700, 20, f"url(#{grad})", spacing=-0.2),
        f'<path d="M{num(title_x + title_w + 16)} 24H{num(w - PAD - meta_w - 16)}" stroke="url(#{line})" stroke-opacity="0.45"/>',
        svg.text(w - PAD - 2, 29, meta, "mono", 500, 11.5, TITLE_META, "end"),
    )
    return svg


def chip(svg: Svg, x, y, label, color, h=21, size=11.0):
    w = measure(label, "sans", 500, size) + 18
    svg.add(
        f'<rect x="{num(x)}" y="{num(y)}" width="{num(w)}" height="{h}" rx="{h / 2}" fill="{color}" fill-opacity="0.08" stroke="{color}" stroke-opacity="0.3"/>',
        svg.text(x + w / 2, y + h / 2 + size * 0.36, label, "sans", 500, size, "#d5deea", "middle"),
    )
    return w


def stars_and_forks(svg: Svg, right, baseline, repo):
    x = right
    label = compact(repo["stars"])
    tw = measure(label, "mono", 500, 12)
    svg.add(svg.text(x, baseline, label, "mono", 500, 12, INK["soft"], "end"))
    x -= tw + 6
    svg.add(icon_star(x - 6, baseline - 4.3, 12.5, INK["amber"]))
    x -= 14
    if repo["forks"]:
        label = compact(repo["forks"])
        tw = measure(label, "mono", 500, 12)
        x -= 10
        svg.add(svg.text(x, baseline, label, "mono", 500, 12, INK["soft"], "end"))
        x -= tw + 18
        svg.add(icon_fork(x + 2, baseline - 11, INK["muted"]))
    return x


# ---------------------------------------------------------------- project cards


def project_card(item: dict, repo: dict, accents) -> Svg:
    w, h = HALF, 212
    svg = Svg(w, h, item["title"], item["blurb"])
    a, b = accents
    panel(svg, PAD, PAD, w - 2 * PAD, h - 2 * PAD, a, b)
    x0, x1 = PAD + 22, w - PAD - 22

    svg.add(icon_repo(x0, 24, INK[a]))
    left_of_stars = stars_and_forks(svg, x1, 38, repo) if repo["stars"] or repo["forks"] else x1
    title_x = x0 + 26
    room = left_of_stars - title_x - 10
    size = 17.0
    while measure(item["title"], "sans", 700, size, -0.2) > room and size > 14:
        size -= 0.5
    svg.add(svg.text(title_x, 38, fit(item["title"], room, "sans", 700, size, -0.2), "sans", 700, size, INK["text"], spacing=-0.2))

    meta = " · ".join(v for v in (repo["name"], repo.get("version"), repo.get("language")) if v)
    svg.add(svg.text(title_x, 57, fit(meta, x1 - title_x, "mono", 400, 11), "mono", 400, 11, INK["dim"]))

    for i, line in enumerate(wrap(item["blurb"], x1 - x0, "sans", 400, 13.5, 3, item["title"])):
        svg.add(svg.text(x0, 88 + i * 19.5, line, "sans", 400, 13.5, INK["soft"]))

    mx = x0
    for i, metric in enumerate(item.get("metrics", [])[:2]):
        color = INK[a] if i == 0 else INK[b]
        tw = measure(metric, "mono", 500, 11.5)
        if mx + 12 + tw > x1:
            break
        svg.add(icon_diamond(mx + 4, 157, color), svg.text(mx + 13, 161, metric, "mono", 500, 11.5, color))
        mx += 13 + tw + 20

    tx = x0
    for tag in item.get("tags", []):
        tw = measure(tag, "sans", 500, 11) + 18
        if tx + tw > x1:
            break
        tx += chip(svg, tx, 175, tag, "#94a3b8") + 6
    return svg


def mini_card(item: dict, repo: dict, accents) -> Svg:
    w, h = THIRD, 138
    svg = Svg(w, h, item["title"], item["blurb"])
    a, b = accents
    panel(svg, PAD, PAD, w - 2 * PAD, h - 2 * PAD, a, b, radius=12)
    x0, x1 = PAD + 18, w - PAD - 18
    left_of_stars = stars_and_forks(svg, x1, 32, repo) if repo["stars"] or repo["forks"] else x1
    size = 14.5
    while measure(item["title"], "sans", 700, size) > left_of_stars - x0 - 8 and size > 12.5:
        size -= 0.5
    svg.add(svg.text(x0, 32, fit(item["title"], left_of_stars - x0 - 8, "sans", 700, size), "sans", 700, size, INK["text"]))
    for i, line in enumerate(wrap(item["blurb"], x1 - x0, "sans", 400, 12, 3, item["title"])):
        svg.add(svg.text(x0, 56 + i * 17, line, "sans", 400, 12, INK["soft"]))
    color = readable(repo.get("language_color") or "#8b98ad")
    svg.add(f'<circle cx="{x0 + 4}" cy="{h - PAD - 21}" r="4" fill="{color}"/>')
    stack = " · ".join(item.get("tags", []))
    svg.add(svg.text(x0 + 14, h - PAD - 17, fit(stack, x1 - x0 - 14, "mono", 500, 10.5), "mono", 500, 10.5, INK["muted"]))
    return svg


# ---------------------------------------------------------------- upstream


def upstream_card(cfg: dict, stats: dict) -> Svg:
    rows = stats["prs"][: cfg.get("upstream", {}).get("rows", 4)]
    row_h = 54
    w = FULL
    h = 2 * PAD + 24 + max(len(rows), 1) * row_h + 10
    svg = Svg(w, h, "Open-source pull requests", "Pull requests merged into or open on other people's projects.")
    panel(svg, PAD, PAD, w - 2 * PAD, h - 2 * PAD, "violet", "cyan", (0.0, 0.0), (1.0, 1.0))
    x0, x1 = PAD + 24, w - PAD - 24
    if not rows:
        svg.add(svg.text(w / 2, h / 2 + 5, "first upstream pull request coming soon", "mono", 500, 12, INK["muted"], "middle"))
        return svg
    for i, pr in enumerate(rows):
        top = PAD + 18 + i * row_h
        if i:
            svg.add(f'<path d="M{x0} {top - 6}H{x1}" stroke="#94a3b8" stroke-opacity="0.1"/>')
        merged = pr["merged"]
        color = INK["violet"] if merged else INK["green"]
        label = "MERGED" if merged else "OPEN"
        svg.add(
            f'<rect x="{x0}" y="{top + 8}" width="66" height="22" rx="11" fill="{color}" fill-opacity="0.12" stroke="{color}" stroke-opacity="0.45"/>',
            svg.text(x0 + 33, top + 23, label, "mono", 700, 10.5, color, "middle", 0.8),
        )
        tx = x0 + 84
        repo_name = pr["repository"]["nameWithOwner"]
        svg.add(svg.text(tx, top + 16, repo_name, "mono", 700, 12.5, INK["text"]))
        rx = tx + measure(repo_name, "mono", 700, 12.5) + 8
        number = f"#{pr['number']}"
        svg.add(svg.text(rx, top + 16, number, "mono", 500, 12.5, INK["cyan"]))
        rx += measure(number, "mono", 500, 12.5) + 14
        stars = pr["repository"]["stargazerCount"]
        if stars:
            svg.add(icon_star(rx + 5, top + 11.7, 11, INK["amber"]), svg.text(rx + 14, top + 16, compact(stars), "mono", 500, 11.5, INK["muted"]))

        when = dt.datetime.fromisoformat((pr["mergedAt"] or pr["createdAt"]).replace("Z", "+00:00"))
        date_label = f"{MONTHS[when.month - 1]} {when.year}"
        svg.add(svg.text(x1, top + 16, date_label, "mono", 500, 11.5, INK["dim"], "end"))
        diff_add, diff_del = f"+{pr['additions']}", f"−{pr['deletions']}"
        dx = x1 - measure(date_label, "mono", 500, 11.5) - 16
        svg.add(svg.text(dx, top + 16, diff_del, "mono", 500, 11.5, "#f87171", "end"))
        dx -= measure(diff_del, "mono", 500, 11.5) + 8
        svg.add(svg.text(dx, top + 16, diff_add, "mono", 500, 11.5, INK["green"], "end"))

        svg.add(svg.text(tx, top + 36, fit(pr["title"], x1 - tx, "sans", 400, 13), "sans", 400, 13, INK["soft"]))
    return svg


# ---------------------------------------------------------------- toolbox


def toolbox_card(cfg: dict) -> Svg:
    w = FULL
    x_label, x_chips, x1 = PAD + 26, PAD + 196, w - PAD - 24
    rows = []
    y = PAD + 22
    for group in cfg["toolbox"]:
        lines = [[]]
        cx = x_chips
        for item in group["items"]:
            cw = measure(item, "sans", 500, 12) + 28
            if cx + cw > x1 and lines[-1]:
                lines.append([])
                cx = x_chips
            lines[-1].append((item, cx, cw))
            cx += cw + 6
        rows.append((group, y, lines))
        y += len(lines) * 32 + 10
    h = y + 10 + PAD
    svg = Svg(w, h, "Toolbox", "; ".join(f"{g['label']}: {', '.join(g['items'])}" for g in cfg["toolbox"]))
    panel(svg, PAD, PAD, w - 2 * PAD, h - 2 * PAD, "sky", "pink", (0.0, 0.0), (1.0, 1.0))
    for i, (group, top, lines) in enumerate(rows):
        color = INK[group["accent"]]
        if i:
            svg.add(f'<path d="M{x_label} {top - 6}H{x1}" stroke="#94a3b8" stroke-opacity="0.08"/>')
        svg.add(
            f'<rect x="{x_label}" y="{top + 6}" width="3" height="14" rx="1.5" fill="{color}"/>',
            svg.text(x_label + 12, top + 17.5, group["label"].upper(), "mono", 700, 10, color, spacing=0.9),
        )
        for j, line in enumerate(lines):
            for item, cx, cw in line:
                cy = top + j * 32
                svg.add(
                    f'<rect x="{num(cx)}" y="{cy}" width="{num(cw)}" height="26" rx="13" fill="{color}" fill-opacity="0.07" stroke="{color}" stroke-opacity="0.28"/>',
                    f'<circle cx="{num(cx + 11.5)}" cy="{cy + 13}" r="3" fill="{color}"/>',
                    svg.text(cx + 20, cy + 17.3, item, "sans", 500, 12, "#d5deea"),
                )
    return svg


# ---------------------------------------------------------------- numbers


def stats_card(stats: dict) -> Svg:
    w, h = HALF, 222
    svg = Svg(w, h, "By the numbers", f"{stats['total']:,} contributions in the last year")
    panel(svg, PAD, PAD, w - 2 * PAD, h - 2 * PAD, "cyan", "violet")
    x0 = PAD + 22
    svg.add(svg.text(x0, 36, "LAST 12 MONTHS", "mono", 700, 10, INK["dim"], spacing=1.2))
    neon = neon_gradient(svg)
    total = f"{stats['total']:,}"
    svg.add(svg.text(x0 - 1, 80, total, "display", 800, 42, f"url(#{neon})", spacing=-0.8))
    svg.add(svg.text(x0 + measure(total, "display", 800, 42, -0.8) + 6, 80, "contributions", "sans", 500, 12.5, INK["muted"]))

    best = stats["best"]["contributionCount"] if stats["best"] else 0
    cells = [
        (f"{stats['longest']}", "longest streak", "days"),
        (f"{best}", "busiest day", "contribs"),
        (f"{stats['repos']}", "public repos", ""),
        (f"{stats['stars']}", "stars earned", ""),
    ]
    for i, (value, label, unit) in enumerate(cells):
        cx = x0 + (i % 2) * 112
        cy = 122 + (i // 2) * 50
        svg.add(svg.text(cx, cy, value, "sans", 700, 19, INK["text"]))
        if unit:
            svg.add(svg.text(cx + measure(value, "sans", 700, 19) + 4, cy, unit, "sans", 500, 12, INK["muted"]))
        svg.add(svg.text(cx, cy + 17, label, "mono", 500, 10.5, INK["dim"]))

    bx0, bx1, top, bottom = 262, w - PAD - 22, 62, 164
    svg.add(svg.text(bx0, 36, "PER MONTH", "mono", 700, 10, INK["dim"], spacing=1.2))
    months = stats["months"]
    peak = max((v for _, v in months), default=0) or 1
    slot = (bx1 - bx0) / len(months)
    bar_w = slot - 3.5
    fill = svg.uid("bars")
    svg.defs.append(
        f'<linearGradient id="{fill}" x1="0" y1="1" x2="0" y2="0"><stop offset="0" stop-color="#a78bfa"/><stop offset="1" stop-color="#22d3ee"/></linearGradient>'
    )
    peak_i = max(range(len(months)), key=lambda i: months[i][1])
    for i, (key, value) in enumerate(months):
        bx = bx0 + i * slot
        bh = max((bottom - top) * value / peak, 2 if value else 1)
        partial = i == len(months) - 1
        svg.add(
            f'<rect x="{num(bx)}" y="{num(top)}" width="{num(bar_w)}" height="{bottom - top}" rx="2" fill="#94a3b8" fill-opacity="0.07"/>',
            f'<rect x="{num(bx)}" y="{num(bottom - bh)}" width="{num(bar_w)}" height="{num(bh)}" rx="2" fill="url(#{fill})"'
            + (' fill-opacity="0.45"' if partial else "") + "/>",
            svg.text(bx + bar_w / 2, bottom + 14, MONTHS[int(key[5:]) - 1][0], "mono", 500, 9.5, INK["dim"], "middle"),
        )
    pk, pv = months[peak_i]
    svg.add(svg.text(bx0, bottom + 36, f"peak {MONTHS[int(pk[5:]) - 1]} {pk[:4]}: {pv:,}", "mono", 500, 10.5, INK["muted"]))
    return svg


def languages_card(stats: dict) -> Svg:
    w, h = HALF, 222
    langs = stats["languages"]
    svg = Svg(w, h, "Languages", ", ".join(f"{n} {p * 100:.1f}%" for n, p, _ in langs))
    panel(svg, PAD, PAD, w - 2 * PAD, h - 2 * PAD, "violet", "pink")
    x0, x1 = PAD + 22, w - PAD - 22
    svg.add(svg.text(x0, 36, "LANGUAGES · BY CODE SIZE", "mono", 700, 10, INK["dim"], spacing=1.2))
    bar_w = x1 - x0
    clip = svg.uid("bar")
    svg.defs.append(f'<clipPath id="{clip}"><rect x="{x0}" y="54" width="{bar_w}" height="10" rx="5"/></clipPath>')
    shown = sum(p for _, p, _ in langs)
    segments = []
    bx = x0
    for name, share, color in langs:
        sw = bar_w * share
        segments.append(f'<rect x="{num(bx)}" y="54" width="{num(max(sw - 2, 0.5))}" height="10" fill="{color}"/>')
        bx += sw
    if shown < 0.999:
        segments.append(f'<rect x="{num(bx)}" y="54" width="{num(x1 - bx)}" height="10" fill="#475569"/>')
    svg.add(f'<rect x="{x0}" y="54" width="{bar_w}" height="10" rx="5" fill="#94a3b8" fill-opacity="0.14"/>')
    svg.add(f'<g clip-path="url(#{clip})">{"".join(segments)}</g>')

    col_w = (bar_w - 24) / 2
    for i, (name, share, color) in enumerate(langs):
        cx = x0 + (i % 2) * (col_w + 24)
        cy = 100 + (i // 2) * 34
        svg.add(
            f'<circle cx="{num(cx + 5)}" cy="{num(cy - 4.5)}" r="5" fill="{color}"/>',
            svg.text(cx + 17, cy, fit(name, col_w - 70, "sans", 500, 13.5), "sans", 500, 13.5, INK["text"]),
            svg.text(cx + col_w, cy, f"{share * 100:.1f}%", "mono", 500, 12, INK["muted"], "end"),
        )
    return svg


def activity_card(cfg: dict, data: dict, stats: dict) -> Svg:
    weeks = data["calendar"]["weeks"]
    w, h = FULL, 226
    svg = Svg(w, h, "Contribution activity", f"{stats['total']:,} contributions in the last year")
    panel(svg, PAD, PAD, w - 2 * PAD, h - 2 * PAD, "cyan", "violet", (0.0, 0.0), (1.0, 1.0))
    x0, x1 = PAD + 24, w - PAD - 24

    total = f"{stats['total']:,}"
    svg.add(
        svg.text(x0, 38, total, "sans", 700, 15, INK["cyan"]),
        svg.text(x0 + measure(total, "sans", 700, 15) + 6, 38, "contributions in the last year", "sans", 500, 14, INK["text"]),
    )
    levels = {
        "NONE": "#141d35",
        "FIRST_QUARTILE": "#0e4f63",
        "SECOND_QUARTILE": "#0b88a6",
        "THIRD_QUARTILE": "#22d3ee",
        "FOURTH_QUARTILE": "#a5f3fc",
    }
    lx = x1
    svg.add(svg.text(lx, 37, "more", "mono", 500, 10.5, INK["dim"], "end"))
    lx -= measure("more", "mono", 500, 10.5) + 8 + 11
    for key in reversed(list(levels)):
        svg.add(f'<rect x="{num(lx)}" y="27.5" width="11" height="11" rx="2.5" fill="{levels[key]}"/>')
        lx -= 14
    svg.add(svg.text(lx + 6, 37, "less", "mono", 500, 10.5, INK["dim"], "end"))

    step, cell = 14, 11
    gx, gy = x0 + 34, 76
    last_month = None
    month_x = -100.0
    for col, week in enumerate(weeks):
        first = dt.date.fromisoformat(week["contributionDays"][0]["date"])
        if first.month != last_month:
            x = gx + col * step
            if col == 0 and len(weeks) > 1:
                last_month = first.month
                if week["contributionDays"][0]["weekday"] != 0 or first.day > 7:
                    continue
            if x - month_x >= 3 * step:
                svg.add(svg.text(x, gy - 9, MONTHS[first.month - 1], "mono", 500, 10, INK["dim"]))
                month_x = x
            last_month = first.month
    for row, label in ((1, "Mon"), (3, "Wed"), (5, "Fri")):
        svg.add(svg.text(x0, gy + row * step + 9, label, "mono", 500, 10, INK["dim"]))

    glow = svg.uid("hot")
    svg.defs.append(f'<filter id="{glow}" x="-60%" y="-60%" width="220%" height="220%"><feGaussianBlur stdDeviation="2.4"/></filter>')
    last_date = None
    for col, week in enumerate(weeks):
        cells = []
        hot = []
        for day in week["contributionDays"]:
            x = gx + col * step
            y = gy + day["weekday"] * step
            color = levels.get(day["contributionLevel"], levels["NONE"])
            cells.append(f'<rect x="{x}" y="{y}" width="{cell}" height="{cell}" rx="2.5" fill="{color}"/>')
            if day["contributionLevel"] == "FOURTH_QUARTILE":
                hot.append(f'<rect x="{x}" y="{y}" width="{cell}" height="{cell}" rx="2.5" fill="{color}" opacity="0.55" filter="url(#{glow})"/>')
            last_date = (x, y)
        svg.add("".join(hot) + "".join(cells))
    grid_w = len(weeks) * step
    beam = svg.uid("beam")
    svg.defs.append(
        f'<linearGradient id="{beam}"><stop offset="0" stop-color="#22d3ee" stop-opacity="0"/>'
        f'<stop offset="0.5" stop-color="#22d3ee" stop-opacity="0.16"/><stop offset="1" stop-color="#22d3ee" stop-opacity="0"/></linearGradient>'
    )
    svg.add(
        f'<g class="motion"><rect x="{gx - 60}" y="{gy - 4}" width="60" height="{7 * step + 5}" fill="url(#{beam})">'
        f'<animate attributeName="x" values="{gx - 60};{gx + grid_w}" dur="7s" repeatCount="indefinite"/></rect></g>'
    )
    if last_date:
        x, y = last_date
        svg.add(
            f'<g class="motion"><rect x="{x - 2}" y="{y - 2}" width="{cell + 4}" height="{cell + 4}" rx="4" fill="none" stroke="{INK["pink"]}" stroke-width="1.2">'
            f'<animate attributeName="opacity" values="1;0.2;1" dur="1.6s" repeatCount="indefinite"/></rect></g>'
        )

    foot = gy + 7 * step + 22
    facts = [f"{stats['active']} active days", f"average {stats['total'] / max(stats['span'], 1):.1f} a day"]
    best = stats["best"]
    if best and best["contributionCount"]:
        bd = dt.date.fromisoformat(best["date"])
        facts.append(f"busiest {MONTHS[bd.month - 1]} {bd.day} ({best['contributionCount']})")
    if stats["current"]:
        facts.append(f"current streak {stats['current']} days")
    svg.add(svg.text(x0, foot, "   ·   ".join(facts), "mono", 500, 10.5, INK["muted"]))
    svg.add(svg.text(x1, foot, f"updated {nice_date(stats['updated'])}", "mono", 500, 10.5, INK["dim"], "end"))
    return svg


# ---------------------------------------------------------------- main


def build(cfg: dict, data: dict, out: Path) -> list[str]:
    stats = summarize(cfg, data)
    out.mkdir(parents=True, exist_ok=True)
    files: dict[str, Svg] = {"hero.svg": hero(cfg, data)}
    for link in cfg["links"]:
        files[f"link-{link['id']}.svg"] = link_pill(link)

    featured = cfg["featured"]
    more = cfg.get("more", [])
    upstream_meta = f"{stats['merged']} merged · {stats['open']} open"
    files["section-work.svg"] = section(1, "featured work", f"{len(featured)} projects · click a card to open it")
    files["section-more.svg"] = section(2, "more builds", "from assembly to agents")
    files["section-upstream.svg"] = section(3, "upstream", f"{upstream_meta} · other people's codebases")
    files["section-toolbox.svg"] = section(4, "toolbox", "what the projects above are built with")
    files["section-numbers.svg"] = section(5, "by the numbers", f"live from the GitHub API · {nice_date(stats['updated'])}")

    for i, item in enumerate(featured):
        files[f"card-{item['repo'].lower()}.svg"] = project_card(item, data["repos"][item["repo"]], ACCENTS[i % len(ACCENTS)])
    for i, item in enumerate(more):
        files[f"mini-{item['repo'].lower()}.svg"] = mini_card(item, data["repos"][item["repo"]], ACCENTS[(i + 2) % len(ACCENTS)])

    files["upstream.svg"] = upstream_card(cfg, stats)
    files["toolbox.svg"] = toolbox_card(cfg)
    files["stats.svg"] = stats_card(stats)
    files["languages.svg"] = languages_card(stats)
    files["activity.svg"] = activity_card(cfg, data, stats)

    for name, svg in files.items():
        (out / name).write_text(svg.render(), encoding="utf-8")
    return sorted(files)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", default="dist", type=Path)
    parser.add_argument("--config", default=HERE / "config.json", type=Path)
    parser.add_argument("--data", type=Path, help="read API data from this JSON file instead of calling GitHub")
    parser.add_argument("--save", type=Path, help="also write the fetched API data to this JSON file")
    args = parser.parse_args()

    cfg = json.loads(args.config.read_text(encoding="utf-8"))
    if args.data:
        data = json.loads(args.data.read_text(encoding="utf-8"))
    else:
        data = collect(cfg)
        if args.save:
            args.save.write_text(json.dumps(data, indent=1), encoding="utf-8")
    names = build(cfg, data, args.out)
    print(f"wrote {len(names)} cards to {args.out}")


if __name__ == "__main__":
    main()
