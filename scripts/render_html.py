#!/usr/bin/env python3
"""Compile a Markdown illustrated report and local images into a single-file editorial HTML document.

Zero external dependencies (Python 3.9+ stdlib only).
Maps standard Markdown report blocks deterministically to semantic HTML components.
"""

from __future__ import annotations

import argparse
import base64
import html
import mimetypes
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple


YOUTUBE_TS_RE = re.compile(r"^https?://(?:youtu\.be/|www\.youtube\.com/watch\?).*[?&]t=\d+", re.IGNORECASE)
HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
HR_RE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
UL_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
OL_RE = re.compile(r"^(\s*)(\d+)\.\s+(.*)$")
IMG_LINE_RE = re.compile(r"^!\[([^\]]*)\]\(([^)]+)\)\s*$")
ITALIC_LINE_RE = re.compile(r"^\*(?!\*)(.+?)(?<!\*)\*\s*$")
CALLOUT_RE = re.compile(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$", re.IGNORECASE)
FENCE_RE = re.compile(r"^```(\w*)\s*$")
TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")
SUMMARY_HEADING_RE = re.compile(r"(?:TL;DR|Summary)", re.IGNORECASE)

CALLOUT_LABELS = {
    "NOTE": "Note",
    "TIP": "Tip",
    "IMPORTANT": "Key Point",
    "WARNING": "Warning",
    "CAUTION": "Caution",
}


def detect_html_lang(text: str) -> str:
    """Detect primary document language tag for <html lang=...>."""
    if re.search(r"[\u3040-\u30ff]", text):
        return "ja"
    if re.search(r"[\uac00-\ud7af]", text):
        return "ko"
    cjk_count = len(re.findall(r"[\u4e00-\u9fff]", text))
    latin_count = len(re.findall(r"[A-Za-z]", text))
    if cjk_count >= 20 and cjk_count * 3 >= latin_count:
        return "zh-CN"
    return "en"


def slugify_id(used: Dict[str, int]) -> str:
    idx = used.get("_seq", 0) + 1
    used["_seq"] = idx
    return f"sec-{idx}"


def embed_image_src(src: str, base_dir: Path) -> Tuple[str, Optional[str]]:
    """Resolve local relative image paths into Base64 data URIs for single-file portability."""
    if src.startswith(("http://", "https://", "data:")):
        return src, None
    img_path = (base_dir / src).resolve()
    if not img_path.is_file():
        return src, None
    mime, _ = mimetypes.guess_type(str(img_path))
    if not mime:
        mime = "image/jpeg"
    b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}", mime


def render_inline_formatting_only(text: str) -> str:
    escaped = html.escape(text)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"<em>\1</em>", escaped)
    return escaped


def render_inline(text: str) -> str:
    """Render inline Markdown (code spans, links, bold, italic) safely with HTML escaping."""
    tokens: List[str] = []

    def _stash(fragment: str) -> str:
        idx = len(tokens)
        tokens.append(fragment)
        return f"\x00TOK{idx}\x00"

    def _code_repl(m: re.Match) -> str:
        return _stash(f"<code>{html.escape(m.group(1))}</code>")

    out = re.sub(r"`([^`]+)`", _code_repl, text)

    def _link_repl(m: re.Match) -> str:
        label_raw = m.group(1)
        url_raw = m.group(2).strip()
        label_html = render_inline_formatting_only(label_raw)
        url_esc = html.escape(url_raw, quote=True)
        is_ts = bool(YOUTUBE_TS_RE.match(url_raw)) or label_raw.strip().startswith("\u25b6")
        cls = ' class="ts-link"' if is_ts else ""
        return _stash(
            f'<a href="{url_esc}"{cls} target="_blank" rel="noopener noreferrer">{label_html}</a>'
        )

    out = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", _link_repl, out)
    out = render_inline_formatting_only(out)

    for idx, frag in enumerate(tokens):
        out = out.replace(f"\x00TOK{idx}\x00", frag)
    return out


