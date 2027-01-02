"""Layout checks shared by hands-on runs and browser regression tests."""
from __future__ import annotations

import functools
import shutil
import subprocess


PROBE_JS = r"""() => {
  const visible = el => {
    if (!el || !el.isConnected) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    for (let p = el; p && p.nodeType === 1; p = p.parentElement) {
      const s = getComputedStyle(p);
      if (p.hidden || s.display === 'none' || s.visibility === 'hidden' || Number(s.opacity) === 0) return false;
    }
    return true;
  };
  const label = el => ((el.getAttribute('aria-label') || el.textContent || el.title || el.id || el.tagName).trim().replace(/\s+/g, ' ').slice(0, 50));
  const name = el => el.id ? '#' + el.id : el.tagName.toLowerCase() + (typeof el.className === 'string' && el.className.trim() ? '.' + el.className.trim().split(/\s+/).slice(0, 2).join('.') : '');

  const buttonSel = 'button, a[href], [role="button"], [role="menuitem"], [role="tab"]';
  const rowSel = [
    'header', '[role="toolbar"]', '.topbar', '.topbar-actions', '.st-topbar', '.st-nle-toolbar',
    '.st-nle-transport', '.st-proj-list-head', '.ql-top-right', '.ql-top-left',
    '[class*="toolbar"]', '[class*="action-bar"]', '[class$="-head"]'
  ].join(',');
  const rows = [];
  const wrappedRows = [];
  for (const bar of document.querySelectorAll(rowSel)) {
    if (!visible(bar)) continue;
    // Menus may arrange their own items; check the bars themselves.
    if (bar.matches('[role="menu"], .st-toolbar-more-menu, .st-more-menu')) continue;
    const buttons = Array.from(bar.querySelectorAll(buttonSel)).filter(b => {
      if (!visible(b)) return false;
      const menu = b.closest('[role="menu"], .st-projects-panel, [role="dialog"], .st-float-popover');
      if (menu && menu !== bar && bar.contains(menu)) return false;
      return true;
    });
    // Ignore nested descendants of another button.
    const top = buttons.filter(b => !buttons.some(o => o !== b && o.contains(b)));
    const groups = [];
    for (const b of top) {
      const r = b.getBoundingClientRect();
      const c = r.top + r.height / 2;
      let g = groups.find(g => Math.abs(g.center - c) < Math.max(8, Math.min(g.height, r.height) * 0.5));
      if (!g) { g = {center: c, height: r.height, items: []}; groups.push(g); }
      g.items.push(label(b));
    }
    if (top.length) {
      const item = {bar: name(bar), rows: groups.length, buttons: top.length};
      rows.push(item);
      if (groups.length > 1) wrappedRows.push({...item, lines: groups.map(g => g.items)});
    }
  }

  // A toolbar button whose own label breaks into several lines is also a wrapped row.
  const wrappedLabels = [];
  for (const bar of document.querySelectorAll('.st-topbar, .st-nle-toolbar, .st-nle-transport, .topbar')) {
    if (!visible(bar)) continue;
    for (const b of bar.querySelectorAll('button')) {
      if (!visible(b)) continue;
      const walker = document.createTreeWalker(b, NodeFilter.SHOW_TEXT);
      let n;
      while ((n = walker.nextNode())) {
        if (!(n.textContent || '').trim()) continue;
        const range = document.createRange();
        range.selectNodeContents(n);
        const rects = Array.from(range.getClientRects()).filter(r => r.width > 1 && r.height > 1);
        if (new Set(rects.map(r => Math.round(r.top / 6))).size > 1 && rects[rects.length - 1].top - rects[0].top > 8) {
          wrappedLabels.push(label(b));
          break;
        }
      }
    }
  }

  const canvas = document.createElement('canvas');
  canvas.width = 64;
  canvas.height = 64;
  const g = canvas.getContext('2d', {willReadFrequently: true});
  const draw = (ch, font) => {
    g.clearRect(0, 0, 64, 64);
    g.font = font;
    g.fillStyle = '#000';
    g.textBaseline = 'top';
    g.fillText(ch, 8, 8);
    const data = g.getImageData(0, 0, 64, 64).data;
    let h = 2166136261;
    let ink = 0;
    for (let i = 3; i < data.length; i += 4) {
      const v = data[i] > 32 ? 1 : 0;
      ink += v;
      h = Math.imul(h ^ v, 16777619);
    }
    return {hash: h >>> 0, ink, width: g.measureText(ch).width};
  };
  const cache = new Map();
  const segmenter = new Intl.Segmenter(undefined, {granularity: 'grapheme'});
  const missingChars = (text, font) => {
    const missing = [];
    for (const part of segmenter.segment(text)) {
      const ch = part.segment;
      if (/^[\s\u200B-\u200F\uFE0E\uFE0F]+$/u.test(ch)) continue;
      const key = font + '\u0000' + ch;
      if (!cache.has(key)) {
        let miss = false;
        // ASCII is present in every configured font.
        if (!/^[\x20-\x7e]$/.test(ch)) {
          if (ch.includes('\uFFFD')) miss = true;
          else {
            const actual = draw(ch, font);
            const tofu = ['\u0378', '\u{10FFFD}', '\u{F0000}'].map(x => draw(x, font));
            miss = actual.ink === 0 || tofu.some(t => t.hash === actual.hash && t.ink === actual.ink && Math.abs(t.width - actual.width) < 0.1);
          }
        }
        cache.set(key, miss);
      }
      if (cache.get(key)) missing.push(ch);
    }
    return missing;
  };

  const missingGlyphs = [];
  // Check every button in Studio and every rendered button, including tools scrolled off-screen.
  // Disabled buttons still render their icons and must not show missing glyphs.
  const buttons = Array.from(document.querySelectorAll(buttonSel)).filter(visible);
  const glyphChecked = [];
  for (const b of buttons) {
    const checked = [];
    const walker = document.createTreeWalker(b, NodeFilter.SHOW_TEXT);
    let n;
    const missing = new Set();
    while ((n = walker.nextNode())) {
      const parent = n.parentElement;
      if (!parent || !visible(parent)) continue;
      const s = getComputedStyle(parent);
      const font = s.fontStyle + ' ' + s.fontWeight + ' ' + s.fontSize + ' ' + s.fontFamily;
      checked.push(...Array.from(n.textContent || ''));
      for (const ch of missingChars(n.textContent || '', font)) missing.add(ch);
    }
    for (const pseudo of ['::before', '::after']) {
      const s = getComputedStyle(b, pseudo);
      const c = s.content;
      if (c && c !== 'none' && c !== 'normal' && /^["'].*["']$/.test(c)) {
        const font = s.fontStyle + ' ' + s.fontWeight + ' ' + s.fontSize + ' ' + s.fontFamily;
        checked.push(...Array.from(c.slice(1, -1)));
      for (const ch of missingChars(c.slice(1, -1), font)) missing.add(ch);
      }
    }
    for (const use of b.querySelectorAll('svg use')) {
      const href = use.getAttribute('href') || use.getAttribute('xlink:href') || '';
      if (href.startsWith('#') && !document.getElementById(href.slice(1))) missing.add('svg:' + href);
    }
    for (const ch of checked) {
      if (ch.codePointAt(0) > 127 && !/^[\s\u200B-\u200F\uFE0E\uFE0F]$/u.test(ch)) {
        glyphChecked.push({button: label(b), ch});
      }
    }
    if (missing.size) {
      missingGlyphs.push({
        button: label(b),
        id: b.id || '',
        glyphs: [...missing],
        codes: [...missing].map(ch => 'U+' + ch.codePointAt(0).toString(16).toUpperCase().padStart(4, '0')),
      });
    }
  }

  const small = [];
  for (const el of document.querySelectorAll('button, .card-badge, label, span, p, h1, h2, h3, input')) {
    if (!visible(el)) continue;
    const ownText = Array.from(el.childNodes).some(n => n.nodeType === 3 && (n.textContent || '').trim());
    if (!ownText && el.tagName !== 'INPUT') continue;
    const fs = parseFloat(getComputedStyle(el).fontSize);
    if (fs && fs < 12) small.push((el.textContent || el.getAttribute('aria-label') || '').trim().slice(0, 24) + '@' + fs);
  }

  const phone = window.innerWidth <= 768;
  const smallTargets = [];
  const clipped = [];
  let studio = null;
  const topbar = document.querySelector('.st-topbar');
  if (topbar && visible(topbar)) {
    const stage = document.querySelector('.st-nle-stage');
    const toolbar = document.querySelector('.st-nle-toolbar');
    const nav = Array.from(document.querySelectorAll('.mobile-nav, #mobileNav')).find(visible);
    const navTop = phone && nav ? nav.getBoundingClientRect().top : window.innerHeight;
    const tr = topbar.getBoundingClientRect();
    const title = topbar.querySelector('.st-title-input');
    studio = {
      headerHeight: Math.round(tr.height),
      headerTop: Math.round(tr.top),
      previewHeight: stage ? Math.round(stage.getBoundingClientRect().height) : 0,
      toolbarHeight: toolbar ? Math.round(toolbar.getBoundingClientRect().height) : 0,
      titleWidth: title ? Math.round(title.getBoundingClientRect().width) : 0,
    };
    for (const area of [topbar, toolbar].filter(Boolean)) {
      for (const b of area.querySelectorAll('button')) {
        if (!visible(b)) continue;
        const r = b.getBoundingClientRect();
        if (phone && (r.width < 43.5 || r.height < 43.5)) smallTargets.push(label(b) + ' ' + Math.round(r.width) + 'x' + Math.round(r.height));
        const scrollsX = area.scrollWidth > area.clientWidth + 1 && ['auto', 'scroll'].includes(getComputedStyle(area).overflowX);
        if (r.top < -1 || r.bottom > navTop + 1 || (!scrollsX && (r.left < -1 || r.right > window.innerWidth + 1))) {
          clipped.push(label(b));
        }
      }
    }
  }

  return {
    horizOverflow: document.documentElement.scrollWidth > window.innerWidth + 1,
    fontsStatus: document.fonts.status,
    buttonsChecked: buttons.length,
    glyphChecked,
    fontFamily: getComputedStyle(document.body).fontFamily,
    rows,
    wrappedRows,
    wrappedLabels: [...new Set(wrappedLabels)],
    missingGlyphs,
    small: [...new Set(small)],
    smallTargets,
    clipped,
    studio,
  };
}"""


