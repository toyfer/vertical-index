// web/core.mjs — pure, dependency-free client search core for vertical-index.
//
// This is a browser/Node-shared prototype of the DESIGN §11.3.5 keyword
// scorer (recall from an in-memory inverted index, then deterministic,
// explainable field-weighted rerank). It is NOT the production MCP
// reader and holds no credentials. No external dependencies; importable in
// Node for tests (`node --test web/core.test.mjs`).
//
// Index-only invariant: scoring reads only title / heading / heading_path /
// URL path / snippet (+ source/lang/version metadata). There is no full
// text anywhere in this module or in the generated web index.

export const FIELD_WEIGHTS = Object.freeze({
  title: 6,
  heading: 5,
  heading_path: 3,
  url: 2,
  snippet: 1,
});
export const FIELD_ORDER = Object.freeze(['title', 'heading', 'heading_path', 'url', 'snippet']);
const PHRASE_WEIGHTS = Object.freeze({ title: 3, heading: 2.5, heading_path: 1.5, url: 1, snippet: 1 });

// \u30fc (ー, prolonged sound mark) is Script=Common, not Katakana, so it
// must be listed explicitly or マイナンバー would split after バ.
const CJK_CLASS = '\\p{Script=Han}\\p{Script=Hiragana}\\p{Script=Katakana}\\p{Script=Hangul}\\u30fc';
const CJK_TEST_RE = new RegExp(`[${CJK_CLASS}]`, 'u');

export function normalizeText(value) {
  return String(value ?? '').normalize('NFKC').toLowerCase();
}

export function stripFragment(url) {
  const s = String(url ?? '');
  const i = s.indexOf('#');
  return i === -1 ? s : s.slice(0, i);
}

/** Page identity for the 1-result-per-page collapse: fragment-free URL. */
export function pageKeyOf(record) {
  const r = record ?? {};
  const u = r.canonicalUrl ?? r.canonical_url ?? r.url ?? r.u ?? '';
  return stripFragment(u);
}

function toStringArray(v) {
  if (Array.isArray(v)) return v.map((x) => String(x ?? ''));
  if (v == null || v === '') return [];
  return [String(v)];
}

/**
 * Normalize a canonical long-field record, a camelCase internal record, or a
 * compact web-shard record into one internal shape:
 *   {id,url,canonicalUrl,title,heading,headingPath,snippet,lang,source,
 *    version,profileId,licenseId,lastmod}
 *
 * Compact shard encoding (scripts/build_web_index.py), reconstructed here:
 *  - keys i/u/t/s/l/lm/h, `hp` = full heading_path when its first element is
 *    not the title, `hpt` = heading_path tail when hp[0] === title (the
 *    title is prepended), `h` omitted when heading === heading_path.at(-1).
 *    An absent hp/hpt pair means heading_path was exactly [title].
 */
export function normalizeRecord(input, hints = {}) {
  const r = input ?? {};
  const url = String(r.url ?? r.u ?? '');
  const title = String(r.title ?? r.t ?? '');
  let headingPath;
  if (Array.isArray(r.headingPath)) headingPath = toStringArray(r.headingPath);
  else if (Array.isArray(r.heading_path)) headingPath = toStringArray(r.heading_path);
  else if (Array.isArray(r.hp)) headingPath = toStringArray(r.hp);
  else if (Array.isArray(r.hpt)) headingPath = [title, ...toStringArray(r.hpt)];
  else headingPath = title ? [title] : [];
  let heading = String(r.heading ?? r.h ?? '');
  if (!heading) heading = headingPath.length ? headingPath[headingPath.length - 1] : title;
  const license = r.license && typeof r.license === 'object' ? r.license : null;
  return {
    id: String(r.id ?? r.i ?? ''),
    url,
    canonicalUrl: stripFragment(String(r.canonicalUrl ?? r.canonical_url ?? r.c ?? url)),
    title,
    heading,
    headingPath,
    snippet: String(r.snippet ?? r.s ?? ''),
    lang: String(r.lang ?? r.l ?? hints.lang ?? ''),
    source: String(r.source ?? hints.source ?? ''),
    version: String(r.version ?? r.v ?? hints.version ?? ''),
    profileId: String(r.profileId ?? r.profile_id ?? r.p ?? hints.profileId ?? hints.profile_id ?? ''),
    licenseId: String(r.licenseId ?? r.license_id ?? license?.id ?? hints.licenseId ?? ''),
    lastmod: String(r.lastmod ?? r.lm ?? ''),
  };
}

