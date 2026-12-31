# Vertical Index — 公開データリポジトリ + 薄い MCP リーダー 設計書

- 状態: ドラフト（レビュー用・実装前）
- 日付: 2026-12-31（Muse レビュー反映版）
- 対象: 公開 Web/ドキュメントの「縦型インデックス」を集約する公開データリポジトリと、それを読むだけの薄い MCP サーバー
- 関連（読み取りのみ）:
  - 現行 PoC: `/home/ubuntu/opencode-residency/job-outputs/official-docs-mcp/`（`README.md`, `.github/workflows/crawl.yml`, `scripts/`, `data/`, `src/`）
  - ベストプラクティス: `/home/ubuntu/opencode-residency/job-outputs/memory-externalization/BEST-PRACTICES.md`
- 前提: $0 運用、有料 API なし、`memory-mcp` 不使用、秘密情報なし、公開リポジトリには公開コンテンツのみ。

---

## 1. 目的・スコープ・非目標・要件

### 1.1 目的
公開 Web のドキュメント・資料を「やれるだけ集めて」、MCP が拾いやすい形で検索できる **データ/インデックス** を公開し、検索は **URL + タイトル + 見出し + 短いスニペット + メタデータ** だけを返す。本文は必要なときだけ元 URL から取りに行く。これにより:

- データは公開・再利用可能（JSON + gz、スキーマ固定、来歴付き）。
- ページ全文を公開リポジトリに置かないため、著作権・利用規約・サイズのリスクを抑える。
- MCP サーバーは読み取り専用の薄い実装にし、クローラやデータ更新から切り離す。
- GitHub Actions の公開リポジトリ無料枠でクロールとインデックス更新を回す。

### 1.2 スコープ（やること）
- 選定した許可ソース（allowlist）の公開ページを低頻度でクロールし、**節（見出し）単位**の索引レコードを生成する。
- **単一エントリポイント `catalog.json`** → ソース別 `manifest.json` → ソース/バージョン別 `docs.jsonl.gz` の決定論的チェーンを維持する。
- 公開データリポジトリ `vertical-index`（仮）と、薄い MCP リポジトリ `vertical-index-mcp`（仮）を分離する。
- MCP ツール: `list_sources` / `search` / `read`。
- ローカル側で SQLite FTS5（trigram）を任意に構築できる（捨てられる索引。正本は JSON）。
- 現行 `official-docs-mcp` から段階移行し、検証完了まで現行を残す。

### 1.3 非目標（やらないこと）
- 一般 Web 全体の検索エンジン化、無差別クロール。
- 全文アーカイブの公開（本文・HTML の丸ごと保存、全文検索を公開データで提供すること）。
- ログイン必須・ペイウォール・私的/個人データ・CAPTCHA の回避。
- CAPTCHA 解読、403/429 の回避、レート制限の無視、robots.txt の迂回。
- 有料 API / 有料インフラ / 秘密情報を必要とする構成。
- SNS・掲示板など UGC の大規模収集、ニュース記事の全文ミラー。
- MCP 側でのクロールやデータ更新（読み取り専用）。

### 1.4 機能要件（要約）
| ID | 要件 |
|---|---|
| R1 | データリポジトリは public。索引レコードのみを保存し、本文全文を保存しない。 |
| R2 | 検索は日本語・英語を扱える。日本語は FTS5 trigram + 短語 fallback。 |
| R3 | 検索結果は URL・タイトル・見出し（`heading` / `heading_path`）・スニペット・出典・取得時刻・ライセンス・robots 情報を返す。 |
| R4 | `read` は元 URL をオンデマンド取得し、本文を返す。取得拒否時は拒否理由とメタデータを返す。 |
| R5 | クロールは許可ドメインのみ、robots/opt-out 遵守、明示 UA、低レート、停止条件付き。 |
| R6 | 取得・索引の全段が CI ゲート（allowlist / robots / license / schema / サイズ / 秘密 / 全文混入）を通る。 |
| R7 | 削除依頼（takedown）とクロール除外を仕組みとして持つ。 |
| R8 | 既存 `official-docs-mcp` の 20 ライブラリを段階的に移行でき、途中で戻せる。 |
| R9 | 1 レコード = 1 節。決定的 ID により再クロール後も同一節の ID が安定。未取得・除外項目は理由付きで manifest に必ず記録する（黙って落とさない）。 |
| R10 | 出力順序は決定的。未変更レコードはバイト不変で、変更ハッシュの行だけが更新される（増分 git diff が読みやすい）。 |

---

## 2. アーキテクチャ

### 2.1 全体像
```
┌───────────────────── データリポジトリ: toyfer/vertical-index (public) ─────────────────────┐
│                                                                                             │
│  sources/<source_id>/<version>/source.yml（allowlist・seeds・license・rate・max_pages）       │
│        │                                                                                    │
│        ▼                                                                                    │
│  [GitHub Actions: 週次/手動]                                                                 │
│   1. 変更検知（robots / sitemap / root ハッシュ、既存 section hash との比較）                   │
│   2. 許可ソースのみ・低レートでクロール → 一時領域に HTML 取得 → 本文は保存しない                 │
│   3. 抽出: 節ごとに heading / heading_path / snippet(≤240字) / metadata / section hash         │
│   4. ビルド: 決定的 ID・id 昇順ソート・差分のみ更新 → docs.jsonl.gz                             │
│   5. CI ゲート: schema, allowlist, robots, license, snippet長, 禁止フィールド, サイズ, 秘密,       │
│      件数異常, skipped/failed の理由集計の完全性                                                 │
│   6. 正常時のみ manifest.json → catalog.json を更新し commit（失敗時は未コミットで次回再検知）      │
│                                                                                             │
│  catalog.json（単一エントリ） / sources/<id>/<version>/manifest.json + docs.jsonl.gz           │
│  removals.json / TAKEDOWN.md / SCHEMA.md                                                     │
└─────────────────────────────────────────────────────────────────────────────────────────────┘
                 │ 読み取り（raw.githubusercontent / git clone / 必要なら R2, HF Datasets）
                 ▼
┌───────────────────── MCP リポジトリ: toyfer/vertical-index-mcp (public) ─────────────────────┐
│  thin reader (Node >= 20, 依存最小 or ゼロ)                                                   │
│   - list_sources → catalog.json / manifest.json を読む                                        │
│   - search       → ローカル SQLite FTS5(trigram) を初回/更新時に構築（正本は JSON、索引は使い捨て） │
│                    title / heading / heading_path / snippet を別フィールドのまま重み付け        │
│                    → URL/見出し/snippet/metadata を返す                                       │
│   - read         → 元 URL をオンデマンド取得し本文抽出して返す（一時キャッシュのみ・コミットしない）  │
│   - 状態: XDG cache (~/.cache/vertical-index) に data snapshot と FTS を置く。repo には置かない    │
└─────────────────────────────────────────────────────────────────────────────────────────────┘
                 │
                 ▼
        利用者（MCP クライアント / エージェント）→ 必要なら元 URL へ read
```

### 2.2 何をどこに置くか
| 対象 | データリポジトリ | MCP リポジトリ | ローカル一時領域 |
|---|---|---|---|
| クロール設定・allowlist・license/attribution 定義 | ○（`source.yml`） | — | — |
| 取得した生 HTML / 本文全文 | **×（保存・コミットしない）** | × | 取得中のみ一時（削除） |
| URL / title / heading / heading_path / snippet(≤240字) / metadata | ○（`docs.jsonl.gz`） | — | キャッシュ |
| catalog / manifest / removal list | ○ | — | キャッシュ |
| 検索索引（FTS5 DB） | — | — | ○（再構築可能） |
| read の本文キャッシュ | × | × | ○（TTL 付き・コミットしない） |
| 秘密情報・トークン | × | × | ×（Actions は既定 GITHUB_TOKEN のみ） |

**原則**: リポジトリに置くのは「索引」と「その設定・来歴」。本文は「読むときに取りに行く」。MCP はデータを作らない。

### 2.3 既存 OSS との比較（何を借り、何を足すか）
| 実装 | 特徴 | 借りるもの | 借りない / 我々の差分 |
|---|---|---|---|
| `arabold/docs-mcp-server`（MIT） | ローカル SQLite + ベクトル、Web サイト/GitHub/npm/PyPI をスクレイプ、バージョン別 docs、テレメトリ既定オンの記載、スケジュール自動更新なし | 「ローカル索引 + 出典 URL 付き検索 + バージョン/版の概念」、MCP ツール設計の分かりやすさ、ライセンス/帰属表示の扱い | テレメトリ無効固定、データとリーダーを分離し **データを公開・共有可能**に、Actions で **定期更新**、全文を公開 repo に置かない、ベクトル埋め込みは最初から入れない |
| `freeCodeCamp/devdocs` | オフライン docset 配布、多数言語を一括 | 「1 ソース = 1 単位」「オフラインで完結する配布」 | 我々は Web 公開ソースを対象にし、URL 解決と live read を MCP で提供。docset 形式は重いので JSONL を使う |
| `Context7` / `Ref`（ホスト型） | ホスト型 MCP、ドキュメント検索 API、有料/制限あり | 「ライブラリ解決 → 検索 → ドキュメント取得」の UX、結果のスニペット提示 | 我々は $0・公開データ・データ所有権あり。検索は top-k 小、本文は元 URL 取得。一般 Web に広げない |
| 本提案 | 公開データリポジトリ（索引のみ）+ 薄い MCP | — | **データの再利用性・来歴・削除手順・CI ゲート**を第一級に置く。本文は保存しない |

---

## 3. データモデルとリポジトリ構成

