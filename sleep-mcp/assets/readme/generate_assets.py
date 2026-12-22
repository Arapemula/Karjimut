"""Generator aset visual README Karjimut (SVG murni, tanpa dependensi, animasi CSS aman untuk GitHub/PyPI)."""

from __future__ import annotations

import base64
import io
import math
import random
from collections import deque
from pathlib import Path
from xml.sax.saxutils import escape

from PIL import Image

OUT = Path(__file__).resolve().parent
LOGO_PATH = OUT.parent / "karjimut_logo.png"
FONT_UI = "Inter, 'Segoe UI', system-ui, -apple-system, 'Helvetica Neue', Arial, sans-serif"
FONT_MONO = "'JetBrains Mono', 'Cascadia Code', Consolas, 'SF Mono', Menlo, monospace"

INDIGO, VIOLET, CYAN, GREEN, RED = "#6798ff", "#a78bfa", "#22d3ee", "#34d399", "#f87171"


def _write(name: str, svg: str) -> None:
    (OUT / name).write_text(svg, encoding="utf-8", newline="\n")
    print("wrote", name, len(svg), "bytes")


def moon_mask(cx: float, cy: float, r: float, uid: str) -> str:
    return (
        f'<mask id="{uid}"><rect x="{cx - r * 2}" y="{cy - r * 2}" width="{r * 4}" height="{r * 4}" fill="#fff"/>'
        f'<circle cx="{cx + r * 0.42}" cy="{cy - r * 0.18}" r="{r * 0.86}" fill="#000"/></mask>'
    )


