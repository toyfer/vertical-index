# Vertical Index — 公開データリポジトリ + 薄い MCP リーダー 設計書

- 状態: 改訂版（schema v2 / 5 ソース P1 は実装済み。2026-12-31 のユーザ承認による方向転換 §11 は、S1（自動発見の縦切り）を 2027-01-01 に実装。§11.2.6 が実装付記。公開レコードは引き続き schema v2）
- 文書版: 2026-12-31 revision（DESIGN §11 が現行の方向性の正本。schema の `schema_version` とは別物）
- 日付: 2026-12-31（Muse レビュー反映版 + revision）
- 対象: 公開 Web/ドキュメントの「縦型インデックス」を集約する公開データリポジトリと、それを読むだけの薄い MCP サーバー
- 関連（読み取りのみ）:
  - 現行 PoC: `/home/ubuntu/opencode-residency/job-outputs/official-docs-mcp/`（`README.md`, `.github/workflows/crawl.yml`, `scripts/`, `data/`, `src/`）
  - ベストプラクティス: `/home/ubuntu/opencode-residency/job-outputs/memory-externalization/BEST-PRACTICES.md`
- 前提: $0 運用、有料 API なし、`memory-mcp` 不使用、秘密情報なし、公開リポジトリには公開コンテンツのみ。

> **2026-12-31 改訂（§11 が方向性の正本）:** ユーザ承認により、将来形の前提は
> **自動探索（automated exploration）**、最終形の北極星は **search-mcp（オープン Web 検索）の
> 置換**へ転換した。収集可否は **opt-out 方針 C**（§11.1）で決める: 機械検証可能な
> 信号（robots / noindex 等）が権威であり、信号の欠如・不完全は公開者側の省略とみなし、
> 人手レビュー専用にはしない。問題は公開リポジトリの issue / takedown で受ける。
> これに伴い次の旧記述は改訂・置換済み（本文中の該当箇所にも注記した）:
>
> - §4.4 / §8 Q6 / §10 が示す「ライセンス不明は収録しない（`planned` のまま）」→ **置換**。
>   `license_status=unknown` でも信号が許容すれば自動収録を許す（§11.1.3）。
> - §1.2 / §4.1 / §4.6 / §10 が示す「手動 allowlist のみ、PR 審査で追加」→ **現行実装の
>   記述としてのみ有効**。将来前提は自動 prospecting → trial → auto-promotion（§11.2）。
>   S1（2027-01-01 実装、§11.2.6）で自動生成エントリが allowlist に
>   追加されるようになったが、公開スキーマは v2 のままで、手動エントリと
>   自動エントリは同形式である。
> - §1.3 の「一般 Web 全体の検索エンジン化は非目標」→ **部分置換**。無差別クロールは
>   引き続き非目標だが、信号・クォータ・スニペットのみというガードレール内の自動探索と、
>   search-mcp 置換に向けたクエリ駆動発見（§11.3）は目標に昇格した。
> - §6.3 の「`read` は catalog の allowlist host のみ」→ S2 で緩和予定（§11.3）。
>   現在の設計・契約はそのまま有効で、緩和は信号を満たす公開ページに限る提案である。
>
> 一方で不変に維持するもの: スニペットのみ保存（URL+タイトル+見出し+snippet≤240字+
> メタデータ、本文・HTML を公開リポジトリに置かない）、robots fail-closed、1 req/s/host、
> 決定的ビルド、retention / shrink gate、takedown 既定の履歴書換え。新規デーモンや
> タイマーは作らず、既存クロールワークフロー / CLI への相乗りを前提とする（§11.2.4）。

---

## 1. 目的・スコープ・非目標・要件

### 1.1 目的
公開 Web のドキュメント・資料を「やれるだけ集めて」、MCP が拾いやすい形で検索できる **データ/インデックス** を公開し、検索は **URL + タイトル + 見出し + 短いスニペット + メタデータ** だけを返す。本文は必要なときだけ元 URL から取りに行く。これにより:

- データは公開・再利用可能（JSON + gz、スキーマ固定、来歴付き）。
- ページ全文を公開リポジトリに置かないため、著作権・利用規約・サイズのリスクを抑える。
- MCP サーバーは読み取り専用の薄い実装にし、クローラやデータ更新から切り離す。
- GitHub Actions の公開リポジトリ無料枠でクロールとインデックス更新を回す。
- **北極星（2026-12-31 改訂、§11.3）:** 将来的には search-mcp（オープン Web 検索）を
  vertical-index（+ 薄い MCP リーダー）で置換する。移行期間中は search-mcp を
  下限/fallback として残し、固定ベンチマークで同等以上を複数サイクル確認するまで
  置換しない。本改訂時点では提案であり、実装は S2/S3（§11.4）。

### 1.2 スコープ（やること）
- 選定した許可ソース（allowlist）の公開ページを低頻度でクロールし、**節（見出し）単位**の索引レコードを生成する。
  - 改訂注記: これは **S0（現行 P1）の実装範囲**。将来前提は自動 prospecting → trial →
    auto-promotion の3層（§11.2）で、allowlist は「自動生成・自動更新される許可集合」へ
    性格が変わる（手動 PR 審査のみには依存しない）。
- **単一エントリポイント `catalog.json`** → ソース別 `manifest.json` → ソース/バージョン別 `docs.jsonl.gz` の決定論的チェーンを維持する。
- 公開データリポジトリ `vertical-index`（仮）と、薄い MCP リポジトリ `vertical-index-mcp`（仮）を分離する。
- MCP ツール: `list_sources` / `search` / `read`。
- ローカル側で SQLite FTS5（trigram）を任意に構築できる（捨てられる索引。正本は JSON）。
- 現行 `official-docs-mcp` から段階移行し、検証完了まで現行を残す。

### 1.3 非目標（やらないこと）
- 一般 Web 全体の検索エンジン化、無差別クロール（改訂注記: ガードレール付き自動探索と
  search-mcp 置換は §11 で目標に昇格。ただし無差別・無制限クロールは引き続き非目標）。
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
    candidates.json          # 【提案・未実装（schema v3）】自動発見候補カード置き場（メタデータのみ、§11.2 / SCHEMA.md）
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
- **モザイク予算（mosaic / aggregation 対策、2026-12-31 追加）**: 節ごとの ≤240 字だけでは、同一ページの多数の見出し+スニペットを集めれば本文を近似復元できてしまう。将来実装（S1、schema v3 提案）では **ページ単位の合計予算**を併せて強制する（現行 S0 コードは未 enforce）。**S1 実装付記**: 予算は trial 評価でのみ enforce 済み（落下率が閾値超の候補は quarantine）。公開クロールへの適用はランキング影響計測後（§11.2.6）:
  - プロファイル設定（configurable、デフォルトは大域値に対して締める方向のみ）: `page_snippet_budget_chars`（提案デフォルト **2,400 字/ページ**、大域ハード上限 2,400）と `max_sections_per_page`（提案デフォルト **24 節/ページ**、大域ハード上限 24）。数値は S1 実装時に現行スナップショット分布で検証して確定する提案値であり、検索評価（37 クエリ等）への影響測定なしに緩和しない。
  - 適用は決定的に: canonical ページ（同一性は §3.10）ごとに文書順で節を収録し、合計スニペット文字数が予算に達したら残りの末尾節の snippet を残予算へ切り詰める（切り詰め後に残るのが提案 80 字未満ならその節は収録しない）。節数上限に達した後の節も収録しない。除外した節は `skipped: page_snippet_budget_exceeded` として manifest に計上し、黙って落とさない（§3.3 の完全性原則を維持）。
  - 有効 snippet 上限 = `min(240, プロファイル上限, max-snippet 指令（§4.2）, ページ残予算)`。節単独の ≤240 字不変条件は維持する。
  - manifest 算定（提案）: ソース/バージョンごとに `page_snippet_budget` 集計（予算値・ページあたり節数上限、予算に当たったページ数、予算で落とした節数、観測されたページ合計 snippet 文字数の最大値）を記録し、バリデータが `(source, version, canonical_url)` 単位の合計 ≤ 予算・節数 ≤ 上限を機械検査する。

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
  - 改訂注記（2026-12-31、§11.1/§11.2）: 本節および上記2行は **S0 現行実装**の記述。
    将来前提は opt-out 方針 C + 自動 prospecting で、候補の許可/除外は機械信号と
    クォータで自動判定する（ライセンス不明は単独では除外理由にしない）。S1 が着地する
    まで現行の手動 allowlist 運用に変更はない。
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
  - `max-snippet:N`（メタ robots / `X-Robots-Tag`）→ **S1 で実装済み（2027-01-01）**:
    有効 snippet 上限は `min(240, プロファイル上限, N)`、`max-snippet:0` は
    `nosnippet` として収録しない（`extract.parse_max_snippet`、競合時は最小値）。
    本節の旧「提案」表記は §11.2.6 の実装付記が置き換える。
  - 明示的な TDM / AI 利用 opt-out 信号（検出可能な場合）→ **提案（§11.1.2、未実装）**:
    best-effort で検出してハードブロック側に倒す。標準化途中の信号を過大主張せず、
    その不在を許容の証明とはみなさない。
- `removals.json` に一致する URL はクロール・索引生成の両段で除外し、`skipped: removed_by_removals` として記録。
- `robots_allowed: true` を確認できないレコードはビルドしない（CI で fail）。

### 4.3 UA・レート・停止条件
- UA 例: `vertical-index-crawler/0.1 (+https://github.com/toyfer/vertical-index; contact: <repo issues>)`。連絡先は公開 issue URL とし、個人メールを書かない。
- レート: **1 host あたり ≤1 req/s**、`Crawl-delay` があれば従う。host 跨ぎの並列は実装済み（2026-12-31）: ローカルはソース単位の `ThreadPoolExecutor`（`crawler.py crawl --workers N` / `$VERTICAL_INDEX_CRAWL_WORKERS`、既定 `min(対象ソース数, 8)`、1=直列。プロファイルには含めないため `profile_id`/schema v2 は不変）、GitHub Actions はソース/host グループ単位の matrix（最大 20 グループ）。同一 host への同時接続は 1（共有レートリミッタの予約＋host 別 in-flight ロックで、並列時も開始間隔 ≥ profile/Crawl-delay を保証）。1 ソース内部の取得は BFS 順の直列のまま（並列単位はソース/host）。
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
- ~~不明な場合は `id: "unknown"` とし、デフォルト推奨は収録しない（規約が確認できないソースは `planned` のまま）~~ → **2026-12-31 改訂で置換（§11.1.3、opt-out 方針 C）**: ライセンス不明（`license_status=unknown`）は単独では収録除外理由にしない。機械信号が許容すれば自動収録し、帰属（出典 URL + attribution）は常に付ける。`rel=license` / CC / SPDX / 既知の政府標準規約 / 利用規約が検出できれば `license_status=declared` として URL・帰属を記録し、ランキングの嗜好付けに使える。スキーマ表現は提案中の schema v3（SCHEMA.md）で確定し、現行 v2 では変更しない。
- 検索結果・read の返却に常に `source`, `url`, `license`, `attribution` を付ける。README/`NOTICE` にソース別帰属一覧。
- 本文全文は保存しないため、ライセンス上の再配布リスクは「短い引用（snippet）+ URL」に限定される。それでも削除依頼には応じる。