def _ranges(charset: str):
    for part in charset.split():
        bounds = part.split("-")
        start = int(bounds[0], 16)
        end = int(bounds[-1], 16)
        yield start, end


@functools.lru_cache(maxsize=1)
def _font_coverage():
    if not shutil.which("fc-list"):
        raise RuntimeError("fc-list is required to verify real font coverage")
    out = subprocess.check_output(["fc-list", "--format", "%{family}|%{charset}\n"], text=True)
    ranges = []
    families = set()
    for line in out.splitlines():
        if "|" not in line:
            continue
        family, charset = line.split("|", 1)
        # Last-resort fonts deliberately draw placeholder boxes for every character.
        if "lastresort" in family.lower().replace(" ", ""):
            continue
        families.update(f.strip() for f in family.split(",") if f.strip())
        ranges.extend(_ranges(charset))
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged, families


@functools.lru_cache(maxsize=4096)
def font_has_glyph(ch: str) -> bool:
    from bisect import bisect_right
    return _covered(ord(ch))


@functools.lru_cache(maxsize=1)
def _starts():
    return [r[0] for r in _font_coverage()[0]]


def _covered(code: int) -> bool:
    from bisect import bisect_right
    ranges = _font_coverage()[0]
    i = bisect_right(_starts(), code) - 1
    return i >= 0 and ranges[i][0] <= code <= ranges[i][1]