export function urlPathText(url) {
  const s = String(url ?? '');
  try {
    const u = new URL(s);
    let p = u.pathname || '';
    try { p = decodeURIComponent(p); } catch { /* keep raw path */ }
    return p;
  } catch {
    return stripFragment(s);
  }
}

function ngrams(chars, n) {
  const out = [];
  if (chars.length < n) return out;
  for (let i = 0; i + n <= chars.length; i++) out.push(chars.slice(i, i + n).join(''));
  return out;
}

function camelParts(raw) {
  // AbortSignal -> abortsignal is kept whole by the caller; parts add recall
  // for split queries such as "abort signal".
  const spaced = String(raw)
    .replace(/([a-z0-9])([A-Z])/g, '$1 $2')
    .replace(/([A-Z]+)([A-Z][a-z])/g, '$1 $2');
  return spaced.split(/[^A-Za-z0-9]+/).filter(Boolean).map((p) => p.toLowerCase());
}

/**
 * Analyze one field's text: normalized text, word tokens/sequence, and the
 * recall tokens (words, camel parts, CJK unigrams/bigrams/trigrams, Latin
 * trigrams for substring recall) used to build the inverted index.
 */
function isCjkCodePoint(cp) {
  return (cp >= 0x3040 && cp <= 0x30ff) || (cp >= 0x31f0 && cp <= 0x31ff) ||
    (cp >= 0x3400 && cp <= 0x9fff) || (cp >= 0xf900 && cp <= 0xfaff) ||
    (cp >= 0xac00 && cp <= 0xd7af) || (cp >= 0x20000 && cp <= 0x2fa1f);
}
function isAsciiAlnum(cp) {
  return (cp >= 48 && cp <= 57) || (cp >= 65 && cp <= 90) || (cp >= 97 && cp <= 122);
}
function isSeparatorCodePoint(cp, ch) {
  return cp <= 32 || (cp >= 0x2000 && cp <= 0x206f) || (cp >= 0x3000 && cp <= 0x303f) ||
    (cp >= 0xff01 && cp <= 0xff0f) || (cp >= 0xff1a && cp <= 0xff20) ||
    (cp >= 0xff3b && cp <= 0xff40) || (cp >= 0xff5b && cp <= 0xff65) ||
    '.,;:!?\'"()[]{}<>|/\\@#$%^&*+=~`'.includes(ch);
}