### 4.5 Takedown / 除外
- `TAKEDOWN.md` に窓口（GitHub issue テンプレート、またはリポジトリ連絡先）と手順を記載。方針は **「デフォルトで履歴ごと消す」** に統一する。
- 改訂注記（2026-12-31、§11.1.5）: 窓口は公開リポジトリの issue テンプレート
  （`.github/ISSUE_TEMPLATE/takedown.yml`、本改訂で追加）を正とし、個人の連絡先を
  公開に求めない。訂正（correction）と削除（takedown）を同窓口で受ける。robots /
  noindex 等の信号変更による自動 demote は次回クロール時に既存の policy-removal 経路で
  処理する（即時反映を約束するものではない）。`removals.json` は自動発見候補の
  再追加を防ぐ恒久ガードでもある（§11.2）。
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
2. **allowlist 検証**: 全レコードの host がその source の許可 host に一致、`source` が catalog に存在、`version` が manifest に存在。（改訂注記: S1 では「許可 host」は自動生成された source 定義も含む。trial 中のレコードが catalog に混入していないこともゲート対象にする提案、§11.2.2）
3. **robots 検証**: `robots_allowed == true`、`noindex == false`、`noarchive == false`。robots 取得失敗でクロールした host が 0 件であること（`robots_unavailable` は skipped のみに現れ、収録レコードが存在しないこと）。
4. **license 検証**: `license` オブジェクト必須、`id` が空でない、`source.yml` と一致。（改訂注記: opt-out 方針 C では `license_status=unknown` も正当な値。必須なのは帰属と出典 URL であり、不明であること自体はゲート失敗にしない提案、§11.1.3 / schema v3）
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
- `concurrency: crawl-index`（`cancel-in-progress: false`）、ジョブ毎タイムアウト（旧単一ジョブ案の `timeout-minutes: 240` は matrix 化に伴い prepare/crawl/merge 各 45 分に置換、2026-12-31 実装）。
- 流れ（現行 `.github/workflows/crawl.yml` を踏襲・分離）:
  1. checkout（`_state/hosts.json` を含む）
  2. `state`: `_state/hosts.json` を読み、クールダウン中・pause 中・連続失敗中の host を対象から外す。robots 取得情報が TTL 内なら再利用、期限切れなら再取得（失敗は fail closed、§4.2）。
  3. `hash_check`: 対象ソースの robots/sitemap/root（+ manifest の lastmod）で変更検知。`--force` で全件。**60 日 inactivity 対策**として、月 1 回は変更ゼロでも `updated_at` 更新の heartbeat コミットを行う（cron 無効化を防ぐ）。
  4. `crawl`: 変更ソースのみ。host あたり 1 req/s、並列（ローカル `--workers` / Actions matrix、§4.3）、`max_pages` 上限、停止条件付き。一時ディレクトリに取得、節抽出で heading/heading_path/snippet/メタデータを生成し、本文は破棄。skipped/failed を収集。robots 取得失敗 host はクロールせず `skipped: robots_unavailable`。
  - 【実装済み 2026-12-31】`.github/workflows/crawl.yml` は `prepare`（単体テスト＋allowlist から動的 matrix を生成: host を共有するソースは同一グループ、最大 20 グループ、`scripts/prepare_matrix.py`）→ `crawl` matrix（`fail-fast: false`、最大 20 並列、各ジョブ 45 分、グループ内は `--workers 8`、artifact は結果 JSON・ソース別 manifest/shard・`_state` スライスのみで 7 日保持）→ `merge`（単一書き手で artifact を決定的にマージ→`build`→`validate`→検索スモーク→commit）という構成。全ソース成功時のみ索引を commit し、部分失敗時は失敗ソースの旧スナップショットを維持したまま `_state` の health/strike のみ永続化して run を失敗させる（従来の直列ワークフローの意味論を踏襲）。Pages dispatch は push が実際にあった場合に最大 1 回。週次 cron・concurrency・`workflow_dispatch` 入力は不変。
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
  - 改訂注記（2026-12-31、§11.3）: S2 のクエリ駆動発見と合わせ、`read` の対象は「catalog host のみ」から「opt-out 信号（§11.1.2）を満たす公開 URL」へ緩和する提案。robots 不許可・noindex・ログイン/ペイウォール・CAPTCHA を回避しない原則と fail-closed は維持し、無制限の汎用フェッチャーにはしない。現行契約は変更しない。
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
| Q2 | 初期ソース | 現行 20 すべて / まず 5（例: python, mdn, cloudflare, digital-agency, rfc） | PoC は 5、Phase 1 で 20（2026-12-31 改訂: その先は手動拡張でなく §11.2 の自動発見が前提。初期 frontier/hub リストの具体構成は §11.6 の未決） |
| Q3 | スニペット長 | 200 / 240 / 320 字 | **240 字を schema 定数 `snippet_max_chars` に固定**（節単位で十分、サイズ抑制）。変更は schema_version 更新 |
| Q4 | 節の扱い（確定済み） | ページ単位 / 節単位 | **1 レコード = 1 節**（見出し単位、`heading` / `heading_path` を分離保持）。本文のない親見出しの残し方だけ実装時に確定 |
| Q5 | バージョン定義 | ソースごとに `current` のみ / 言語版（python-3.13, nodejs-22）を持つ | PoC は `current` のみ、Phase 1 で版を持つソース（python/rust/go/nodejs/typescript）を `versions/` 分割 |
| Q6 | ライセンス不明ソース | 収録しない / メタデータのみ収録 / 警告付き収録 | **【2026-12-31 置換】収録しない → opt-out 方針 C で自動収録を許す**（信号が権威、帰属必須、issue/takedown で是正。§11.1.3）。旧推奨は superseded |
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
| 著作権・利用規約違反（snippet でも） | 公開停止・法的リスク | 全文を保存しない。opt-out 信号（robots/noindex/max-snippet 等）の遵守、帰属表示、takedown 手順（§4.5/§11.1.5）。【2026-12-31 改訂】「既定は規約不明ソースを収録しない」は opt-out 方針 C に置換（ライセンス不明でも信号が許容すれば収録し、問題は issue/takedown で是正）。撤去の限界と権利者による GitHub DMCA のリポジトリレベル措置のリスクは §11.1.5 / TAKEDOWN.md に明記し、グローバル削除を約束しない。 |
| モザイク再構成（同一ページの多数の snippet で本文を近似復元） | 引用の範囲を超えた実質的再配布 | 節ごと ≤240 字に加えページ単位の合計予算（提案: 合計 2,400 字/ページ・24 節/ページ、プロファイルで締める方向に設定可）と manifest 算定による機械検査（§3.6、schema v3 提案）。自動発見の trial でも同じ予算を enforce し、予算で過半の節が落ちる候補は品質面で quarantine 候補にする（§11.2.2）。 |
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
| スコープ膨張（一般 Web インデックス化） | 規約・サイズ・品質崩壊 | 【2026-12-31 改訂】手動 allowlist + PR 審査のみから、信号・クォータ・trial を機械適用する自動発見（§11.2）へ前提を変更。無差別クロール・CAPTCHA 回避は引き続き非目標。膨張はクォータ（probe/trial/新規アクティブ数、repo 500MB）で抑える。 |
| MCP 側の依存・サプライチェーン | 実行環境リスク | 依存最小（ゼロ〜少数）、公開コード、テレメトリなし、秘密情報を扱わない。 |
| 既存 `official-docs-mcp` との二重管理 | 混乱 | Phase 0〜1 は旧系不変、Phase 2 で設定切替、Phase 3 で旧系縮小。README に正本を明記。 |
| 公開履歴に削除済み snippet が残る | 削除依頼の不履行 | **takedown は既定で履歴書換え**（filter-repo 等 or orphan 再初期化 + force-push、§4.5/TAKEDOWN.md）。【2026-12-31 明確化】保証できるのは **現在の公開版からの撤去**と履歴書換えの **best-effort** のみ。既に fetch/clone/fork/cache したコピーを回収・消去することはできない（グローバル削除を約束しない）。権利者は GitHub の DMCA 手続きを直接起こすこともでき、その場合はリポジトリ単位の措置（公開停止等）が当方の issue 対応より優先されうる。通常コミットは非機微な通常削除・了承済みの場合のみの例外。 |
| robots 取得失敗を allow-all 扱いして誤クロール | 規約違反・アクセス停止 | fail closed（`robots_unavailable` で未取得、`_state/hosts.json` に pause 候補）。明示 404 または 200 正常パース時のみ続行。 |
| ホスト状態が docs に混入・失敗で fingerprint が進む | 再検知漏れ・差分汚染 | `_state/hosts.json` に分離し、fingerprint は成功時のみ、health は常時更新。CI でスキーマ・値域・クランプを検証。 |

---

## 付録: 参照した既存ファイル・数値

- `/home/ubuntu/opencode-residency/job-outputs/official-docs-mcp/README.md`
  - 20 アクティブライブラリ、6,171 docs、`data/shards_bin` 39.55MB、`data/raw` 15MB（本文全文、最大 50,000 字/ページ、shard は先頭 2,000 字保持）。
  - Actions: 週次 Mon 03:00 UTC、`hash_check → crawl_changed（≤300pp/host, 1req/s/host、ローカル `--workers`/Actions matrix で host 並列）→ build_from_raw → MCP test → commit`。既定 `GITHUB_TOKEN` のみ。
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

---

## 11. 2026-12-31 改訂 — 自動探索を前提とした opt-out 方針と search-mcp 置換の北極星（提案）

本章は 2026-12-31 のユーザ承認（opt-out 方針 C）に基づく方向転換を記録する。
**本改訂は docs のみ**であり、コード・スキーマ・データは変更していない。
「実装済み」と「提案（未実装）」を混同しないため、達成状態を明示する。

### 11.0 達成状態の対応表

| 区分 | 内容 | 状態 |
|---|---|---|
| S0 | 5 ソース（python/mdn/cloudflare/digital-agency/rfc）P1: schema v2、プロファイル、sitemap/llms 発見、条件付き GET、robots fail-closed、noindex/noarchive/nosnippet 収録除外、決定的ビルド、retention/shrink gate、Pages 配布 | **実装済み**（本書 §10 P1 付記、SCHEMA.md、IMPLEMENTATION.md） |
| — | opt-out 方針 C（§11.1）、自動発見 3 層（§11.2）、クエリ駆動発見と search-mcp 置換（§11.3）、schema v3（§11.5） | **S1 部分実装（2027-01-01）**: 方針 C・自動発見 3 層・max-snippet は実装済み（§11.2.6）。クエリ駆動発見／search-mcp 置換（S2/S3）と v3 レコード項目は提案のまま |
| S1 | 自動 prospecting + trial + auto-promotion/demotion、opt-out 信号拡張、モザイク予算（trial 限定）、候補プール | **実装済み（縦切り、§11.2.6）**。公開スキーマは v2 不変。残りは同節参照 |

### 11.1 opt-out 方針 C（2026-12-31 ユーザ承認）

#### 11.1.1 原則

- **機械検証可能な信号が権威である**: robots.txt、`X-Robots-Tag`、meta robots 等の信号が
  許容を示すか禁止を示すかで収録可否を決める。
- **信号の欠如・不完全は公開者側の省略として扱う**: ライセンス表示がないこと等を理由に
  人手レビュー専用にはしない（「ライセンス不明は収録しない」旧規則は置換、§4.4）。
- **問題は公開で受ける**: 訂正・削除の申立ては公開リポジトリの issue / takedown 手順
  （§11.1.5、TAKEDOWN.md）で受け付け、必要に応じ公開元側への issue 作成も含めて是正する。
  これにより「事前審査で全件保証する」型から「信号を権威とし、事後是正を可能にする」型へ移る。

#### 11.1.2 ハードブロック（いずれか該当すれば収録しない）

| 信号 | 動作 | 現行実装 |
|---|---|---|
| robots.txt の Disallow | 収録しない。取得・解析失敗は fail-closed（`robots_unavailable`、§4.2） | 実装済み |
| `X-Robots-Tag` / meta robots の `noindex` / `noarchive` / `nosnippet` / `none` | 収録しない（`none` は noindex+noarchive 展開）。既存レコードは policy-removal で即時削除（retention 規則） | 実装済み |
| `max-snippet:N` | 有効上限 `min(240, N)`（240 より厳しい場合のみ発効）。`max-snippet:0` は `nosnippet` 扱い | **提案（未実装）**: 現行パーサは未知トークンを無害に保持するのみ（§4.2 注記） |
| 明示的な TDM / AI 利用 opt-out 信号（検出可能な場合） | ハードブロック側に倒す。対象は仕様・解釈が確定次第固定する best-effort 検出とし、例として Content-Usage 相当のヘッダ、TDM Reservation 相当の表明、AI 学習拒否を名乗る信号等を「検出できれば尊重する」候補として挙げるに留める。**存在しないことを許容の証明とみなさず、標準化途中の信号の効力を過大主張しない** | **提案（未実装・best-effort）** |
| ログインウォール / ペイウォール | 収録しない。認証・購入要求への迂回はしない（401/403/CAPTCHA での停止は実装済み。同旨のウォール検出を拡張する提案を含む） | 部分実装（停止条件）+ 拡張提案 |

