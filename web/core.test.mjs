// Node tests for the client search core: node --test web/core.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  tokenizeQuery, buildSearchIndex, searchIndex, normalizeRecord, pageKeyOf,
} from './core.mjs';

const rec = (o) => ({
  id: o.id ?? '0'.repeat(15) + String(Math.abs([...JSON.stringify(o)].reduce((a, c) => a + c.charCodeAt(0), 7)) % 10),
  url: o.url,
  canonical_url: o.canonical_url ?? o.url.split('#')[0],
  title: o.title ?? '',
  heading: o.heading ?? '',
  heading_path: o.heading_path ?? [o.title ?? ''],
  snippet: o.snippet ?? '',
  lang: o.lang ?? 'en',
  source: o.source ?? 'python',
  version: 'current',
  license: { id: o.license_id ?? 'PSF-2.0', url: 'https://example.test/lic', attribution: 'X' },
  profile_id: 'a'.repeat(32),
  ...o.extra,
});

const FIXTURES = [
  rec({ id: '1111111111111111', url: 'https://docs.python.org/3/library/asyncio-eventloop.html#run', title: 'asyncio event loop — Python', heading: 'Running the asyncio event loop', heading_path: ['asyncio event loop — Python', 'Running the asyncio event loop'], snippet: 'Run the asyncio event loop with run_until_complete.', source: 'python' }),
  rec({ id: '2222222222222222', url: 'https://docs.python.org/3/library/asyncio-eventloop.html#stop', title: 'asyncio event loop — Python', heading: 'Stopping the loop', heading_path: ['asyncio event loop — Python', 'Stopping the loop'], snippet: 'Stop the event loop gracefully.', source: 'python' }),
  rec({ id: '3333333333333333', url: 'https://docs.python.org/3/library/threading.html', title: 'threading — Thread-based parallelism', heading: 'threading', heading_path: ['threading — Thread-based parallelism'], snippet: 'Python loop iterations in threads; loop loop loop.', source: 'python' }),
  rec({ id: '4444444444444444', url: 'https://developer.mozilla.org/en-US/docs/Web/API/AbortSignal', title: 'AbortSignal — MDN', heading: 'AbortSignal', heading_path: ['AbortSignal'], snippet: 'The AbortSignal interface reports abort events.', source: 'mdn', lang: 'en-us' }),
  rec({ id: '5555555555555555', url: 'https://www.digital.go.jp/policies/mynumber-insurance-card', canonical_url: 'https://digital.go.jp/policies/mynumber-insurance-card', title: 'マイナンバー保険証について', heading: 'マイナンバー保険証', heading_path: ['マイナンバー保険証について'], snippet: 'マイナンバーカードを健康保険証として利用できます。通知を受け取ります。', source: 'digital-agency', lang: 'ja' }),
  rec({ id: '6666666666666666', url: 'https://www.digital.go.jp/policies/notification', canonical_url: 'https://digital.go.jp/policies/notification', title: 'お知らせ一覧', heading: '通知', heading_path: ['お知らせ一覧', '通知'], snippet: '各種通知を掲載しています。', source: 'digital-agency', lang: 'ja' }),
  rec({ id: '7777777777777777', url: 'https://www.rfc-editor.org/rfc/rfc9110.html', title: 'RFC 9110: HTTP Semantics', heading: 'HTTP Semantics', heading_path: ['RFC 9110: HTTP Semantics'], snippet: 'HTTP semantics define the octobre notion of resources.', source: 'rfc' }),
  rec({ id: '8888888888888888', url: 'https://example.test/asynciofoo', title: 'asynciofoo notes', heading: 'asynciofoo', heading_path: ['asynciofoo notes'], snippet: 'asynciofoo asynciofoo', source: 'python' }),
];

const idx = buildSearchIndex(FIXTURES);
const urls = (out) => out.results.map((r) => r.record.url);

test('tokenizeQuery: English, numbers, camelCase, CJK', () => {
  assert.deepEqual(tokenizeQuery('Python asyncio event loop').terms, ['python', 'asyncio', 'event', 'loop']);
  assert.deepEqual(tokenizeQuery('RFC 9110').terms, ['rfc', '9110']);
  assert.deepEqual(tokenizeQuery('AbortSignal').terms, ['abortsignal']);
  assert.deepEqual(tokenizeQuery('通知').terms, ['通知']);
  assert.deepEqual(tokenizeQuery('マイナンバー 保険証').terms, ['マイナンバー', '保険証']);
  assert.deepEqual(tokenizeQuery('  — ').terms, []);
});