export function analyzeText(text) {
  const nfkc = String(text ?? '').normalize('NFKC');
  const norm = nfkc.toLowerCase();
  const wordList = []; // token sequence (phrase/proximity checks)
  const wordSet = new Set(); // whole-word membership
  const wordCounts = new Map(); // whole-word tf (built once, not per query)
  const indexTokens = new Set();
  const addCjk = (raw) => {
    const term = raw.toLowerCase();
    wordList.push(term);
    wordCounts.set(term, (wordCounts.get(term) ?? 0) + 1);
    wordSet.add(term);
    indexTokens.add(term);
    const chars = [...term];
    for (const ch of chars) indexTokens.add(ch);
    for (const g of ngrams(chars, 2)) indexTokens.add(g);
    for (const g of ngrams(chars, 3)) indexTokens.add(g);
  };
  const addWord = (raw0) => {
    const wholeRaw = raw0.replace(/^[._-]+|[._-]+$/g, '');
    if (!wholeRaw) return;
    const whole = wholeRaw.toLowerCase();
    const pieces = whole.split(/[._-]+/).filter(Boolean);
    for (const p of pieces) {
      wordList.push(p);
      wordCounts.set(p, (wordCounts.get(p) ?? 0) + 1);
    }
    wordSet.add(whole);
    indexTokens.add(whole);
    for (const p of pieces) { wordSet.add(p); indexTokens.add(p); }
    if (/[A-Z]/.test(wholeRaw)) for (const p of camelParts(wholeRaw)) { wordSet.add(p); indexTokens.add(p); }
    for (const p of [...pieces, whole]) {
      if (p.length >= 3) for (const g of ngrams([...p], 3)) indexTokens.add(g);
    }
  };
  // Manual scanner (Unicode-property regexes over every character of every
  // field were measurably slow at index-build time; ranges above cover the
  // same Han/Hiragana/Katakana/Hangul runs for this corpus).
  let i = 0;
  while (i < nfkc.length) {
    const cp = nfkc.codePointAt(i);
    const ch = String.fromCodePoint(cp);
    if (isAsciiAlnum(cp)) {
      let j = i + 1;
      while (j < nfkc.length) {
        const c2 = nfkc.codePointAt(j);
        if (isAsciiAlnum(c2) || c2 === 46 || c2 === 95 || c2 === 45) j++;
        else break;
      }
      addWord(nfkc.slice(i, j));
      i = j;
    } else if (isCjkCodePoint(cp)) {
      let j = i + ch.length;
      while (j < nfkc.length) {
        const c2 = nfkc.codePointAt(j);
        if (isCjkCodePoint(c2)) j += String.fromCodePoint(c2).length;
        else break;
      }
      addCjk(nfkc.slice(i, j));
      i = j;
    } else if (cp >= 128 && !isSeparatorCodePoint(cp, ch)) {
      let j = i + ch.length;
      while (j < nfkc.length) {
        const c2 = nfkc.codePointAt(j);
        const ch2 = String.fromCodePoint(c2);
        if (c2 >= 128 && !isCjkCodePoint(c2) && !isSeparatorCodePoint(c2, ch2)) j += ch2.length;
        else break;
      }
      addWord(nfkc.slice(i, j));
      i = j;
    } else {
      i += ch.length;
    }
  }
  return { norm, wordList, wordSet, wordCounts, wordSeq: ` ${wordList.join(' ')} `, indexTokens };
}

/**
 * Tokenize a query into coverage units.
 *  - NFKC + lowercase, split on punctuation/whitespace.
 *  - Latin/alphanumeric runs are single terms.
 *  - CJK runs are one coverage unit (1 char -> unigram, 2 chars -> the
 *    bigram, >=3 chars -> the whole run; recall uses its bigrams, scoring
 *    verifies the exact substring — the LIKE fallback for short CJK).
 */
export function tokenizeQuery(query) {
  const raw = String(query ?? '');
  const normalized = normalizeText(raw);
  const chunks = normalized.split(/[^\p{L}\p{N}]+/u).filter(Boolean);
  const units = [];
  const seen = new Set();
  const runRe = new RegExp(`[${CJK_CLASS}]+|[^${CJK_CLASS}]+`, 'gu');
  function push(unit) {
    const key = `${unit.kind}:${unit.term}`;
    if (seen.has(key)) return;
    seen.add(key);
    units.push(unit);
  }
  for (const chunk of chunks) {
    for (const m of chunk.matchAll(runRe)) {
      const run = m[0];
      if (CJK_TEST_RE.test(run)) {
        const chars = [...run];
        const grams = chars.length >= 3 ? ngrams(chars, 2) : [run];
        push({ term: run, kind: chars.length === 1 ? 'cjk1' : 'cjk', grams });
      } else {
        const grams = run.length >= 3 ? ngrams([...run], 3) : [];
        push({ term: run, kind: run.length < 3 ? 'short' : 'word', grams });
      }
    }
  }
  return { raw, normalized, units, terms: units.map((u) => u.term) };
}