def _platform_fonts(page) -> list[dict]:
    # Ask Chromium which actual fonts rendered the Studio header.
    session = page.context.new_cdp_session(page)
    try:
        session.send("DOM.enable")
        session.send("CSS.enable")
        doc = session.send("DOM.getDocument", {"depth": 0, "pierce": True})
        root = doc["root"]["nodeId"]
        fonts = []
        for selector in (".st-topbar #stBackToProjectsBtn", ".st-nle-toolbar #stSplitBtn", ".topbar"):
            node = session.send("DOM.querySelector", {"nodeId": root, "selector": selector}).get("nodeId")
            if node:
                for item in session.send("CSS.getPlatformFontsForNode", {"nodeId": node}).get("fonts", []):
                    entry = {"family": item.get("familyName"), "custom": item.get("isCustomFont", False)}
                    if entry not in fonts:
                        fonts.append(entry)
        return fonts
    finally:
        session.detach()


def layout_probe(page) -> dict:
    page.evaluate('''async () => {
      if (document.fonts) {
        await document.fonts.load('14px ' + getComputedStyle(document.body).fontFamily, '한글 Aa');
        await document.fonts.ready;
      }
      return true;
    }''')
    probe = page.evaluate(PROBE_JS)
    # Cross-check canvas rendering against installed font coverage, which also catches
    # placeholder boxes that differ per character.
    import unicodedata
    missing = {}
    for item in probe.pop("glyphChecked", []):
        ch = item["ch"]
        category = unicodedata.category(ch)
        if category in ("Cf", "Cc", "Mn", "Me", "Zs"):
            continue
        if not font_has_glyph(ch):
            key = (item["button"], ch)
            missing[key] = item
    for (button, ch), _ in missing.items():
        code = f"U+{ord(ch):04X}"
        exists = any(m["button"] == button and code in m["codes"] for m in probe["missingGlyphs"])
        if not exists:
            probe["missingGlyphs"].append({"button": button, "id": "", "glyphs": [ch], "codes": [code]})
    probe["platformFonts"] = _platform_fonts(page)
    return probe