def logo_data_uri(size: int = 220) -> str:
    """Ambil maskot tanpa kotak abu-abu luar (flood-fill berhenti di tepi stiker putih)."""
    img = Image.open(LOGO_PATH).convert("RGBA")
    w, h = img.size
    px = img.load()
    seen = [[False] * w for _ in range(h)]
    q: deque[tuple[int, int]] = deque()
    for x in range(w):
        for y in (0, h - 1):
            if not seen[y][x]:
                seen[y][x] = True
                q.append((x, y))
    for y in range(h):
        for x in (0, w - 1):
            if not seen[y][x]:
                seen[y][x] = True
                q.append((x, y))
    while q:
        x, y = q.popleft()
        r, g, b, a = px[x, y]
        if a == 0 or (r < 70 and g < 70 and b < 70):
            px[x, y] = (0, 0, 0, 0)
            for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                if 0 <= nx < w and 0 <= ny < h and not seen[ny][nx]:
                    seen[ny][nx] = True
                    q.append((nx, ny))
    # Haluskan 1 piksel tepi luar abu-abu terang menuju garis putih stiker
    for y in range(1, h - 1):
        for x in range(1, w - 1):
            r, g, b, a = px[x, y]
            if a > 0 and max(r, g, b) < 200:
                if any(px[nx, ny][3] == 0 for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1))):
                    lum = (r + g + b) / 3
                    new_a = int(max(0, min(255, (lum - 50) / 140 * 255)))
                    px[x, y] = (255, 255, 255, new_a) if new_a > 0 else (0, 0, 0, 0)
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)
    img.thumbnail((size, size), Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    canvas.paste(img, ((size - img.width) // 2, (size - img.height) // 2), img)
    buf = io.BytesIO()
    canvas.save(buf, format="PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def hero() -> None:
    logo_uri = logo_data_uri(220)
    rnd = random.Random(7)
    stars = []
    for i in range(46):
        x, y = rnd.uniform(20, 1260), rnd.uniform(16, 300)
        if (320 < x < 960 and 30 < y < 225) or (200 < x < 1080 and 220 <= y < 325):
            continue
        r = rnd.choice([1, 1.2, 1.6, 2])
        d = rnd.uniform(0, 4)
        dur = rnd.uniform(2.4, 5)
        stars.append(
            f'<circle cx="{x:.0f}" cy="{y:.0f}" r="{r}" fill="#fff" class="tw" style="animation-duration:{dur:.1f}s;animation-delay:{d:.1f}s"/>'
        )
    pills = [
        ("86%", "fewer tokens burned", INDIGO),
        ("100%", "of affected files flagged", GREEN),
        ("0 bytes", "ever leave your computer", VIOLET),
    ]
    pw, gap = 372, 18
    x0 = (1280 - (pw * 3 + gap * 2)) / 2
    pill_svg = ""
    for i, (big, small, col) in enumerate(pills):
        x = x0 + i * (pw + gap)
        pill_svg += (
            f'<g class="bob" style="animation-delay:{0.4 * i:.2f}s">'
            f'<rect x="{x:.0f}" y="344" width="{pw}" height="62" rx="31" fill="#0c1431" stroke="{col}" stroke-opacity="0.6" stroke-width="1.5"/>'
            f'<text x="{x + pw / 2:.0f}" y="383" text-anchor="middle" font-family="{FONT_UI}" font-size="16" fill="#cbd5e1">'
            f'<tspan font-size="25" font-weight="800" fill="{col}">{escape(big)}</tspan><tspan dx="10">{escape(small)}</tspan></text>'
            f"</g>"
        )
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="446" viewBox="0 0 1280 446" role="img" aria-label="Karjimut: long-term memory for AI coding assistants">
<title>Karjimut — your AI coding assistant finally remembers</title>
<defs>
  <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#050813"/><stop offset="0.55" stop-color="#0b1330"/><stop offset="1" stop-color="#16225a"/></linearGradient>
  <linearGradient id="ttl" x1="0" y1="0" x2="1" y2="0"><stop offset="0" stop-color="#9fc0ff"/><stop offset="0.5" stop-color="#c4adff"/><stop offset="1" stop-color="#6ff3dc"/></linearGradient>
  <linearGradient id="moonfill" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#fff7d6"/><stop offset="1" stop-color="#ffd98a"/></linearGradient>
  <radialGradient id="moonglow" cx="0.5" cy="0.5" r="0.5"><stop offset="0" stop-color="#ffe6a8" stop-opacity="0.34"/><stop offset="0.55" stop-color="#ffd98a" stop-opacity="0.09"/><stop offset="1" stop-color="#ffd98a" stop-opacity="0"/></radialGradient>
  <radialGradient id="logoglow" cx="0.5" cy="0.5" r="0.5"><stop offset="0" stop-color="{INDIGO}" stop-opacity="0.45"/><stop offset="0.55" stop-color="{VIOLET}" stop-opacity="0.16"/><stop offset="1" stop-color="{VIOLET}" stop-opacity="0"/></radialGradient>
  <radialGradient id="glow" cx="0.5" cy="0.5" r="0.5"><stop offset="0" stop-color="{INDIGO}" stop-opacity="0.5"/><stop offset="1" stop-color="{INDIGO}" stop-opacity="0"/></radialGradient>
  <radialGradient id="glow2" cx="0.5" cy="0.5" r="0.5"><stop offset="0" stop-color="{VIOLET}" stop-opacity="0.35"/><stop offset="1" stop-color="{VIOLET}" stop-opacity="0"/></radialGradient>
  <pattern id="grid" width="48" height="48" patternUnits="userSpaceOnUse"><path d="M48 0H0V48" fill="none" stroke="#fff" stroke-opacity="0.035"/></pattern>
  {moon_mask(886, 84, 24, "mk")}
</defs>
<style>
  .tw{{animation:tw 3s ease-in-out infinite}}
  @keyframes tw{{0%,100%{{opacity:.25}}50%{{opacity:.95}}}}
  .pulse{{animation:pulse 5s ease-in-out infinite;transform-box:fill-box;transform-origin:center}}
  @keyframes pulse{{0%,100%{{opacity:.78;transform:scale(1)}}50%{{opacity:1;transform:scale(1.06)}}}}
  .bob{{animation:bob 4.2s ease-in-out infinite}}
  @keyframes bob{{0%,100%{{transform:translateY(0)}}50%{{transform:translateY(-3px)}}}}
</style>
<rect width="1280" height="446" rx="26" fill="url(#bg)"/>
<rect width="1280" height="446" rx="26" fill="url(#grid)"/>
<ellipse class="pulse" cx="640" cy="40" rx="440" ry="215" fill="url(#glow)"/>
<ellipse cx="1130" cy="400" rx="330" ry="170" fill="url(#glow2)"/>
{''.join(stars)}
<circle cx="430" cy="138" r="102" fill="url(#logoglow)" class="pulse"/>
<image href="{logo_uri}" x="356" y="64" width="148" height="148" preserveAspectRatio="xMidYMid meet"/>
<circle cx="886" cy="84" r="64" fill="url(#moonglow)" class="pulse"/>
<circle cx="886" cy="84" r="24" fill="url(#moonfill)" mask="url(#mk)"/>
<text x="530" y="176" font-family="{FONT_UI}" font-size="96" font-weight="800" letter-spacing="-2" fill="url(#ttl)">Karjimut</text>
<text x="640" y="256" text-anchor="middle" font-family="{FONT_UI}" font-size="25" fill="#94a3b8">Your AI coding assistant forgets everything the moment a chat ends.</text>
<text x="640" y="298" text-anchor="middle" font-family="{FONT_UI}" font-size="29" font-weight="700" fill="#ffffff">Karjimut gives it a memory — and shrinks your token bill.</text>
{pill_svg}
</svg>
"""
    _write("hero.svg", svg)


def terminal() -> None:
    # Semua baris tampil penuh sejak t=0 agar aman di GitHub Camo, Safari, & screenshot statis.
    rows = [
        (106, "cmd", "pip install karjimut", None),
        (140, "ok", "Successfully installed karjimut-2.1.0", None),
        (188, "cmd", "karjimut setup", None),
        (228, "tool", "Cursor", "connected"),
        (262, "tool", "Claude Code / Desktop", "connected"),
        (296, "tool", "Windsurf", "connected"),
        (330, "tool", "Antigravity IDE", "connected"),
        (364, "tool", "VS Code (Cline / Roo)", "connected"),
        (414, "done", "Karjimut is awake. Just code — your AI remembers.", None),
    ]
    body = []
    tool_idx = 0
    for y, kind, txt, extra in rows:
        if kind == "cmd":
            body.append(
                f'<text x="64" y="{y}" font-family="{FONT_MONO}" font-size="21" font-weight="600" fill="{GREEN}">$</text>'
                f'<text x="92" y="{y}" font-family="{FONT_MONO}" font-size="21" fill="#f1f5f9">{escape(txt)}</text>'
            )
        elif kind == "ok":
            body.append(
                f'<text x="92" y="{y}" font-family="{FONT_MONO}" font-size="18" fill="#64748b">{escape(txt)}</text>'
            )
        elif kind == "tool":
            delay = tool_idx * 0.35
            tool_idx += 1
            body.append(
                f'<g class="chk" style="animation-delay:{delay:.2f}s">'
                f'<text x="92" y="{y}" font-family="{FONT_MONO}" font-size="19" font-weight="700" fill="{GREEN}">✓</text>'
                f'<text x="124" y="{y}" font-family="{FONT_MONO}" font-size="19" fill="#e2e8f0">{escape(txt)}</text>'
                f'<text x="456" y="{y}" font-family="{FONT_MONO}" font-size="18" fill="{GREEN}" fill-opacity="0.82">{escape(extra or "")}</text>'
                f"</g>"
            )
        else:
            body.append(
                f'<rect x="52" y="{y - 30}" width="876" height="44" rx="10" fill="#6798ff" fill-opacity="0.09" stroke="#6798ff" stroke-opacity="0.28"/>'
                f'<text x="72" y="{y}" font-family="{FONT_UI}" font-size="21" font-weight="700" fill="url(#ttl)">{escape(txt)}</text>'
            )
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="980" height="500" viewBox="0 0 980 500" role="img" aria-label="Install Karjimut in two commands">
<title>pip install karjimut, then karjimut setup</title>
<defs>
  <linearGradient id="ttl" x1="0" y1="0" x2="1" y2="0"><stop offset="0" stop-color="#9fc0ff"/><stop offset="0.5" stop-color="#c4adff"/><stop offset="1" stop-color="#6ff3dc"/></linearGradient>
  <linearGradient id="win" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#0f172a"/><stop offset="1" stop-color="#070b16"/></linearGradient>
  <filter id="sh" x="-8%" y="-8%" width="116%" height="122%"><feDropShadow dx="0" dy="16" stdDeviation="18" flood-color="#2b4bff" flood-opacity="0.24"/></filter>
</defs>
<style>
  .chk{{animation:glow 3.5s ease-in-out infinite}}
  @keyframes glow{{0%,100%{{opacity:.88}}40%{{opacity:1}}}}
  .dot{{animation:pulse 2.2s ease-in-out infinite}}
  @keyframes pulse{{0%,100%{{opacity:.6}}50%{{opacity:1}}}}
  .cur{{animation:blink 1.1s steps(1) infinite}}
  @keyframes blink{{50%{{opacity:.15}}}}
</style>
<rect x="20" y="14" width="940" height="462" rx="16" fill="url(#win)" stroke="#1e293b" stroke-width="1.5" filter="url(#sh)"/>
<path d="M20 30a16 16 0 0 1 16-16h908a16 16 0 0 1 16 16v28H20z" fill="#111a2e"/>
<line x1="20" y1="58" x2="960" y2="58" stroke="#1e293b" stroke-width="1"/>
<circle cx="52" cy="36" r="7" fill="#ff5f57"/><circle cx="76" cy="36" r="7" fill="#febc2e"/><circle cx="100" cy="36" r="7" fill="#28c840"/>
<text x="490" y="41" text-anchor="middle" font-family="{FONT_UI}" font-size="14" fill="#94a3b8">~/my-project — 30 seconds to a smarter AI</text>
<rect x="838" y="24" width="102" height="24" rx="12" fill="#0b2a23" stroke="{GREEN}" stroke-opacity="0.5"/>
<circle class="dot" cx="854" cy="36" r="4" fill="{GREEN}"/>
<text x="896" y="40" text-anchor="middle" font-family="{FONT_MONO}" font-size="12" font-weight="600" fill="{GREEN}">v2.1.0</text>
{''.join(body)}
<text x="64" y="456" font-family="{FONT_MONO}" font-size="19" font-weight="600" fill="{GREEN}">$</text>
<rect class="cur" x="90" y="440" width="11" height="20" rx="2" fill="{INDIGO}"/>
</svg>
"""
    _write("terminal.svg", svg)


def savings() -> None:
    rows = [
        ("Understand one core file + everything that depends on it", 12457, 2138),
        ("Read a failing test run (165 tests)", 3110, 318),
        ("Read the last 30 commits of git history", 6597, 153),
    ]
    W, bar_w = 1000, 640
    parts, css = [], []
    y = 150
    for i, (label, before, after) in enumerate(rows):
        pct = round((1 - after / before) * 100)
        aw = max(8, bar_w * after / before)
        d = 0.5 + i * 0.35
        css.append(
            f".g{i}{{animation:barpulse 3.6s ease-in-out {d:.2f}s infinite}}"
        )
        parts.append(
            f'<text x="48" y="{y}" font-family="{FONT_UI}" font-size="19" font-weight="600" fill="#e2e8f0">{escape(label)}</text>'
            f'<text x="48" y="{y + 38}" font-family="{FONT_UI}" font-size="14" fill="#94a3b8">Without</text>'
            f'<rect x="150" y="{y + 22}" width="{bar_w}" height="22" rx="11" fill="{RED}" fill-opacity="0.85"/>'
            f'<text x="{150 + bar_w + 14}" y="{y + 39}" font-family="{FONT_MONO}" font-size="15" fill="{RED}">{before:,} tok</text>'
            f'<text x="48" y="{y + 74}" font-family="{FONT_UI}" font-size="14" font-weight="700" fill="#e2e8f0">With</text>'
            f'<rect class="g{i}" x="150" y="{y + 58}" width="{aw:.0f}" height="22" rx="11" fill="url(#gr)"/>'
            f'<text x="{150 + aw + 14:.0f}" y="{y + 75}" font-family="{FONT_MONO}" font-size="15" font-weight="700" fill="{GREEN}">{after:,} tok</text>'
            f'<g class="pop" style="animation-delay:{d + 0.9:.2f}s"><rect x="{W - 150}" y="{y - 22}" width="102" height="36" rx="18" fill="{GREEN}" fill-opacity="0.15" stroke="{GREEN}" stroke-opacity="0.6"/>'
            f'<text x="{W - 99}" y="{y + 2}" text-anchor="middle" font-family="{FONT_UI}" font-size="18" font-weight="800" fill="{GREEN}">−{pct}%</text></g>'
        )
        y += 118
    H = y + 40
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-label="Measured token savings">
<title>Measured token savings on Karjimut's own repository</title>
<defs>
  <linearGradient id="gr" x1="0" y1="0" x2="1" y2="0"><stop offset="0" stop-color="#22d3ee"/><stop offset="1" stop-color="#34d399"/></linearGradient>
  <linearGradient id="bgc" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#0b1022"/><stop offset="1" stop-color="#101a38"/></linearGradient>
</defs>
<style>
{''.join(css)}
  @keyframes barpulse{{0%,100%{{filter:brightness(1)}}50%{{filter:brightness(1.16)}}}}
  .pop{{animation:popglow 3.6s ease-in-out infinite}}
  @keyframes popglow{{0%,100%{{opacity:.92}}50%{{opacity:1}}}}
</style>
<rect width="{W}" height="{H}" rx="22" fill="url(#bgc)" stroke="#1e293b"/>
<text x="48" y="58" font-family="{FONT_UI}" font-size="28" font-weight="800" fill="#ffffff">Real numbers, not promises</text>
<text x="48" y="88" font-family="{FONT_UI}" font-size="15" fill="#94a3b8">Measured on Karjimut's own codebase. Every affected file and every error line still reaches your AI.</text>
{''.join(parts)}
<text x="48" y="{H - 24}" font-family="{FONT_UI}" font-size="13" fill="#64748b">Tokens counted with the cl100k_base tokenizer · reproducible benchmark ships in the repo (addons/context_shield/benchmark)</text>
</svg>
"""
    _write("savings.svg", svg)


def features() -> None:
    cards = [
        ("Wakes up already briefed", "Your stack, folders and house rules are loaded at the start of every chat. No more “let me explain the project again”.", INDIGO, "spark"),
        ("Context Shield", "Shows your AI a smart map of every file an edit can break, and trims log noise while keeping every real error line.", CYAN, "shield"),
        ("Self-healing memory", "While you take a break, old notes are checked against your live code. Renamed or deleted files can't mislead your AI.", GREEN, "heal"),
        ("Team memory via Git", "Fixes your AI learned are saved inside the repo. A teammate runs git pull and their AI already knows.", VIOLET, "git"),
    ]
    icons = {
        "spark": '<path d="M0-16l4.5 11.5L16 0l-11.5 4.5L0 16l-4.5-11.5L-16 0l11.5-4.5z" fill="{c}"/>',
        "shield": '<path d="M0-17l14 5v9c0 8-6 13-14 17-8-4-14-9-14-17v-9z" fill="none" stroke="{c}" stroke-width="3" stroke-linejoin="round"/><path d="M-6 0l4 4 8-9" fill="none" stroke="{c}" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>',
        "heal": '<circle r="15" fill="none" stroke="{c}" stroke-width="3"/><path d="M-6 0h12M0-6v12" stroke="{c}" stroke-width="3" stroke-linecap="round"/>',
        "git": '<circle cx="-9" cy="-9" r="4" fill="{c}"/><circle cx="-9" cy="10" r="4" fill="{c}"/><circle cx="10" cy="-2" r="4" fill="{c}"/><path d="M-9-5v11M-9 4c0-8 19-4 19-11" fill="none" stroke="{c}" stroke-width="2.5"/>',
    }
    cw, ch, gx, gy, pad = 558, 186, 24, 24, 24
    W = pad * 2 + cw * 2 + gx
    H = pad * 2 + ch * 2 + gy
    out = []
    for i, (title, desc, col, ic) in enumerate(cards):
        x = pad + (i % 2) * (cw + gx)
        y = pad + (i // 2) * (ch + gy)
        words, lines, cur = desc.split(), [], ""
        for w in words:
            if len(cur) + len(w) + 1 > 52:
                lines.append(cur)
                cur = w
            else:
                cur = f"{cur} {w}".strip()
        lines.append(cur)
        txt = "".join(
            f'<text x="{x + 96}" y="{y + 100 + j * 24}" font-family="{FONT_UI}" font-size="16" fill="#aab6cc">{escape(l)}</text>'
            for j, l in enumerate(lines)
        )
        out.append(
            f'<g class="card" style="animation-delay:{i * 0.12:.2f}s">'
            f'<clipPath id="cp{i}"><rect x="{x}" y="{y}" width="{cw}" height="{ch}" rx="20"/></clipPath>'
            f'<rect x="{x}" y="{y}" width="{cw}" height="{ch}" rx="20" fill="url(#cg)" stroke="{col}" stroke-opacity="0.45"/>'
            f'<rect x="{x}" y="{y}" width="7" height="{ch}" fill="{col}" clip-path="url(#cp{i})"/>'
            f'<circle cx="{x + 56}" cy="{y + 62}" r="28" fill="{col}" fill-opacity="0.14"/>'
            f'<g transform="translate({x + 56} {y + 62})">{icons[ic].format(c=col)}</g>'
            f'<text x="{x + 96}" y="{y + 66}" font-family="{FONT_UI}" font-size="23" font-weight="800" fill="#ffffff">{escape(title)}</text>'
            f"{txt}</g>"
        )
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-label="Karjimut features">
<title>What Karjimut does for you automatically</title>
<defs><linearGradient id="cg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#0d1428"/><stop offset="1" stop-color="#121c3d"/></linearGradient></defs>
<style>.card{{animation:soft 5s ease-in-out infinite}}@keyframes soft{{0%,100%{{opacity:.96}}50%{{opacity:1}}}}</style>
<rect width="{W}" height="{H}" rx="24" fill="#070b18"/>
{''.join(out)}
</svg>
"""
    _write("features.svg", svg)


def flow() -> None:
    steps = [
        ("1", "Open a chat", "AI is briefed on\nyour project", INDIGO),
        ("2", "Edit code", "Smart map of every\nfile it can break", CYAN),
        ("3", "Hit an error", "Proven fix + warning\nabout past dead ends", GREEN),
        ("4", "Take a break", "Notes tidied and\nchecked vs. live code", VIOLET),
        ("5", "git pull", "Your team's AI\nlearns it too", "#fbbf24"),
    ]
    W, H, n = 1240, 230, 5
    cw = 200
    gap = (W - 80 - cw * n) / (n - 1)
    out = []
    for i, (num, title, desc, col) in enumerate(steps):
        x = 40 + i * (cw + gap)
        l1, l2 = desc.split("\n")
        out.append(
            f'<g class="s" style="animation-delay:{i * 0.18:.2f}s">'
            f'<rect x="{x}" y="34" width="{cw}" height="170" rx="18" fill="#0d1428" stroke="{col}" stroke-opacity="0.5"/>'
            f'<circle cx="{x + 34}" cy="74" r="18" fill="{col}"/>'
            f'<text x="{x + 34}" y="81" text-anchor="middle" font-family="{FONT_UI}" font-size="20" font-weight="800" fill="#07101f">{num}</text>'
            f'<text x="{x + 64}" y="81" font-family="{FONT_UI}" font-size="20" font-weight="800" fill="#fff">{escape(title)}</text>'
            f'<text x="{x + 22}" y="132" font-family="{FONT_UI}" font-size="16" fill="#aab6cc">{escape(l1)}</text>'
            f'<text x="{x + 22}" y="156" font-family="{FONT_UI}" font-size="16" fill="#aab6cc">{escape(l2)}</text></g>'
        )
        if i < n - 1:
            ax = x + cw + 6
            out.append(
                f'<path d="M{ax} 119h{gap - 12:.0f}" stroke="#475569" stroke-width="2.5" stroke-dasharray="4 5" class="dash"/>'
                f'<path d="M{ax + gap - 18:.0f} 112l9 7-9 7" fill="none" stroke="#64748b" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>'
            )
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-label="How Karjimut works day to day">
<title>How Karjimut fits into your day</title>
<style>.s{{opacity:1}}
.dash{{animation:mv 1.2s linear infinite}}@keyframes mv{{to{{stroke-dashoffset:-18}}}}</style>
<rect width="{W}" height="{H}" rx="22" fill="#070b18"/>
{''.join(out)}
</svg>
"""
    _write("flow.svg", svg)


if __name__ == "__main__":
    hero()
    terminal()
    savings()
    features()
    flow()
