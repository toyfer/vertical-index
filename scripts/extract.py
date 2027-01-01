#!/usr/bin/env python3
"""Heading-based section extraction (DESIGN §3.5/§3.6), stdlib html.parser.

Deterministic rules (fixed by tests):
- script/style/nav/footer/aside/header/noscript/svg/template/form/iframe
  subtrees are dropped, as are elements with role navigation /
  complementary / banner / contentinfo / search, a `hidden` attribute,
  `aria-hidden="true"`, or sidebar/related/footer class markers
  (Sphinx chrome); <pre> content goes to a separate code buffer (never
  used as the snippet source when prose exists).
- Sphinx chrome headings (Navigation / Next topic / Previous topic /
  This page) outside a recognised container are also discarded with
  their following prose, so the meta-description snippet lands on the
  first real content section.
- Email addresses and obfuscated contact patterns are redacted from
  title/headings/snippets before storage: spaced/unspaced bracket or
  paren forms (`name [at] host [dot] tld`, `name(at)host(dot)tld`,
  mixed bracket/literal forms) always match, while the ambiguous
  bare-word form (`name at host dot tld`) matches only email-like
  patterns (known TLD, no prose stopword local/host) so ordinary
  English ("look at the dot product", "the resource at
  example.com/contact") is preserved.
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
             "footer", "aside", "header", "iframe", "form"}
SKIP_ROLES = {"navigation", "complementary", "banner", "contentinfo",
              "search"}
SKIP_CLASS_MARKERS = ("sidebar", "sphinxsidebar", "navigation", "navbar",
                      "breadcrumb", "footer")
# Sphinx relbar/sidebar chrome headings; their prose (and links) are
# discarded even when a theme places them outside a skipped container.
CHROME_HEADINGS = {"navigation", "next topic", "previous topic",
                   "this page"}
VOID_TAGS = {"meta", "link", "br", "hr", "img", "input", "col", "area",
             "base", "wbr"}

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_LOCAL = r"[A-Za-z0-9._%+\-]+"
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?"
_TLD = r"[A-Za-z]{2,}"
_AT_BRACKET = r"(?:\[\s*at\s*\]|\(\s*at\s*\))"
_DOT_BRACKET = r"(?:\[\s*dot\s*\]|\(\s*dot\s*\))"
_AT_BARE = r"(?:\s+at\s+|\s*-\s*at\s*-\s*)"
_DOT_BARE = r"(?:\s+dot\s+|\s*-\s*dot\s*-\s*)"
_NOT_LOCAL = r"(?<![A-Za-z0-9._%+\-])"
_LITERAL_MID = r"(?:\." + _LABEL + r")*"
# Explicit-token forms: a bracket/paren [at]/(at) or [dot]/(dot) token
# is present, so the pattern is unambiguously an obfuscated address.
# Optional whitespace around every bracket/paren token covers the
# documented spaced form `name [at] host [dot] tld` as well as the
# unspaced `name[at]host[dot]tld`.
_EXPLICIT_B1 = (_NOT_LOCAL + _LOCAL + r"\s*" + _AT_BRACKET + r"\s*"
                + _LABEL + _LITERAL_MID
                + r"(?:\s*" + _DOT_BRACKET + r"\s*" + _LABEL + r")*"
                + r"\s*" + _DOT_BRACKET + r"\s*" + _TLD + r"\b")
_EXPLICIT_B3 = (_NOT_LOCAL + _LOCAL + _AT_BARE
                + _LABEL + _LITERAL_MID
                + r"(?:\s*" + _DOT_BRACKET + r"\s*" + _LABEL + r")*"
                + r"\s*" + _DOT_BRACKET + r"\s*" + _TLD + r"\b")
_EXPLICIT_B4 = (_NOT_LOCAL + _LOCAL + r"\s*" + _AT_BRACKET + r"\s*"
                + _LABEL + _LITERAL_MID
                + r"(?:" + _DOT_BARE + _LABEL + r")*"
                + _DOT_BARE + _TLD + r"\b")
_EXPLICIT_B2 = (_NOT_LOCAL + _LOCAL + r"\s*" + _AT_BRACKET + r"\s*"
                + _LABEL + _LITERAL_MID + r"\." + _TLD + r"\b")
EMAIL_OBFUSCATED_RES = tuple(
    re.compile(p, re.I)
    for p in (_EXPLICIT_B1, _EXPLICIT_B3, _EXPLICIT_B4, _EXPLICIT_B2))
# Backwards-compatible single-pattern alias (the both-bracket form).
EMAIL_OBFUSCATED_RE = EMAIL_OBFUSCATED_RES[0]
# Bare-word form (`name at host dot tld`, hyphen-spaced variants):
# structurally identical to ordinary prose ("look at the dot
# product"), so a bare match counts as an address only when the TLD
# is a known/common suffix and neither the local part nor any host
# label is a prose stopword. The bare-at + literal-domain variant
# (`name at host.tld`) is deliberately NOT matched here: it is
# indistinguishable from prose such as "the resource at
# example.com/contact" (seen in live MDN/Cloudflare snippets); the
# bracket-at + literal form (`name [at] host.tld`, _EXPLICIT_B2)
# still matches. Bracket/paren and plain-@ forms are unaffected by
# these guards.
KNOWN_TLDS = frozenset(
    "com org net edu gov mil int io co ai app dev info biz me tv cc name pro "
    "xyz site online tech store blog news agency group zone world life live "
    "us uk ca au de fr jp cn kr br in it nl se es ru ch be at nz za sg hk tw "
    "mx ar pl tr il ie pt gr cz dk fi no pe ve cl id th vn ph my eu asia "
    "museum mobi travel jobs tel aero coop cat post".split())
_BARE_LOCAL_STOP = frozenset(
    "a an the this that it is are was were be been being at on in of to and "
    "or if when while now then there here me us you look looks looking see "
    "sees seeing meet meets meeting come comes coming go goes going arrive "
    "arrives arriving stay stays join visit check try".split())
_BARE_HOST_STOP = frozenset(
    "a an the this that it its is are was were of at on in to and or as by "
    "for with from noon midnight morning evening night today tomorrow "
    "yesterday now then here there".split())
EMAIL_BARE_RE = re.compile(
    _NOT_LOCAL + r"(?P<local>" + _LOCAL + r")"
    r"(?:\s+at\s+|\s*-\s*at\s*-\s*)"
    r"(?P<host>" + _LABEL + r"(?:\." + _LABEL + r")*)"
    r"(?:\s+dot\s+|\s*-\s*dot\s*-\s*)(?P<tld>[A-Za-z]{2,})"
    r"(?:(?:\s+dot\s+|\s*-\s*dot\s*-\s*)" + _LABEL + r")*"
    r"\b", re.I)
REDACTED = "[redacted]"


def _bare_match_is_email(m):
    local = (m.group("local") or "").lower().strip(".-_")
    if not local or local in _BARE_LOCAL_STOP:
        return False
    if (m.group("local") or "")[:1] in ".-_":
        return False
    host_labels = [p.lower() for p in (m.group("host") or "").split(".") if p]
    if not host_labels or any(p in _BARE_HOST_STOP for p in host_labels):
        return False
    tld = (m.group("tld") or "").lower()
    if tld not in KNOWN_TLDS:
        return False
    return True


def _bare_sub(m):
    return REDACTED if _bare_match_is_email(m) else m.group(0)


def redact_pii(text):
    """Replace email addresses (plain, mailto:, bracket/paren
    obfuscated, or guarded bare-word obfuscated) with
    '[redacted]'. Idempotent."""
    if not text:
        return text or ""
    text = EMAIL_RE.sub(REDACTED, text)
    for rx in EMAIL_OBFUSCATED_RES:
        text = rx.sub(REDACTED, text)
    text = EMAIL_BARE_RE.sub(_bare_sub, text)
    return text


def contains_pii(text):
    if not text:
        return False
    if EMAIL_RE.search(text):
        return True
    if any(rx.search(text) for rx in EMAIL_OBFUSCATED_RES):
        return True
    return any(_bare_match_is_email(m) for m in EMAIL_BARE_RE.finditer(text))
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


def parse_simple_selector(sel):
    """Parse a deliberately tiny selector subset (no combinators):
    ``tag``, ``.class``, ``#id``, ``tag.class``, ``tag#id``,
    ``tag.class1.class2``. Returns (tag|None, classes tuple, id|None)
    with tag/id/classes lower-cased. Raises ValueError otherwise."""
    s = (sel or "").strip()
    if not s or any(c in s for c in " \t\r\n>+~[]():,\"'"):
        raise ValueError("unsupported selector %r (simple selectors only)" % sel)
    tag = None
    classes = []
    ident = None
    i = 0
    m = re.match(r"[A-Za-z][\w\-]*", s)
    if m:
        tag = m.group(0).lower()
        i = m.end()
    while i < len(s):
        m = re.match(r"([.#])([\w\-]+)", s[i:])
        if not m:
            raise ValueError("unsupported selector %r" % sel)
        if m.group(1) == ".":
            classes.append(m.group(2).lower())
        elif ident is None:
            ident = m.group(2).lower()
        else:
            raise ValueError("unsupported selector %r (multiple ids)" % sel)
        i += m.end()
    if tag is None and not classes and ident is None:
        raise ValueError("unsupported selector %r" % sel)
    return (tag, tuple(classes), ident)


def selector_matches(parsed, tag, attrs):
    stag, classes, ident = parsed
    if stag is not None and (tag or "").lower() != stag:
        return False
    if ident is not None and (attrs.get("id") or "").lower() != ident:
        return False
    if classes:
        have = set((attrs.get("class") or "").lower().split())
        if not set(classes) <= have:
            return False
    return True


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
                 "paragraphs", "code_chunks", "is_lead", "discarded")

    def __init__(self, level, heading, heading_path, anchor, is_lead=False,
                 discarded=False):
        self.level = level
        self.heading = heading
        self.heading_path = heading_path
        self.anchor = anchor
        self.chunks = []
        self.paragraphs = []
        self.code_chunks = []
        self.is_lead = is_lead
        self.discarded = discarded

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


class _SelectorProbe(HTMLParser):
    """First pass: does any content selector match any element?"""

    def __init__(self, selectors):
        super().__init__(convert_charrefs=True)
        self._selectors = selectors
        self.found = False

    def handle_starttag(self, tag, attrs):
        if self.found:
            return
        ad = {k.lower(): (v or "") for k, v in attrs}
        if any(selector_matches(s, tag.lower(), ad) for s in self._selectors):
            self.found = True


class _Extractor(HTMLParser):
    def __init__(self, extraction_profile=None, restrict_to_content=False):
        super().__init__(convert_charrefs=True)
        profile = extraction_profile or {}
        self._content_selectors = [
            parse_simple_selector(s) for s in profile.get("content_selectors", [])]
        self._exclude_selectors = [
            parse_simple_selector(s) for s in profile.get("exclude_selectors", [])]
        self._exclude_roles = {str(r).strip().lower()
                               for r in profile.get("exclude_roles", [])}
        self._exclude_class_tokens = {
            str(t).strip().lower() for t in profile.get("exclude_class_tokens", [])}
        self._table_mode = str(profile.get("table_mode") or "text").lower()
        self._restrict_content = bool(restrict_to_content)
        self._elem_stack = []       # (tag, is_content_match)
        self._content_depth = 0
        self.title_parts = []
        self.in_title = False
        self.meta_description = ""
        self.meta_robots = []          # list of content strings (lowered later)
        self.license_hrefs = []        # <link>/<a rel="license"> hrefs (S1)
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
        text = collapse_ws(" ".join(parts).replace("¶", ""))
        if text.endswith(" #"):
            text = text[:-2].rstrip()
        text = trunc(redact_pii(text), MAX_HEADING)
        text = collapse_ws(text)
        if not text:
            return
        if text.lower() in CHROME_HEADINGS:
            # Discard this heading and the prose/links that follow it
            # (until the next real heading); do not push it on the
            # heading stack, so following paths are unaffected.
            self._cur = Section(level, text, [], None, discarded=True)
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

    def _in_content(self):
        return not self._restrict_content or self._content_depth > 0

    def _is_skip_elem(self, tag, ad):
        if tag in SKIP_TAGS:
            return True
        if tag in ("html", "body"):
            # The root elements are never chrome containers: themes put
            # state classes on <html>/<body> (e.g. mdBook's
            # class="sidebar-visible" on <html>), and treating those as
            # a skipped sidebar discards the entire page (live S1
            # finding on doc.rust-lang.org, where extraction fell back
            # to a bare filename section). Chrome inside the root is
            # still skipped by its own containers below.
            return False
        if self._table_mode == "skip" and tag == "table":
            return True
        role = (ad.get("role") or "").strip().lower()
        if role in SKIP_ROLES or role in self._exclude_roles:
            return True
        if "hidden" in ad:
            return True
        if (ad.get("aria-hidden") or "").strip().lower() == "true":
            return True
        class_attr = (ad.get("class") or "").lower()
        combined = class_attr + " " + (ad.get("id") or "").lower()
        # Token-boundary marker match (not raw substring): the
        # marker must be the whole token, its suffix segment
        # ("sphinxsidebar", "page-layout__footer") or its leading
        # segment ("sidebar-wrapper"). A substring test wrongly
        # skipped MDN's current layout container
        # "layout__2-sidebars-inline", dropping the main content.
        for _tok in combined.split():
            for _marker in SKIP_CLASS_MARKERS:
                if _tok == _marker or _tok.endswith(_marker) or \
                        _tok.startswith(_marker + "-") or \
                        _tok.startswith(_marker + "_"):
                    return True
        if self._exclude_class_tokens and (
                set(class_attr.split()) & self._exclude_class_tokens):
            return True
        if self._exclude_selectors and any(
                selector_matches(s, tag, ad) for s in self._exclude_selectors):
            return True
        # Sphinx relbar: <div class="related" role="navigation">.
        # Exact class token only, so e.g. "related-products" content
        # blocks on other themes are not skipped by this rule.
        if "related" in class_attr.split():
            return True
        return False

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
            # Track *every* nested non-void element: tracking only
            # skip elements let the first inner </div> prematurely
            # end a skipped <div class="sphinxsidebar">, leaking its
            # Previous/Next-topic headings into the extracted text.
            if tag not in VOID_TAGS:
                self._skip_stack.append(tag)
            return
        if self._is_skip_elem(tag, ad):
            if tag not in VOID_TAGS:
                self._skip_stack.append(tag)
            return
        # Content-restriction tracking applies to ordinary (non-skip,
        # non-void) elements. Title/meta/link handling below is
        # exempt (head metadata is always collected).
        if tag not in VOID_TAGS:
            is_content = bool(self._content_selectors) and any(
                selector_matches(s, tag, ad) for s in self._content_selectors)
            self._elem_stack.append((tag, is_content))
            if is_content:
                self._content_depth += 1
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
            if "license" in (ad.get("rel") or "").lower().split() and ad.get("href"):
                self.license_hrefs.append(ad["href"])
        elif tag == "a":
            href = ad.get("href") or ""
            if href and "license" in (ad.get("rel") or "").lower().split():
                self.license_hrefs.append(href)
            if href and self._in_content() and not (
                    self._cur is not None and self._cur.discarded):
                self.links.append(href)
            # anchor candidate while inside a heading
            if self._heading is not None:
                cand = ad.get("id") or ad.get("name") or ""
                if cand:
                    self._heading[1].append(cand)
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            if self._in_content():
                self._finish_heading()
                if self._para_parts is not None:
                    self._flush_para()
                level = int(tag[1])
                anchors = []
                if ad.get("id"):
                    anchors.append(ad["id"])
                self._heading = [level, anchors, []]
        elif tag == "pre":
            if self._in_content():
                self._pre_depth += 1
        elif tag == "br":
            if self._heading is not None:
                self._heading[2].append(" ")
            elif self._para_parts is not None:
                self._para_parts.append(" ")
            elif not self._pre_depth and self._in_content():
                self._ensure_lead().chunks.append(" ")
        elif tag in _PARA_TAGS:
            if self._in_content():
                self._para_parts = []
        elif tag in _BLOCK_TAGS:
            if not self._pre_depth and self._heading is None and self._in_content():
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
        # Pop the element stack up to and including this tag,
        # unwinding any content-match depth it carried.
        if tag not in VOID_TAGS and self._elem_stack:
            for idx in range(len(self._elem_stack) - 1, -1, -1):
                if self._elem_stack[idx][0] == tag:
                    for _t, _c in self._elem_stack[idx:]:
                        if _c and self._content_depth > 0:
                            self._content_depth -= 1
                    del self._elem_stack[idx:]
                    break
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
            if not self._pre_depth and self._heading is None and self._in_content():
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
        if not self._in_content():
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
        text = redact_pii("".join(self._para_parts))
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


def parse_max_snippet(values):
    """Declared ``max-snippet:N`` across meta-robots / X-Robots-Tag
    values (S1, DESIGN §11.1.2). Returns the strictest declared
    non-negative cap, or None when no capping directive is present.
    ``max-snippet:-1`` means "no limit" in the robots spec and is
    ignored; ``max-snippet:0`` is returned as 0 (callers treat it
    like ``nosnippet``). Multiple conflicting declarations resolve
    to the minimum (strictest wins)."""
    best = None
    for v in values or []:
        for m in re.finditer(r"max-snippet\s*:\s*(-?\d+)", str(v or ""), re.I):
            n = int(m.group(1))
            if n < 0:
                continue
            best = n if best is None else min(best, n)
    return best


def expand_robots_directives(directives):
    """Expand combined directives: `none` means noindex + noarchive
    (Google/Meta robots spec). Unknown tokens are kept harmlessly."""
    out = set(directives or set())
    if "none" in out:
        out.update({"noindex", "noarchive"})
    return out


def extract(html_text, page_url, extraction_profile=None):
    """Parse HTML -> dict(title, meta_description, meta_robots(list),
    license_hrefs(list, S1), canonical_href, lang, links,
    sections[list[Section]], noheadings_fallback).
    Sections have lead/heading rules applied (lead dropped if empty prose and
    other sections exist; no-heading page -> single lead section).
    `extraction_profile` (P1, optional) may set content_selectors
    (simple selectors; restriction applies only when at least one
    matches, else the whole document is used), exclude_selectors,
    exclude_roles, exclude_class_tokens and table_mode
    ("text"|"skip"). Defaults preserve the P0 behaviour exactly."""
    profile = extraction_profile or {}
    restrict = False
    selectors = profile.get("content_selectors") or []
    if selectors:
        probe = _SelectorProbe([parse_simple_selector(s) for s in selectors])
        try:
            probe.feed(html_text or "")
            probe.close()
        except Exception:
            pass
        restrict = probe.found
    parser = _Extractor(profile, restrict_to_content=restrict)
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception:
        pass  # html.parser is lenient; keep whatever was collected
    parser.finish()
    title = trunc(redact_pii(" ".join(parser.title_parts)), MAX_TITLE)
    if not title:
        title = fallback_title(page_url)
    sections = [s for s in parser.sections if not s.discarded]
    for sec in sections:
        # Join loose-text chunks so an address split by inline markup
        # is still recognised, then redact once.
        if sec.chunks:
            sec.chunks = [redact_pii(" ".join(sec.chunks))]
        sec.paragraphs = [redact_pii(p) for p in sec.paragraphs]
        sec.heading = redact_pii(sec.heading or "")
        sec.heading_path = [redact_pii(p) for p in (sec.heading_path or [])]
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
        "meta_description": redact_pii(collapse_ws(_html.unescape(parser.meta_description or ""))),
        "meta_robots": parser.meta_robots,
        "license_hrefs": list(parser.license_hrefs),
        "canonical_href": parser.canonical_href,
        "lang": detect_lang(parser.lang_attr, whole_text),
        "links": parser.links,
        "sections": sections,
        "noheadings_fallback": noheadings,
        "whole_text": whole_text,
    }


SNIPPET_STRATEGIES = ("meta_description", "first_paragraph", "lead")


def section_snippet(sec, is_first, meta_description, strategy_order=None,
                    max_chars=MAX_SNIPPET):
    """Return (snippet, strategy). `strategy_order` (P1 profile) is
    tried in order; meta_description only applies to the first
    emitted section. The default order reproduces P0 behaviour."""
    order = list(strategy_order or SNIPPET_STRATEGIES)
    limit = max(0, min(int(max_chars or MAX_SNIPPET), MAX_SNIPPET))
    for name in order:
        if name == "meta_description":
            if is_first and meta_description:
                return make_snippet(meta_description, limit), "meta_description"
        elif name == "first_paragraph":
            fp = sec.first_paragraph()
            if fp:
                return make_snippet(fp, limit), "first_paragraph"
        elif name == "lead":
            if sec.prose():
                return make_snippet(sec.prose(), limit), "lead"
    return "", (order[0] if order else "lead")