def layout_errors(name: str, probe: dict, *, phone: bool = False) -> list[str]:
    errors = []
    if probe.get("error"):
        return [f"{name}: {probe['error']}"]
    if probe.get("horizOverflow"):
        errors.append(f"{name}: horizontal overflow")
    if probe.get("fontsStatus") != "loaded":
        errors.append(f"{name}: fonts are {probe.get('fontsStatus')}")
    if not font_has_glyph("한"):
        errors.append(f"{name}: no installed font covers Korean text")
    if probe.get("studio") and not probe.get("platformFonts"):
        errors.append(f"{name}: browser reported no rendered fonts for Studio")
    for row in probe.get("wrappedRows", []):
        errors.append(f"{name}: {row['bar']} wraps to {row['rows']} rows: {row['lines']}")
    if probe.get("wrappedLabels"):
        errors.append(f"{name}: wrapped button labels: {probe['wrappedLabels']}")
    for item in probe.get("missingGlyphs", []):
        errors.append(f"{name}: missing glyph {item['codes']} in button {item['button']!r}")
    if probe.get("clipped"):
        errors.append(f"{name}: clipped Studio buttons: {probe['clipped']}")
    if phone:
        if probe.get("small"):
            errors.append(f"{name}: text under 12px: {probe['small'][:8]}")
        if probe.get("smallTargets"):
            errors.append(f"{name}: Studio touch targets under 44px: {probe['smallTargets']}")
    studio = probe.get("studio")
    if phone and studio and studio["previewHeight"] < 220:
        errors.append(f"{name}: phone Studio preview is only {studio['previewHeight']}px")
    return errors