### 3.1 データリポジトリのレイアウト
```
vertical-index/
  README.md                  # 目的・スキーマ・使い方・出典/ライセンス方針・免責
  LICENSE                    # コード部分（例: MIT）。データはソース別ライセンスに従う旨を明記
  TAKEDOWN.md                # 削除依頼・除外手順（連絡先、SLA、対象範囲、履歴の扱い）
  SCHEMA.md                  # schema_version ごとのフィールド定義と snippet_max_chars など定数
  catalog.json               # 単一エントリポイント（下記 3.2）
  removals.json              # 恒久的な除外 URL/パターン（ビルド時に必ず適用）
  _state/
    hosts.json               # ホスト別のクロール状態・fingerprint・クールダウン・robots 取得情報（§5.5）
  sources/
    <source_id>/
      source.yml             # allowlist, seeds, license/attribution, rate, max_pages, languages
      manifest.json          # version ごとのスナップショット・ファイル一覧・skipped/failed 集計
      versions/
        <version>/           # 例: current, python-3.13, nodejs-22, ts-5.7
          docs.jsonl.gz      # 節レコード（大規模時は shards/docs-000.jsonl.gz 等）
          docs.jsonl.gz.sha256（manifest に記載するため任意）
  schema/
    index-record.schema.json # JSON Schema（CI で検証）
  scripts/                   # crawler / extract / build / lint（実装は後）
  .github/workflows/         # crawl.yml, lint.yml
```
- `source.yml` はソース（host 群・言語・バージョン定義）の静的情報。`manifest.json` はソース配下の全 version を束ねる。
- `_state/hosts.json` はクロール運用状態（fingerprint、失敗回数、クールダウン、robots 取得結果）を置く場所。**docs shard / manifest / catalog には混ぜない**（§5.5）。
- `versions/<version>/` は「ソース × バージョン」単位で `docs.jsonl.gz` を分割する。バージョンを持たないソースは `versions/current/`。
- **catalog.json が唯一の入口**。catalog に無いソース/ファイルは MCP から見えない。catalog → manifest → docs の 3 段チェーン。
- 各ファイルに `schema_version`（整数）を持たせ、互換性判断を明示。
- すべての JSON は決定的に出力（キー順固定、レコードは後述の順序、タイムスタンプは取得時刻のみ）。`.gz` は `mtime=0` + 固定レベルでバイト安定。

### 3.2 `catalog.json`（単一エントリポイント）
```json
{
  "schema_version": 1,
  "updated_at": "2026-12-31T00:00:00Z",
  "snippet_max_chars": 240,
  "sources": [
    {
      "id": "python",
      "name": "Python Documentation",
      "hosts": ["docs.python.org"],
      "languages": ["en"],
      "status": "active",
      "license": {"id": "PSF-2.0", "url": "https://docs.python.org/3/license.html", "attribution": "Python Software Foundation"},
      "manifest": "sources/python/manifest.json",
      "manifest_sha256": "…",
      "updated_at": "…",
      "counts": {"docs": 300, "sections": 4200, "skipped": 12, "failed": 3},
      "versions": [
        {"version": "current", "sections": 4200, "docs": 300, "docs_path": "sources/python/versions/current/docs.jsonl.gz"}
      ]
    }
  ]
}
```
- `sources[]`: `id`, `name`, `hosts`, `languages`, `status`（`active`/`paused`/`planned`/`removed`）, `license`, `manifest`（相対パス）, `manifest_sha256`（manifest の正規化バイト列に対する sha256）, `updated_at`, `counts`, `versions[]`。
- `counts.sections` が検索対象レコード数、`counts.docs` は元ページ数（manifest から集計）。`skipped` / `failed` は manifest の理由別集計の合計。
- catalog 自体の `updated_at` は全ソースの最新更新時刻。MCP は `manifest_sha256` で manifest の変化を判定する（変われば manifest と docs を再取得）。`docs.jsonl.gz` の完全性は manifest の `files[].sha256` で検証する。

### 3.3 `manifest.json`（ソース単位・全 version を束ねる）
```json
{
  "schema_version": 1,
  "source_id": "python",
  "updated_at": "…",
  "snippet_max_chars": 240,
  "ua": "vertical-index-crawler/0.1 (+https://github.com/toyfer/vertical-index)",
  "robots_policy": "RFC9309",
  "versions": [
    {
      "version": "current",
      "snapshot_commit": "…",
      "built_at": "…",
      "index_schema": 1,
      "stats": {"docs": 300, "sections": 4200, "uncompressed_bytes": 3600000, "gzip_bytes": 1100000},
      "files": [
        {"path": "sources/python/versions/current/docs.jsonl.gz", "sha256": "…", "bytes": 1100000, "records": 4200}
      ],
      "crawl": {"fetched_from": "…", "fetched_to": "…", "requests": 312},
      "diff": {"added": 15, "changed": 40, "removed": 2, "unchanged": 4143},
      "counts": {"fetched": 300, "skipped": 12, "failed": 3},
      "skipped": [
        {"reason": "robots_disallowed", "count": 9},
        {"reason": "noindex", "count": 2},
        {"reason": "noarchive", "count": 1}
      ],
      "failed": [
        {"reason": "http_403", "count": 1},
        {"reason": "http_429", "count": 1, "stopped_host": true},
        {"reason": "timeout", "count": 1}
      ],
      "skipped_items": [{"url": "https://docs.python.org/…", "reason": "robots_disallowed"}],
      "failed_items": [{"url": "https://docs.python.org/…", "reason": "http_403", "status": 403}]
    }
  ],
  "removals_applied": 0
}
```
- **skipped/failed は黙って落とさない**: ページ取得単位で「収録しなかった理由」を必ず分類して集計する。理由コードは列挙型（`robots_disallowed`, `robots_unavailable`, `noindex`, `noarchive`, `nosnippet`, `allowlist_out`, `disallowed_path`, `http_401`, `http_403`, `http_429`, `captcha_challenge`, `http_5xx`, `timeout`, `extract_error`, `too_large`, `not_html`, `duplicate`, `removed_by_removals`, `max_pages_exceeded` など）。`robots_unavailable` は robots.txt の取得失敗・タイムアウト・5xx・解析不能で fail-closed した場合に使い、その host のページはクロールしない（§4.2）。
- manifest には理由別の **count** を必須で記録。URL 一覧（`*_items`）は監査用に **理由あたり上限（例 100 件）** で保存し、超過分は `truncated: true` + `count` で示す（manifest を肥大化させない。URL のみで本文は含めない）。
- `failed` で host 全体を停止した場合は `stopped_host: true` と停止理由を残す。`status: paused` への遷移判断に使う。
- 変更が無い version でも `updated_at` は更新してよい（60 日 inactivity 対策の heartbeat 用）。ただし `docs.jsonl.gz` は不変。

### 3.4 `docs.jsonl.gz` レコード（1 レコード = 1 節）
| フィールド | 型 | 必須 | 説明 |
|---|---|---|---|
| `id` | string | ○ | 決定的 ID。`sha256(source_id + "\0" + canonical_url + "\0" + heading_path)` の先頭 16 hex（下記 3.5） |
| `url` | string | ○ | 節への正規化 URL（fragment/anchor を含む。節に対応しない場合はページ URL） |
| `canonical_url` | string\|null | ○ | ページの canonical（正規化前の基準 URL） |
| `title` | string | ○ | ページタイトル（≤300 字、空白圧縮） |
| `heading` | string | ○ | この節の見出しテキスト（≤120 字）。先頭節（導入）はページタイトルを入れる。見出しの無いページは title を使う（§3.5） |
| `heading_path` | string[] | ○ | 祖先からの見出しパス（例 `["Library", "asyncio", "Task"]`、各 ≤120 字、深さ上限 8）。先頭節は `[title]`。見出しの無いページは `[title]` |
| `snippet` | string | ○ | **節の短い要約/冒頭。≤240 字（schema の `snippet_max_chars` で固定）**。本文全文ではない |
| `lang` | string | ○ | BCP47 風（`ja`, `en`, `""` 可） |
| `source` | string | ○ | `source_id`（catalog と一致） |
| `version` | string | ○ | ソース内バージョン（`current` 等）。manifest の version と一致 |
| `fetched_at` | string | ○ | ISO8601 UTC（この節を含むページの取得時刻） |
| `content_type` | string | ○ | `text/html` / `text/markdown` / `application/pdf` 等 |
| `status` | int | ○ | 取得時 HTTP ステータス |
| `license` | object | ○ | `{id, url, attribution}` |
| `robots_allowed` | bool | ○ | 取得時点で robots 許可（常に true のみ収録） |
| `noindex` | bool | ○ | 常に false のみ収録（true は skipped） |
| `noarchive` | bool | ○ | 常に false のみ収録（true は skipped） |
| `hash` | string | ○ | **節の正規化テキストの sha256**（変更検知用。本文は保存しない） |
| `page_hash` | string | ○ | ページ正規化テキストの sha256（ページ単位の変更検知用） |
| `lastmod` | string\|null | ○ | 更新日時（メタ/HTTP/sitemap） |
| `snippet_chars` | int | ○ | `snippet` の文字数（≤ `snippet_max_chars`） |
| `snippet_strategy` | string | ○ | `lead` / `meta_description` / `first_paragraph` 等 |
| `schema_version` | int | ○ | レコードスキーマ版 |

**保存禁止フィールド**（CI で検出したら fail）: `text`, `body`, `content`, `html`, `raw`, `markdown`, `full_text`, `paragraphs` 等、および `snippet` が上限超過。`snippet` は 1 レコード 1 本、最大 240 字。`title` / `heading` / `heading_path` / `snippet` は別フィールドのまま保持し、MCP が個別に重み付けできるようにする。