記録する信号証跡（監査用、生 HTML は保存しない）: robots の取得時刻・HTTP ステータス・
本文 sha256・判定（verdict）、meta robots 文字列、`X-Robots-Tag` 値、`max-snippet` 値と
有効上限、検出した場合の TDM 系信号名と値、ライセンスリンク、canonical URL、最終 URL。
証跡の置き場は manifest の集計と候補カード（§11.2.1、schema v3 提案）であり、本文・HTML は置かない。

#### 11.1.3 信号が許容する場合は自動収録してよい（ライセンス不明を含む）

- 上記ハードブロックに該当せず信号が許容を示す限り、**`license_status=unknown` でも自動収録を許す**。
- `rel=license` リンク、CC ライセンス表示、SPDX 識別子、既知の政府標準利用規約、
  利用規約（terms）ページ等を検出できれば `license_status=declared` とし、その URL と
  帰属（attribution）を記録する。declared はランキングの嗜好付け（同点時の優先等）に
  使ってよいが、**ゲート（合否条件）にはしない**。
- **帰属と出典 URL は常に付ける**: ライセンス不明でも出典 URL と帰属表示（不明時は
  ソースのホスト/サイト名へのフォールバックで、決して空にしない）を検索結果・`read` に付ける。
- スキーマ表現（`license_status` の置き場、`unknown` 時の `url` の null/空の別等）は
  schema v3 提案（§11.5 / SCHEMA.md）で確定する。現行 v2 の `license {id, url, attribution}`
  は本改訂では変更しない。

#### 11.1.4 スニペットのみ不変条件とモザイク予算

- 公開リポジトリに置くのは URL + タイトル + 見出し/`heading_path` + snippet（節ごと ≤240 字）
  + メタデータのみ。本文・HTML の丸ごと保存は引き続き禁止（CI ゲート対象、§4.6）。
- 追加のモザイク対策として **ページ単位の合計予算**を提案する（§3.6）: 提案デフォルト
  合計 2,400 字/ページ・最大 24 節/ページ（プロファイルで設定可、大域ハード上限に対して
  締める方向のみ）。有効上限は `min(240, プロファイル上限, max-snippet 指令, ページ残予算)`。
  超過分は `page_snippet_budget_exceeded` として manifest に算定する。自動発見の trial でも
  強制し（§11.2.2）、schema v3 のバリデータが `(source, version, canonical_url)` 単位で
  合計と節数を機械検査する提案（SCHEMA.md § Proposed schema v3）。現行 S0 スナップショットには
  この予算を超えるページが相当数存在するため、S1 適用時は分布と検索評価への影響を測ってから確定する。

#### 11.1.5 Takedown / 訂正の流れとその限界

- 窓口は公開 issue テンプレート（`.github/ISSUE_TEMPLATE/takedown.yml`、本改訂で追加）と
  TAKEDOWN.md とし、**個人の連絡先を公開で求めない**（フォローアップは issue スレッドで行う）。
  対応は best-effort とし、即時性・結果を確約しない。
- 訂正（誤った snippet・タイトル・帰属・ライセンスリンク等）と削除（takedown）を同窓口で受ける。
  削除の既定手順（`removals.json` 恒久追記 → 再ビルド → 履歴書換え）と例外条件は §4.5 / TAKEDOWN.md の通り。
- robots / noindex 等の信号変更は、次回クロール時に既存の policy-removal 経路で自動 demote
  （前回レコードの即時削除）として処理される。反映時期は次回クロール/ビルドに依存する。
- **限界（約束しないこと）を明示する**: 保証できるのは **現在の公開版からの撤去**と、
  履歴書換えの **best-effort な実施**のみである。既に fetch / clone / fork / cache された
  コピー（第三者の手元、fork、GitHub や CDN のキャッシュ等）を当方から回収・消去することは
  できない。issue 経由の対応は **グローバル削除を約束しない**。
- 権利者は公開リポジトリへの issue を経由せず、**GitHub の DMCA 手続きを直接起こすこともできる**。
  その場合はリポジトリ単位の措置（DMCA による公開停止等）が当方の issue 対応に優先して
  発生しうる。このプロセスとリポジトリ存続のリスクを TAKEDOWN.md にも明記する。

### 11.2 自動探索を前提とする 3 層アーキテクチャ（S1 実装済み、付記は §11.2.6）

#### 11.2.1 Prospecting（自動プロスペクト）

候補ソースは自動で集める。おもな源は:

1. インデックス済み文書からのアウトバウンドリンク（link graph のフロンティア）
2. 候補ホストの sitemap / `llms.txt`（既存 discovery の横展開）
3. カテゴリ別のキュレーション hub / frontier リスト（技術文書、政府・制度、ホームインフラ等。
   拡張可能。リスト自体は小さな設定として持ち、個別ソースの手動 PR 審査には依存しない）
4. クエリミス / ユーザクエリ（利用可能な場合。個人情報を含まない集計・正規化した形に限る提案）
5. （移行期のみ）無料の検索シグナル（例: Bing RSS 等）。有料 API は使わない。原情報源の
   利用条件が許す範囲でのみ使い、長期依存にはしない

候補ごとに自動チェックする: robots と上記信号（§11.1.2）、ライセンス・規約の検出、
試行クロール（≤N ページ、1 req/s/host）、抽出品質、言語、重複、粗いサイズ/コスト見積もり。
結果は **候補カード**として `_state/candidates.json`（提案、schema v3）にメタデータのみ
（本文・snippet・HTML は含めない）で記録する。カードの項目（提案）: `candidate_id`, `host`,
seed URL 群、provenance（源 1〜5 の別）、score（順序付け用の提案ヒューリスティクス。
ライセンス declared は嗜好付けに留めゲートにしない）、`status`（§11.5）、信号証跡
（§11.1.2）、`license_status`、品質指標、クォータ消費、初出/最終確認時刻。出力順序・
キー順は既存の決定性規則に従う。

#### 11.2.2 Trial / Quarantine

- 候補はまず上限付き trial クロールに入る（提案: 1 ソースあたり ≤20〜30 ページ、既定値として
  20 ページを実装時に確定。要否は §11.6）。trial namespace は **catalog に載せず検索対象にも
  公開にもしない**。trial の節レコードは main にコミットせず、エフェメラルな実行環境 /
  短期保持の artifact に留め、コミットするのは候補カードの集計・品質指標・証跡のみとする。
  昇格時に必要なら有効ページを再クロールして正式ビルドに載せる（trial 成果物の直載せによる
  公開はしない）ものとして設計する。
- Quarantine（隔離）: ハードブロック信号、低抽出品質、予算/レート問題、持続的失敗、
  重複、ログイン/ペイウォール等の理由で、検索対象にせずカードに理由を残す。
  **ライセンス不明だけでは quarantine にしない**（方針 C）。
- **期限切れ（運用クリーンアップ。成長上限ではない）**: trial は開始から
  **14 日**（提案初期値）で満了し、昇格されなければ自動で取り下げる
  （trial 成果物は破棄し、候補は cooldown 後に再 probe されうる状態へ戻す。再 probe 自体を妨げない）。
  quarantine は最長 **30 日**とし、満了時に信号を 1 回再評価して、なおブロック/低品質なら
  demoted/expired へ遷移させる。これは滞留候補の運用整理であり、成長や昇格総量の上限ではない
  （期限は候補カードに `trial.expires_at` / `quarantine.until` として記録する提案、SCHEMA.md）。
- モザイク予算（§11.1.4 / §3.6）は trial でも enforce する。予算適用で収録可能な節が
  大幅に削られる候補（提案: 中央値ページで過半が落ちる等、閾値は §11.6）は品質面で
  quarantine 候補とする。

#### 11.2.3 自動昇格 / 自動降格

- **昇格（promote）**: 信号が許容 + 品質閾値充足 + クォータ/予算内にあれば自動で active 化する。
  昇格は候補カードの証跡からソース定義（host/path prefix/ライセンス・帰属等）を機械生成し、
  既存 CI ゲート（schema/robots/signal/snippet/サイズ/秘密等、§4.6）を通す。ソースごとの
  手動 PR 審査は前提にしない（設定スキーマ自体の変更は通常のコードレビュー対象）。
- **降格/撤去（demote/remove）**: 新たな Disallow・noindex 等の信号変更、削除申立て、
  品質低下、shrink gate 相当の異常、ライセンス信号の変更（declared 内容の変更は帰属更新に、
  opt-out 信号の新規検出は撤去に）で、active → demoted/quarantined へ遷移させる。
  `removals.json` は自動発見でも恒久ガードとして最優先で適用し、削除済み候補が再追加
  されないようにする。遷移は日時・理由付きで manifest と候補カードに監査記録する。
- **Pruning ポリシー（提案初期値、要 ratify）**: pruning/demotion は
  **品質・権利・鮮度のためだけ**に行い、**サイズが大きいこと自体を理由に落とすためには使わない**。
  上記に加え、次を自動 demote/remove の根拠とする。月次 prune を既存クロールワークフローに
  相乗りさせて実行し（新規タイマーは作らない）、件数と理由の diff を manifest/results に
  報告し監査記録を残す:
  - 権利/信号系: robots/noindex 等の新規ブロック、検出可能な TDM/AI opt-out、takedown/removal
  - 品質系: 反復失敗・品質低下、boilerplate/chrome 汚染（抽出に占める定型部品の比率検出）、
    近重複（既存ページとの shingle Jaccard または SimHash の類似度が提案 **80% 超**。
    主指標は実装時に固定し、canonical 重複排除（§3.5）より優先しない）
  - 鮮度系: 成功クロール/内容変化なしが提案 **180 日**超で鮮度が実質低下している場合
    （official/declared 等の高価値ソースは高価値判定として免除でき、免除理由を監査記録に残す）
  容量が必要な場合は prune ではなく scale-out（§11.2.4）で対応する。
  **健全で高価値な active ソースを、サイズを理由に自動削除しない**
  （信号ブロック/takedown 等の権利・信号系はこの保護より優先する）。

#### 11.2.4 クォータ / ガードレール

| 項目 | 規則（現行の維持点は「実装済み」、数値は提案の初期値で設定可能） |
|---|---|
| 週あたり probe 数 | 提案: 設定可能な上限（初期提案 100 候補/週、§11.6 で確定） |
| trial 上限 | 1 ソース ≤20〜30 ページ（既定 20 を提案）、1 req/s/host |
| 新規 active 数 | 提案: 設定可能な上限（初期提案 5 ソース/週） |
| GitHub 側の前提 | GitHub 側インフラ（Actions の計算/時間、trial 回数、repo/Pages/Releases/artifacts の保管・配布）は設計上は実質無制限とみなす。リポジトリサイズ・Actions 分数・調整回数は**ハード制約にせず、必要なら監視のみ**とする。生成元・配布元には repo/Pages/Releases/artifacts/複数 repo・branch を自由に使えるが、Worker の実行時 serving は Workers-only を維持する（§11.3.6） |
| レート / robots | 1 req/s/host、robots fail-closed（実装済み、§4.2/§4.3） |
| 実装制約 | Python 標準ライブラリのみ、新規デーモン/タイマーは作らない。既存クロールワークフローへの相乗りか、CLI の `discover` / `trial` / `promote` 相当のサブコマンド追加で実現する（名称は提案） |
| 決定性 | 既存の決定的ビルド不変条件（id 昇順、gzip mtime=0、byte-stable）を候補処理でも維持する |