function countOccurrences(haystack, needle) {
  if (!needle) return 0;
  let count = 0;
  let i = haystack.indexOf(needle);
  while (i !== -1 && count < 20) {
    count++;
    i = haystack.indexOf(needle, i + Math.max(1, needle.length));
  }
  return count;
}

function tfFactor(tf) {
  return tf <= 1 ? 1 : 1 + 0.3 * Math.log(tf);
}

/** Build the in-memory inverted index over normalized records. */
export function buildSearchIndex(inputRecords, hints = {}) {
  const records = (inputRecords ?? []).map((r) => normalizeRecord(r, hints));
  const fieldsByRecord = [];
  const postings = new Map(); // recall token -> record idx[]
  const dfWord = new Map(); // whole-word df
  records.forEach((rec, idx) => {
    const texts = {
      title: rec.title,
      heading: rec.heading,
      heading_path: rec.headingPath.join(' '),
      url: urlPathText(rec.url),
      snippet: rec.snippet,
    };
    const fields = FIELD_ORDER.map((name) => ({ name, weight: FIELD_WEIGHTS[name], ...analyzeText(texts[name]) }));
    fieldsByRecord.push(fields);
    const idxTokens = new Set();
    const words = new Set();
    for (const f of fields) {
      for (const t of f.indexTokens) idxTokens.add(t);
      for (const w of f.wordSet) words.add(w);
    }
    for (const t of idxTokens) {
      let arr = postings.get(t);
      if (!arr) { arr = []; postings.set(t, arr); }
      arr.push(idx);
    }
    for (const w of words) dfWord.set(w, (dfWord.get(w) ?? 0) + 1);
  });
  return { records, fieldsByRecord, postings, dfWord, size: records.length };
}

function idfForUnit(index, unit) {
  const n = index.size;
  let df;
  if (unit.kind === 'word' || unit.kind === 'short') {
    df = index.dfWord.get(unit.term);
  } else if (unit.kind === 'cjk1' || unit.kind === 'cjk') {
    if ([...unit.term].length <= 2) df = (index.postings.get(unit.term) ?? []).length;
    else {
      // Rarest-bigram approximation for a >=3-char CJK run (documented;
      // scoring verifies the exact substring, so this only weights rarity).
      df = undefined;
      for (const g of unit.grams) {
        const c = (index.postings.get(g) ?? []).length;
        if (df === undefined || c < df) df = c;
      }
    }
  }
  if (!df) df = 0;
  return 1 + Math.log(1 + n / (1 + df));
}

function langMatches(recLang, filter) {
  if (!filter) return true;
  const f = String(filter).toLowerCase();
  const l = String(recLang ?? '').toLowerCase();
  return l === f || l.startsWith(`${f}-`);
}