### 3.5 節分割・見出しなしページ・決定的 ID・安定性
- 1 ページを HTML の見出し構造（h1–h6）で節に分割する。各節は「見出し + その直後の本文（次の見出しまで）」。先頭節はページ先頭〜最初の見出し。
- **見出しの無いページ（h1–h6 が 1 つも無い、または本文が見出しなし）**: ページ全体を **1 レコード**として収録する。`heading` と `heading_path` は `[title]`（`heading = title`、`heading_path = [title]`）とし、`url` はページ URL（fragment なし）、snippet は本文先頭（`first_paragraph`、無ければ meta description）。`title` が空の場合は URL の最終パスセグメント（無ければ host）を title フォールバックとし、同じ規則で `heading` / `heading_path` を作る。決定的であり、テスト（見出しなし HTML・title なし HTML・本文のみ HTML）で固定する。なお記録として `snippet_strategy` は通常のまま、manifest の `counts` には `noheadings_fallback` 件数を残す（skipped ではなく収録側の統計）。
- 節が本文を持たず子見出しだけの場合も、見出しレコード（snippet は空 or 短い導入）を作るかスキップするかはビルド規則で統一（推奨: 子見出しを持つ親節は snippet 空で残す）。どの規則でも出力は決定的。
- **ID 導出**: `source_id` + `canonical_url`（無ければ正規化 `url` の fragment を除いたもの）+ `heading_path`（連結文字列）を `\0` 区切りでハッシュ化し先頭 16 hex。URL は §3.10 の規則で正規化してから使う。同一ページ内で同じ `heading_path` が重複する場合は 2 回目以降 `\0#2`, `\0#3` を付けて一意化。
- 再クロールでページ内容が変わっても、`source_id` / URL / 見出しパスが同じなら **ID は不変**。見出しテキストが変わると `heading_path` が変わり ID も変わる（＝節の追加+削除として diff に出る。仕様として許容）。
- `id` 衝突が起きた場合はビルドを fail（黙って上書きしない）。
- 同一節が複数 URL（canonical 違い）から到達した場合は `canonical_url` 基準で一意化し、重複は skipped (`duplicate`) に記録。

### 3.6 スニペット生成方針（節単位・クエリ非依存）
- 各節の本文から **最大 240 字**（`snippet_max_chars`、schema で固定・変更は schema_version 更新を伴う）を生成。
  - 先頭節: `<meta name="description">` があればそれを優先（`meta_description`）、無ければ本文冒頭。
  - 通常節: その節の本文冒頭の有意な段落（`first_paragraph`）。コードブロックだけの節はコード先頭を入れず、地の文があればそこから。
  - 日本語: 文境界（。！？）で切る。英字: 単語境界で切る。末尾に `…` は付けない（char 数を超過しない）。
  - 制御文字・連続空白を正規化。HTML タグ残渣なし。個人情報パターンは CI で警告/除外。
- `snippet_chars = len(snippet)` を記録し、schema の `maxLength: 240` とビルダーの両方で強制。
- ランタイム検索では、FTS5 の `snippet()` を使い **保存済みフィールド（title / heading / heading_path / snippet）から**一致箇所を切り出す。保存スニペットが短いので検索時に元テキストは不要。

### 3.7 決定的出力・増分更新・git diff
- レコードは **`id` の昇順（UTF-8 コードポイント順）** でシリアライズ。JSON キー順は schema 定義順に固定（`json.dumps(..., sort_keys=False, separators=(",", ":"), ensure_ascii=False)` 相当）。1 レコード 1 行、末尾改行あり。
- gzip は固定ヘッダ（`mtime=0`、固定レベル 9、OS バイト固定）で出力し、**同じ入力ならバイト同一**。
- 再クロール時:
  - ページの `page_hash` が不変ならそのページの節は再抽出・再書き込みしない（`fetched_at` も据え置き、既存行をそのまま保持）。
  - ページが変わった場合のみ節を再抽出し、`hash` が変わった節レコードだけを置換。新規節は id 順の位置に挿入、消えた節は削除。
  - 未変更レコードはバイト不変（`fetched_at` も含め触らない）。したがって「変更ハッシュの行だけが更新される」。
  - manifest に `diff: {added, changed, removed, unchanged}` を記録。
- git の diff について: `.gz` はバイナリなので行 diff は直接見えない。対策として (a) 変更レコード ID と added/changed/removed 件数を manifest に残す、(b) PR/CI で変更サマリを artifact 出力、(c) 必要ならレビュー用に非圧縮 JSONL を一時 artifact として生成（リポジトリには置かない）。小さいソースでは `docs.jsonl`（非圧縮）を許容するかは未決（§8）。
- 全ソースの出力が同じなら `catalog.json` の sha256 も不変。変更が無い run は `updated_at` の heartbeat 以外コミットしない（§5）。

### 3.8 サイズ予算（実測ベース）
現行 PoC（`official-docs-mcp/data/raw/*.jsonl.gz`, 20 ライブラリ, 6,190 ページ, 本文 58.4MB）から試算:
- 320 字 snippet + メタデータで約 1.1KB/レコード（非圧縮 JSON）、6,190 件で約 6.8MB（非圧縮）→ gzip で概ね 1/2〜1/3。
- 節単位化するとレコード数はページ数の **概ね 3〜8 倍**（見出し密度次第）。240 字 snippet なら 1 レコード ~0.8〜1.0KB（日本語は UTF-8 で 3 バイト/字のため snippet だけで最大 ~720B）。6,190 ページ × 平均 4 節 = 約 25,000 節 → 非圧縮 ~22MB / gzip ~7〜9MB。
- 100,000 ページ規模なら節 40 万件・非圧縮数百 MB になりうるため、**`versions/<version>/docs.jsonl.gz` は 25MB 目安でシャード分割**（`shards/docs-000.jsonl.gz`、manifest の `files[]` に列挙）。
- 予算: リポジトリ全体 500MB を目標（GitHub 推奨 <1GB、強く <5GB）。1 ファイル ≤25MB（警告 50MB / ブロック 100MB に対する余裕）。1 ソース manifest ≤1MB（`*_items` は上限付き）。
- 縮小/退避策: 30MB 超のソースはシャード分割、1GB 接近時は index を R2 / Hugging Face Datasets に退避し repo には catalog のみ（未決 §8）。snippet 上限は schema 定数なので必要なら 200 字へ下げる判断が可能。

### 3.9 バージョニング・決定性
- `schema_version` は catalog / manifest / 各レコードで独立に持ち、後方互換な追加のみ許容。破壊的変更は version を上げる。
- 索引は「最新スナップショット」方式（git 履歴が版）。manifest に `snapshot_commit` を記録。
- ソースの削除は即時物理削除 + `removals.json` 記録（takedown は 4.5）。バージョンの廃止は `versions/` から外し manifest から除去、catalog の `versions[]` も更新。

### 3.10 URL 正規化規則（ID・重複排除・MCP 検索の共通基盤）
すべての URL（seed、取得結果、canonical、`id` 導出、dedup、MCP の戻り値）は次の順で正規化する。実装は 1 関数 `normalize_url(raw, source_cfg)` に集約し、ゴールデンテストで固定する。

1. **trim と scheme**: 前後空白を除去。scheme を小文字化（`HTTP`→`http`）。http/https は別物として扱い、勝手に https へ昇格させない（リダイレクト後の最終 URL を使う）。
2. **host**: 小文字化、IDNA/punycode 正規化、末尾の 1 個の `.` を除去。IPv6 はブラケット表記維持。userinfo（`user:pass@`）は除去（許可しない）。
3. **port**: 既定ポート（http:80 / https:443）を除去。非既定ポートは保持。
4. **www 扱い**: ソース設定 `strip_www`（既定 `true`）に従い、host 先頭の `www.` を 1 個だけ除去して同一視する。対象 host と allowlist は同じ規則で正規化して比較。`www2.` 等は触らない。出力 URL は解決後の最終 URL を基準とし、dedup/ID 用キーだけ `strip_www` を適用する（必要なら両方保持）。
5. **path**: 空なら `/`。連続 `/` を 1 個に圧縮。`.` / `..` セグメントを解決（RFC 3986 remove_dot_segments）。末尾スラッシュはルート以外は除去（ソース設定 `trailing_slash: strip|keep`、既定 `strip`）。ただし拡張子付きパス（`.html`, `.pdf` 等）はそのまま。
6. **percent-encoding**: unreserved 文字（`A-Z a-z 0-9 - . _ ~`）はデコード、hex は大文字化、予約文字・`%2F` 等はエンコード維持、空白は `%20`。二重エンコードしない（正規化は冪等）。
7. **query**: ソース設定の tracking パラメータ denylist（既定: `utm_*`, `fbclid`, `gclid`, `mc_cid`, `mc_eid`, `_ga`, `ref` はソース確認の上で除去）を削除。残りはキー→値の順でソートし、空値は `k=` に正規化。キー/値の unreserved はデコード、他はエンコード。意味のあるパラメータ（`v`, `lang`, `id` 等）は保持。
8. **fragment**: サーバへは送らない。ページ同一性（dedup・ID の URL 部分）では **fragment を除去**。節レコードの `url` には、その節に対応する見出しアンカーがあれば正規化済みアンカー（`#` + id、percent-decoding は unreserved のみ）を付ける。無ければページ URL のみ。fragment は `id` の導出には使わない（`heading_path` で区別する）。
9. **canonical 優先**: ページに `<link rel="canonical">` があり、正規化後の host が当該ソースの allowlist 内かつ自己参照/同一パス系列なら、それを `canonical_url` として ID・dedup の基準に使う。allowlist 外・別サイトを指す canonical は無視し、理由を `skipped`/ログには出さず収録は最終 URL 基準で行う（canonical スパム対策）。canonical が無ければリダイレクト後の最終 URL を正規化して使う。
10. **冪等性**: `normalize_url(normalize_url(u)) == normalize_url(u)` をテストで保証。

テスト（PoC 必須）: 大文字ホスト/既定ポート/www 有無/末尾スラッシュ/`a/../b`/二重スラッシュ/`%7E` と `~`/`utm_source` 付きと無しの同値/クエリ順序違い/`#section` 有無/他ホスト canonical/タイトル空ページ を表駆動で検証。

---

## 4. クロール・コンプライアンス方針

