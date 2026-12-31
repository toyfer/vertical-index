#!/usr/bin/env python3
"""Heading-based section extraction (DESIGN §3.5/§3.6), stdlib html.parser.

Deterministic rules (fixed by tests):
- script/style/nav/footer/aside/noscript/svg/template/form/iframe subtrees
  are dropped; <pre> content goes to a separate code buffer (never used as
  the snippet source when prose exists).
- Sections: lead (before first heading) then one per h1-h6.  The lead is
  emitted only if it has prose; parent sections with no prose are kept with
  an empty snippet.  A page with no headings at all falls back to a single
  record (heading = heading_path = [title]).
- Title fallback when <title> is empty: last non-empty path segment of the
  URL (unless it looks like an index file), else the host.
- Snippets <=240 chars, whitespace collapsed, no trailing ellipsis;
  first emitted section prefers <meta name="description">.
"""
import html as _html
import re
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

MAX_SNIPPET = 240
MAX_TITLE = 300
MAX_HEADING = 120
MAX_HEADING_PATH = 8

SKIP_TAGS = {"script", "style", "nav", "noscript", "svg", "template",
             "footer", "aside", "iframe", "form"}
SKIP_CLASS_MARKERS = ("sidebar", "sphinxsidebar", "navigation", "navbar",
                      "breadcrumb")
VOID_TAGS = {"meta", "link", "br", "hr", "img", "input", "col", "area",
             "base", "wbr"}
_PARA_TAGS = {"p"}
_BLOCK_TAGS = {"p", "li", "div", "section", "article", "blockquote", "tr",
               "td", "th", "dd", "dt", "figcaption", "caption"}
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def collapse_ws(text):
    text = _CTRL_RE.sub(" ", text or "")
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def trunc(text, limit):
    text = collapse_ws(text)
    if len(text) <= limit:
        return text
    return text[:limit].rstrip()


def make_snippet(text, limit=MAX_SNIPPET):
    """Cut to <=limit chars at a sentence/word boundary when possible."""
    text = collapse_ws(text)
    if len(text) <= limit:
        return text
    cut = text[:limit]
    # sentence boundary (JP/EN) at >=100 chars wins
    best = -1
    for ch in "。！？.!?":
        idx = cut.rfind(ch)
        if idx >= 100:
            best = max(best, idx)
    if best >= 100:
        return cut[:best + 1].rstrip()
    sp = cut.rfind(" ")
    if sp >= 60:
        return cut[:sp].rstrip()
    return cut.rstrip()


class Section:
    __slots__ = ("level", "heading", "heading_path", "anchor", "chunks",
                 "paragraphs", "code_chunks", "is_lead")

    def __init__(self, level, heading, heading_path, anchor, is_lead=False):
        self.level = level
        self.heading = heading
        self.heading_path = heading_path
        self.anchor = anchor
        self.chunks = []
        self.paragraphs = []
        self.code_chunks = []
        self.is_lead = is_lead

    def prose(self):
        return collapse_ws(" ".join(self.chunks))

    def first_paragraph(self):
        for p in self.paragraphs:
            pc = collapse_ws(p)
            if len(pc) >= 20:
                return pc
        for p in self.paragraphs:
            pc = collapse_ws(p)
            if pc:
                return pc
        return self.prose()