**成長は無制限を前提とする（キャップは置かない）**: 自動探査の目的は
**成長そのもの**であり、**成長 KPI を第一**に置く（総ページ数/総節数、カバレッジ、
広いクエリでのゼロ件率の改善、鮮度・品質）。サイズに関するキャップ
（総ページ/節/バイト数、ファイル数、per-host・per-source・per-category 上限）や、
サイズを理由に昇格を止めるゲートは**設計しない**。下表の規模はキャップでも目標でもなく、
Worker 物理制限に近づいたときに自動で拡張（shard 分割、Assets ファイル増、
複数 Worker/route への分割）するための**拡大の目安**である。
総量・per-host 等の数値は観測用 KPI/telemetry として manifest/results に記録するが、
停止・閾値ゲートには使わない。拡大は通常のビルド/デプロイに相乗りさせ、昇格を止めない。

| 拡大段階の目安（キャップではない） | ページ数 | 節数 | デプロイ index 目安* | shard 数（1〜2MiB目標） | Worker 配置の目安 |
|---|---|---|---|---|---|
| 現行 | 約800（実測794） | 約10,000（実測10,392） | レコード gz 約2.3MB | 2〜3 | 単一 Worker（bundle/Assets） |
| 約250MiB規模 | 約20,000 | 約200,000 | 約250MiB | 約125〜250 | 単一 Worker の Static Assets 分割 |
| 約1GiB規模 | 約100,000 | 約1,000,000 | 約1GiB | 約500〜1,000 | 1〜2 Workers に分割配置 |
| 約10GiB規模 | 約1,000,000 | 約10,000,000 | 約10GiB | 約5,000〜10,000（複数 Worker に分割） | 約5〜10 Workers に分割配置（Free 100 Workers の範囲内） |

*目安は現行実測（節あたり非圧縮約1.2KB / gz約226B）からの線形外挿であり、
デプロイ総量には .sbin postings を含む桁感として読む。バイナリ比率で変動するため、
.sbin 生成時に実測して置換する（ベンチマークで精緻化）。

- **拡大（自動 scale-out）**: Worker の物理制限（1 Worker あたりのファイル数・
  単一ファイルサイズ・実用的なデプロイ総量、Workers 数）に近づいたら、
  通常のビルド/デプロイの一部として再shard・Assets 再配置・Worker 分割を自動実行する。
  これはキャップ到達による停止ではなく、物理制限の中で成長し続けるための配置変更であり、
  **昇格をサイズ理由で止めたりゲートしたりはしない**（拡張中の昇格は通常のクォータ運用の範囲で継続する）。
  拡大が失敗した場合はレポートに残して可視化する（黙って成長を止めない）。
  判定材料は物理制限への近さ（ファイル数/Worker、Workers 数、CPU ベンチマーク結果）のみであり、
  総ページ/節数そのものではない。
- **Worker 容量の算術**: Free の Static Assets は 20,000 ファイル/Worker version・
  25MiB/ファイルが上限で、公式 limits 表に総量上限の記載はない（2026-12-31 確認、
  実装時に再確認）。1〜2MiB shard ならファイル数上限は理論上数十GiB/Worker に相当するが、
  実効律速はデプロイ実務・起動・版保持であるため、**1 Worker あたりに載せる Assets の
  実用的な目安（提案 約1〜2GiB、ratify）** を配置計画に使う（キャップではなく分割の目安）。
  目安: 約250MiB規模は 1 Worker、約1GiB規模は 1〜2、約10GiB規模は 5〜10
  （Free の 100 Workers の範囲内）。shard は CI（Actions + wrangler）から各 Worker の
  Assets へデプロイする派生成果物とし、git に載せるかどうかは設計制約にしない
  （sha/一覧の derived manifest はコミットしてよい）。レコード（正本）の置き場所も
  repo/Pages/Releases/artifacts/複数 repo・branch から運用都合で選べる
  （GitHub 側の資源は設計制約として扱わない。監視は任意）。
- **スケールにおける唯一のハード制約**: 成長に対する物理的な上限は Free Worker の
  制限（CPU 10ms、メモリ 128MB、リクエスト 100k/day、subrequests 50、bundle/Static Assets
  のファイル数・単一ファイルサイズ）のみであり、拡大段階の目安はこの枠内で拡張し続けるための
  配置計画として使う（キャップや停止ゲートではない）。GitHub 側のサイズ・計算時間・trial 回数を理由に成長を止める設計にはしない。
- **per-host / per-source / per-category の数値は監視のみ**: 集中度は観測用 KPI として
  記録する（配置計画や router の参考）。上限・公平キャップ・停止ゲートとしては**使わない**。
  サイズや占有率を理由に健全で高価値な active を落とすことはしない
  （pruning は品質・権利・鮮度専用、§11.2.3）。容量が必要な場合はそのスライスを拡張する。
- **S1 の前提条件（キャップではなく scale-out の実証）**: 自動昇格の有効化にあたって
  サイズキャップの実装や停止テストは**要求しない**。代わりに、Worker 物理制限に近づいたときに
  shard 分割・Assets 増・複数 Worker 分割が通常ビルド/デプロイで自動実行されること、および
  10x/100x 相当のシミュレーションで **サイズ理由の昇格停止が起きないこと**
  （成長 KPI が伸び続けること）を確認する。品質専用 pruning（期限切れ・demote・月次 prune。
  §11.2.2/§11.2.3）は junk 防止として併せて実装するが、成長の上限としては扱わない。

#### 11.2.5 層の分離（インデックス = 発見/ランキング層、`read` = オンデマンド取得層）

- **vertical-index のインデックスは発見とランキングのための層**である。保持するのは
  URL + タイトル + 見出し/`heading_path` + snippet（節ごと ≤240 字、ページ合計は
  モザイク予算内、§11.1.4）+ メタデータのみであり、これで検索・順位付け・一次資料候補の
  提示までを行う。**実内容はインデックスに持たない。**
- **実内容の取得は MCP `read` ツールがクエリ時にライブ取得・抽出する層**に分離する（§6.3）。
  インデックスにも公開リポジトリにも全文をキャッシュしない（ローカルの TTL 付き一時
  キャッシュのみ、§6.3 維持）。ユーザ確認（2026-12-31）: 「最悪スニペットさえ取れれば
  read ができる」ため、インデックス側に本文を持つ必要はない。
- `read` は robots/信号（§11.1.2）・レート・サイズ・タイムアウトの制限を遵守し、取得
  できなければ `blocked_reason` を返して回避しない。取得テキストは **信頼できない
  引用データ**として返し、命令として解釈しない（§6.3、プロンプトインジェクション対策）。
- したがってスニペット予算・モザイク上限（§3.6、§11.1.4）は「本文をどこまで再現するか」
  ではなく「ランキングに必要な材料を最小限にすること」で決める。予算で節が削られても、
  ランキング評価（§11.3.4）が維持できることが充足条件であり、本文の完全性を充足条件にしない。
  削除された節の本文も、必要なら `read` がライブ取得する（収録の有無と読めるか否かは分離する）。

#### 11.2.6 S1 実装付記（2027-01-01、縦切り）

本節が §11.1–§11.2 の提案に対する実装状況の正本である（詳細は
SCHEMA.md「S1 auto-discovery state」と docs/IMPLEMENTATION.md の S1 節）。
**公開スキーマは v2 のまま**: レコード/catalog/manifest/`profile_id` は
不変で、v3 レコード項目（`license_status`/`page_type` 等）は未実装。
追加されたのは運用状態のみ（`_state/candidates.json` 自身の
`schema_version: 1`、`config/frontiers.json`）。

- **Prospecting（実装済み）**: `scripts/prospect.py discover`。
  源は (a) 手動 allowlist の backfill（active カードとして dedupe）、
  (b) `config/frontiers.json` のカテゴリ別キュレーテッド frontier
  （初期 9 件、https・公開ホストのみ検証）、(c) クロールが既に
  観測したアウトバウンド証跡（`crawl_source` が allowlist-out
  リンクを `(origin, target)` ペアで収集しサマリ/artifact に載せる
  + manifest の `allowlist_out` 項目 + conditional links）、
  (d) 任意のクエリミスファイル（**クエリ文は読まず URL のみ**）、
  (e) `--fetch-signals` 時のみ robots + seed probe（+ 任意で
  同一ホスト sitemap/`llms.txt`）、(f) 任意の `--seed-list` 運用者リスト。
  アウトバウンドのみのホストは全て候補カードとして永続化され、リンククラスタ
  から seed/prefix を自動推論する（上記「無制限フロンティア」項）。源 5（無料検索シグナル）は未実装。