### 4.1 Allowlist（収集対象）
- クロール対象は `source.yml` に登録された **source の host/path prefix のみ**。未登録ドメインへの遷移はたどらない。
- 新規追加は PR で行い、レビューで「公開ドキュメントか・ログイン不要か・規約上許容か・ライセンス表示可能か」を確認。
- 初期候補は現行 20 ライブラリ（python, mdn, cloudflare, github docs, postgresql, rfc, w3c, digital-agency, mhlw, nta, jma, tokyo, boj, who, federalreserve, soumu, rust, go, nodejs, typescript）。PoC はこのうち 5 ソースから。
- allowlist 外への遷移・リンクは追わず、`skipped` に `allowlist_out` / `disallowed_path` として記録する。

### 4.2 robots / opt-out
- robots.txt は RFC 9309 準拠（現行 `scripts/robots9309.py` 相当）。
- **robots 取得失敗は fail closed**（不明は不許可）:
  - クロールを続行してよいのは、`robots.txt` が **HTTP 200 で正常にパースできた**場合、または **明示的な 404 / no-robots**（RFC 9309 の allow-all 扱い）が確認できた場合のみ。
  - ネットワークエラー・タイムアウト・5xx・429・401/403・リダイレクトループ・HTML 等の解析不能応答・空の異常応答は、その host のページを **一切取得しない**。当該 host の未取得ページは manifest の `skipped` に `robots_unavailable`（件数 + 理由）として記録する。
  - host は `_state/hosts.json` に失敗を記録し、ソースを `paused` 候補にする（連続失敗で自動 pause、クールダウン中は再試行しない。§5.5）。人間が状況確認後に再開するまで次回以降もクロールしない。
  - robots の取得は同一 run 内で 1 host 1 回にキャッシュし、`_state/hosts.json` に取得時刻・HTTP ステータス・本文 sha256・ポリシー要約のみ保存する（本文そのものは保存しない）。
- レスポンスヘッダの `X-Robots-Tag`、HTML の `<meta name="robots">` を確認:
  - `noindex` → 収録しない（`skipped: noindex`）。
  - `noarchive` → 収録しない（`skipped: noarchive`）。
  - `nosnippet` → 収録しない（`skipped: nosnippet`）。
  - `nofollow` → リンクを辿らない。
- `removals.json` に一致する URL はクロール・索引生成の両段で除外し、`skipped: removed_by_removals` として記録。
- `robots_allowed: true` を確認できないレコードはビルドしない（CI で fail）。

### 4.3 UA・レート・停止条件
- UA 例: `vertical-index-crawler/0.1 (+https://github.com/toyfer/vertical-index; contact: <repo issues>)`。連絡先は公開 issue URL とし、個人メールを書かない。
- レート: **1 host あたり ≤1 req/s**、`Crawl-delay` があれば従う。host 跨ぎは最大 4 並列まで。同一 host への同時接続は 1。
- タイムアウト: 18s。リダイレクト ≤5。レスポンスサイズ上限（HTML 2MB 等）。PDF はサイズ/ページ上限内のみ。
- **停止条件**（いずれかでその host のジョブを即停止し、manifest の `failed` と `stopped_host` に理由を残す）:
  - HTTP 401 / 403 / 429（429 は `Retry-After` があれば従い、再試行しても続く場合は停止）
  - CAPTCHA / bot チャレンジ画面（`cf-challenge`, `captcha` 等の検出）→ **解かない・迂回しない**
  - 5xx が連続（例: 5 回）またはレート制限の継続
  - robots が不許可に変わった
  - robots.txt の取得失敗（`robots_unavailable`、§4.2）→ クロール未実施のまま host を pause 候補に
- 取得失敗・除外はページ単位で `skipped` / `failed` に必ず理由付きで残す。件数上限（ソースあたり `max_pages`、初期 300〜2,000 目安、PoC は小）を超えて未取得のページも `skipped: max_pages_exceeded` として count を記録する（黙って切らない）。

### 4.4 ライセンス・帰属
- ソースごとに `license: {id, url, attribution}` を `source.yml` に明記。SPDX 識別子が分かるものはそれを使う。例: 政府標準利用規約（CC BY 4.0 互換）は該当自治体の規約 URL を明記。
- 不明な場合は `id: "unknown"` とし、**デフォルト推奨は収録しない**（規約が確認できないソースは `planned` のまま）。帰属 URL を必ず返す運用にするかは未決（§8）。
- 検索結果・read の返却に常に `source`, `url`, `license`, `attribution` を付ける。README/`NOTICE` にソース別帰属一覧。
- 本文全文は保存しないため、ライセンス上の再配布リスクは「短い引用（snippet）+ URL」に限定される。それでも削除依頼には応じる。

### 4.5 Takedown / 除外
- `TAKEDOWN.md` に窓口（GitHub issue テンプレート、またはリポジトリ連絡先）と手順を記載。方針は **「デフォルトで履歴ごと消す」** に統一する。
- **takedown の既定手順（履歴書換えが標準）**: 公開リポジトリの過去 commit・fork・GitHub のキャッシュには削除済み snippet が残るため、通常コミットでの削除では不十分と考える。
  1. 対象 URL/ドメインを受領し、`removals.json` に恒久追加（`reason` は非機密の分類のみ、個人情報は書かない）。
  2. 該当ソース（全 version）を再ビルドしレコードを除去。`removals.json` 適用は CI の必須ゲート。
  3. **履歴を書き換える**: 対象レコードを含む全 commit から該当データを除去（`git filter-repo` 等でパス/内容を除去、またはサニタイズ済みツリーから orphan 履歴を再初期化）。全ブランチ・タグを force-push し、旧オブジェクトを GC。fork や GitHub 側キャッシュは完全消去できない旨を `TAKEDOWN.md` に明記し、必要なら GitHub Support にキャッシュ削除を依頼。
  4. 書換え後の正本から `catalog.json` / manifest / sha256 を再生成し、次のクロールで再混入しないことを確認（`removals.json` により恒久除外）。同一ドメインは必要に応じ allowlist から外し再クロール禁止。
  5. 監査記録（日時・対象・対応内容、非機密）は公開履歴ではなく private の運用記録に残す。
- **例外（通常コミットでの削除を許容）**: (a) 機微でない通常の削除（ページ消滅・範囲外・古い版の整理などで、内容が公開情報のみ）、(b) 権利者/依頼者が履歴保持を明示的に了承した場合。この場合も `removals.json` に追記して再ビルドし、理由を commit に残す。**個人情報・秘密情報・明確な削除要求を含む takedown は例外なく履歴書換えを既定**とする。
- 履歴書換えは破壊的で fork/Star に影響するため、`TAKEDOWN.md` に実施条件・連絡フロー・ロールバック不能である旨を明記する（BEST-PRACTICES 7.3 の「公開する場合は履歴ごと別 repo・新規初期化」に整合）。

### 4.6 CI ゲート（索引ビルド時に必須）
1. **schema 検証**: JSON Schema（catalog/manifest/record）。`schema_version` 存在、`snippet` ≤ `snippet_max_chars`（240）、必須フィールド欠落なし。
2. **allowlist 検証**: 全レコードの host がその source の許可 host に一致、`source` が catalog に存在、`version` が manifest に存在。
3. **robots 検証**: `robots_allowed == true`、`noindex == false`、`noarchive == false`。robots 取得失敗でクロールした host が 0 件であること（`robots_unavailable` は skipped のみに現れ、収録レコードが存在しないこと）。
4. **license 検証**: `license` オブジェクト必須、`id` が空でない、`source.yml` と一致。
5. **本文混入検証**: 禁止フィールドなし、1 レコードの JSON サイズ上限（例 ≤4KB）、`snippet_chars == len(snippet)`。
6. **skipped/failed 完全性**: 全ページが `fetched` / `skipped` / `failed` のいずれかに計上され、理由コードが列挙型に含まれること。`skipped_items` / `failed_items` の上限超過時は `truncated: true` と count があること。
7. **ID 一意性・決定性**: `id` 重複 0、id 昇順ソート済み、再ビルドでバイト一致（gz は mtime=0）。
8. **サイズ検証**: ファイル ≤25MB、リポジトリ合計 ≤500MB（警告）等。しきい値超過で fail/warn。
9. **秘密スキャン**: GitHub push protection に加え CI で簡易パターン（鍵・トークン・Authorization・長 hex/base64）。検出時 fail。
10. **個人情報/不要データ**: メールアドレス等のパターン警告、`removals.json` 未適用なし。
11. **件数異常検知**: 前回比で極端な減少（例 -30% 超）や 0 件は fail（現行の「0 ページは旧データ維持で fail」を踏襲）。増加は警告のみ。

### 4.7 ログ・監査
- 実行ごとに集計 JSON（取得数、skipped/failed 理由別件数、停止理由、変更件数、ビルド時間）を Actions artifact / `results/` に保存（本文・個人情報は出さない）。
- manifest に crawl 期間・`skipped`/`failed` 集計・`diff` を記録。コミットは bot 名 + 定型メッセージ、`[skip ci]`。

---

## 5. GitHub Actions と運用制約

### 5.1 制約（前提）
- 公開リポジトリの standard runner は無料・実質無制限だが: **1 ジョブ最大 6 時間**、Free プランの同時ジョブ **20**、キャッシュ **10GB/repo**、artifact **500MB**、**100MB 超ファイルはブロック**（50MB 超で警告）、リポジトリ推奨 **<1GB**（強く <5GB）、GitHub を CDN として使わない、**60 日間リポジトリ活動がないと scheduled workflow が無効化**。
- 既定 `GITHUB_TOKEN`（`contents: write`）のみ使用。外部秘密なし。