class _Extractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title_parts = []
        self.in_title = False
        self.meta_description = ""
        self.meta_robots = []          # list of content strings (lowered later)
        self.canonical_href = None
        self.lang_attr = ""
        self.links = []
        self.sections = []
        self._stack = []                  # (level, text)
        self._cur = None                  # current Section
        self._heading = None              # [level, anchor_candidates, parts]
        self._skip_stack = []
        self._pre_depth = 0
        self._para_parts = None           # list while inside <p>
        self._saw_heading = False
        self._html_seen = False

    # -- helpers ------------------------------------------------------------
    def _ensure_lead(self):
        if self._cur is None:
            self._cur = Section(0, "", [], None, is_lead=True)
            self.sections.append(self._cur)
        return self._cur

    def _finish_heading(self):
        if self._heading is None:
            return
        level, anchors, parts = self._heading
        self._heading = None
        text = trunc(" ".join(parts), MAX_HEADING)
        text = collapse_ws(text.replace("¶", ""))
        if text.endswith(" #"):
            text = text[:-2].rstrip()
        if not text:
            return
        self._saw_heading = True
        while self._stack and self._stack[-1][0] >= level:
            self._stack.pop()
        path = [t for _, t in self._stack] + [text]
        if len(path) > MAX_HEADING_PATH:
            path = path[-MAX_HEADING_PATH:]
        self._stack.append((level, text))
        anchor = anchors[0] if anchors else None
        sec = Section(level, text, path, anchor)
        self.sections.append(sec)
        self._cur = sec

    def _is_skip_elem(self, tag, ad):
        if tag in SKIP_TAGS:
            return True
        combined = ((ad.get("class") or "") + " " + (ad.get("id") or "")).lower()
        return any(m in combined for m in SKIP_CLASS_MARKERS)

    # -- parser events ------------------------------------------------------
    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        ad = {}
        for k, v in attrs:
            ad[k.lower()] = v if v is not None else ""
        if tag == "html" and not self._html_seen:
            self._html_seen = True
            self.lang_attr = (ad.get("lang") or "").strip()
        if self._skip_stack:
            if tag not in VOID_TAGS and self._is_skip_elem(tag, ad):
                self._skip_stack.append(tag)
            return
        if self._is_skip_elem(tag, ad):
            if tag not in VOID_TAGS:
                self._skip_stack.append(tag)
            return
        if tag == "title":
            self.in_title = True
        elif tag == "meta":
            name = (ad.get("name") or "").lower()
            prop = (ad.get("property") or "").lower()
            content = ad.get("content") or ""
            if name == "description" and not self.meta_description:
                self.meta_description = content
            elif prop == "og:description" and not self.meta_description:
                self.meta_description = content
            if name in ("robots", "googlebot", "bingbot"):
                self.meta_robots.append(content)
        elif tag == "link":
            if "canonical" in (ad.get("rel") or "").lower().split():
                if not self.canonical_href:
                    self.canonical_href = ad.get("href") or ""
        elif tag == "a":
            href = ad.get("href") or ""
            if href:
                self.links.append(href)
            # anchor candidate while inside a heading
            if self._heading is not None:
                cand = ad.get("id") or ad.get("name") or ""
                if cand:
                    self._heading[1].append(cand)
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._finish_heading()
            if self._para_parts is not None:
                self._flush_para()
            level = int(tag[1])
            anchors = []
            if ad.get("id"):
                anchors.append(ad["id"])
            self._heading = [level, anchors, []]
        elif tag == "pre":
            self._pre_depth += 1
        elif tag == "br":
            if self._heading is not None:
                self._heading[2].append(" ")
            elif self._para_parts is not None:
                self._para_parts.append(" ")
            elif not self._pre_depth:
                self._ensure_lead().chunks.append(" ")
        elif tag in _PARA_TAGS:
            self._para_parts = []
        elif tag in _BLOCK_TAGS:
            if not self._pre_depth and self._heading is None:
                self._ensure_lead().chunks.append(" ")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self._skip_stack:
            if tag in self._skip_stack:
                while self._skip_stack:
                    top = self._skip_stack.pop()
                    if top == tag:
                        break
            return
        if tag == "title":
            self.in_title = False
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._finish_heading()
        elif tag == "pre":
            if self._pre_depth:
                self._pre_depth -= 1
        elif tag in _PARA_TAGS:
            self._flush_para()
        elif tag in _BLOCK_TAGS:
            if not self._pre_depth and self._heading is None:
                self._ensure_lead().chunks.append(" ")

    def handle_data(self, data):
        if self._skip_stack:
            return
        if self.in_title:
            self.title_parts.append(data)
            return
        if self._heading is not None:
            self._heading[2].append(data)
            return
        if self._pre_depth:
            self._ensure_lead().code_chunks.append(data)
            return
        if self._para_parts is not None:
            self._para_parts.append(data)
            return
        self._ensure_lead().chunks.append(data)

    def _flush_para(self):
        if self._para_parts is None:
            return
        text = "".join(self._para_parts)
        self._para_parts = None
        sec = self._ensure_lead()
        sec.paragraphs.append(text)
        sec.chunks.append(text)
        sec.chunks.append(" ")

    def finish(self):
        self._finish_heading()
        if self._para_parts is not None:
            self._flush_para()


