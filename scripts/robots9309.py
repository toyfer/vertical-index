# Ported verbatim from websearch-research E2 (e2/scripts/robots9309.py).
"""RFC 9309-style robots.txt parser (subset sufficient for this crawler).

Deliberately differs from urllib.robotparser:
- '?' in a pattern is a LITERAL question mark (query-string separator),
  not a single-character wildcard. '*' is the only wildcard; '$' at the
  end anchors the match to the end of path+query.
  (This is why W3's `Disallow: /TR/?` must NOT block `/TR/webauthn-3/`:
  the URL path+query `/TR/webauthn-3/` does not start with literal `/TR/?`.)
- Most specific (longest) matching rule wins; on a tie Allow wins.
- User-agent group selection: a group whose UA value is a case-insensitive
  substring of the crawler's product token (or the token is a substring of it)
  is specific; longest such value wins. If no specific group matches,
  groups with UA '*' apply. Specific groups replace '*' groups entirely.
- Empty Disallow/Allow values are ignored (allow).
- Percent-encoding: patterns and URL are compared after unquoting the
  path+query (both sides), so %XX variants match. '+' is kept literal.
"""
import re
from urllib.parse import urlparse, unquote


class _Rule:
    __slots__ = ("allow", "pattern", "regex", "specificity")

    def __init__(self, allow, pattern):
        self.allow = allow
        self.pattern = pattern
        anchored = pattern.endswith("$")
        body = pattern[:-1] if anchored else pattern
        # specificity: pattern length in characters (excluding trailing $)
        self.specificity = len(body)
        rx = ""
        for ch in body:
            if ch == "*":
                rx += ".*"
            else:
                rx += re.escape(ch)
        if anchored:
            rx += "$"
        # prefix match (no anchor unless $ present)
        self.regex = re.compile("^" + rx, re.DOTALL)


class _Group:
    def __init__(self):
        self.agents = []      # raw user-agent values
        self.rules = []       # _Rule
        self.crawl_delay = None


class Robots9309:
    def __init__(self):
        self.groups = []
        self.sitemaps = []

    # -- parsing -----------------------------------------------------------
    @classmethod
    def parse(cls, text):
        obj = cls()
        current = None
        seen_rule_in_group = False
        for raw in (text or "").splitlines():
            if raw.lstrip().startswith("#"):
                continue  # comment-only line: ignored, does NOT end the group
            line = raw.split("#", 1)[0].strip()
            if not line:
                current = None
                seen_rule_in_group = False
                continue
            if ":" not in line:
                continue
            field, value = line.split(":", 1)
            field = field.strip().lower()
            value = value.strip()
            if field == "user-agent":
                if current is None or seen_rule_in_group:
                    current = _Group()
                    obj.groups.append(current)
                    seen_rule_in_group = False
                current.agents.append(value)
            elif field == "sitemap":
                if value:
                    obj.sitemaps.append(value)
            elif field in ("allow", "disallow"):
                if current is None:
                    continue
                seen_rule_in_group = True
                if value == "":
                    continue  # empty = no restriction
                current.rules.append(_Rule(field == "allow", unquote(value)))
            elif field == "crawl-delay":
                if current is None:
                    continue
                seen_rule_in_group = True
                try:
                    current.crawl_delay = float(value)
                except ValueError:
                    pass
            else:
                # unknown fields (clean-param etc.) ignored; they do not
                # terminate a group in our subset implementation
                pass
        return obj

    # -- matching ----------------------------------------------------------
    def _select_groups(self, user_agent_token):
        ua = (user_agent_token or "").lower()
        best_specificity = -1
        specific = []
        star = []
        for g in self.groups:
            g_best = -1
            for a in g.agents:
                av = a.strip().lower()
                if av == "*":
                    continue
                if av and (av in ua or ua in av):
                    g_best = max(g_best, len(av))
            if g_best >= 0:
                if g_best > best_specificity:
                    best_specificity = g_best
                    specific = [g]
                elif g_best == best_specificity:
                    specific.append(g)
            elif any(a.strip() == "*" for a in g.agents):
                star.append(g)
        return specific if specific else star

    def _path_query(self, url):
        p = urlparse(url)
        pq = p.path or "/"
        if p.query:
            pq += "?" + p.query
        return unquote(pq)

    def can_fetch(self, user_agent_token, url):
        groups = self._select_groups(user_agent_token)
        if not groups:
            return True
        target = self._path_query(url)
        best_spec = -1
        best_allow = True  # default allow when nothing matches
        matched = False
        for g in groups:
            for rule in g.rules:
                if rule.regex.match(target):
                    if not matched or rule.specificity > best_spec or (
                            rule.specificity == best_spec and rule.allow):
                        matched = True
                        best_spec = rule.specificity
                        best_allow = rule.allow
        return best_allow if matched else True

    def crawl_delay(self, user_agent_token):
        groups = self._select_groups(user_agent_token)
        delays = [g.crawl_delay for g in groups if g.crawl_delay is not None]
        return max(delays) if delays else None


# Backwards-compatible alias used by crawl.py
RobotFileParser9309 = Robots9309