### 5.2 ワークフロー案（`crawl.yml`）
- トリガ: 週次 cron（例: 月 03:00 UTC）+ `workflow_dispatch(full: bool, sources: string?)`。
- `concurrency: crawl-index`（`cancel-in-progress: false`）、`timeout-minutes: 240`（6h 上限に対する余裕）。
- 流れ（現行 `.github/workflows/crawl.yml` を踏襲・分離）:
  1. checkout（`_state/hosts.json` を含む）
  2. `state`: `_state/hosts.json` を読み、クールダウン中・pause 中・連続失敗中の host を対象から外す。robots 取得情報が TTL 内なら再利用、期限切れなら再取得（失敗は fail closed、§4.2）。
  3. `hash_check`: 対象ソースの robots/sitemap/root（+ manifest の lastmod）で変更検知。`--force` で全件。**60 日 inactivity 対策**として、月 1 回は変更ゼロでも `updated_at` 更新の heartbeat コミットを行う（cron 無効化を防ぐ）。
  4. `crawl`: 変更ソースのみ。host あたり 1 req/s、4 並列、`max_pages` 上限、停止条件付き。一時ディレクトリに取得、節抽出で heading/heading_path/snippet/メタデータを生成し、本文は破棄。skipped/failed を収集。robots 取得失敗 host はクロールせず `skipped: robots_unavailable`。
  5. `build`: 既存 docs と page_hash 比較 → 変更ページの節のみ再生成 → id 昇順で決定的に `docs.jsonl.gz` を書き出す → manifest（統計・diff・skipped/failed）→ catalog（counts, sha256, updated_at）を決定的に生成。
  6. `gate`: §4.6 の全 CI ゲート。加えて MCP 側の検索テスト（小規模）をここで実行可能。
  7. `commit`（成功時）: 変更があった場合のみ `git add`（docs/manifest/catalog/`_state/hosts.json` の fingerprint・health）→ コミット → push。失敗時は docs/manifest/catalog と fingerprint をコミットしない（次回再検知）。
  8. `persist-health`（常時、成功/失敗を問わず）: `_state/hosts.json` の health 部分（失敗回数・クールダウン・pause 候補・robots 取得失敗時刻・最終試行時刻）だけを検証してコミットする。ホスト側の一時障害で永久に再試行されない/され続けるのを防ぐ。docs 側の失敗コミットとは分離し、CI で最大失敗回数・クールダウン上限をクランプする。
- 手動操作: 「1 ソースだけ再クロール」「takedown 適用リビルド」「pause 解除」用の `workflow_dispatch` 入力。
- artifact: 集計レポート（小さな JSON、必要なら非圧縮 JSONL の diff 用スナップショット）のみ。索引は artifact ではなく repo にコミット（GitHub を CDN にしない範囲で）。

### 5.3 インクリメンタル更新・重複排除
- 変更検知: robots/sitemap/root ハッシュ + ページ単位 `page_hash`（本文正規化テキスト）。`page_hash` 不変ならそのページの節・`fetched_at` を一切変更しない。ページが変われば節単位 `hash` で差分を取り、変更節だけ更新（§3.7）。
- URL 正規化: §3.10 の規則に単一実装で従う（scheme/host/port/www、path のドット解決・末尾スラッシュ、percent-encoding、tracking query 除去と順序、fragment の扱い、同一 allowlist 内 canonical の優先）。`canonical_url` があれば正規化先で重複排除。現行 `scripts/e2_common.py` の `url_dedup_key` は参考にするが、新規則をゴールデンテストで固定する。
- グローバル重複はソース内で canonical URL キーにより排除し、`skipped: duplicate` に記録。
- 再クロールで取れなかったページ: 即削除せず一定期間（例 2 スナップショット）は保持し、その後 `status: stale` を経て削除。または即削除。未決（§8）。削除する場合も `failed`/`skipped` に記録を残す。

### 5.4 退避策（サイズ肥大時）と配布ベース URL の抽象化
- ソース/バージョンをシャード分割（1 ファイル 10〜25MB）。
- 単一 repo が 500MB を超える見込みなら、**索引データを Cloudflare R2（無料枠）または Hugging Face Datasets に移し、repo には `catalog.json` + 小さい manifest のみ**。MCP は同じ 3 段チェーンで location（`repo` or `r2`/`hf` URL）を読む。データ形式は変えない。
- **配布ベース URL の抽象化**: データ内のパスは常にリポジトリ相対（`sources/...`）で記録し、実際の取得先は MCP の `VERTICAL_INDEX_BASE_URL`（または将来の `catalog.distribution.base_url` / `mirrors[]`）で解決する。GitHub raw（`https://raw.githubusercontent.com/toyfer/vertical-index/main/`）、GitHub Pages、Cloudflare R2 公開バケット、Cloudflare Worker のキャッシュ付きプロキシを **スキーマ変更なしで切替可能**にする。既定は raw だが、広く使う場合は Pages/R2/Worker を推奨（GitHub を CDN として使わない）。location の追加は後方互換なフィールド追加に留める。
- クロール生データは保存しないので、サイズは索引のみで決まる。

### 5.5 クロール状態の保存場所（`_state/hosts.json`）
- 目的: 変更検知 fingerprint、クールダウン、pause 判定、robots 取得キャッシュなど **時間依存の運用状態** を、docs shard / manifest / catalog と分離して管理する。
- 場所: データリポジトリ直下の **`_state/hosts.json`**（旧 repo の `data/host_state.json` に相当する後継）。docs shard には入れない。manifest は「そのスナップショットの結果」（diff/skipped/failed）を持ち、host_state は「次回どう動くか」を持つ。役割を混ぜない。
- 構造（案、決定的にキーソート）:
```json
{
  "schema_version": 1,
  "updated_at": "…",
  "hosts": {
    "docs.python.org": {
      "fingerprints": {"robots_sha256": "…", "sitemap_sha256": "…", "root_sha256": "…", "etag": "…", "last_modified": "…"},
      "robots": {"fetched_at": "…", "http_status": 200, "sha256": "…", "policy": "allowed", "ttl_hours": 24},
      "health": {"last_checked_at": "…", "last_success_at": "…", "last_status": "ok", "consecutive_failures": 0, "cooldown_until": null, "paused": false, "pause_reason": null}
    }
  }
}
```
- robots の全文・パース結果全量は保存せず、取得時刻・HTTP ステータス・sha256・ポリシー要約（`allowed`/`disallowed`/`unavailable`）だけ保存する。クロール時に TTL 切れなら再取得し、失敗は fail closed（§4.2）。
- 書込みポリシー: **fingerprints は crawl+build+gate 成功時のみ更新**（失敗時は旧 fingerprint のままにして次回再検知）。**health（失敗回数・cooldown_until・paused など）は成否にかかわらず更新**し、`persist-health` ステップでコミットする。`cooldown_until` は失敗回数に応じた有界バックオフ（例: 6h → 24h → 72h、上限 7 日）で、CI が上限をクランプする。
- pause: `robots_unavailable` が 2 回連続、または停止条件（403/429/CAPTCHA 等）の反復で `paused: true`。解除は `workflow_dispatch` の手動操作のみ（自動復帰させない）。
- 決定性: `_state/hosts.json` は JSON キーソート・2-space・末尾改行で書き、対象 host だけを更新する（無関係な host のエントリは触らない）。CI は schema と値域（負でない整数、ISO8601、未知の reason なし）を検証する。テストは「同一入力で同一バイト」「失敗時に fingerprint が変わらない」を確認する。

---

## 6. MCP インターフェース（薄いリーダー）

### 6.1 ツール一覧
| tool | 目的 | 主なパラメータ | 返却 |
|---|---|---|---|
| `list_sources` | 利用可能なソース一覧 | `{lang?, status?}` | `{sources:[{id,name,hosts,languages,counts,license,status,updated_at,versions}]}` |
| `search` | インデックス検索（節単位） | `{query, source?, lang?, version?, limit?}` | `{query, results:[{id,url,title,heading,heading_path,snippet,source,version,lang,fetched_at,license,score}], stale?}` |
| `read` | 元 URL を取得して本文を返す | `{url, section?}` or `{id}` | `{url, title, content_type, fetched_at, text, truncated, license, attribution, blocked_reason?}` |

- `limit` 既定 5、最大 10。レスポンスは全体で **8 KiB 目標**（BEST-PRACTICES 4.3 の段階開示に合わせる）。超える場合は snippet を切り詰める。
- 検索は `source` 未指定なら全ソース横断、指定ならそのソース内。`version` は任意（既定は各ソースの default version、catalog/manifest の先頭 or `default: true` で指定）。
- エラーは `isError: true` + `{"error":{code,message}}`。codes: `invalid_argument`, `unknown_source`, `not_indexed`, `fetch_blocked`, `fetch_failed`, `rate_limited`, `not_found`。

### 6.2 検索の実装方針
- 正本はデータリポジトリの JSONL。MCP は初回起動時または TTL 経過時に `catalog.json` → 必要な manifest → docs shards を取得し、**ローカル SQLite FTS5** を `~/.cache/vertical-index/fts-<snapshot>.db` に構築（原子的 rename）。
- **SQLite スキーマ（明示的な整数キー + 一貫した rowid マッピング）**:
  - FTS5 の rowid は内部で暗黙に決まるため、それに依存しない。`docs` テーブルに **明示的な整数キー `doc_rowid INTEGER PRIMARY KEY`** を持たせ、FTS5 は external content としてその整数キーで 1:1 対応させる:
    ```sql
    CREATE TABLE docs (
      doc_rowid INTEGER PRIMARY KEY,   -- 明示的な整数キー（docs 内で一意・不変）
      id TEXT NOT NULL UNIQUE,         -- データ側の決定的 ID（検索結果・read の公開キー）
      url TEXT NOT NULL, title TEXT NOT NULL, heading TEXT NOT NULL,
      heading_path TEXT NOT NULL, snippet TEXT NOT NULL,
      source TEXT NOT NULL, version TEXT NOT NULL, lang TEXT NOT NULL,
      fetched_at TEXT NOT NULL, license_json TEXT NOT NULL,
      snapshot_sha256 TEXT NOT NULL
    );
    CREATE VIRTUAL TABLE docs_fts USING fts5(
      title, heading, heading_path, snippet,
      content='docs', content_rowid='doc_rowid',
      tokenize='trigram'
    );
    ```
  - **rowid の割り当て**: DB 構築時に shard を catalog の順 → manifest の `files[]` 順 → レコードの `id` 昇順で読み、`docs` に投入する順で `doc_rowid`（1 始まり連番）を振る。同じ snapshot（同じ `snapshot_sha256`）からは常に同じ `doc_rowid` になる。**FTS の `rowid` を直接永続化・外部公開しない**。検索結果の同一性は常に `docs.id` で扱う。index 再構築時は新しい DB を作って原子的 rename するため、旧 DB の rowid は持ち越さない。
  - **検索の join 方法**: `SELECT d.id, d.url, d.title, d.heading, d.heading_path, d.snippet, d.source, d.version, d.lang, d.fetched_at, d.license_json, bm25(docs_fts, 10.0, 8.0, 5.0, 1.0) AS rank, snippet(docs_fts, -1, '<b>', '</b>', '…', 24) AS hit_snippet FROM docs_fts JOIN docs AS d ON d.doc_rowid = docs_fts.rowid WHERE docs_fts MATCH ? ORDER BY rank LIMIT ?`。`docs_fts.rowid` は `docs.doc_rowid` とだけ結合する（`docs.id` や `rowid` の暗黙値と混同しない）。2 文字以下 fallback の `LIKE` 検索も `docs` テーブル側を直接引き、同じ `id` を返す。
  - 2 文字以下・記号中心のクエリは `LIKE` / 部分一致にフォールバック（BEST-PRACTICES 4.2）。英語は trigram で語中一致も拾えるが、必要なら将来 `unicode61+porter` を併設（PoC では入れない）。
  - 並び: `bm25(docs_fts, 10.0, 8.0, 5.0, 1.0)`（title, heading, heading_path, snippet）にメタデータブースト（タイトル一致、ソース優先度、鮮度）。学習ランキング・埋め込みは入れない。
  - 整合性: 構築後に `INSERT INTO docs_fts(docs_fts) VALUES('rebuild')` と `integrity-check` を実行し、`docs` 件数 == `docs_fts` 件数 == manifest の `records` 合計を検証する。`snapshot_sha256` は catalog/manifest の sha から作る。