def fallback_title(url):
    parts = urlsplit(url or "")
    segs = [s for s in parts.path.split("/") if s]
    if segs:
        last = unquote(segs[-1])
        if last.lower() not in ("index.html", "index.htm", "index.php"):
            # strip a trailing file extension only if a stem remains
            stem = last.rsplit(".", 1)[0] if "." in last[1:] else last
            if stem:
                return trunc(stem, MAX_TITLE)
    return trunc(parts.hostname or "unknown", MAX_TITLE)


def detect_lang(lang_attr, text):
    la = collapse_ws((lang_attr or "").split(";")[0]).strip().lower()
    if la:
        return la[:20]
    if re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", text or ""):
        return "ja"
    if re.search(r"[A-Za-z]", text or ""):
        return "en"
    return ""


def parse_robots_directives(directives):
    """Return set of lowered tokens from meta robots / X-Robots-Tag values."""
    out = set()
    for d in directives or []:
        for tok in re.split(r"[,\s]+", (d or "").lower()):
            tok = tok.strip()
            if tok:
                out.add(tok)
    return out


def extract(html_text, page_url):
    """Parse HTML -> dict(title, meta_description, meta_robots(list),
    canonical_href, lang, links, sections[list[Section]], noheadings_fallback).
    Sections have lead/heading rules applied (lead dropped if empty prose and
    other sections exist; no-heading page -> single lead section)."""
    parser = _Extractor()
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception:
        pass  # html.parser is lenient; keep whatever was collected
    parser.finish()
    title = trunc(" ".join(parser.title_parts), MAX_TITLE)
    if not title:
        title = fallback_title(page_url)
    sections = parser.sections
    noheadings = not parser._saw_heading
    # drop empty lead when real heading sections exist
    if sections and sections[0].is_lead and not noheadings:
        lead = sections[0]
        if not collapse_ws(" ".join(lead.chunks)) and not lead.paragraphs:
            sections = sections[1:]
    if noheadings:
        # single-section page (lead, or synthesize an empty one)
        if not sections:
            sec = Section(0, title, [title], None, is_lead=True)
            sections = [sec]
        else:
            sec = sections[0]
            sec.heading = title
            sec.heading_path = [title]
            sec.anchor = None
    else:
        for sec in sections:
            if sec.is_lead:
                sec.heading = title
                sec.heading_path = [title]
                sec.anchor = None
    whole_text = collapse_ws(" ".join(
        s.heading + " " + " ".join(s.paragraphs) + " " + s.prose()
        for s in sections))
    return {
        "title": title,
        "meta_description": collapse_ws(_html.unescape(parser.meta_description or "")),
        "meta_robots": parser.meta_robots,
        "canonical_href": parser.canonical_href,
        "lang": detect_lang(parser.lang_attr, whole_text),
        "links": parser.links,
        "sections": sections,
        "noheadings_fallback": noheadings,
        "whole_text": whole_text,
    }


def section_snippet(sec, is_first, meta_description):
    """Return (snippet, strategy)."""
    if is_first and meta_description:
        return make_snippet(meta_description), "meta_description"
    fp = sec.first_paragraph()
    if fp:
        return make_snippet(fp), "first_paragraph"
    if sec.prose():
        return make_snippet(sec.prose()), "lead"
    return "", "lead"