function scoreRecord(index, idx, units, idfs, opts, phraseSubs) {
  const rec = index.records[idx];
  const fields = index.fieldsByRecord[idx]; // FIELD_ORDER-aligned
  const fieldContributions = { title: 0, heading: 0, heading_path: 0, url: 0, snippet: 0 };
  let positionBonusRaw = 0;
  const terms = units.map((unit, ui) => {
    const idf = idfs[ui];
    const fieldResults = {};
    let contribution = 0;
    let matched = false;
    for (let fi = 0; fi < FIELD_ORDER.length; fi++) {
      const name = FIELD_ORDER[fi];
      const f = fields[fi];
      let match = 'none';
      let tf = 0;
      let quality = 0;
      const firstIndex = f.norm.indexOf(unit.term);
      if (unit.kind === 'word' || unit.kind === 'short') {
        if (f.wordSet.has(unit.term)) {
          match = 'whole-word'; quality = 1;
          tf = f.wordCounts.get(unit.term) || 1;
        } else if (firstIndex !== -1) {
          match = 'substring'; quality = 0.35;
          tf = countOccurrences(f.norm, unit.term);
        }
      } else { // cjk / cjk1: exact substring (whole run or unigram)
        if (firstIndex !== -1) {
          match = unit.kind === 'cjk1' ? 'exact-substring' : 'exact-substring';
          quality = unit.kind === 'cjk1' ? 0.8 : 1;
          tf = countOccurrences(f.norm, unit.term);
        }
      }
      const c = match === 'none' ? 0 : FIELD_WEIGHTS[name] * idf * quality * tfFactor(tf);
      fieldResults[name] = { match, tf, contribution: c, firstIndex };
      fieldContributions[name] += c;
      contribution += c;
      if (match !== 'none') {
        matched = true;
        if ((name === 'title' || name === 'heading') && firstIndex === 0) positionBonusRaw += 0.3;
      }
    }
    return { term: unit.term, kind: unit.kind, matched, idf, fields: fieldResults, contribution };
  });

  const matchedTerms = terms.filter((t) => t.matched).map((t) => t.term);
  const missingTerms = terms.filter((t) => !t.matched).map((t) => t.term);
  const ratio = units.length ? matchedTerms.length / units.length : 0;
  const coverageBonus = ratio * ratio * 10;

  let phraseBonus = 0;
  const proximityPositions = [];
  if (units.length >= 2) {
    // Longest contiguous (in query order) subsequence present in a field,
    // scaled by (len-1)/(units-1): "asyncio event loop" inside a 4-term
    // query still earns a partial phrase bonus, a full 2-term phrase the
    // field's full phrase weight. Space-joined matches Latin text,
    // joined matches CJK text (no spaces), wordList matches through
    // punctuation.
    for (let fi = 0; fi < FIELD_ORDER.length; fi++) {
      const name = FIELD_ORDER[fi];
      const f = fields[fi];
      const wordSeq = f.wordSeq;
      let best = 0;
      for (const sub of phraseSubs) { // longest first, precomputed per query
        if (f.norm.includes(sub.spaced) || f.norm.includes(sub.joined) || wordSeq.includes(` ${sub.spaced} `)) {
          best = sub.len;
          break;
        }
      }
      if (best >= 2) phraseBonus += PHRASE_WEIGHTS[name] * ((best - 1) / (units.length - 1));
      const positions = units
        .map((u) => f.norm.indexOf(u.term))
        .filter((p) => p !== -1);
      if (positions.length >= 2) {
        const span = Math.max(...positions) - Math.min(...positions);
        if (span <= 80) proximityPositions.push(2 * (1 - span / 80));
      }
    }
  }
  const proximityBonus = proximityPositions.length ? Math.max(...proximityPositions) : 0;
  const positionBonus = Math.min(0.6, positionBonusRaw);
  const sourceBoosts = opts.sourceBoosts ?? {};
  let officialBoost = 0;
  if (Object.prototype.hasOwnProperty.call(sourceBoosts, rec.source)) officialBoost = Number(sourceBoosts[rec.source]) || 0;
  else if (rec.licenseId && rec.licenseId !== 'unknown') officialBoost = 0.1;

  const fieldSum = terms.reduce((a, t) => a + t.contribution, 0);
  const total = fieldSum + coverageBonus + phraseBonus + proximityBonus + positionBonus + officialBoost;
  const breakdown = {
    total,
    terms,
    matchedTerms,
    missingTerms,
    matched: matchedTerms,
    missing: missingTerms,
    coverage: { matched: matchedTerms, missing: missingTerms, matchedCount: matchedTerms.length, totalCount: units.length, ratio },
    fieldContributions,
    coverageBonus,
    phraseBonus,
    proximityBonus,
    positionBonus,
    officialBoost,
  };
  return { record: rec, score: total, pageKey: pageKeyOf(rec), breakdown };
}