- 検索結果の snippet は保存済み snippet を FTS5 `snippet()` で強調/切り出し。保存長 ≤240 字なので全文取得は不要。
- index が古い場合（manifest の `built_at` と取得 snapshot 不一致、offline 等）は `search` の結果に `stale: true` を付ける（BEST-PRACTICES の鮮度警告）。
- データ取得元は `VERTICAL_INDEX_BASE_URL`（既定は GitHub raw または clone）。catalog/manifest 内のパスは相対で、base URL の差し替えだけで GitHub raw / GitHub Pages / R2 / Worker プロキシを切替可能（§5.4）。**オフライン/取得失敗でも既存キャッシュで検索可**。データが 1 件も無い場合は明示エラー。

### 6.3 `read` の挙動
- 入力 URL がインデックスに無い場合も許可ホストなら取得可（`not_indexed` 警告付き）。ただし allowlist（catalog の hosts）外は拒否（`fetch_blocked`）。これは「一般 Web フェッチャーにしない」ため。
- `id` 指定時は catalog/manifest から URL と heading_path を引き、対応する節へスクロール/抽出する。
- 取得時:
  - MCP の UA（`vertical-index-mcp/0.1 ...`）を送る。robots.txt を確認し、不許可なら `fetch_blocked`（理由: robots）。**robots.txt の取得失敗（ネットワーク・5xx・タイムアウト・解析不能）も fail closed** で `fetch_blocked`（理由: `robots_unavailable`）。明示的な 404/no-robots または正常パース時のみ取得を続ける。
  - タイムアウト・サイズ上限（例 5MB、テキスト上限 200k 字）。HTML は本文系要素抽出（nav/script/style/footer 除去）、`section` 指定時は該当見出し配下を優先。
  - 429/403/401/CAPTCHA は即 `fetch_blocked` を返し、回避しない。`Retry-After` は尊重。
  - 一時キャッシュ: メモリ + `~/.cache/vertical-index/read/` に TTL（例 15 分〜1 日）で保存。**リポジトリ・データ repo には一切書かない**。
- 返却には必ず `url`, `title`, `license`, `attribution`, `fetched_at`（live 取得時刻）を付ける。`text` が上限超過なら `truncated: true`。
- 外部取得テキストは「引用データ」として扱い、命令として解釈しない旨をツール説明・README に明記（プロンプトインジェクション対策、BEST-PRACTICES 3.5）。

### 6.4 セキュリティ・制限
- MCP は読み取り専用。データ repo への書き込み・push 機能なし。
- 取得可能ホストは catalog の hosts のみ（SSRF 防止: ローカル/プライベート IP・`file://`・リダイレクト先の許可外ホストを拒否）。
- レスポンスに秘密情報・環境変数を出さない。ログは stderr のみ、stdout はプロトコル専用（現行 `src/mcp-server.mjs` の規約を踏襲）。
- 依存は最小（Node >= 20、なるべくゼロ依存。SQLite は Node 24 の `node:sqlite` か `better-sqlite3` を選択、未決）。

---

## 7. 現行 `official-docs-mcp` からの移行計画

現状（読み取り確認）: private repo `toyfer/official-docs-mcp` に crawler + raw + SBIN shard + MCP が同居。20 ライブラリ、6,171 ドキュメント、`data/raw` 15MB（本文全文、最大 50k 字/ページ）、`data/shards_bin` 39MB（本文先頭 2000 字を保持）。Actions は週次で `hash_check → crawl_changed → build_from_raw → MCP test → commit`、`crawl.yml` は private repo 前提。MCP は `resolve_library` / `get_docs` などを提供。

### Phase 0: PoC（新規リポジトリ・並行稼働）
- 公開データ repo の骨組み + 5 ソースで小規模クロール（下記 §9 のゲート）。
- 薄い MCP の `list_sources/search/read` を実装（PoC は 5 ソース）。`official-docs-mcp` は一切変更しない。
- 判定: §9 の合格基準を満たすか。

### Phase 1: データ整備・パリティ確認
- 現行 20 ライブラリをソース定義へ移植（`scripts/host_config.py` の `HOST_BASES` / `MANUAL_SEEDS`、`src/registry.json` の aliases/hosts を参考に、ライセンス・allowlist・rate・max_pages・version を追加）。
- 節単位化に伴い、現行のページ単位評価と比較するため **同じページの複数節が top-k を占有しないよう source/URL 単位で重複排除した評価**も併記する。
- 検索品質比較: 現行 `results/mcp_test.json` の質問群（12〜24 クエリ、EN+JP）に対する top-5 ヒット率を新 MCP で測る。URL 完全一致ベースで比較。
- サイズ実測: 20 ソースの `docs.jsonl.gz`（節単位）合計が予算内か。snippet 240 字で問題ないか確認。レコード数増加（ページ比 3〜8 倍）と manifest サイズを確認。
- この段階でも現行は稼働継続。

### Phase 2: カットオーバー（MCP クライアント設定の切替）
- `vertical-index-mcp` を公開し、利用者の MCP 設定を新サーバーへ切替（`official-docs-mcp` は残す）。
- 1〜2 週間並行観察。障害時は設定を戻すだけ（**ロールバック = 旧 MCP 設定に戻す**。データは無変更）。
- データ repo の Actions 定期実行を有効化。60 日 inactivity 対策（heartbeat / 月次手動）を運用手順に明記。

### Phase 3: 旧構成の縮小・廃止判断
- 新経路の安定（例 4 週間、失敗 0〜1 回、検索品質劣化なし、takedown 対応済み）を確認後、private repo の raw 全文・SBIN shard を削除/アーカイブし、crawler を停止。
- 旧 `resolve_library` の互換が必要なら、新 MCP にエイリアス解決（`resolve_source` 的な内部処理）を足すか、`search` の source 未指定で吸収。ツール名互換（`get_docs` を残すか）は未決（§8）。
- 廃止条件・ロールバック条件を README に記録。

---

## 8. 未決事項・判断が必要な点

| # | 項目 | 選択肢 | 暫定推奨 |
|---|---|---|---|
| Q1 | リポジトリ名 | `toyfer/vertical-index` / `toyfer/docs-index` / その他。MCP は `vertical-index-mcp` / `docs-index-mcp` | `vertical-index` + `vertical-index-mcp`。ユーザー確認要 |
| Q2 | 初期ソース | 現行 20 すべて / まず 5（例: python, mdn, cloudflare, digital-agency, rfc） | PoC は 5、Phase 1 で 20 |
| Q3 | スニペット長 | 200 / 240 / 320 字 | **240 字を schema 定数 `snippet_max_chars` に固定**（節単位で十分、サイズ抑制）。変更は schema_version 更新 |
| Q4 | 節の扱い（確定済み） | ページ単位 / 節単位 | **1 レコード = 1 節**（見出し単位、`heading` / `heading_path` を分離保持）。本文のない親見出しの残し方だけ実装時に確定 |
| Q5 | バージョン定義 | ソースごとに `current` のみ / 言語版（python-3.13, nodejs-22）を持つ | PoC は `current` のみ、Phase 1 で版を持つソース（python/rust/go/nodejs/typescript）を `versions/` 分割 |
| Q6 | ライセンス不明ソース | 収録しない / メタデータのみ収録 / 警告付き収録 | **収録しない**（規約確認を allowlist 条件にする） |
| Q7 | noarchive / nosnippet の扱い | 収録除外 / snippet なしで収録 | **収録除外**（最も安全、`skipped` に記録） |
| Q8 | ストレージ分割 | 1 repo 完結 / 500MB 超で R2 or HF へ退避 | 1 repo で開始、しきい値で退避。catalog/manifest に location を抽象化 |
| Q9 | データ更新の書き戻し | GitHub Actions コミット / 外部ストレージ | Actions コミット（無料・来歴が git に残る）。60 日対策必須 |
| Q10 | 削除の履歴扱い（確定済み） | 通常コミット / 履歴書換えを既定 | **takedown の既定は履歴書換え（filter-repo 等 or orphan 再初期化）+ force-push**。機微でない通常削除・依頼者が履歴保持を了承した場合のみ通常コミットの例外（§4.5、TAKEDOWN.md） |
| Q11 | MCP 実装言語/SQLite | Node（`node:sqlite` or `better-sqlite3`）/ Python | Node（現行 `src/mcp-server.mjs` を踏襲、依存最小）。Node 24 の `node:sqlite` を試す |
| Q12 | 旧ツール名互換 | `get_docs` をエイリアスとして残す / 新 API のみ | 移行期のみ `resolve_source`/`get_docs` シムを検討。最終的には `list_sources/search/read` |
| Q13 | クローラの言語 | Python（現行踏襲）/ Node 統一 | Python（既存 `scripts/` の robots・hash_check・crawler を再利用） |
| Q14 | 再クロールで消えたページ | 即削除 / 数スナップショット保持 | 2 スナップショット保持後に削除（`status: stale` で返却対象外）。削除も `failed`/`removed` に記録 |
| Q15 | `docs.jsonl` 非圧縮の許容 | 常に gz / 小ソースは非圧縮 JSONL も可 | 常に gz。行 diff は manifest の diff サマリ + 一時 artifact で担保（§3.7） |
| Q16 | `skipped_items` の保存上限 | 100 件/理由 / 全件 | 100 件/理由 + `truncated`。全件監査が要るなら別 artifact |
| Q17 | 公開前の非公開期間 | いきなり public / 最初 unlisted→public | 最初から public で問題ない（本文なし）。検証中は draft でも可 |
| Q18 | 配布ベース URL | GitHub raw 固定 / Pages / R2 / Worker | `VERTICAL_INDEX_BASE_URL` で抽象化し、catalog は相対パス。既定 raw、広範利用時は Pages/R2/Worker へ無変更で切替（§5.4） |
| Q19 | robots 取得失敗 | allow-all 継続 / fail closed | **fail closed**（`robots_unavailable` でクロールせず host を pause 候補、§4.2） |
| Q20 | ホスト状態の置き場 | manifest 内 / 独立ファイル | **`_state/hosts.json`**（docs/manifest/catalog と分離、fingerprint は成功時のみ・health は常時更新、§5.5） |