test('coverage + phrase: asyncio event loop doc ranks first', () => {
  const out = searchIndex(idx, 'Python asyncio event loop');
  assert.ok(out.results.length >= 1);
  assert.match(urls(out)[0], /asyncio-eventloop/);
  const top = out.results[0];
  assert.deepEqual(top.breakdown.missingTerms, []);
  assert.equal(top.breakdown.coverage.ratio, 1);
  // phrase "event loop" present in the winning heading
  assert.ok(top.breakdown.phraseBonus > 0);
});

test('one result per page by default; maxPerPage=2 allows both sections', () => {
  const one = searchIndex(idx, 'event loop', { limit: 10 });
  const pageHits = one.results.filter((r) => r.pageKey.includes('asyncio-eventloop'));
  assert.equal(pageHits.length, 1);
  const two = searchIndex(idx, 'event loop', { limit: 10, maxPerPage: 2 });
  assert.equal(two.results.filter((r) => r.pageKey.includes('asyncio-eventloop')).length, 2);
});

test('whole-word beats substring-only (asyncio vs asynciofoo)', () => {
  const out = searchIndex(idx, 'asyncio', { limit: 10 });
  assert.match(urls(out)[0], /asyncio-eventloop/);
  const foo = out.results.find((r) => r.record.url.includes('asynciofoo'));
  assert.ok(foo, 'asynciofoo still recalled via substring');
  assert.equal(foo.breakdown.terms[0].fields.title.match, 'substring');
});

test('short Latin query uses substring fallback (as -> asyncio)', () => {
  const out = searchIndex(idx, 'as', { limit: 10 });
  assert.ok(urls(out).some((u) => u.includes('asyncio-eventloop')));
});

test('CJK: 通知 (2 chars) and マイナンバー 保険証', () => {
  const t = searchIndex(idx, '通知');
  assert.ok(urls(t).length >= 1);
  assert.ok(t.results[0].breakdown.matchedTerms.includes('通知'));
  const m = searchIndex(idx, 'マイナンバー 保険証');
  assert.match(urls(m)[0], /mynumber-insurance-card/);
  assert.equal(m.results[0].breakdown.coverage.ratio, 1);
});

test('filters: source and lang (en matches en-us)', () => {
  const bySrc = searchIndex(idx, 'AbortSignal', { source: 'mdn' });
  assert.equal(bySrc.results.length, 1);
  assert.equal(bySrc.results[0].record.source, 'mdn');
  const noSrc = searchIndex(idx, 'AbortSignal', { source: 'python' });
  assert.equal(noSrc.results.length, 0);
  const en = searchIndex(idx, 'AbortSignal', { lang: 'en' });
  assert.equal(en.results.length, 1);
  const ja = searchIndex(idx, 'AbortSignal', { lang: 'ja' });
  assert.equal(ja.results.length, 0);
});

test('breakdown components sum to total', () => {
  const out = searchIndex(idx, 'Python asyncio event loop');
  const b = out.results[0].breakdown;
  const fieldSum = Object.values(b.fieldContributions).reduce((a, x) => a + x, 0);
  const rebuilt = fieldSum + b.coverageBonus + b.phraseBonus + b.proximityBonus + b.positionBonus + b.officialBoost;
  assert.ok(Math.abs(rebuilt - b.total) < 1e-9, `${rebuilt} vs ${b.total}`);
  assert.equal(b.terms.length, 4);
  for (const t of b.terms) assert.ok('title' in t.fields && 'snippet' in t.fields);
});

test('empty query and no-match query', () => {
  assert.deepEqual(searchIndex(idx, '   ').results, []);
  assert.equal(searchIndex(idx, 'zzzzqqqq').results.length, 0);
});

test('deterministic: repeated search returns identical URL order', () => {
  const a = urls(searchIndex(idx, 'loop', { limit: 10 }));
  const b = urls(searchIndex(idx, 'loop', { limit: 10 }));
  assert.deepEqual(a, b);
});

test('normalizeRecord: compact shard reconstruction (hpt/h/hp)', () => {
  const full = {
    id: 'aaaaaaaaaaaaaaaa', url: 'https://example.test/p#s', title: 'Title Here',
    heading: 'Section One', heading_path: ['Title Here', 'Section One'],
    snippet: 'snip', lang: 'en', source: 'python', version: 'current',
  };
  const compact = { i: full.id, u: full.url, t: 'Title Here', hpt: ['Section One'], s: 'snip', l: 'en' };
  const n = normalizeRecord(compact, { source: 'python', version: 'current' });
  assert.deepEqual(n.headingPath, full.heading_path);
  assert.equal(n.heading, 'Section One');
  assert.equal(pageKeyOf(n), 'https://example.test/p');

  const n2 = normalizeRecord({ i: 'b'.repeat(16), u: 'https://example.test/q', t: 'Only', s: '' }, { source: 'rfc' });
  assert.deepEqual(n2.headingPath, ['Only']);
  assert.equal(n2.heading, 'Only');
  assert.equal(n2.source, 'rfc');
});
