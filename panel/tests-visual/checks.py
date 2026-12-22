"""Pengukuran di halaman: overflow horizontal, pasangan kontras token, dan axe-core.

Semua fungsi mengembalikan struktur polos (dict/list) agar mudah ditulis ke JSON.
"""
import json
import os

import settings

# ----------------------------------------------------------------------------
# JS: deteksi overflow horizontal + "offender" (elemen yang melewati viewport)
# ----------------------------------------------------------------------------
JS_OVERFLOW = r"""
() => {
  const doc = document.documentElement;
  const vw = doc.clientWidth;
  const out = {
    scrollWidth: doc.scrollWidth,
    clientWidth: doc.clientWidth,
    bodyScrollWidth: document.body ? document.body.scrollWidth : doc.scrollWidth,
    offenders: [],
  };
  const seen = new Set();
  const all = document.querySelectorAll('*');
  for (const el of all) {
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) === 0) continue;
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    // elemen yang menonjol ke kanan / kiri viewport (toleransi 1px)
    const overflowRight = r.right - vw;
    const overflowLeft = -r.left;
    const bad = Math.max(overflowRight, overflowLeft);
    if (bad > 1) {
      // ikuti ke atas: bila induk sudah overflow, catat leluhur teratas saja
      const key = el.tagName + '|' + (el.id || '') + '|' + (el.className || '') + '|' + Math.round(r.left) + ',' + Math.round(r.width);
      if (seen.has(key)) continue;
      seen.add(key);
      out.offenders.push({
        tag: el.tagName.toLowerCase(),
        id: el.id || '',
        cls: (typeof el.className === 'string' ? el.className : '').slice(0, 80),
        right: Math.round(r.right),
        left: Math.round(r.left),
        width: Math.round(r.width),
        overflow_px: Math.round(bad),
        text: (el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 60),
        scrollable_self: (el.scrollWidth > el.clientWidth + 1),
      });
    }
  }
  out.offenders.sort((a, b) => b.overflow_px - a.overflow_px);
  out.offenders = out.offenders.slice(0, 25);
  return out;
}
"""

# ----------------------------------------------------------------------------
# JS: baca token warna terkomputasi (sudah ikut skema gelap/terang aktif)
# ----------------------------------------------------------------------------
JS_TOKENS = r"""
() => {
  const cs = getComputedStyle(document.documentElement);
  const pick = (name) => (cs.getPropertyValue(name) || '').trim();
  return {
    scheme_dark: (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches),
    bg: pick('--bg'), card: pick('--card'), card2: pick('--card-2'),
    fg: pick('--fg'), muted_fg: pick('--muted-fg'),
    accent: pick('--accent'), on_accent: pick('--on-accent'),
    danger: pick('--danger'), border: pick('--border'),
  };
}
"""

JS_BODY_BG = r"""
() => {
  const b = getComputedStyle(document.body);
  return { body_color: b.color, body_bg: b.backgroundColor };
}
"""


def measure_overflow(page):
    return page.evaluate(JS_OVERFLOW)


def read_tokens(page):
    tok = page.evaluate(JS_TOKENS)
    body = page.evaluate(JS_BODY_BG)
    tok.update(body)
    return tok


def axe_run(page, timeout_ms=45000):
    """Suntik axe-core lalu jalankan. Kembalikan daftar violation ringkas."""
    if not os.path.exists(settings.AXE_PATH):
        return {"ok": False, "error": "axe.min.js tidak ditemukan di " + settings.AXE_PATH, "violations": []}
    try:
        page.add_script_tag(path=settings.AXE_PATH)
        res = page.evaluate(
            """async (ms) => {
              return await window.axe.run(document, {
                resultTypes: ['violations'],
                runOnly: { type: 'tag', values: ['wcag2a','wcag2aa','wcag21a','wcag21aa','best-practice'] },
                // batasi waktu agar tidak menggantung di halaman panjang
                elementRef: false,
              });
            }""",
            timeout_ms,
        )
    except Exception as e:
        return {"ok": False, "error": str(e)[:200], "violations": []}

    ringkas = []
    for v in res.get("violations", []):
        nodes = v.get("nodes", [])
        contoh = []
        for n in nodes[:3]:
            contoh.append({
                "target": n.get("target"),
                "html": (n.get("html") or "")[:140],
                "failureSummary": (n.get("failureSummary") or "")[:220],
            })
        ringkas.append({
            "id": v.get("id"),
            "impact": v.get("impact"),
            "help": v.get("help"),
            "description": v.get("description"),
            "tags": v.get("tags"),
            "count": len(nodes),
            "examples": contoh,
        })
    # urutkan per dampak
    urutan = {"critical": 0, "serious": 1, "moderate": 2, "minor": 3, None: 4}
    ringkas.sort(key=lambda x: urutan.get(x.get("impact"), 4))
    return {"ok": True, "violations": ringkas}


# ----------------------------------------------------------------------------
# Kontras WCAG
# ----------------------------------------------------------------------------
def _parse_color(s):
    """'#RRGGBB' | 'rgb(r, g, b)' -> (r,g,b) 0..255, atau None."""
    if not s:
        return None
    s = s.strip()
    if s.startswith("#"):
        h = s[1:]
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        if len(h) >= 6:
            try:
                return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
            except ValueError:
                return None
        return None
    if s.lower().startswith("rgb"):
        nums = s[s.find("(") + 1:s.find(")")].split(",")
        try:
            return tuple(int(float(n.strip())) for n in nums[:3])
        except ValueError:
            return None
    return None


def _lum(rgb):
    def ch(c):
        c = c / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = rgb
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def contrast_ratio(fg, bg):
    a = _parse_color(fg)
    b = _parse_color(bg)
    if not a or not b:
        return None
    la, lb = _lum(a), _lum(b)
    hi, lo = max(la, lb), min(la, lb)
    return round((hi + 0.05) / (lo + 0.05), 2)


# Pasangan token yang wajib diuji + ambangnya (WCAG AA).
#  - 4.5 untuk teks normal, 3.0 untuk teks besar / elemen non-teks (border fokus, aksen).
CONTRAST_PAIRS = [
    ("teks utama / latar", "fg", "bg", 4.5),
    ("teks utama / kartu", "fg", "card", 4.5),
    ("teks redup / latar", "muted_fg", "bg", 3.0),
    ("teks redup / kartu", "muted_fg", "card", 3.0),
    ("aksen / latar", "accent", "bg", 3.0),
    ("teks di atas aksen", "on_accent", "accent", 4.5),
    ("bahaya / latar", "danger", "bg", 3.0),
]


def evaluate_contrast(tokens):
    hasil = []
    for label, fg_key, bg_key, ambang in CONTRAST_PAIRS:
        fg = tokens.get(fg_key)
        bg = tokens.get(bg_key)
        rasio = contrast_ratio(fg, bg)
        lulus = (rasio is not None and rasio >= ambang)
        hasil.append({
            "label": label,
            "fg_token": fg_key, "bg_token": bg_key,
            "fg": fg, "bg": bg,
            "rasio": rasio, "ambang": ambang, "lulus": lulus,
        })
    return hasil