---

## 9. 検証・受入基準（PoC ゲート）

フル構築前に、5 ソース・小規模（各 ≤300 ページ、PoC は 50〜100 ページでも可）で以下を確認する。実装は別タスク。

### 9.1 PoC スコープ
- ソース: 例 `python`（docs.python.org）, `mdn`（developer.mozilla.org）, `cloudflare`（developers.cloudflare.com）, `digital-agency`（digital.go.jp）, `rfc`（rfc-editor.org）。日本語を含むため `digital-agency` + `mhlw` なども候補。
- data repo（新規）+ MCP repo（新規）。`official-docs-mcp` には触れない。

### 9.2 合格基準
| カテゴリ | 基準 |
|---|---|
| 単一エントリ | `catalog.json` のみから全ソース・manifest・docs が辿れる。catalog に `schema_version` / `updated_at` / `sources[].manifest` / `manifest_sha256` / `counts` がある。 |
| スキーマ | catalog / manifest / record が JSON Schema に合格。`snippet` ≤240 字（`snippet_max_chars`）で `snippet_chars == len(snippet)`。再ビルドでバイト一致。 |
| 節単位モデル | 全レコードが 1 節 = 1 行で、`title` / `heading` / `heading_path` / `snippet` を別フィールドに持つ。`heading_path` は配列。本文なし親見出しの扱いが一貫。 |
| 見出しなしページ | h1–h6 が無い HTML で 1 レコード・`heading = title`・`heading_path = [title]` になる。title 空でも決定的にタイトル/見出しが補完され、テストが固定されている。 |
| URL 正規化 | §3.10 の全規則（scheme/host/port/www/path/percent/query/fragment/canonical）を表駆動テストで検証。正規化が冪等。tracking query 違い・`www` 違いが同一キーに畳まれる。 |
| 決定的 ID | 同一ページを 2 回抽出して ID が完全一致。再クロール（同一内容）で `id` 変化 0、diff = 0。ID 重複 0、id 昇順ソート済み。 |
| 増分更新 | 1 ページ改変 → その節のみ `changed`、他はバイト不変（`git diff` で docs.jsonl.gz の sha が変わるのは該当ソースのみ）。manifest の `diff` が added/changed/removed/unchanged を正しく報告。 |
| 全文非保存 | 全レコードに `text`/`body`/`html` 等の禁止フィールドなし。1 レコード ≤4KB。**保存 JSONL に本文全文が含まれない**機械検査が pass。 |
| skipped/failed 記録 | 各 version の manifest に `counts.fetched/skipped/failed` と理由別 count があり、`fetched + skipped + failed` が取得試行ページ数と一致。robots 不許可・403/429・allowlist 外・max_pages 超過・noindex を模擬して、それぞれが対応理由で記録されること。黙って消えるページが 0。 |
| サイズ | 5 ソース合計の docs.jsonl.gz が 10MB 未満。1 ファイル ≤25MB。リポジトリ全体 ≤50MB。manifest ≤1MB。 |
| robots/opt-out | 対象 5 ソースで robots.txt を取得・適用。`robots_allowed` 全レコード true、`noindex`/`noarchive` 全レコード false。noindex ページが `skipped: noindex` になること。robots 200 正常パースと明示 404 のみ続行し、**robots 取得失敗（タイムアウト/5xx/解析不能のモック）でその host のページを 0 件取得し `skipped: robots_unavailable` + `_state/hosts.json` の pause 候補になること**。 |
| 状態管理 | `_state/hosts.json` が docs/manifest から独立し、成功時に fingerprint 更新・失敗時に fingerprint 不変・health は常に更新される。schema/値域検証とキーソートの決定性テストが通る。 |
| takedown | ダミーの takedown 訓練: 対象レコードが `removals.json` で除外され、**履歴書換え手順**（filter-repo 等 or orphan 再初期化 + force-push）がドキュメント通り実行可能で、書換え後の履歴に対象 snippet が存在しない。通常削除の例外条件も文書化されている。 |
| allowlist | allowlist 外 URL を含むレコード 0。リダイレクト先の逸脱を検出できること。停止条件（403/429/CAPTCHA モック）でジョブが停止し、本文未保存で fail + `failed` 記録されること。 |
| license | 5 ソースすべて `license` オブジェクトが非空、README に帰属一覧。 |
| 秘密 | CI 秘密スキャン pass、repo に秘密・個人メール・内部パスなし。 |
| スニペット品質 | 20 サンプルで日本語/英語の文境界切れ、タグ残渣なし、`meta description` 優先、240 字以内の確認。人手レビューで可。 |
| 検索品質 | 既存 `official-docs-mcp` のテスト質問（EN+JP）のうち、新 MCP で top-5 に正解 URL が入る率 **≥ 80%**（5 ソース分、URL 単位で重複排除した評価も併記）。2 文字日本語クエリ（「通知」等）で fallback が機能。 |
| FTS5 整合 | `docs.doc_rowid INTEGER PRIMARY KEY` と `docs_fts(..., content='docs', content_rowid='doc_rowid')` が明示され、検索は `docs_fts JOIN docs ON docs.doc_rowid = docs_fts.rowid` で `docs.id` を返す。件数一致・`integrity-check`・2 文字 fallback の同一 `id`・再構築後の結果一致をテスト。 |
| 配布切替 | 相対パスのみで catalog/manifest/docs を解決し、`VERTICAL_INDEX_BASE_URL` を変えるだけで raw / Pages / R2 相当の配信先を切替できる（スキーマ変更なし）。 |
| レイテンシ | ローカル FTS 構築後、`search` p95 < 100ms（節 5 万件以下想定）。`list_sources` < 200ms（キャッシュ時）。 |
| MCP read | インデックス内 URL/`id` で本文取得成功、allowlist 外 URL で `fetch_blocked`、robots 不許可で `fetch_blocked`、取得本文はローカル一時領域のみで repo に書かれない。 |
| Actions | `crawl.yml` が GitHub 上で完走（5 ソース、<30 分）。タイムアウト・同時実行・artifact 上限内。失敗時にコミットされないこと。heartbeat コミットが動くこと。 |
| 段階開示 | `search` の 5 件結果が 8KiB 以内。`read` は必要時のみ。 |

### 9.3 PoC で記録する実測値
- ソース別ページ数・節数・非圧縮/圧縮サイズ・1 節平均バイト・snippet 長分布・`heading_path` 深さ分布。
- skipped/failed の理由別件数（実クロールで何が落ちたか）。
- クロール時間、1 ソースあたりリクエスト数、停止/失敗理由。
- 検索評価（Recall@5, MRR@10、URL 重複排除版、誤ヒットの例）。
- Actions 実行時間・ログ・heartbeat の効果。

---

## 10. リスクと対策