function compareResults(a, b) {
  if (b.score !== a.score) return b.score - a.score;
  const cr = b.breakdown.coverage.ratio - a.breakdown.coverage.ratio;
  if (cr) return cr;
  const ta = normalizeText(a.record.title);
  const tb = normalizeText(b.record.title);
  if (ta !== tb) return ta < tb ? -1 : 1;
  if (a.record.url !== b.record.url) return a.record.url < b.record.url ? -1 : 1;
  if (a.record.id !== b.record.id) return a.record.id < b.record.id ? -1 : 1;
  return 0;
}

/**
 * Search. opts: {limit/topK, source, lang, version, maxPerPage=1, sourceBoosts}
 * Recall: inverted-index postings (whole words, Latin trigrams, CJK
 * uni/bi/trigrams) unioned per unit; 1–2 char Latin units fall back to a
 * substring scan (LIKE-style) over all records. Scoring then verifies real
 * field matches, so broad trigram recall never inflates scores.
 */
export function searchIndex(index, query, opts = {}) {
  const limit = Math.max(1, Math.min(200, Number(opts.limit ?? opts.topK ?? 10) || 10));
  const maxPerPage = Math.max(1, Number(opts.maxPerPage ?? 1) || 1);
  const { units } = tokenizeQuery(query);
  const baseStats = { totalRecords: index.size, candidates: 0, matchedSections: 0, matchedPages: 0 };
  if (!units.length) {
    return { query: String(query ?? ''), units, terms: [], results: [], emptyQuery: true, stats: baseStats };
  }
  const candidates = new Set();
  let needsScan = false;
  for (const unit of units) {
    if (unit.kind === 'short') { needsScan = true; continue; }
    const addPosting = (tok) => { for (const i of index.postings.get(tok) ?? []) candidates.add(i); };
    addPosting(unit.term);
    for (const g of unit.grams) addPosting(g);
  }
  if (needsScan) {
    const shortTerms = units.filter((u) => u.kind === 'short').map((u) => u.term);
    index.records.forEach((rec, idx) => {
      if (opts.source && rec.source !== opts.source) return;
      const fields = index.fieldsByRecord[idx];
      if (fields.some((f) => shortTerms.some((t) => f.norm.includes(t)))) candidates.add(idx);
    });
  }
  const idfs = units.map((u) => idfForUnit(index, u));
  const phraseSubs = [];
  for (let len = units.length; len >= 2; len--) {
    for (let start = 0; start + len <= units.length; start++) {
      const sub = units.slice(start, start + len).map((u) => u.term);
      phraseSubs.push({ len, spaced: sub.join(' '), joined: sub.join('') });
    }
  }
  const scored = [];
  for (const idx of candidates) {
    const rec = index.records[idx];
    if (opts.source && rec.source !== opts.source) continue;
    if (opts.version && rec.version !== opts.version) continue;
    if (!langMatches(rec.lang, opts.lang)) continue;
    const r = scoreRecord(index, idx, units, idfs, opts, phraseSubs);
    if (r.breakdown.matchedTerms.length && r.score > 0) scored.push(r);
  }
  scored.sort(compareResults);
  const matchedPagesSet = new Set(scored.map((r) => r.pageKey));
  const results = [];
  const perPage = new Map();
  for (const r of scored) {
    const c = perPage.get(r.pageKey) ?? 0;
    if (c >= maxPerPage) continue;
    perPage.set(r.pageKey, c + 1);
    results.push(r);
    if (results.length >= limit) break;
  }
  return {
    query: String(query ?? ''),
    units,
    terms: units.map((u) => u.term),
    results,
    emptyQuery: false,
    stats: { ...baseStats, candidates: candidates.size, matchedSections: scored.length, matchedPages: matchedPagesSet.size },
  };
}