def split_table_row(line: str) -> List[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    cells: List[str] = []
    buf: List[str] = []
    in_code = False
    for ch in stripped:
        if ch == "`":
            in_code = not in_code
            buf.append(ch)
        elif ch == "|" and not in_code:
            cells.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    cells.append("".join(buf).strip())
    return cells


def render_list(lines: List[str], start_idx: int) -> Tuple[str, int]:
    """Parse nested bullet or numbered lists into semantic <ul>/<ol> HTML."""
    n = len(lines)
    m_ul = UL_RE.match(lines[start_idx])
    m_ol = OL_RE.match(lines[start_idx])
    assert m_ul or m_ol
    is_ordered = m_ol is not None
    base_indent = len((m_ol or m_ul).group(1))
    tag = "ol" if is_ordered else "ul"

    items: List[str] = []
    i = start_idx

    while i < n:
        line = lines[i]
        if not line.strip():
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            if j < n:
                nm = (OL_RE if is_ordered else UL_RE).match(lines[j])
                if nm and len(nm.group(1)) == base_indent:
                    i = j
                    continue
            break

        cur_ul = UL_RE.match(line)
        cur_ol = OL_RE.match(line)
        cur = cur_ol if is_ordered else cur_ul
        other = cur_ul if is_ordered else cur_ol

        if cur and len(cur.group(1)) == base_indent:
            content = cur.group(3) if is_ordered else cur.group(2)
            item_parts = [render_inline(content.strip())]
            i += 1
            while i < n:
                nxt = lines[i]
                if not nxt.strip():
                    break
                sub_ul = UL_RE.match(nxt)
                sub_ol = OL_RE.match(nxt)
                if (sub_ul and len(sub_ul.group(1)) > base_indent) or (
                    sub_ol and len(sub_ol.group(1)) > base_indent
                ):
                    sub_html, i = render_list(lines, i)
                    item_parts.append(sub_html)
                    continue
                if nxt.startswith(" " * (base_indent + 2)) and not (
                    UL_RE.match(nxt) or OL_RE.match(nxt)
                ):
                    item_parts.append("<br>" + render_inline(nxt.strip()))
                    i += 1
                    continue
                break
            items.append(f"<li>{''.join(item_parts)}</li>")
        elif (cur or other) and len((cur or other).group(1)) > base_indent:
            sub_html, i = render_list(lines, i)
            if items:
                items[-1] = items[-1][:-5] + sub_html + "</li>"
        else:
            break

    return f"<{tag}>\n" + "\n".join(items) + f"\n</{tag}>", i


def render_table(lines: List[str], start_idx: int, table_num: int) -> Tuple[str, int]:
    """Parse a Markdown pipe table into an accessible, responsive HTML table."""
    headers = split_table_row(lines[start_idx])
    i = start_idx + 2
    rows: List[List[str]] = []
    while i < len(lines):
        line = lines[i].strip()
        if not line or "|" not in line:
            break
        rows.append(split_table_row(lines[i]))
        i += 1

    plain_headers = [re.sub(r"[`*_\[\]]", "", h).strip() for h in headers]
    thead_cells = "".join(f'<th scope="col">{render_inline(h)}</th>' for h in headers)
    tbody_rows: List[str] = []
    for row in rows:
        padded = row + [""] * max(0, len(headers) - len(row))
        cells_html = []
        for idx, cell in enumerate(padded[: len(headers)]):
            lbl = html.escape(plain_headers[idx], quote=True)
            if idx == 0:
                cells_html.append(f'<th scope="row" data-label="{lbl}">{render_inline(cell)}</th>')
            else:
                cells_html.append(f'<td data-label="{lbl}">{render_inline(cell)}</td>')
        tbody_rows.append("<tr>" + "".join(cells_html) + "</tr>")

    aria = f"Table {table_num}"
    table_html = (
        f'<div class="table-wrapper" tabindex="0" role="region" aria-label="{aria}">\n'
        f"  <table>\n"
        f"    <thead><tr>{thead_cells}</tr></thead>\n"
        f"    <tbody>\n      " + "\n      ".join(tbody_rows) + "\n    </tbody>\n"
        f"  </table>\n"
        f"</div>"
    )
    return table_html, i


def parse_markdown_to_components(md_text: str, base_dir: Path) -> Dict[str, object]:
    """Deterministically map Markdown report blocks into structured document components."""
    lines = md_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    n = len(lines)
    i = 0

    doc_title = "YouTube Illustrated Report"
    meta_lines: List[str] = []
    toc: List[Dict[str, object]] = []
    body_blocks: List[str] = []
    used_ids: Dict[str, int] = {}
    table_count = 0
    image_count = 0
    seen_first_h2 = False

    while i < n and not lines[i].strip():
        i += 1

    # Component 1: Document Title (# ...)
    if i < n:
        hm = HEADING_RE.match(lines[i])
        if hm and len(hm.group(1)) == 1:
            doc_title = hm.group(2).strip()
            i += 1
            while i < n and not lines[i].strip():
                i += 1

    # Component 2: Metadata blockquote immediately following title (> **Key**: Value)
    if i < n and lines[i].lstrip().startswith(">"):
        peek_meta: List[str] = []
        j = i
        while j < n and lines[j].lstrip().startswith(">"):
            raw = lines[j].lstrip()[1:].strip()
            if raw:
                peek_meta.append(raw)
            j += 1
        if peek_meta and not CALLOUT_RE.match(peek_meta[0]):
            meta_lines = peek_meta
            i = j
            while i < n and (not lines[i].strip() or HR_RE.match(lines[i])):
                i += 1

    open_section = False

    def _close_section() -> None:
        nonlocal open_section
        if open_section:
            body_blocks.append("</section>")
            open_section = False

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        if HR_RE.match(line):
            _close_section()
            body_blocks.append("<hr>")
            i += 1
            continue

        hm = HEADING_RE.match(line)
        if hm:
            level = len(hm.group(1))
            text = hm.group(2).strip()
            hid = slugify_id(used_ids)
            if level == 2:
                _close_section()
                is_tldr = bool(SUMMARY_HEADING_RE.search(text)) and not seen_first_h2
                seen_first_h2 = True
                sec_cls = ' class="doc-section doc-summary"' if is_tldr else ' class="doc-section"'
                body_blocks.append(f"<section{sec_cls}>")
                open_section = True
                toc.append({"level": 2, "id": hid, "text": re.sub(r"[`*_]", "", text)})
            elif level == 3:
                toc.append({"level": 3, "id": hid, "text": re.sub(r"[`*_]", "", text)})
            body_blocks.append(f'<h{level} id="{hid}">{render_inline(text)}</h{level}>')
            i += 1
            continue

        fm = FENCE_RE.match(stripped)
        if fm:
            lang = fm.group(1)
            code_lines: List[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            cls_attr = f' class="language-{html.escape(lang, quote=True)}"' if lang else ""
            body_blocks.append(
                f"<pre><code{cls_attr}>{html.escape(chr(10).join(code_lines))}</code></pre>"
            )
            continue

        if line.lstrip().startswith(">"):
            q_lines: List[str] = []
            while i < n and lines[i].lstrip().startswith(">"):
                q_lines.append(lines[i].lstrip()[1:].strip())
                i += 1
            cm = CALLOUT_RE.match(q_lines[0]) if q_lines else None
            if cm:
                kind = cm.group(1).upper()
                first_rest = cm.group(2).strip()
                content_lines = ([first_rest] if first_rest else []) + q_lines[1:]
                inner = "<br>".join(render_inline(x) for x in content_lines if x)
                body_blocks.append(
                    f'<aside class="doc-callout callout-{kind.lower()}">'
                    f'<div class="callout-label">{CALLOUT_LABELS.get(kind, kind)}</div>'
                    f'<div class="callout-body">{inner}</div>'
                    f"</aside>"
                )
            else:
                inner = "<br>".join(render_inline(x) for x in q_lines if x)
                body_blocks.append(f"<blockquote><p>{inner}</p></blockquote>")
            continue

        im = IMG_LINE_RE.match(stripped)
        if im:
            alt_text = im.group(1).strip()
            src_raw = im.group(2).strip()
            data_src, _ = embed_image_src(src_raw, base_dir)
            image_count += 1
            caption_html = ""
            j = i + 1
            if j < n:
                cap_m = ITALIC_LINE_RE.match(lines[j].strip())
                if cap_m:
                    caption_html = f"<figcaption>{render_inline(cap_m.group(1).strip())}</figcaption>"
                    i = j + 1
                else:
                    i += 1
            else:
                i += 1

            alt_esc = html.escape(alt_text, quote=True)
            body_blocks.append(
                f'<figure class="doc-figure">'
                f'<button type="button" class="figure-trigger" aria-label="Zoom image: {alt_esc}">'
                f'<img src="{data_src}" alt="{alt_esc}" loading="lazy" decoding="async">'
                f"</button>"
                f"{caption_html}"
                f"</figure>"
            )
            continue

        if "|" in line and i + 1 < n and TABLE_SEP_RE.match(lines[i + 1]):
            table_count += 1
            tbl_html, i = render_table(lines, i, table_count)
            body_blocks.append(tbl_html)
            continue

        if UL_RE.match(line) or OL_RE.match(line):
            lst_html, i = render_list(lines, i)
            body_blocks.append(lst_html)
            continue

        para_lines: List[str] = []
        while i < n:
            cur = lines[i]
            cs = cur.strip()
            if (
                not cs
                or HR_RE.match(cur)
                or HEADING_RE.match(cur)
                or FENCE_RE.match(cs)
                or cur.lstrip().startswith(">")
                or IMG_LINE_RE.match(cs)
                or UL_RE.match(cur)
                or OL_RE.match(cur)
                or ("|" in cur and i + 1 < n and TABLE_SEP_RE.match(lines[i + 1]))
            ):
                break
            para_lines.append(cs)
            i += 1
        if para_lines:
            joined = "<br>".join(render_inline(p) for p in para_lines)
            body_blocks.append(f"<p>{joined}</p>")

    _close_section()

    return {
        "title": doc_title,
        "lang": detect_html_lang(md_text),
        "meta_lines": meta_lines,
        "toc": toc,
        "body_html": "\n".join(body_blocks),
        "image_count": image_count,
        "table_count": table_count,
    }


def build_html_document(parsed: Dict[str, object]) -> str:
    title_str = str(parsed["title"])
    lang_tag = str(parsed["lang"])
    meta_lines: List[str] = parsed["meta_lines"]  # type: ignore[assignment]
    toc: List[Dict[str, object]] = parsed["toc"]  # type: ignore[assignment]
    body_html = str(parsed["body_html"])

    meta_html = ""
    if meta_lines:
        rows = "".join(f'<div class="meta-row">{render_inline(m)}</div>' for m in meta_lines)
        meta_html = f'<div class="doc-meta">{rows}</div>'

    toc_items = "\n".join(
        f'<li class="toc-l{item["level"]}"><a href="#{html.escape(str(item["id"]), quote=True)}">'
        f'{html.escape(str(item["text"]))}</a></li>'
        for item in toc
    )

    desktop_toc = (
        f'<aside class="doc-sidebar" aria-label="Table of contents">\n'
        f'  <nav class="doc-toc">\n'
        f'    <div class="toc-title">Contents</div>\n'
        f"    <ol>\n{toc_items}\n    </ol>\n"
        f"  </nav>\n"
        f"</aside>"
        if toc
        else ""
    )

    h2_count = len([t for t in toc if t["level"] == 2])
    mobile_toc = (
        f'<details class="toc-mobile">\n'
        f"  <summary>Contents ({h2_count})</summary>\n"
        f"  <ol>\n{toc_items}\n  </ol>\n"
        f"</details>"
        if toc
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="{html.escape(lang_tag, quote=True)}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light dark">
  <title>{html.escape(title_str)}</title>
  <style>
    :root {{
      color-scheme: light dark;
      --bg: light-dark(#fdfdfc, #141413);
      --surface: light-dark(#f5f5f2, #1c1c1a);
      --surface-subtle: light-dark(#f9f9f7, #181816);
      --ink: light-dark(#1a1a19, #e6e6e2);
      --ink-secondary: light-dark(#575753, #a3a39e);
      --ink-muted: light-dark(#767670, #85857f);
      --border: light-dark(#e5e5e0, #2b2b28);
      --border-strong: light-dark(#d2d2cb, #3a3a36);
      --accent: light-dark(#0f5c5c, #69bdbd);
      --accent-soft: light-dark(#eef5f5, #182929);
      --code-bg: light-dark(#f1f1ed, #222220);

      --font-sans: system-ui, -apple-system, "PingFang SC", "Hiragino Sans GB",
        "Noto Sans CJK SC", "Microsoft YaHei", "Helvetica Neue", sans-serif;
      --font-mono: ui-monospace, "SF Mono", SFMono-Regular, Menlo, Consolas, monospace;

      --measure: 740px;
      --sidebar: 224px;
      --radius: 6px;
    }}

    *, *::before, *::after {{
      box-sizing: border-box;
    }}

    html {{
      scroll-behavior: smooth;
      -webkit-text-size-adjust: 100%;
    }}

    body {{
      margin: 0;
      background: var(--bg);
      color: var(--ink);
      font-family: var(--font-sans);
      font-size: 16px;
      line-height: 1.82;
      font-kerning: normal;
      text-rendering: optimizeLegibility;
      -webkit-font-smoothing: antialiased;
      overflow-wrap: break-word;
    }}

    .doc-shell {{
      max-width: calc(var(--measure) + var(--sidebar) + 72px);
      margin: 0 auto;
      padding: 48px 28px 88px;
      display: grid;
      grid-template-columns: var(--sidebar) minmax(0, var(--measure));
      gap: 56px;
      align-items: start;
    }}

    .doc-sidebar {{
      position: sticky;
      top: 36px;
      max-height: calc(100vh - 72px);
      overflow-y: auto;
      padding-right: 12px;
      font-size: 13px;
      line-height: 1.5;
    }}

    .toc-title {{
      font-size: 11px;
      font-weight: 600;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      color: var(--ink-muted);
      margin-bottom: 10px;
    }}

    .doc-toc ol, .toc-mobile ol {{
      list-style: none;
      margin: 0;
      padding: 0;
    }}

    .doc-toc li {{
      margin: 0;
    }}

    .doc-toc a {{
      display: block;
      padding: 4px 0 4px 10px;
      border-left: 1.5px solid var(--border);
      color: var(--ink-secondary);
      text-decoration: none;
      transition: color 0.12s ease, border-color 0.12s ease;
    }}

    .doc-toc li.toc-l3 a {{
      padding-left: 22px;
      font-size: 12.5px;
      color: var(--ink-muted);
    }}

    .doc-toc a:hover,
    .doc-toc a.is-active {{
      color: var(--ink);
      border-left-color: var(--accent);
    }}

    .doc-toc a.is-active {{
      font-weight: 550;
    }}

    .toc-mobile {{
      display: none;
      margin: 0 0 28px;
      padding: 12px 16px;
      background: var(--surface-subtle);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      font-size: 14px;
    }}

    .toc-mobile summary {{
      cursor: pointer;
      font-weight: 600;
      color: var(--ink-secondary);
    }}

    .toc-mobile ol {{
      margin-top: 10px;
      padding-top: 8px;
      border-top: 1px solid var(--border);
    }}

    .toc-mobile li {{
      margin: 4px 0;
    }}

    .toc-mobile li.toc-l3 {{
      padding-left: 16px;
      font-size: 13px;
    }}

    .toc-mobile a {{
      color: var(--ink-secondary);
      text-decoration: none;
    }}

    .doc-main {{
      min-width: 0;
    }}

    .doc-header {{
      margin-bottom: 28px;
      padding-bottom: 22px;
      border-bottom: 1px solid var(--border);
    }}

    h1 {{
      margin: 0 0 18px;
      font-size: clamp(1.6rem, 2.6vw, 2.05rem);
      line-height: 1.3;
      font-weight: 700;
      letter-spacing: -0.015em;
      color: var(--ink);
    }}

    .doc-meta {{
      font-size: 14px;
      line-height: 1.65;
      color: var(--ink-secondary);
      display: flex;
      flex-direction: column;
      gap: 4px;
    }}

    .doc-meta strong {{
      color: var(--ink);
      font-weight: 600;
    }}

    .doc-section {{
      margin-top: 36px;
    }}

    .doc-summary {{
      margin-top: 0;
      padding: 20px 24px 22px;
      background: var(--surface-subtle);
      border: 1px solid var(--border);
      border-left: 3px solid var(--accent);
      border-radius: var(--radius);
    }}

    .doc-summary h2 {{
      margin-top: 0;
      padding-top: 0;
      border-top: none;
      font-size: 1.12rem;
    }}

    h2 {{
      margin: 0 0 16px;
      font-size: 1.32rem;
      line-height: 1.38;
      font-weight: 680;
      letter-spacing: -0.01em;
      scroll-margin-top: 24px;
    }}

    h3 {{
      margin: 28px 0 12px;
      font-size: 1.08rem;
      line-height: 1.45;
      font-weight: 640;
      scroll-margin-top: 24px;
    }}

    h4 {{
      margin: 20px 0 8px;
      font-size: 0.98rem;
      font-weight: 620;
    }}

    hr {{
      border: 0;
      border-top: 1px solid var(--border);
      margin: 36px 0;
    }}

    p {{
      margin: 0 0 15px;
    }}

    p:last-child {{
      margin-bottom: 0;
    }}

    ul, ol {{
      margin: 0 0 16px;
      padding-left: 1.45em;
    }}

    li {{
      margin: 6px 0;
    }}

    li > ul, li > ol {{
      margin-top: 6px;
      margin-bottom: 6px;
    }}

    strong {{
      font-weight: 620;
    }}

    a {{
      color: var(--accent);
      text-decoration: underline;
      text-decoration-thickness: 1px;
      text-underline-offset: 2.5px;
    }}

    a:hover {{
      text-decoration-thickness: 1.5px;
    }}

    a.ts-link {{
      display: inline-block;
      font-family: var(--font-mono);
      font-size: 0.82em;
      font-variant-numeric: tabular-nums;
      line-height: 1.35;
      padding: 1px 6px;
      border-radius: 4px;
      background: var(--accent-soft);
      color: var(--accent);
      text-decoration: none;
      white-space: nowrap;
      vertical-align: baseline;
    }}

    a.ts-link:hover {{
      text-decoration: underline;
    }}

    code {{
      font-family: var(--font-mono);
      font-size: 0.87em;
      background: var(--code-bg);
      padding: 0.12em 0.36em;
      border-radius: 4px;
      overflow-wrap: anywhere;
    }}

    pre {{
      margin: 18px 0;
      padding: 14px 16px;
      background: var(--code-bg);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      overflow-x: auto;
      line-height: 1.6;
    }}

    pre code {{
      background: none;
      padding: 0;
      font-size: 0.86rem;
    }}

    blockquote {{
      margin: 18px 0;
      padding: 2px 0 2px 16px;
      border-left: 2.5px solid var(--border-strong);
      color: var(--ink-secondary);
    }}

    .doc-callout {{
      margin: 22px 0;
      padding: 14px 18px;
      background: var(--surface);
      border-left: 3px solid var(--accent);
      border-radius: 0 var(--radius) var(--radius) 0;
      font-size: 0.95rem;
    }}

    .callout-label {{
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.06em;
      text-transform: uppercase;
      color: var(--accent);
      margin-bottom: 6px;
    }}

    .doc-figure {{
      margin: 24px 0 26px;
    }}

    .figure-trigger {{
      display: block;
      width: 100%;
      padding: 0;
      border: 1px solid var(--border);
      border-radius: var(--radius);
      background: var(--surface);
      overflow: hidden;
      cursor: zoom-in;
      line-height: 0;
    }}

    .figure-trigger:focus-visible {{
      outline: 2px solid var(--accent);
      outline-offset: 2px;
    }}

    .doc-figure img {{
      display: block;
      width: 100%;
      height: auto;
    }}

    .doc-figure figcaption {{
      margin-top: 9px;
      font-size: 13.5px;
      line-height: 1.55;
      color: var(--ink-secondary);
    }}

    .table-wrapper {{
      margin: 20px 0 24px;
      overflow-x: auto;
      max-inline-size: 100%;
      container-type: inline-size;
    }}

    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 14.5px;
      line-height: 1.6;
    }}

    thead th {{
      text-align: left;
      font-weight: 620;
      font-size: 13.5px;
      color: var(--ink-secondary);
      padding: 9px 12px;
      border-top: 1.5px solid var(--ink);
      border-bottom: 1px solid var(--border-strong);
      background: var(--bg);
      white-space: nowrap;
    }}

    tbody th, tbody td {{
      text-align: left;
      vertical-align: top;
      padding: 10px 12px;
      border-bottom: 1px solid var(--border);
      font-weight: 400;
    }}

    tbody tr:last-child th,
    tbody tr:last-child td {{
      border-bottom: 1.5px solid var(--border-strong);
    }}

    @container (width < 540px) {{
      table, thead, tbody, tr, th, td {{
        display: block;
      }}
      thead {{
        display: none;
      }}
      tbody tr {{
        margin-bottom: 12px;
        padding: 10px 12px;
        border: 1px solid var(--border);
        border-radius: var(--radius);
        background: var(--surface-subtle);
      }}
      tbody th, tbody td {{
        padding: 4px 0;
        border: none;
      }}
      tbody tr:last-child th,
      tbody tr:last-child td {{
        border: none;
      }}
      tbody th::before,
      tbody td::before {{
        content: attr(data-label) ": ";
        font-weight: 600;
        color: var(--ink-secondary);
      }}
    }}

    dialog.lightbox {{
      max-width: min(94vw, 1520px);
      max-height: 92vh;
      padding: 12px;
      border: 1px solid var(--border-strong);
      border-radius: 8px;
      background: var(--bg);
      color: var(--ink);
      box-shadow: 0 20px 60px rgba(0, 0, 0, 0.35);
    }}

    dialog.lightbox::backdrop {{
      background: rgba(0, 0, 0, 0.72);
      backdrop-filter: blur(2px);
    }}

    .lightbox-bar {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 16px;
      margin-bottom: 10px;
      font-size: 13.5px;
      color: var(--ink-secondary);
    }}

    .lightbox-close {{
      padding: 4px 10px;
      border: 1px solid var(--border-strong);
      border-radius: 4px;
      background: var(--surface);
      color: var(--ink);
      font-size: 13px;
      cursor: pointer;
    }}

    .lightbox img {{
      display: block;
      max-width: 100%;
      max-height: calc(92vh - 70px);
      width: auto;
      height: auto;
      margin: 0 auto;
      border-radius: 4px;
    }}

    @media (max-width: 1080px) {{
      .doc-shell {{
        display: block;
        max-width: calc(var(--measure) + 48px);
        padding: 32px 20px 64px;
      }}
      .doc-sidebar {{
        display: none;
      }}
      .toc-mobile {{
        display: block;
      }}
    }}

    @media print {{
      :root {{
        color-scheme: light;
      }}
      body {{
        background: #fff;
        color: #111;
        font-size: 11pt;
        line-height: 1.65;
      }}
      .doc-shell {{
        display: block;
        max-width: none;
        padding: 0;
      }}
      .doc-sidebar, .toc-mobile, dialog.lightbox {{
        display: none !important;
      }}
      .doc-figure, .doc-callout, tr {{
        break-inside: avoid;
      }}
      h2, h3 {{
        break-after: avoid;
      }}
    }}
  </style>
</head>
<body>
  <div class="doc-shell">
    {desktop_toc}
    <main class="doc-main">
      <header class="doc-header">
        <h1>{render_inline(title_str)}</h1>
        {meta_html}
      </header>
      {mobile_toc}
      <article class="doc-body">
        {body_html}
      </article>
    </main>
  </div>

  <dialog id="lightbox" class="lightbox" closedby="any" aria-labelledby="lightbox-caption">
    <div class="lightbox-bar">
      <span id="lightbox-caption"></span>
      <form method="dialog">
        <button type="submit" class="lightbox-close">Close (Esc)</button>
      </form>
    </div>
    <img id="lightbox-img" src="" alt="">
  </dialog>

  <script>
    (function () {{
      const dialog = document.getElementById("lightbox");
      const lbImg = document.getElementById("lightbox-img");
      const lbCap = document.getElementById("lightbox-caption");

      if (dialog && lbImg && lbCap) {{
        document.querySelectorAll(".figure-trigger").forEach((btn) => {{
          btn.addEventListener("click", () => {{
            const img = btn.querySelector("img");
            if (!img) return;
            lbImg.src = img.src;
            lbImg.alt = img.alt;
            const fig = btn.closest("figure");
            const cap = fig ? fig.querySelector("figcaption") : null;
            lbCap.textContent = cap ? cap.textContent : img.alt;
            dialog.showModal();
          }});
        }});

        if (!("closedBy" in HTMLDialogElement.prototype)) {{
          dialog.addEventListener("click", (event) => {{
            if (event.target !== dialog) return;
            const rect = dialog.getBoundingClientRect();
            const inside =
              rect.top <= event.clientY &&
              event.clientY <= rect.top + rect.height &&
              rect.left <= event.clientX &&
              event.clientX <= rect.left + rect.width;
            if (!inside) dialog.close();
          }});
        }}
      }}

      const tocLinks = Array.from(document.querySelectorAll(".doc-toc a"));
      if (tocLinks.length && "IntersectionObserver" in window) {{
        const map = new Map();
        tocLinks.forEach((a) => {{
          const id = a.getAttribute("href").slice(1);
          const el = document.getElementById(id);
          if (el) map.set(el, a);
        }});
        const observer = new IntersectionObserver(
          (entries) => {{
            entries.forEach((entry) => {{
              if (entry.isIntersecting) {{
                tocLinks.forEach((l) => l.classList.remove("is-active"));
                const active = map.get(entry.target);
                if (active) active.classList.add("is-active");
              }}
            }});
          }},
          {{ rootMargin: "-10% 0px -75% 0px", threshold: 0 }}
        );
        map.forEach((_, el) => observer.observe(el));
      }}
    }})();
  </script>
</body>
</html>
"""


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Compile a Markdown report and local images into a single-file editorial HTML document."
    )
    parser.add_argument("input_md", help="Path to source Markdown report")
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Output .html path (default: sibling .html sharing the Markdown filename)",
    )
    args = parser.parse_args()

    in_path = Path(args.input_md).expanduser().resolve()
    if not in_path.is_file():
        print(f"Error: input file not found: {in_path}", file=sys.stderr)
        return 1

    out_path = Path(args.output).expanduser().resolve() if args.output else in_path.with_suffix(".html")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    md_text = in_path.read_text(encoding="utf-8")
    parsed = parse_markdown_to_components(md_text, in_path.parent)
    out_path.write_text(build_html_document(parsed), encoding="utf-8")

    size_kb = out_path.stat().st_size / 1024.0
    print(
        f"Rendered: {out_path} ({size_kb:.1f} KB, "
        f"{parsed['image_count']} embedded images, "
        f"{parsed['table_count']} tables, "
        f"{len(parsed['toc'])} TOC entries)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