| リスク | 影響 | 対策 |
|---|---|---|
| 著作権・利用規約違反（snippet でも） | 公開停止・法的リスク | 全文を保存しない。allowlist + ライセンス確認、帰属表示、`noarchive`/`nosnippet` 遵守、takedown 手順、既定は規約不明ソースを収録しない。 |
| クロール先からのブロック / ToS 変更 | データ欠損・停止 | 低レート、明示 UA、robots 遵守、停止条件で即停止、`failed` に理由を残して `paused`、変更検知、手動再開。 |
| CAPTCHA / bot 対策の誘発 | アクセス禁止 | 回避しない。検出したら停止し `captcha_challenge` を記録して人間にエスカレーション。 |
| 節単位化によるレコード/サイズ増加 | リポジトリ上限超過 | snippet 240 字、version 別 + 25MB シャード、全体 500MB 警告、超過時 R2/HF 退避、CI サイズ監視。PoC で実測。 |
| 見出し変更で ID が変わる | 差分が大きく見える・リンク不安定 | 仕様として受容（変更は追加+削除）。ID は「source + URL + heading_path」に限定し、本文変更では不変。旧→新の対応は diff で追える。 |
| 決定的出力の破れ（並列・順序・gz ヘッダ） | 毎回全ファイルが差分になる | id 昇順・キー順固定・gz mtime=0 固定・並列収集はソート後に直列化。CI で再ビルドのバイト一致を検証。 |
| 黙ってデータが消える（取得失敗・除外） | 品質劣化・無言の欠落 | skipped/failed の理由別集計を manifest に必須化し、合計一致を CI で検査。件数異常減少で fail。 |
| GitHub Actions の 60 日 inactivity による cron 無効化 | 更新停止 | 月次 heartbeat コミット（変更なしでも `updated_at` 更新）or 定期手動実行の運用 + 監視。 |
| Actions 6h / 同時 20 上限 | 大規模クロール不能 | ソース別にジョブ分割（matrix）、ページ上限、変更ソースのみ再クロール、タイムアウト 240 分。 |
| 秘密情報・個人情報の混入 | 公開事故 | 取得データは公開ページのみ、CI 秘密スキャン + push protection、生データを repo に置かない、snippet の個人情報パターン検査。 |
| プロンプトインジェクション（外部ページの指示文） | エージェント誤動作 | MCP は取得テキストを「引用データ」として返し、命令として扱わない旨を明記。snippet/本文の制御を最小化。`read` はサイズ上限。 |
| データの陳腐化・URL 切れ | 誤回答 | `fetched_at`/`built_at` を必ず返す、`stale` 警告、`read` は live 取得、リンク切れ検知は次回クロールで削除。 |
| スコープ膨張（一般 Web インデックス化） | 規約・サイズ・品質崩壊 | allowlist ベースの縦型に限定。PR でソース追加の審査必須。一般検索・CAPTCHA 回避は非目標。 |
| MCP 側の依存・サプライチェーン | 実行環境リスク | 依存最小（ゼロ〜少数）、公開コード、テレメトリなし、秘密情報を扱わない。 |
| 既存 `official-docs-mcp` との二重管理 | 混乱 | Phase 0〜1 は旧系不変、Phase 2 で設定切替、Phase 3 で旧系縮小。README に正本を明記。 |
| 公開履歴に削除済み snippet が残る | 削除依頼の不履行 | **takedown は既定で履歴書換え**（filter-repo 等 or orphan 再初期化 + force-push、§4.5/TAKEDOWN.md）。fork/キャッシュは完全消去できない旨を明記し必要なら GitHub Support。通常コミットは非機微な通常削除・了承済みの場合のみの例外。 |
| robots 取得失敗を allow-all 扱いして誤クロール | 規約違反・アクセス停止 | fail closed（`robots_unavailable` で未取得、`_state/hosts.json` に pause 候補）。明示 404 または 200 正常パース時のみ続行。 |
| ホスト状態が docs に混入・失敗で fingerprint が進む | 再検知漏れ・差分汚染 | `_state/hosts.json` に分離し、fingerprint は成功時のみ、health は常時更新。CI でスキーマ・値域・クランプを検証。 |

---

## 付録: 参照した既存ファイル・数値

- `/home/ubuntu/opencode-residency/job-outputs/official-docs-mcp/README.md`
  - 20 アクティブライブラリ、6,171 docs、`data/shards_bin` 39.55MB、`data/raw` 15MB（本文全文、最大 50,000 字/ページ、shard は先頭 2,000 字保持）。
  - Actions: 週次 Mon 03:00 UTC、`hash_check → crawl_changed（≤300pp/host, 1req/s/host, 4 並列）→ build_from_raw → MCP test → commit`。既定 `GITHUB_TOKEN` のみ。
  - `scripts/host_config.py`: `UA`, `HOST_BASES`, `MANUAL_SEEDS`。`src/registry.json`: ライブラリ/エイリアス/hosts。
- `/home/ubuntu/opencode-residency/job-outputs/official-docs-mcp/.github/workflows/crawl.yml`
- `/home/ubuntu/opencode-residency/job-outputs/official-docs-mcp/src/sbin/FORMAT.md`（SBIN 形式。本文 2,000 字保持）
- `/home/ubuntu/opencode-residency/job-outputs/memory-externalization/BEST-PRACTICES.md`
  - 段階開示（検索結果 5 件 ≤1.5KiB、読み込み 1〜2 件 ≤6KiB、合計 ≤8KiB）
  - FTS5 trigram + 短語 fallback、BM25 重み付け、索引は捨てられる派生（commit_sha / built_at を持つ）
  - 来歴必須、外部データを命令として解釈しない、秘密スキャン（ローカル + push protection + CI）、公開は履歴ごと別 repo・新規初期化
- サイズ試算: `official-docs-mcp/data/raw/*.jsonl.gz` 6,190 ページ・本文 58.4MB。320 字 snippet + メタデータで約 1.1KB/レコード（非圧縮）。節単位（240 字、平均 4 節/ページ想定）では約 25,000 レコード・非圧縮 ~22MB / gzip ~7〜9MB と試算（PoC で実測）。
- 旧 `data/host_state.json`（現行 PoC）は新構成の `_state/hosts.json`（§5.5）へ移行する。`scripts/e2_common.py` の `url_dedup_key` は §3.10 の URL 正規化規則へ発展させる。
- GitHub 制約（ユーザー提供の前提）: 6h/job、同時 20（Free）、cache 10GB、artifact 500MB、100MB 超ファイルブロック（50MB 超警告）、repo 推奨 <1GB / 強く <5GB、60 日 inactivity で scheduled workflow 無効化、GitHub を CDN として使わない。

---

## 10. P1 実装付記（2026-12-31、schema v2）

本節は P1 で実装した範囲と、設計からの意図的な簡略化を記録する（詳細は `SCHEMA.md` / `docs/IMPLEMENTATION.md`）。ランタイム依存は引き続き **Python 標準ライブラリのみ**（新規依存なし、新規サービスなし）。

- **プロファイル設定**: `config/allowlist.json` に大域デフォルト（`defaults`）とソース別 `profile` 上書き（discovery / scope / budget / extraction / metadata）を追加。有効プロファイルの正規化 JSON の sha256（先頭32hex）を `profile_id` として manifest（全文）と全レコードに記録。ガードレール: 未知キーは拒否、robots/noindex/noarchive/nosnippet・allowlist・license・removals・PII はプロファイルから上書き不可、数値上限は大域デフォルトとレガシー上限の両方に対して「締める方向のみ」（ページ数・試行数・バイト数・タイムアウト・リダイレクト・snippet ≤240字・sitemap/llms上限・depth は減少方向、遅延は増加方向、rps は減少方向）、scope の include は狭めるのみ、sitemap/llms URL は allowlist ホストのみ、`llms-full.txt` は設定自体を拒否。スキーマは v2（catalog/manifest/record の `schema_version`/`index_schema`）へ移行し、マイグレーションは `profile_id` 刻印のみで ID・件数は不変。
- **発見（discovery）**: seeds → sitemap 候補（lastmod 降順）→ llms.txt リンク → リンクBFS（`max_depth` 制限）の順。sitemap は robots.txt の `Sitemap:` と設定 URL の双方に対応し、index の1段子追跡（≤10）、gzip 圧縮 sitemap（上限付き展開）、DOCTYPE/ENTITY 拒否、5MB/2,000件の上限（超過は `crawl.discovery` に真の総数と truncate として計上）を行う。llms.txt はリンク抽出のみ（`llms-full.txt` は絶対に取得しない）。全候補は分類・計上され、黙って落とす経路はない。実測: python の sitemap は7件（範囲内0件）、MDN は gzip 子 sitemap 群（総68,334件、上限で切詰）、Cloudflare/Digital Agency/RFC は大規模 sitemap、Cloudflare の llms.txt は113リンク。
- **条件付きGET**: ページ別 ETag/Last-Modified と保存済みアウトリンク（URLのみ、範囲内≤50件/ページ）を `_state/conditional.json` に永続化し、`If-None-Match`/`If-Modified-Since` を送信。304 は `not_modified` として計上し抽出を省略、既存レコードを保持（`retained_not_modified_*`）、保存済みリンクでBFSフロンティアを再シードする。検証子を送らないホスト（Cloudflare docs 等）では自然に無効化される（実測で確認）のみで、動作は変わらない。
- **抽出プロファイル**: セレクタは単純形（`tag`/`.class`/`#id`/`tag.class`/`tag#id`）のみとし、CSSエンジン依存を持ち込まない。`content_selectors` はマッチしたページでのみ本文を制限し、無ければ全体にフォールバック。`table_mode`、`snippet_strategy_order`、ソース別 `snippet_max_chars` を実装。ついでに発見した実障害の修正: MDN の現行レイアウト `layout__2-sidebars-inline` を旧来の部分一致クラス判定（"sidebar"）がスキップし本文全体を落としていたため、トークン境界マッチに修正（回帰テスト追加）。
- **検索の多様化**: 結果リストは1ページ1節に潰す（P1）。節単位索引では1ページが top-k を洪水する問題（MDN Cascade layers 等の実測）への対策で、recall@5 はスナップショット増大後も 30/37 ≈ 0.81 を維持。
- **配布**: 主配布を GitHub Pages（`/.github/workflows/pages.yml`、push main / 手動実行）にし、raw GitHub をミラーとした。`distribution.base_url`/`mirrors[]` は catalog と全 manifest に同値を記録し、`VERTICAL_INDEX_BASE_URL` の解決順序（ビルダー側・リーダー側）を SCHEMA.md に明記。MCP リーダーの契約（catalog→manifest→shard の取得と sha 検証、FTS5 trigram、read は live 取得）は文書化のみで、リポジトリはまだ作らない。crawl ワークフローも含め全アクションをフルSHAピン留め・`ubuntu-24.04`・最小権限（jobスコープ）に統一。GITHUB_TOKEN の push は他ワークフローを起動しないため、crawl 側から pages を明示dispatchする。
- **保持の帰結**: 実行あたりのページ上限は据え置きだが、保持（retention）連合により公開スナップショットは312ページ/4,241節から658ページ/9,137節へ拡大した（追跡サイズ約3.6MB）。P2項目（埋め込み・R2・zstd・PDF等）は対象外のままである。