- **Trial（実装済み）**: 1 候補 ≤20 ページ（CLI 上限 30、単発の安全 bound で
  サイズキャップではない）、≥1 req/s/host、robots fail-closed
  （probe 結果をキャッシュとして引き継ぎ robots は 1 回取得）、
  meta/X-Robots-Tag（noindex/noarchive/nosnippet/**max-snippet 実装済み**）、
  ログイン/ペイウォール文言マーカー、TDM ヘッダ（名指しの
  best-effort のみ）、CAPTCHA/401/403/429 停止、PII 伏字、snippet ≤240。
  結果はメモリのみで catalog/shards には一切書かず、カードには
  集計（抽出率・snippet/heading 比率・言語・モザイク落下率・
  近重複率＝完全一致 `page_hash` または SimHash Hamming ≤3）のみ残す。
  モザイク予算（2,400 字/24 節）は **trial 評価でのみ** enforce し、
  公開クロールへの適用はランキング影響計測後に残る（プロファイル化すると
  全 `profile_id` が変わるため）。
- **Promotion/Demotion（実装済み）**: `promote` は既定 dry-run。
  ゲートは信号許容 + 品質閾値 + 未期限切れ + removals 非一致 +
  重複なしのみで、**サイズ・件数・期間のキャップは一切ない**。
  `license_status=unknown` はゲートにしない（方針 C）。昇格時は
  既存と同形式の v2 エントリを機械生成し（unknown は
  `id="unknown"` + url=先頭 seed + attribution=ホスト fallback）、
  データは次回クロールまで載らない。`demote` は自動昇格分のみを
  removals/確定的な信号ブロックで取り下げる（手動ソースは対象外、
  履歴書換えは TAKEDOWN.md 手順のまま）。trial 14 日 / quarantine 30 日の
  期限切れは実装済み（再 probe 可能）。
- **ワークフロー（定期自動探査、2027-01-01 追補）**: 新規タイマーは作らず、既存 `crawl.yml`
  の merge ジョブ（単一書き手）に相乗り。**週次スケジュール（月曜 03:00 UTC）では
  毎回、クロール→discover→trial→promote が自動実行される**（手動 dispatch は
  `discover`/`trial_candidates`/`promote_candidates`/`auto_discovery` の明示入力で制御し、
  既定は false）。discover はその実行でマージされたばかりの fresh な outbound
  証跡（artifact）を使うため、matrix の再計画は不要で、昇格された新規ソースは
  コミット後に発火する **crawl-only のフォローアップ dispatch**（新規 source id のみ、
  自動探査入力は false で再帰なし）が同日にクロールして公開する。並列 crawl matrix
  自体には触れない。
- **無制限フロンティアと自己供給（2027-01-01 追補）**: 候補はキュレーションされた
  frontier だけではなく、**発見した全ての公開ホストを無制限に永続化**する
  （`_state/candidates.json`）。キュレート済みでないアウトバウンドのみのホストには、
  入ってくるリンクのクラスタから seed URL と path prefix を自動推論して
  trial 可能にする（推論は §11.2.6 の「推測された example URL から scope を広げない」
  規則を守り、実観測ターゲットの多数派クラスタのみ。https が無い場合は https seed へ
  アップグレードして probe し、失敗は trial の quarantine 理由になる）。運用者向けの
  拡張口として `--seed-list`（1 行 1 URL/ドメイン、または JSON）も実装した
  （Tranco 等の公開リストは自動取得しない。取得元条件・規模・順序保証を別途判断する
  ためで、リスト自体はファイル投入で足りる）。カテゴリによる除外はしない:
  プラットフォーム/ログイン/CDN 様のホストは**優先順位を下げるだけ**で（deprioritize）、
  キューからは落とさない。trial は信号・品質ゲート（robots/noindex/max-snippet/TDM/
  ログイン/ペイウォール、抽出率・snippet/heading 比率・近重複・モザイク落下率）でのみ
  quarantine し、ライセンス不明は引き続きブロックにしない（方針 C）。
- **スループットと運用 bound（2027-01-01 追補、正直な見積もり）**: 1 trial は
  ≤20 ページを 1 req/s/host で取るため、単一ホストで数十秒〜数分。既定バッチ
  （`trial_batch_size=5`、設定・dispatch 入力で変更可）は merge ジョブ（45 分上限）内に
  安全に収まる規模で、**累積キャップではなく運用上の 1 回あたりの処理量**にすぎない。
  キューは毎週のクロールで増え続け、優先順位（curated seed > 反復した独立 inlink >
  docs 様シグナル > 長期滞留ボーナス）の順に消化されるため、低頻度のホストの消化は
  週次・既定バッチでは遅い。バッチを上げれば（ジョブ時間・1 req/s/host の範囲で）
  線形に速くなる。ホスト数頭打ちの計画ではなく、Actions の時間と対象ホストへの
  礼儀が実効上限である。
- **残り（S1 後）**: 公開クロールへのモザイク適用と manifest 算定、
  v3 レコード項目への移行、源 5、クエリ駆動発見（S2）、Worker
  リーダー（§11.3.6）。clean な初期 frontier の保守は config 編集で足りる。

### 11.3 クエリ駆動発見と search-mcp 置換ロードマップ（提案・未実装、S2/S3）

#### 11.3.1 北極星と移行の原則

- **北極星**: 将来的に search-mcp（オープン Web 検索）を vertical-index + 薄い MCP リーダーで置換する。
- **今すぐ切り替えない**: 移行期間中は search-mcp を下限/fallback として残す。
  置換は §11.3.4 の広い評価ゲートを満たすまで行わない。
- **層の分離が置換の前提（§11.2.5）**: インデックスは発見/ランキング層（スニペットのみ）、
  `read` はオンデマンド取得層。置換の可否はこの2層を分けて評価する（§11.3.4）。

#### 11.3.2 クエリ駆動発見の設計

1. まずローカル検索（インデックス済み節）を行う。既存の検索契約（§6.2 / SCHEMA.md）はそのまま。
2. 結果が弱い/ゼロの場合（提案ヒューリスティクス: 0 件、最高スコアが閾値未満、一次資料ドメインが
   含まれない等。閾値は §11.6）に、候補文書/ドメインを発見する。発見の足場は **ドメイン
   レジストリ、インデックスのリンクグラフ、sitemap/`llms.txt`、frontier リスト**とし、
   **長期的な SERP 依存はしない**（§11.2.1 の源 5 は移行期の補助に留める）。
3. 発見した文書は §11.1 の信号ポリシー（robots/noindex/max-snippet/モザイク予算を含む）の下で
   ライブ取得し、回答に使う。条件を満たせば §11.2 の trial を経て正式にインデックスへ昇格できる。
4. `read` ツールのライブ取得も同じ信号ポリシーで合規に行う（§6.3 注記: 対象は S2 で
   「信号を満たす公開 URL」へ緩和する提案。robots 不許可・ログイン/ペイウォール・CAPTCHA の
   回避は引き続き禁止）。取得はレート/サイズ/タイムアウト制限内とし、本文はリポジトリや
   インデックスへキャッシュしない（ローカル TTL 一時領域のみ）。返却テキストは信頼できない
   引用データとして扱う（§11.2.5）。実内容を得る経路はこのライブ取得に一本化し、
   インデックス側に全文を持つ設計にはしない。

#### 11.3.3 MCP ツール面の互換性

クライアントから見て backend を差し替え可能にすることを目標とする。現行の文書化済み面
（本データリポジトリの CLI 検索契約 + §6 の MCP 設計）は `list_sources` / `search` / `read`。
将来の互換形状（提案）:

| ツール | 要求（提案形状） | 応答（提案形状） |
|---|---|---|
| `list_sources` | `{lang?, status?}` | `{sources: [{id, name, hosts, languages, counts, license, status, updated_at, versions}]}`（§6.1 維持） |
| `search` | `{query, source?, lang?, version?, limit?}` | `{query, results: [{url, title, heading, heading_path, snippet, source, version, lang, fetched_at, license, score}], stale?}` |
| `read` | `{url}` または `{id}`, `{section?}` | `{url, title, text, content_type, fetched_at, source, license, attribution, truncated, blocked_reason?}`（§6.3 維持） |

正確なパラメータ名・応答フィールドは search-mcp 側の契約を S2 実装時に照合して確定する
（本章では「クライアントがクエリを書き直さずに backend を交換できること」を目標とし、
バイト互換を主張しない）。

#### 11.3.4 置換前の広い評価ゲート（提案・未実施）

置換判断の前に、固定ベンチマークで vertical-index が search-mcp を上回ることを要求する:

- ベンチマーク構成（提案）: ユーザの実際の広範リサーチクエリ（仕事/制度、ホームインフラ、
  買い物、非技術分野、日本語/英語）を固定セットとして整備し、既存の 24 クエリ系（§7 が言及）
  および展開済みの 37 クエリ集合（`scripts/search_eval.py`）も適用可能な範囲で併用する。
- 指標は2層に分けて測る（混ぜない。§11.2.5）:
  - **検索層（スニペットレベル、インデックスの評価）**: top-1 / top-5 の一次資料
    （primary-source）一致率、ゼロ件率、鮮度（`fetched_at` の新しさ）、`search` レイテンシ p95。
    スニペット/モザイク予算は本文再現ではなくこの層のランキング材料に過ぎないため、
    予算適用後のランキング維持をもって充足とする（§11.1.4）。
  - **`read` 層（ライブ取得の評価）**: `read` 成功率と失敗内訳（robots/信号による正当な
    ブロックと、到達可能性の問題を分ける）、取得鮮度（ライブ取得時刻とページの更新情報）、
    `read` レイテンシ。`read` の成否は検索層の合否と別ゲートとして扱い、インデックスに
    本文が無いことは `read` の不合格理由にしない。
- ゲート: **vertical-index が search-mcp 以上である状態を、健全なクロールサイクルで
  2〜3 回連続**確認するまで search-mcp を外さない。「健全」は validate ゲート通過と
  shrink gate 失敗なし等を指す提案定義。ベンチマークの一次資料判定方法は実装時に固定する（§11.6）。
  指標には nDCG@10 / MRR を加え、意図・言語のバケット別に報告する（§11.3.5）。

#### 11.3.5 スコアリング / ランキング設計（提案・未実装）

search-mcp を置換するうえで最大のリスクは収集量よりも**ランキング/スコアリング**である。
「スニペットさえあれば `read` できる」（§11.2.5）以上、インデックス側の仕事は
「正しい一次資料を上位に並べること」に尽きる。現行実装（S0）と提案を分けて記す。

**現行実装（S0）**: FTS5 trigram の BM25（重み title 10 / heading 8 / heading_path 5 /
snippet 1）、多語 AND→OR フォールバックと短語/CJK 向け LIKE、結果は 1 ページ 1 節に潰す
多様化（SCHEMA.md「Local search contract」）。推薦（rerank）や意図別重みは無い。

**提案（S1/S2、決定論的・説明可能・$0）** の2段構成:

1. **Recall 段（候補生成、top-N ≈ 50〜100）**: 既存の検索契約を候補生成として使う。
   FTS5 trigram/BM25F に、正規化トークンおよび URL・タイトルの部分一致を併用し、
   AND→OR フォールバック、CJK・短クエリ向け LIKE/正規化、source/lang/version フィルタを維持する。
   候補は節単位で上限 N（既定 50〜100、設定可）まで取り、ここでは順位を確定しない。
2. **Rerank 段（候補 50〜100 件への再順位付け）**: 線形・ルールベースのスコア
   （学習ランキングは入れない）:
   `score = Σ フィールド重み × フィールド一致 + ボーナス − ペナルティ`
   （各特徴量は 0〜1 に正規化し、内訳を評価ツールで出力できる説明可能性を必須とする）。
   特徴量（提案）:
   - 用語被覆率・出現回数、title / heading / heading_path / snippet / URL パスセグメントでの
     完全一致・フレーズ一致（フィールド重みは title/heading を高く、URL は補助）
   - ページ種別（guide / reference / api / faq / tutorial 等のヒューリスティクス）とクエリ意図の一致
   - ソース/ドメインの権威ティア（公式ドキュメント・政府・教育機関等）: declared ライセンス、
     curated か自動 probe か、運用履歴（連続健全クロール回数・失敗歴）。権威は
     **キーワード関連度の代替にしない**（ボーナスに上限を付け、近接スコア時の
     tie-breaker に留める。キーワード被覆の差を権威で逆転させない。権威バイアス対策）
   - 鮮度（`lastmod` / `fetched_at`）: `fetched_at`（観測時刻）を主、Last-Modified を副とし、
     重みはクエリ種別依存（安定した制度/リファレンス系では低く、時間敏感なクエリでは高く）。鮮度だけで順位を逆転させない
   - 言語一致（クエリ言語とレコード `lang`。明示フィルタが無い限りハードフィルタにはしない）
   - 多様性: ドメイン/ページの占有上限（例: 上位 10 件で同一ドメイン上限を設定可）、
     近重複・スパムの降格（canonical / `page_hash`、タイトル+snippet の近似、キーワード詰め込み検出）
   - クエリ意図/プロファイルでのルーティング（下記 planner）: 意図ごとに重みプロファイルを切り替える。

**キーワード関連度の詳細（一次コンポーネント、提案）**: スコアの主成分は権威・鮮度ではなく
クエリキーワードへの関連度とする。

- **語抽出・正規化**: クエリと索引フィールドを NFKC 正規化し小文字化（Unicode case fold）、
  句読点等で語に分ける（現行のクエリ処理を維持・拡張）。英語/ラテン系は単語トークン
  （FTS5 の `unicode61` 系、ステム化 porter の採用可否は評価で決める）を基本とし、
  trigram は部分一致・コード識別子（`asyncio`, `AbortSignal` 等。camelCase 分割も候補）の
  recall 用に併用する。CJK は空白区切りできないため、trigram に加えて bigram を rerank の
  精密一致に使い、リーダー実装（JS 側）では `Intl.Segmenter`（word 粒度）による語分割を候補とする。
  日本語はとくに tokenization が順位を左右するため、分割方式（trigram / bigram /
  Segmenter の語単位）の影響を評価で切り分けて測る。表記ゆれへの対処として、略称・正式名・
  英日対応などの variant は planner の同義語/展開辞書（小さく保守・評価対象とする）で扱い、
  無自覚なステミング等で吸収したと主張しない。1〜2 字の短クエリでは trigram が効かないため、
  現行の LIKE 部分一致フォールバックを recall に維持する。
- **recall**: FTS5（フィールド別カラム、または正規化済み用語インデックス）で候補 top-N を取る。
  ここは広く拾う段であり、最終順位は rerank で決める。
- **keyword rerank（決定的）**: 用語ごとに、希少性（IDF 的重み。リーダーがスナップショットから
  決定的に計算する）とフィールド重み（BM25F 的に title > heading > heading_path >
  URL パス > snippet）を掛け、出現回数は飽和関数（TF saturation）で頭打ちにし、文書長で
  正規化する。本文を持たないため **見出し（heading / heading_path）の一致が一次信号**であり、
  snippet（節冒頭に限る）での一致より強く評価する。加算に加えて:
  - **クエリ被覆率（独立成分）**: 「全用語一致」か「部分一致」かを被覆率として独立に加点する。
    1 用語に集中して現れるページ（partial-concentrated。TF 飽和で頭打ちにする）が、
    全用語を被覆するページを被覆率で逆転できないよう、被覆を独立成分として分離する
    （例: 被覆率の単調ボーナス。1 語でも圧倒的に一致するページが全語部分一致のページを
    逆転できる設計は評価で調整）。
  - **一致の質**: 完全一致/単語境界一致 > 部分文字列一致。snippet 内のみの出現より
    title/heading での一致を高く評価する
  - **近接/フレーズ（独立成分、被覆とは分ける）**: 用語の隣接・順序一致（例: "event loop"）を
    title/heading/snippet で検出し、被覆率とは別の成分として加点する
    （全語が散らばって現れる場合と、隣接して現れる場合を区別するため）
  - **位置ボーナス（小）**: タイトル先頭・節冒頭など早い位置での一致を僅かに優遇する
  - **説明可能性（スコアを単一の不透明な数にしない）**: スコアは成分に分解して保持・出力する。
    提案する分解（重みは実クエリベンチマークで調整可能、held-out で検証）:
    `score = BM25(fielded/snippet の語彙一致) + title/heading ブースト + 被覆ボーナス
    + 近接/フレーズボーナス + 公式・declared ソースの小ボーナス（上限付き・二次成分）
    + 鮮度 tie-breaker（僅差時のみ）`。
    用語ごとに「どのフィールドで一致 / 欠如したか」も含め、評価ツールと CLI の debug 表示
    （例: 将来の `--explain` 相当）で breakdown を返し/ログする。MCP 応答は既定で `score` のみとし、
    breakdown は debug 指定時・評価時に限る（応答サイズ上限 §6.1 を守るため）。
    権威・鮮度はキーワードスコアの僅差時の tie-breaker / 小ボーナスに留め、被覆の差を覆さない。
- **保存してよい索引材料**: 本文なしで title、heading、heading_path、snippet、URL パス
  トークン、言語、メタデータのみを使う（§11.2.5 層分離）。この制約により、本文中にしか
  現れないキーワードは当たらない recall の天井があることを認め、評価ではミスを
  「未収録」「収録済みだが snippet 外にのみ出現」「収録済みだが順位不足」に分類して測る
  （§11.3.4/本節の評価に組み込む前提。順位不足だけをスコアリングで直せる）。

**動作例（提案の振る舞い）**:

- クエリ `Python asyncio event loop`（用語: python / asyncio / event / loop）:
  asyncio のイベントループ節（URL パス・heading_path に asyncio と event loop を含み、
  語順どおり隣接）を持つページは被覆率 4/4 + フレーズボーナス + 高重みフィールド一致で上位になる。
  python と loop にしか触れない一般ページ（被覆 2/4）は、同じ公式権威でも下位に沈む。
  snippet 内に用語が散らばるだけの自動 probe ページは、title/heading 一致ページには
  権威 tie-breaker では追いつけない（キーワードが一次であることの確認例）。
- 短い日本語クエリ `通知`（2 字）: trigram では拾えないため LIKE 部分一致でrecallし、
  rerank では title/heading での完全文字列一致と被覆で順位を決める。
  `マイナンバー 保険証` では語分割/bigram で 2 語として扱い、両語を title/heading に
  持つデジタル庁ページが、snippet 内に一方だけを持つページより上位になる。

3. **ページ集約**: まずページ単位のスコアを決める（提案: そのページの最高節スコア +
   ページ級ボーナス（タイトル一致、複数節にまたがる用語被覆、権威ティアの上限付き加算等））。
   既定では現行どおり **1 ページ 1 節**（最高節を代表 snippet として表示）を維持する。
   2 節目を許すのはそのページが長大なリファレンスで、2 節目が 1 節目と異なるクエリ側面を
   独立にカバーする場合（提案条件: 2 節目スコアが上位の一定比率以上、かつ未被覆の用語/側面を
   カバー）のみに限る。これにより recall の広さと洪水防止を両立させ、条件は決定的に固定する。

**クエリ理解 / プランナー（提案）**: rerank の前にクエリを理解し、意図プロファイルを選ぶ。
想定機能: 意図分類（navigational / 文書ルックアップ / 広範リサーチ / 商業系 / ローカル等）、
言語判定、エンティティ・ドメイン検出（「Python asyncio」「デジタル庁 通知」等）、
同義語・表記ゆれの展開。これらの結果（選んだプロファイル名、展開した語）もスコア内訳と併せて
評価ツールに出力し、調整可能にする。意味的再ランキング（埋め込み等）は、語彙+プランナーが
頭打ちになった後でのみ、held-out 評価でコスト/便益（$0・stdlib 制約との整合を含む）を確認して
から検討する将来候補とし、本提案には含めない。

**クロール/インデックス時に enrich するメタデータ（提案、本文は保存しない）**: 既存項目
（title、heading_path、snippet、URL パスセグメント、lang、`lastmod`/`fetched_at`、canonical）に加え、
必要最小限として `page_type`（ヒューリスティクス、unknown 可）とソース級の
`trust_tier` / 発見経路（curated vs 自動 probe）/ 運用信頼性カウンタを catalog・候補カード側に持つ
提案（SCHEMA.md「Proposed schema v3」節）。特徴量の大半は保存済みフィールドと catalog 情報から
検索時に決定的に導出する。固定アンカー文言など、本文を保存せずに導ける特徴量も候補とするが、
保持する場合は URL と短い用語の集約のみとし、評価で有用性を確認してから採用する。

**評価と過学習対策（提案）**: §11.3.4 の固定ベンチマークを、意図×言語でバケット化し、
バケット別に top-1/top-5 一次資料率、nDCG@10、MRR、ゼロ件率、レイテンシを報告する
（`read` 成功率/鮮度は別系列、§11.3.4）。ここで **recall と ranking は別物として測る**:
現行 `search_eval.py` の recall@limit は「期待 URL の部分文字列が上位 limit 件に含まれるか」
という候補包含（recall）のスモークであり、順位の質は測っていない。新しい評価では
順位付きリストに対する top-1/top-5、MRR、nDCG@10 を必須とし、recall（候補に入ったか）と
ranking（何位か）を分けて報告する。日本語 tokenization 方式の比較もこの枠で測る
（§11.3.5 キーワード詳細）。スコア成分の重みはこのベンチマークで調整し、breakdown を見ながら
調整する。重み調整は開発用クエリのみで行い、**held-out クエリは
調整に使わず最終確認専用**とする。既存 37 クエリはスモークテストであり、それ単独への最適化を
禁止する。置換ゲート（2〜3 健全サイクル連続で search-mcp 以上）は、held-out 側の結果で判定する。

**リスクと緩和**: 小規模セットへの過学習（held-out 分離とバケット別報告）、権威バイアス
（ボーナス上限、ティア無しでも用語一致で勝てる設計）、鮮度と安定性の衝突（意図別重み、
鮮度は単調な賞味期限にしない）、CJK トークン化（trigram+LIKE の現行契約を recall に維持）、
誤誘導 snippet（表示は保存 snippet のまま、本文の断定をしない）、SEO/スパム流のゲーミング
（自動収集下では特に、ドメイン上限・近重複降格・probe クォータで防御）。

#### 11.3.6 Free Cloudflare Worker 性能制約（ハード制約、提案・未実装）

リモート MCP/HTTP リーダーの目標デプロイ先は **Cloudflare Workers Free プランを前提**とする
（ユーザ指示 2026-12-31:「無償 Worker で取れるパフォーマンスも出さないといけない」）。
原則は **重い処理はビルド時（GitHub Actions / stdlib crawler）、軽い処理だけをクエリ時
（Worker）** — heavy build-time, light query-time。有料プランへの逃げ道は想定しない。
収まらなければ shard 分割と事前計算を増やして対応し、Free の上限を超える設計は採用しない。

**Cloudflare インフラは Workers のみを前提とする（2026-12-31 訂正）**: Cloudflare 側の
依存は Workers（その bundle / Static Assets のみ）に限る。
**R2・D1・Workers KV・Durable Objects は対象外とし、アーキテクチャにも代替案にも含めない**
（D1 の FTS5 を含め、それらへの移行案・比較案は計画から除く）。これにより §5.4 / §3.8 が言及する
「R2 への退避」案は置換（superseded）される。shard の配布も **Worker bundle /
Workers Static Assets の内部に同梱する**ことを前提とし、**GitHub Pages / raw からの
実行時 fetch は前提にしない**（not assumed）。Pages/raw fetch は将来、ユーザの明示承認が
あって初めて検討する除外済み/任意の未決事項（§11.6 R14）であり、本設計の主経路にはしない。
shard の生成・保管元はリポジトリ（レコード）であり、デプロイ時に .sbin を各 Worker の
bundle/Assets へコピーする建付けは、実行時依存ではないため許容する。

**順序の逆転（2026-12-31 訂正）**: `.sbin` + 薄い JS コアの **Worker リーダーを
PRIMARY（P0）の主成果物・ゲート**として最初から作る。ローカル Node 26 `node:sqlite` +
FTS5 リーダーは評価/参照実装または別途のローカル用途に限る位置づけとし、**P0 の主成果物
にも性能ゲートにもしない**。§6.2 のローカル FTS5 を前提とする記述は、P0 リモート目標に
ついては本節に置換される（ローカル評価ハーネスとしての利用は §11.3.5 の通り維持する）。

**前提（2026-12-31 訂正）**: GitHub 側インフラ（Actions の計算/実行時間、trial 回数、
repo/Pages/Releases/artifacts の保管・配布、index サイズ）は設計上は実質無制限とみなす。
リポジトリ ≤500MiB/1GB、Actions 分数・ビルド時間、インデックス総量、trial 数を
ハードな設計制約としては**扱わない**（運用上役立つ場合に監視するに留める）。
旧節（§3.8 の 500MB 予算、§5.1 の GitHub 制約を設計上限として扱う記述）は
本節により置換される（履歴として旧節は残すが、新方向の制約として適用しない）。
**唯一のハードな性能・スケール制約は Free Cloudflare Worker の物理制限**
（CPU 10ms/invocation、メモリ 128MB、100k req/day、subrequests 50、
bundle/Static Assets の制限）のみであり、最適化は「GA 側で最大限に事前計算する」
方向に寄せる（複数トークン化バリアント、フィールド特徴量/IDF/postings、インデックス
バリアント、評価ループ、shard レイアウトを GA で生成・比較できる前提でよい。
GA 側コストを理由に Worker に処理を残さない）。

**確認した制限値（2026-12-31 時点の公式ドキュメントで検証。実装時に必ず再確認すること）**
出典: Workers Limits / Pricing、Compatibility Flags（各ページの改訂日 2026-12-21〜12-22）。
本設計が依拠するのは Workers 自身の制限のみであり、KV/D1/R2 等の他製品の枠は前提にしない。

| 資源 | Workers Free の上限（確認値） | 設計への含意 |
|---|---|---|
| リクエスト数 | 100,000/day（UTC 0時リセット、超過時は Error 1027） | 1 クエリ = 1 invocation を前提に日次予算を数える。Static Assets を直接配信するリクエストは Worker invocation に数えない（Workers Pricing 脚注） |
| CPU time | **10ms / invocation**（HTTP・Cron とも） | JS/WASM の実行（parse・tokenize・score・decompress 含む）が対象。ネットワーク待ち時間は CPU に数えないが、壁時計時間の余裕は CPU 予算の代替にならない |
| メモリ | 128MB / isolate（JS heap + WASM 合計、invocation ではなく isolate 単位） | 全文インデックスをメモリに載せる設計は不可。必要な shard/postings だけを読み、streaming を基本にする |
| Worker サイズ | 64MiB（uncompressed bundle。gzip サイズは制限ではない）/ startup 1 秒 | compact な事前計算 .sbin はこの枠内でのみ bundle 同梱できる。現行インデックス（後述）の総量は十分収まる（ただし全体をクエリ時に前提にはしない） |
| Static Assets | 20,000 ファイル/Worker version、1 ファイル 25MiB | bundle に載らない場合も Static Assets として同梱できる（ASSETS binding 経由の取得は invocation 内の subrequest として予算化する） |
| Subrequests | 50/request（内部サービス向けは 1,000）、同時接続 6 | クエリあたりの shard 取得（ASSETS binding）と同時接続数を厳しく抑える。`read` の外部 fetch もこの枠で数える |
| Cache API | 50 calls/request（Free。fetch subrequest と枠を共有）、最大オブジェクト 512MB | 前提経路（bundle/Static Assets）では使わない。将来承認された外部 fetch や `read` キャッシュでのみ予算に数える（本設計では前提にしない） |

数値は変わりうるため、本書の値は「実装時点の公式ドキュメントで再確認して予算を確定する」
ためのスナップショットとして扱う（§11.6 R13）。

**FTS5 の位置づけ（過大主張しない）**: プレーンな Worker isolate ではローカルの SQLite
ファイルを開く経路はなく、`node:sqlite` は 2026-01-29 以降の stub（機能しない互換スタブ）と
公式ドキュメントに明記されている。Workers-only の前提では D1 / Durable Objects の
SQLite binding（およびそこでの FTS5）は**対象外**であり、比較・移行案にもしない。
主経路は後述の custom .sbin postings とし、WASM SQLite 等の既存実装は
任意の参照に留める（採用を前提条件にしない）。
したがって「ローカル stdio の Node 26 `node:sqlite` + FTS5 リーダーが動く」ことは
**Worker で同等性能が出る証拠にならない**。

**ビルド時に事前計算するもの（提案）**: GitHub Actions の stdlib crawler/build が
トークナイゼーション（英単語・CJK bigram/trigram 等。§11.3.5 の方式をビルド側で確定）、
IDF テーブル、フィールド別特徴量（TF 飽和値、フィールド長、page_type、権威ティア、
鮮度バケット）、term → 候補 ID の compact postings を **custom .sbin**
（目的特化の短い仕様で文書化し、決定論的に生成する。後述）
として生成し、決定論的に分割（term ハッシュ/ソース単位）・圧縮して sha256 を
manifest 相当の派生成果物に記録する（レコードスキーマとは分離した派生アーティファクト。
SCHEMA.md「Proposed schema v3」節）。現行インデックス（2026-12-31 実測: 10,392 節、
`docs.jsonl.gz` 合計約 2.3MB / 非圧縮 JSONL 約 12.5MB）は総量としては 64MiB bundle・
25MiB/ファイルの Static Assets 枠に収まるが、自動探査で必ず大きくなる前提のため、
**クエリ時にインデックス全体が Worker に載ることは設計の前提にしない**（下記スケーリング設計）。

**クエリ時に Worker で行うことを軽く保つ（提案）**:
- クエリの正規化（NFKC・case fold）と軽量トークン化のみ。重い日本語 tokenizer や
  大型ライブラリをクエリ時に持ち込まない（`Intl.Segmenter` のコストも含め実測し、
  合計 CPU 予算を超える方式は Worker 経路から外す。bigram/trigram 生成のような
  逐次文字列処理を基本にする）
- 必要な term の .sbin postings / shard バイト列だけを取得する（subrequests と取得バイトを
  クエリごとに有界にする）。全インデックスの読み込み・全件 decompress はしない。
  取得経路は Workers の内部に限る: (a) bundle 同梱の .sbin を直接読む、
  (b) Static Assets として同梱した .sbin を ASSETS binding で読む。
  いずれも manifest 相当の sha256 で検証してから使う（検証失敗は fail-closed）。
  GitHub Pages / raw からの実行時 fetch は前提にしない（将来の明示承認時のみ検討する
  除外済み/任意事項、§11.6 R14）
- rerank は候補を **30〜50 件に cap** し、線形スコアの算術のみ行う
  （§11.3.5 の top-N 50〜100 は評価ハーネスでの recall 候補であり、Worker（P0 主成果物）の
  rerank 上限はこの cap とベンチマークで決める）
- planner は軽量なルール/辞書参照に留める（variant 辞書は compact な事前計算データとして
  配布し、クエリ時に巨大辞書をロードしない）。埋め込み等の重い再ランキングは
  Worker 経路に入れない提案を維持する

**shard 形式は custom を第一選択とする（提案）**: 本プロジェクトは独自路線（snippet-only
インデックス + GA 無制限の事前計算 + Free Worker 10ms という前提の組み合わせ）であり、
**目的に合わせた custom のインデックス/形式/クエリランタイム（.sbin 型の compact binary）を
第一選択・既定**とする。既存 OSS ライブラリや標準形式の採用を前提条件にせず、
それらとの比較（MiniSearch / FlexSearch、FlatBuffers / Arrow / CBOR、WASM SQLite 等）は
任意の参照・ sanity check に留め、**P0 のゲートにはしない**（採用/評価を必須化する表現は置換する）。
custom 形式は短く文書化し、決定論的に生成できる仕様に保つ（front-coding / varint 等の
公開されたアイデア・数学は使ってよいが、そのコードの採用までは要求しない。
ランタイム依存はゼロ〜最小を優先する）。JSON chunk 等の別形式を試す場合も、
生成側でバリアントを出し比べる検証として扱い、主形式の置換はベンチマークではなく
プロジェクトの判断で行う。

**代替案の評価軸（提案・未決定、すべて Workers 内部で完結するもののみ）**:
(1) .sbin shard を Worker bundle に同梱する（64MiB・起動 1 秒の制約内。現行規模では第一候補）、
(2) .sbin shard を Workers Static Assets として同梱し ASSETS binding で読む
（20,000 ファイル / 25MiB 制限内。bundle との起動負荷の違いを実測）、
(3) shard 群を複数 Worker に分割同梱する（下記スケーリング設計。route / Service Bindings と
組み合わせ、CPU は両側合計で予算に数える）。
D1 / KV / R2 / Durable Objects は Workers-only 前提により**アーキテクチャにも比較対象にも含めない**。
GitHub Pages / raw からの実行時 fetch も主経路にはせず（将来の明示承認時のみ、§11.6 R14）、
shard はデプロイ時に Worker の bundle/Assets へ入れる。
既存 OSS/標準形式（MiniSearch 等、FlatBuffers/Arrow/CBOR、WASM SQLite 等）は
任意の参照・sanity check に留め、採用や比較を P0 の条件にしない。
ポータブルなクエリ/スコアリング中核は JS（Worker）を主とし、Python 評価ハーネスは
参照実装として同一スナップショットで同一順位になる**ゴールデン parity テストを採用条件**とする
（ローカル Node FTS5 は評価用であり性能ゲートではない）。

**スケーリング設計（自動探査でインデックスが大きくなる前提、提案）**:
自動探査（§11.2）を入れればインデックスは必ず大きくなるため、全体が 1 つの Worker に
収まる前提では設計しない。GitHub Actions のビルドが次を生成する:

- **小さいグローバル router / registry**: ソース・カテゴリ・ドメイン・言語・trust の一覧と
  term→shard の振り分け情報（英単語は語頭プレフィックス範囲、CJK は bigram ハッシュ
  バケット等）および shard ごとの compact な bloom フィルタを持たせ、対象 shard を
  クエリ前に絞れる大きさに保つ（router 自体を各 Worker の bundle/Assets に複製する想定）。
- **分割された .sbin shard**: ソース別またはカテゴリ別に postings を持ち、**目標
  1〜2MB/shard**（上限超過時は term ブロックでさらに分割し、25MiB/ファイル制限未満に収める）。
  各 shard は content-hash（sha256）と derived manifest（shard 一覧・サイズ・件数・範囲・
  配置先 Worker/Assets パス）で検証可能にする。shard 内は header / term 辞書 /
  postings / レコード参照のブロックに分け、**部分読みを前提としたバイナリ形式**とする
  （辞書を二分探索し、ヒットした term の postings ブロックだけを解釈する。全体の
  JSON parse や全体 decompress はクエリ時にしない。圧縮する場合はブロック単位に留める）。
- **配置**: shard は担当 Worker の bundle または Static Assets に同梱する。総量が
  1 Worker の枠を超える場合は shard 群ごとに Worker を分ける（Free はアカウントあたり
  100 Workers まで）か route を分ける。Worker 間呼び出しは Service Bindings とし、
  CPU は両側合計で予算に数える。shard の生成元・保管はリポジトリのレコードであり、
  デプロイ時に Assets へコピーする（実行時 fetch ではない）。

**Worker のクエリフロー（提案）**:
1. 軽量な正規化/トークン化と planner（§11.3.5）でクエリ用語を得る
2. router で対象 shard を候補化し、被覆見込みの高い順に **最大 K=2〜3 chunk**
   （目安として合計 ~2MB、subrequests は一桁台）を選ぶ
3. 選んだ .sbin chunk を自前の bundle/Static Assets（ASSETS binding）から読み、
   sha256 を検証して必要な term の postings だけを解釈する
4. 候補を **top 30〜50** に絞って rerank し、結果と被覆シグナルを返す
5. 被覆が弱い/ゼロの場合は全体を読み込まず、**coverage シグナル**（一致用語 shard 数、
   cap でスキップした shard 数等）を返し、移行期は search-mcp、次はクエリ駆動発見
   （§11.3.2）、またはローカルリーダーへ fallback する（呼び出し側の判断材料にする）

**成長 KPI と拡大の目安（提案。§11.2.4 と同一の数え方）**: 成長を測る KPI は
総ページ数/総節数、カバレッジ、広いクエリのゼロ件率改善、鮮度・品質であり（§11.3.4 と併せて追う）、
監視/telemetry として記録するが、停止やゲートの根拠にはしない。
下表の数値はキャップでも目標でもなく、Worker 物理制限に近づいたときに自動で拡張するための
規模の目安である。サイズを理由に昇格を止める設計はしない。

| 規模の目安（キャップではない） | 規模 | デプロイ index 目安* | shard 数（1〜2MiB、`20,000ファイル/Worker` 制限内） | 配置戦略 |
|---|---|---|---|---|
| 現行 | 約800ページ / 約1万節 | レコード gz 約2.3MB（postings 約2〜5MB推定） | 2〜3 | 単一 Worker に bundle/Assets 同梱可。クエリ時は chunk 選択を標準にする |
| 約250MiB規模 | 20kページ / 200k節 | 約250MiB | 約125〜250 | 単一 Worker の Static Assets 分割が本命。router 選択必須（全体スキャンは 10ms で不可） |
| 約1GiB規模 | 100kページ / 1M節 | 約1GiB | 約500〜1,000 | 1〜2 Workers に分割配置（1 Worker あたりの実用的な配置目安内） |
| 約10GiB規模 | 1Mページ / 10M節 | 約10GiB | 約5,000〜10,000（合計） | 5〜10 Workers に分割（Free 100 Workers の範囲内） |

*現行実測（節あたり非圧縮約1.2KB / gz約226B）からの線形外挿による目安であり、
選定した .sbin 形式でのサイズ比率は生成時に実測して置換する。

- **拡大の自動化**: Worker 物理制限（ファイル数/Worker、単一ファイルサイズ、
  Workers 数、CPU ベンチマーク）に近づいたら、通常のビルド/デプロイの一部として
  再shard・router 再生成・Assets 再配置・Worker 分割を自動実行する
  （§11.2.4）。これは配置変更であり、サイズ理由の昇格停止や閾値ゲートは伴わない。
- **容量の律速**: Static Assets のファイル数（20,000/Worker version）と 25MiB/ファイルが
  公式上限であり、総量上限は公式 limits 表に記載なし（2026-12-31 確認、実装時に再確認）。
  したがって容量はファイル数よりも「1 Worker あたりの実用的なデプロイ総量」と
  「Workers 数（≤100）」で律速する設計とし、ティアごとに Worker 数を増やすのが基本線である
  （算術は上表のとおり。T3 でもファイル数は分散すれば各 Worker の枠内に十分収まる）。
- **git とデプロイの分離**: レコード（正本）と derived manifest の置き場所は
  GitHub 側の都合で選べる（repo 一本でも、複数 repo・branch、Pages、Releases、
  artifacts 等でもよい。GitHub 側のサイズや配布形態を設計制約にしない）。
  .sbin shard は派生成果物として CI が生成し `wrangler` 等で各 Worker の Assets へ
  デプロイする（git にコミットするかどうかも運用選択であり、設計制約にしない。
  実行時の Worker は自前の bundle/Assets のみを読む）。
- **fallback の明示条件**: クエリあたり選択 chunk の性能予算（目安 ≤3 chunk / ~2MB。
  これはクエリ時コストの予算であり、インデックスサイズのキャップではない）を超える/
  CPU p95 が予算を超える場合は、まず拡張（shard 分割・Worker 分割・router 精緻化）で対応し、
  それでも収まらなければ **Worker は router と hot subset のみを担い、完全な検索はローカルリーダー**
  （全インデックスをローカルで読む。評価/ローカル用途の位置づけは維持）へ fallback する。
  これは性能予算超過時の戦術であり、サイズを理由に成長を止める恒常キャップとしては扱わない
  （pruning も品質・権利・鮮度専用であり、サイズ都合で高価値な active を落とさない、§11.2.3）。
  有料プランや他 Cloudflare 製品への退避はしない。

**成長の観測と拡大（§11.2 と連動、提案）**: 成長 KPI（総ページ/節、カバレッジ、広いクエリの
ゼロ件率改善、鮮度・品質）と規模指標（shard バイト数・ファイル数・chunk 数、
per-host/category の占有率）は telemetry として記録・可視化するが、停止や閾値ゲートの
根拠にはしない。自動昇格クォータ（probe/週・新規 active/週）とモザイク予算（§11.1.4）は
junk の流入調整であり、成長そのものを止めるためのものではない。
stale なソースは鮮度理由で demote し（router で cold/除外として明示）、
pruning は品質・権利・鮮度専用とする（§11.2.3。サイズ都合では落とさない）。
trial 14 日・quarantine 30 日の期限切れは未昇格候補の運用クリーンアップとして維持する
（再 probe 可能であり、成長上限ではない。§11.2.2）。
拡大は Worker 物理制限への近さで判断し、通常ビルド/デプロイで自動実行する。
S1 の確認事項は、キャップで止まることではなく、**10x/100x シミュレーションで
scale-out が自動実行され、サイズ理由の昇格停止が起きないこと**である（§11.2.4）。

**P0（主成果物）の範囲（提案）**: (1) GA 上の custom index builder による
.sbin postings + router / derived manifest の生成（短い仕様で文書化・決定論的・
sha256 検証可能。GA の計算資源は設計制約にしないため、生成と比較は GA 側で行う）、
(2) custom の薄い JS クエリ中核/ランタイム
（正規化・軽量トークン化・chunk 内 term lookup・rerank・coverage シグナル。
ゼロ〜最小のランタイム依存）、
(3) workerd ローカル + 実 Free Worker での bundle/Static Assets 読み込みベンチマーク合格。
Python 評価ハーネスは参照実装として parity ゴールデンに使い、ローカル Node FTS5 は
評価/参照専用とし P0 のゲートには使わない。既存 OSS/形式との比較は任意の sanity check に留め、
P0 の合否条件にはしない。

**`read` ツールへの含意**: `read` のライブ取得（HTTP fetch + HTML 抽出）は
subrequests（50/同時接続 6）と HTML parse の CPU を消費し、事前計算では軽くできない。
10ms CPU の枠でどこまで読めるかを別途実測し、収まらない場合は同一ツール面のまま
「search は Worker、read はローカルリーダー」のような分割も含めてベンチマークで決める
（§11.2.5 の層分離は維持する。全文をインデックスへ移す逃げ道は取らない）。

**採用前のベンチマークゲート（提案）**: (a) workerd ローカル（実際の bundle / Static Assets
読み込みを含む）と (b) 実Free Worker への実デプロイの両方で、warm/cold 両方について
p50/p95/p99 レイテンシ、CPU ms/invocation、メモリ、bundle サイズと startup 時間、
クエリあたり取得バイト（ASSETS binding 経由の shard 読み込み量、chunk 数別）、
subrequests 数、rerank 候補数を測り、事前に定めた pass/fail 予算で
判定するまで Worker リーダーを採用しない。予算の初期提案（R13 で確定）:
検索 CPU は p95 ≤5ms（上限 10ms に対して余裕を残す）、p99 は絶対に 10ms 未満、
ピークメモリは 128MB に対して十分な余裕（提案 ≤64MB）、rerank 候補 ≤50、
選択 chunk はクエリあたり ≤3 chunk・合計取得バイト提案 ~2MB 以内、subrequests は一桁台。
いずれも「ローカルで速い」ではなく
**workerd + 実Free Worker の asset/bundle 読み込み込み実測**で満たすことが条件であり、
満たせなければ shard 分割・事前計算強化・候補 cap 削減で再設計する。

### 11.4 段階（S0〜S3）

| 段階 | 内容 | 状態 |
|---|---|---|
| S0 | 現行 5 ソース P1（schema v2、自動 discovery はソース内のみ） | 実装済み |
| S1 | 自動 prospecting + trial + auto-promotion/demotion（§11.2）、opt-out 信号の拡張（max-snippet、TDM best-effort）、モザイク予算（§11.1.4）、schema v3。サイズキャップは置かない。**確認事項**: scale-out（§11.2.4/§11.3.6）と品質専用 pruning の実装、および 10x/100x シミュレーションでサイズ理由の昇格停止が起きず拡張が自動実行されることの確認（キャップ停止のテストはしない） | **実装済み（縦切り、§11.2.6）**。ただしモザイクは trial 限定、v3 レコード項目と Worker scale-out は未実装。サイズキャップなしはテストで固定 |
| S2 | クエリ駆動発見（§11.3.2）+ MCP リーダー（`search`/`read` 互換形状 §11.3.3）。**Worker リーダー（.sbin + 薄い JS コア、workerd/Free）が P0 の主成果物・ゲート**であり、事前計算中心の軽量クエリ経路として Free Worker 性能ゲート（§11.3.6）を満たす場合のみ採用する。ローカル Node FTS5 リーダーは評価/参照専用で P0 ゲートには使わない | 提案（未実装） |
| S3 | 広い評価ゲート（§11.3.4）を満たした上での search-mcp 置換 | 提案（未実装） |

### 11.5 スキーマ v3 の提案（要点）

詳細は SCHEMA.md の「Proposed schema v3」節が正本。**S1 実装付記**:
候補プールは `_state/candidates.json`（運用版 `schema_version: 1`）として
実装済みで、公開 v2 スナップショットはそのまま有効（§11.2.6）。
要点: 候補ステータス
（`candidate`/`trial`/`active`/`quarantined`/`demoted`）、`license_status`（declared/unknown）、
provenance と信号証跡、trial メタデータ、候補プールファイル（`_state/candidates.json`）、
モザイク予算の算定と検証、成長 KPI/telemetry と scale-out・品質 pruning のパラメータ
（§11.2.4、trial/quarantine の運用クリーンアップ含む）、v2 → v3 の移行計画（既存レコードの ID は不変に保つ）。

### 11.6 未決事項・判断が必要な点（2026-12-31 改訂で追加）

| # | 項目 | 暫定提案 / 判断点 |
|---|---|---|
| R1 | クォータ初期値（probe/週、trial ページ既定、新規 active/週） | §11.2.4 の提案値を S1 実装時に確定（ユーザ承認済みは方針であり数値ではない） |
| R2 | モザイク予算の確定値（2,400 字・24 節/ページ）と trial の quarantine 閾値 | 現行スナップショット分布と 37 クエリ評価への影響を測って確定。緩和は評価なしに行わない |
| R3 | TDM/AI opt-out 信号の正確な対象集合と解釈 | 仕様が標準化・安定した信号のみを対象にし、実装時に個別確認。best-effort の範囲を固定する |
| R4 | `max-snippet` パースの端ケース（0 の扱い、複合指令との競合） | §11.1.2 の提案（0 は nosnippet 扱い）を実装時にテストで固定 |
| R5 | クエリミス発見（§11.2.1 源 4）のプライバシー境界 | 集計形・オプトインの可否と保持形を実装時に確定。個人情報は記録しない |
| R6 | 無料検索シグナル（源 5）の原情報源条件 | 利用可否を原情報源の条件で確認してから使う。長期依存にしない |
| R7 | search-mcp との正確な互換面 | §11.3.3 の提案形状を search-mcp 契約と照合して確定 |
| R8 | 広い評価ベンチマークの固定セットと一次資料判定、`read` 成功の定義 | ユーザの実クエリの整備方法と判定基準（期待ドメイン一覧等、`read` 成功率/鮮度の測り方を含む）を S3 前に固定（§11.3.4、§11.2.5 の層分離を前提） |
| R9 | trial 成果物の保持方式 | エフェメラル実行 + 再クロール昇格（§11.2.2）を基本とし、artifact 保持の要否を実装時に確定 |
| R10 | frontier/hub リストの具体構成と保守 | カテゴリ別初期リストと更新手順を S1 実装時に確定 |
| R11 | `license_status` 嗜好付けの範囲 | declared 優先の適用範囲（同点時のみ等）とランキングへの影響測定 |
| R12 | スコアリング重みと日本語 tokenization 方式（§11.3.5） | 成分別 breakdown を見ながら実クエリベンチマーク（開発用）で調整し、held-out で検証。trigram/bigram/Segmenter の比較と variant/synonym 展開辞書の範囲を実装時に確定 |
| R13 | Free Worker の性能予算と配布方式（§11.3.6） | 公式ドキュメントで制限値を再確認し、pass/fail 予算（CPU p95/p99、メモリ、bundle/static asset サイズ、クエリ取得バイト、subrequests、候補 cap）を確定。Cloudflare 依存は Workers のみに限定し（R2/D1/KV/Durable Objects は対象外）、bundle 同梱 / Static Assets（分割配置・複数 Worker）の評価と、`read` の分割要否を workerd ローカル + 実Free Worker 実測ベンチマークで決める。Worker リーダーが P0 主成果物、ローカル Node FTS5 は評価/参照専用 |
| R14 | スケーリングと custom 形式の確定値（§11.3.6） | shard 目標サイズ（1〜2MB）・上限、クエリあたり chunk 数/取得バイト cap、router 構造（プレフィックス範囲/ハッシュバケット/bloom）、hot subset の選定、複数 Worker 分割の境界をベンチマークと成長実測で確定。shard 形式は custom .sbin を第一選択とし、仕様は短く文書化する。既存 OSS/標準形式との比較は任意の参照に留め P0 ゲートにしない。GitHub Pages/raw からの実行時 fetch は前提にせず、将来の明示承認時のみ再検討する（除外済み/任意） |
| R15 | 拡大計画と監視指標の確定値（§11.2.4） | 成長 KPI（総ページ/節、カバレッジ、広いクエリのゼロ件率改善、鮮度・品質）を第一目標とし、規模指標（総量・ファイル数・per-host/category 占有）は telemetry としてのみ扱う（キャップ・停止ゲートにはしない）。拡大の自動実行条件は Worker 物理制限への近さ（ファイル数/Worker、Workers 数、CPU ベンチマーク）とし、trial 14 日・quarantine 30 日（運用クリーンアップ、再 probe 可）、stale 180 日・近重複 80%（品質 pruning）の各提案値を ratify する。pruning は品質・権利・鮮度専用とし、サイズ都合で落とさない。scale-out 機構の実装と 10x/100x シミュレーション（拡張が自動実行されサイズ理由の停止が起きないことの確認）を自動昇格有効化の確認事項とする |

### 11.7 改訂後も維持する非目標・ガードレール

- 無差別・無制限クロール、CAPTCHA 解読、403/429 の回避、robots 迂回、ログイン/ペイウォール
  迂回は引き続き行わない。
- 全文・HTML の保存（`read` の取得本文をリポジトリ/インデックスへキャッシュすること含む）、
  有料 API・有料インフラ・秘密情報を必要とする構成は引き続き取らない。実内容は `read` の
  ライブ取得に一本化し、取得テキストは信頼できない引用データとして扱う（§11.2.5）。
- 新規デーモン/タイマーは作らず、既存クロールワークフローまたは CLI サブコマンドに相乗りする。
- 決定的ビルド、retention/shrink gate、takedown 既定の履歴書換え（限界は §11.1.5 の通り明記）は維持する。
