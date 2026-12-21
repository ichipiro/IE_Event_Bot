# IE Event Bot

Discord / Google カレンダー / Notion のイベント情報を同期する Cloudflare Workers (Python) プロジェクトです。  
Google Calendar webhook と Discord Bot を入口にして、差分同期、通知、watch 維持、定期メンテナンスを Worker 側で実行します。

## 1. 機能

### 1.1 コア同期
- Google カレンダー差分取得 (`updatedMin` カーソル方式)
- Google イベント -> Notion DB 反映（作成/更新/削除対応）
- Google イベント -> Discord イベント反映
- Discord イベント -> Notion 反映
- Discord イベント -> Google カレンダー反映

### 1.2 Webhook / watch 運用
- `POST /gcal/webhook` で Google 通知を受信し、同期ディスパッチを実行
- Google watch の手動登録 / 更新 API
- cron による watch 自動維持（期限しきい値で renew）

### 1.3 定期ジョブ
- Q&A 未回答更新通知（Notion Q&A DB -> Discord）
- 前日リマインド通知（24 時間後に開始するイベントを Discord 通知）
- Notion イベントページの自動アーカイブ
- まとめ実行ジョブ（`/jobs/run-all`）

### 1.4 Discord カレンダー

- `/calendar` で月間の予定と日別の詳細を表示

## 2. アーキテクチャ概要

主要実装は `workers/` 配下です。

高頻度で更新される状態の扱い:

- `sync:last_epoch` と Google webhook 重複抑止は Durable Object (`SyncCoordinator`) 側で保持
- KV はカーソル、マッピング、キャッシュ、診断結果などの比較的低頻度な状態を保持
- KV へは「値が変わった時だけ」書き込む設計を基本とし、同一内容なら一定時間再保存しない

- エントリポイント: `workers/src/entry.py`
- 状態管理 (KV): `workers/src/state.py`
- 排他ロック (Durable Object): `workers/src/sync_lock_do.py`
- Google 差分取得: `workers/src/google_calendar_sync.py`
- Google 反映（Notion / Discord）: `workers/src/google_apply_sync.py`
- Discord-Notion 同期: `workers/src/discord_notion_sync.py`
- Google 認証: `workers/src/google_auth.py`
- watch 管理: `workers/src/google_watch.py`
- 定期ジョブ: `workers/src/jobs.py`
- 外部疎通確認: `workers/src/health_checks.py`
- PlantUML図: [リポジトリ全体概要](docs/architecture/plantuml/rendered/00-repository-overview.svg) / [`architecture-catalog.md`](docs/architecture/plantuml/architecture-catalog.md) / [信頼境界図](docs/architecture/plantuml/rendered/01-context-trust.svg)

## 3. エンドポイント一覧

`GET /health` と、公開設定を有効にした `GET /calendar` は認証なしで利用できます。同期、管理、ジョブ API は常に `Authorization: Bearer <INTERNAL_API_TOKEN>` を要求し、Secret が未設定でも `401` で拒否します。`POST /gcal/webhook` は `X-Goog-Channel-Token`、`POST /discord/interactions` は Discord のリクエスト署名を検証します。

- `GET /health`
  - ヘルス確認
- `POST /gcal/webhook`
  - Google webhook 受信。`X-Goog-Channel-Token` を検証後、Durable Object（利用不可時は KV）で重複通知を抑止
- `POST /discord/interactions`
  - `/calendar` と表示中のボタン・日付メニューを処理
- `GET /calendar`
  - 外部公開対象の予定を表示
- `GET /`、`GET /activity`
  - 対象サーバーで起動中の Discord Activity に内部イベント DB の予定を表示
- `GET|POST /sync/all` (`/gcal/sync` はエイリアス)
  - 全体同期ディスパッチ
- `GET|POST /sync/discord-notion`
  - Discord Scheduled Events -> Notion 同期
- `POST /admin/google-token`
  - Google access token を KV キャッシュへ手動登録
- `POST /admin/gcal/watch/ensure`
  - watch を ensure（必要時のみ register/renew）
- `POST /admin/discord/calendar/register`
  - 本番 Worker に設定した Discord サーバーの `/calendar` を登録・更新
- `GET /admin/migration-status`
  - 設定・状態・最終結果を診断表示
  - `?include_checks=1` で外部接続テストを追加
- `GET|POST /jobs/qa-check`
  - Q&A 未回答更新通知
- `GET|POST /jobs/reminder`
  - 前日リマインド
- `GET|POST /jobs/cleanup`
  - Notion 内部イベント DB の終了済み予定をアーカイブ
- `GET|POST /jobs/run-all`
  - 同期 + 全ジョブをまとめて実行

`CRON_ENABLE_AUTO_CLEAN=false` のときは、どちらのルートでも cleanup だけをスキップします。終了済み予定の取り込みとページ ID の修復は[単発取り込みの手順](docs/BACKEND.md#終了済みイベントの単発取り込み)を参照してください。

## 4. 同期

- Google 差分取得
- Google -> Notion/Discord 反映
- Discord -> Notion 同期

現行 `workers/wrangler.jsonc` では以下です。

- `SYNC_ALL_INCLUDE_DISCORD_NOTION=true`

Google カレンダーから同期する繰り返し予定は、シリーズごとに次の1回を Discord と Notion に登録します。現在の回の開催最終日の翌日に、その回の開始時刻（日本時間）を迎えてから、次の同期で次回分を登録します。終日予定は翌日0時を基準にします。

### 4.1 Notion からの日程変更

内部イベント DB の「日時」を直接編集します。`NOTION_SCHEDULE_REQUESTS_ENABLED=true` で受付を有効にします。同期済みの Google 起点の単発予定と、現在登録されている繰り返し予定の1回が対象です。

全体同期で前回同期時の日時と照合し、Notion 側の変更を Google カレンダーと Discord に反映します。両方で日程が変更された場合は Google を優先し、Notion の「日時」に書き戻します。既存行の初回同期は Google の日時を基準にします。時刻付きの予定は開始・終了時刻を指定します。終日の1日だけの予定は開始日のみで指定でき、終了日を入力する場合は現在と同じく開催最終日の翌日を指定します。

日時を空欄にした場合や、終了が開始以前の場合は、次の同期で Google の日時が表示されます。編集直後は内部 DB を参照する Discord カレンダーにも編集中の日時が表示されます。日程変更で次に開催される回が入れ替わると、元の Notion ページは通常の同期でアーカイブされます。

日程変更通知は Discord の元の作成通知への返信で送ります。参加表明の案内と ✅ リアクションは作成通知に付きます。元の投稿が削除された場合や、作成通知の ID がまだ保存されていない予定では、変更内容を通常のメッセージで送ります。

### 4.2 Discord のカレンダー表示

`/calendar 年:2026 月:11` を実行すると、Activity が有効な環境では指定月を Discord 内で直接開きます。Activity が無効な環境では、実行した本人に月間カレンダーと日付メニューを表示します。指定範囲は年が1900〜9998、月が1〜12です。年・月を省略した場合は現在年・現在月を使います。前月・今月・翌月への切り替えと更新ができ、予定がある日を選ぶと件名、日時、場所、紐付いている Discord イベントへのリンクを確認できます。「予定なし」と取得エラーは別々に表示します。

通常の表示元は Notion の内部イベント DB（`NOTION_EVENT_INTERNAL_ID`）です。E2E では `NOTION_DISCORD_CALENDAR_ID` に指定した手動テスト用 DB を `/calendar` と Activity で共通して読み取ります。定例会を含む予定は、参照先の「日時」に反映された時点で表示に反映されます。

1. 対象サーバーに Bot をインストールします。アプリのインストールには `applications.commands` スコープが必要で、`bot` スコープに含まれます。[Discord のコマンド認可](https://docs.discord.com/developers/interactions/application-commands#authorizing-your-application)
2. Discord Developer Portal の **General Information** で確認した **Public Key** を、対象 Worker のデプロイ設定で `DISCORD_APPLICATION_PUBLIC_KEY` に設定します。Worker は既存の `DISCORD_GUILD_ID` を対象サーバーに使います。公開キーが空の場合は受付が無効です。[Discord のアプリ設定](https://docs.discord.com/developers/quick-start/getting-started)
3. Worker 反映後、同じ Discord アプリの **Interactions Endpoint URL** を `https://<worker-domain>/discord/interactions` に設定します。[Discord のエンドポイント設定](https://docs.discord.com/developers/interactions/overview#setting-up-an-endpoint)
4. 本番では、デプロイ後に `POST /admin/discord/calendar/register` を呼び出します。Worker に設定済みの `DISCORD_TOKEN`、`DISCORD_GUILD_ID`、`DISCORD_APPLICATION_ID` を使い、対象サーバーの `/calendar` を登録・更新します。リクエスト本文は不要です。

   本番の `INTERNAL_API_TOKEN` を安全に設定済みの端末から実行します。`<worker-domain>` は本番 Worker のホスト名に置き換えます。

   ```bash
   printf 'Authorization: Bearer %s\n' "$INTERNAL_API_TOKEN" |
     curl -sS --fail-with-body --request POST --header @- \
       'https://<worker-domain>/admin/discord/calendar/register'
   ```

   成功時は `200` と `{"ok":true,"command":"calendar","command_id":"<Discord コマンド ID>"}` が返ります。
5. E2E の登録は、GitHub Actions の **E2E Staging** で `deploy-and-register-calendar` を手動実行します。E2E Worker の `DISCORD_TOKEN`、`DISCORD_GUILD_ID`、`DISCORD_APPLICATION_ID` を使い、指定サーバーの `/calendar` を新規登録または更新します。`wrangler.e2e.jsonc` の `vars` にないダッシュボード設定はデプロイ時に保持します。[Discord のサーバー限定コマンド登録](https://docs.discord.com/developers/interactions/application-commands#create-guild-application-command)

Discord に端末から直接登録する場合は、実行環境に `DISCORD_TOKEN`、`DISCORD_GUILD_ID`、`DISCORD_APPLICATION_ID` を設定してリポジトリルートで次のコマンドを実行します。

```bash
node tools/register_discord_calendar.mjs
```

### 4.3 カレンダーの専用画面

`https://<worker-domain>/calendar` からログインなしで月間カレンダーを開けます。Activity を設定していない場合、Discord の `/calendar` にある「カレンダーを開く」からもアクセスできます。日付を押すと、Notion の外部公開用データベースにあるその日の予定を表示します。

対象 Worker の `DISCORD_CALENDAR_ORIGIN` に配信先の HTTPS オリジン、`NOTION_EVENT_ID` に外部公開用データベース ID を設定します。読み取りには既存の `NOTION_TOKEN` を使います。表示するのは外部公開用データベースの件名・日時・場所です。定例会の閲覧には Discord 内の `/calendar` を使います。

### 4.4 Discord Activity のカレンダー

`/calendar` を実行すると、Discord アプリ内でカレンダーが直接開きます。7列のカレンダー上で日付を押すと、コマンドと同じ Notion DB の予定を表示します。Worker は Discord API で対象サーバーの起動中の Activity を照合します。起動時は、照合したチャンネルで直近のコマンドが指定した年月を使います。

1. Discord Developer Portal で、`/calendar` と同じアプリの **Enable Activities** を有効にします。[起動と URL Mapping](https://docs.discord.com/developers/activities/building-an-activity#step-4-running-your-app-in-discord)
2. **URL Mappings** でプレフィックス `/` のターゲットに Worker のホスト名を指定します。
3. Worker に `DISCORD_CALENDAR_ACTIVITY_ENABLED=true`、`DISCORD_APPLICATION_ID`、`DISCORD_GUILD_ID` と、同じアプリの Bot トークン `DISCORD_TOKEN` を設定します。予定の取得には既存の `NOTION_TOKEN` を使います。E2E の手動テスト用 DB にもこの Notion インテグレーションの読み取り権限が必要です。[Activity インスタンスの確認](https://docs.discord.com/developers/activities/development-guides/multiplayer-experience#using-the-activity-instance-api)

## 5. Cron 実行

`workers/wrangler.jsonc` の既定値:

- cron: `*/5 * * * *` (5分)
- `KV_SYNC_COOLDOWN_ENABLED=true`
- `KV_GCAL_DEDUPE_ENABLED=true`
- `KV_RESULT_MIN_WRITE_SECONDS=3600`
- `GCAL_DEDUPE_TTL_SECONDS=86400`
- `SYNC_DO_LOCK_ENABLED=true`
- `SYNC_DO_LOCK_TTL_SECONDS=120`
- `GOOGLE_APPLY_MAX_EVENTS_PER_RUN=5`
- `DISCORD_NOTION_MAX_CHANGES_PER_RUN=2`
- `CRON_ENABLE_SYNC=true`
- `CRON_ENABLE_DISCORD_NOTION_SYNC=false`
- `CRON_ENABLE_GCAL_WATCH_ENSURE=true`
- `CRON_ENABLE_QA=true`
- `CRON_ENABLE_REMINDER=true`
- `CRON_ENABLE_AUTO_CLEAN=false`
- `DISCORD_TO_GOOGLE_SYNC_ENABLED=true`

## 6. シークレット 

- `INTERNAL_API_TOKEN`
- `GCAL_WEBHOOK_TOKEN`
- `NOTION_TOKEN`
- `DISCORD_TOKEN`

`INTERNAL_API_TOKEN` と `GCAL_WEBHOOK_TOKEN` は Wrangler Secret として登録します。`GCAL_WEBHOOK_TOKEN` には推測しにくいランダム値を使い、Google Calendar の上限である256文字以内にします。値は `workers/wrangler.jsonc` や文書へ保存しません。

Google 認証ソースの優先順:

1. `GOOGLE_API_BEARER_TOKEN`
2. KV キャッシュ
3. `GOOGLE_TOKEN_BROKER_URL` + `GOOGLE_TOKEN_BROKER_AUTH`
4. `GOOGLE_SERVICE_ACCOUNT_JSON` または `GOOGLE_SERVICE_ACCOUNT_JSON_B64`

## 7. 主要環境変数

### 7.1 必須クラス
- `INTERNAL_API_TOKEN`: 管理系 API（`/sync/all`, `/jobs/*`, `/admin/*`）の Bearer 認証トークン
- `GCAL_WEBHOOK_TOKEN`: Google watch 登録時に渡し、Webhook の `X-Goog-Channel-Token` と照合する共有トークン
- `GOOGLE_CALENDAR_ID`: 同期対象の Google カレンダー ID
- `GCAL_WEBHOOK_URL`: Google watch 通知の送信先 URL（通常 `https://<worker>/gcal/webhook`）
- `NOTION_TOKEN`: Notion API の認証トークン
- `NOTION_EVENT_INTERNAL_ID`: 内部向けイベント DB の Notion Database ID
- `DISCORD_TOKEN`: Discord Bot トークン
- `DISCORD_GUILD_ID`: 対象 Discord サーバー（Guild）ID

### 7.2 Google 認証ソース（優先順）
1. `GOOGLE_API_BEARER_TOKEN`
2. KV キャッシュ (`google:access_token`, `google:expires_at`) ※ `/admin/google-token` で登録可能
3. `GOOGLE_TOKEN_BROKER_URL` + `GOOGLE_TOKEN_BROKER_AUTH`
4. `GOOGLE_SERVICE_ACCOUNT_JSON` または `GOOGLE_SERVICE_ACCOUNT_JSON_B64`

役割:
- `GOOGLE_API_BEARER_TOKEN`: 固定の Google Access Token を直接使用
- KV キャッシュ: 直近取得した Access Token を再利用（期限管理あり）
- `GOOGLE_TOKEN_BROKER_URL`: 外部トークンブローカーの取得エンドポイント
- `GOOGLE_TOKEN_BROKER_AUTH`: ブローカー呼び出し時の認可トークン
- `GOOGLE_SERVICE_ACCOUNT_JSON`: サービスアカウント JSON（生文字列）
- `GOOGLE_SERVICE_ACCOUNT_JSON_B64`: サービスアカウント JSON の base64 版

備考: 現時点ではサービスアカウント運用(ブローカー不使用)
  
### 7.3 同期・排他
- `SYNC_INTERVAL_SECONDS`: 連続同期の最小間隔（秒）
- `KV_SYNC_COOLDOWN_ENABLED`: クールダウンスキップを有効化（実体は `SyncCoordinator` を優先利用）
- `KV_GCAL_DEDUPE_ENABLED`: webhook 重複通知抑止を有効化（実体は `SyncCoordinator` を優先利用）
- `KV_RESULT_MIN_WRITE_SECONDS`: `result:*` に同一内容を再保存する最小間隔（秒）
- `GCAL_DEDUPE_TTL_SECONDS`: Google webhook 重複抑止レコードの保持秒数
- `SYNC_DO_LOCK_ENABLED`: Durable Object ロックによる同時実行抑止を有効化
- `SYNC_DO_LOCK_TTL_SECONDS`: ロック有効時間（秒）
- `GOOGLE_RECURRING_NEXT_ONLY`: Google の繰り返し予定をシリーズごとに次の1回ずつ同期する。通常 Worker の設定では有効
- `NOTION_SCHEDULE_REQUESTS_ENABLED` は内部 DB の「日時」から Google 予定の日程変更を受け付ける。初期値は `false`。Discord 同期、KV、Durable Object の排他が必要。繰り返し予定の受付には `GOOGLE_RECURRING_NEXT_ONLY` も必要

### 7.4 Cron / watch / ジョブ
- `CRON_ENABLE_SYNC`: cron で `/sync/all` 相当を実行するか
- `CRON_ENABLE_DISCORD_NOTION_SYNC`: cron で Discord->Notion 同期を実行するか
- `CRON_ENABLE_GCAL_WATCH_ENSURE`: watch を「期限確認して必要時のみ register/renew」するか
- `CRON_ENABLE_QA`: Q&A 通知ジョブ実行可否
- `CRON_ENABLE_REMINDER`: 前日リマインド実行可否
- `CRON_ENABLE_AUTO_CLEAN`: Cron と手動ジョブで終了済み予定をアーカイブするか（未設定時は有効）
- `GCAL_WATCH_RENEW_THRESHOLD_SECONDS`: watch 残り期限がこの秒数未満なら renew
- `WATCH_CHANNEL_ID`: Google watch 登録時の channel ID（未指定時は自動生成）
- `CLEANUP_INTERVAL_SECONDS`: cleanup ジョブの最小実行間隔
- `REMINDER_WINDOW_MINUTES`: 「24時間後」から何分幅で通知対象にするか

### 7.5 Discord 同期制御
- `DISCORD_TO_GOOGLE_SYNC_ENABLED`: Discord 変更を Google に反映する経路を有効化
- `DISCORD_SYNC_ENABLED`: Google->Discord 反映自体の有効/無効
- `DISCORD_APPEND_GCAL_MARKER`: Discord イベント本文に gcal-id マーカーを追記するか
- `DISCORD_ORIGIN_MARKER_PREFIX`: マーカー接頭辞（例: `[gcal-id:`）
- `DISCORD_DESCRIPTION_LIMIT`: Discord イベント本文の最大文字数
- `DISCORD_NAME_LIMIT`: イベント名の最大文字数
- `DISCORD_LOCATION_LIMIT`: 場所の最大文字数
- `DISCORD_LOCATION_FALLBACK`: 場所が空のときの代替文字列

### 7.6 Notion プロパティ名上書き
- `NOTION_PROP_TITLE`
- `NOTION_PROP_CONTENT`
- `NOTION_PROP_DATE`
- `NOTION_PROP_MESSAGE_ID`
- `NOTION_PROP_CREATOR_ID`
- `NOTION_PROP_PAGE_ID`
- `NOTION_PROP_EVENT_URL`
- `NOTION_PROP_GOOGLE_EVENT_ID`
- `NOTION_PROP_LOCATION`

役割:
- Notion DB の列名が既定値（`イベント名`, `内容`, `日時` など）と違う場合に、実際の列名へマッピングするための設定群
- 例: `NOTION_PROP_DATE=開始日時` を設定すると、同期時の日付書き込み先が `開始日時` プロパティになる

### 7.7 Q&A / リマインド
- `NOTION_QA_ID`: Bot の接続に共有した Q&A 元データベースの ID（URL の `?v=` 以降のビュー ID ではありません）
- `QA_CHANNEL_ID`: 未回答更新を通知する Discord チャンネル ID
- `EVENT_CREATE_CHANNEL_ID`: Discord で新規イベント作成が観測されたときに通知するチャンネル ID
- `EVENT_CREATE_ROLE_ID`: イベント作成通知時にメンションするロール ID
- `REMINDER_CHANNEL_ID`: 前日リマインド送信先チャンネル ID
- `REMINDER_ROLE_ID`: リマインド時にメンションするロール ID
- `REGULAR_MEETING_CHANNEL_ID`: 名前に「定例会」を含む Discord イベントの通知先チャンネル ID

Q&A の初回実行時、参照 DB の変更時、旧キャッシュからの移行時は、既存の質問を Discord に通知しません。質問番号の補完後に一覧を最後まで取得できた時点で、各ページの更新日時を記録します。以降は新規・更新された未回答の質問だけを通知します。一覧取得に失敗しても前回の記録は消えません。

`REGULAR_MEETING_CHANNEL_ID` を設定すると、定例会の両通知はこのチャンネルを優先します。未設定・空文字・空白のみの場合は、作成通知は `EVENT_CREATE_CHANNEL_ID`、前日リマインドは `REMINDER_CHANNEL_ID` を使います。メンションするロールは、それぞれ既存の `EVENT_CREATE_ROLE_ID`、`REMINDER_ROLE_ID` を使います。

作成通知は設定後に新規検知したイベントが対象です。保存済みスナップショットにある既存イベントへは遡って送信しません。

## 8. Notion DB 想定スキーマ

既定プロパティ名（上書きしない場合）:

- イベント DB
  - `イベント名` (title)
  - `内容` (rich_text)
  - `日時` (date)
  - `メッセージID` (rich_text)
  - `作成者ID` (rich_text)
  - `ページID` (rich_text)
  - `イベントURL` (url)
  - `GoogleイベントID` (rich_text)
  - `場所` (rich_text)

- Q&A DB
  - `質問` (title)
  - `回答` (rich_text)
  - `質問番号` (number)

## 9. 初期動作確認

```bash
BASE_URL="https://<worker-domain>"
TOKEN="<INTERNAL_API_TOKEN>"
```

1. ヘルスチェック
```bash
curl -sS "$BASE_URL/health"
```

2. 設定・状態確認
```bash
curl -sS -H "Authorization: Bearer $TOKEN" \
  "$BASE_URL/admin/migration-status"
```

3. 外部疎通を含む診断
```bash
curl -sS -H "Authorization: Bearer $TOKEN" \
  "$BASE_URL/admin/migration-status?include_checks=1"
```

4. 手動同期
```bash
curl -sS -X POST -H "Authorization: Bearer $TOKEN" \
  "$BASE_URL/sync/all"
```

5. watch ensure
```bash
curl -sS -X POST -H "Authorization: Bearer $TOKEN" \
  "$BASE_URL/admin/gcal/watch/ensure"
```

`GCAL_WEBHOOK_TOKEN` の初回導入時または変更時は、watch ensure が保存済み fingerprint の不一致を検出して watch を再登録します。実環境では、新しい watch の通知に `X-Goog-Channel-Token` が付くことを別途確認します。

## 10. トラブルシュートの入口

- `/sync/all` が `cooldown_skip`: `SYNC_INTERVAL_SECONDS` と `sync:last_epoch` を確認
- `/sync/all` が `in_progress_skip`: `sync_lock` と `SYNC_DO_LOCK_TTL_SECONDS` を確認
- Google 認証失敗: `/admin/migration-status` の `google_auth` を確認
- watch 更新失敗: `watch_state.expiration` と `CRON_ENABLE_GCAL_WATCH_ENSURE` を確認
- キュー滞留: `sync:google_apply_queue` と `sync:discord_notion_queue` を確認
- 疎通切り分け: `/admin/migration-status?include_checks=1`

## 11. 開発メモ

- Python package metadata: `pyproject.toml`
- 開発依存: `ruff`, `pytest`, `pyright`
- Node.js / npm本体: WSL共通環境へ導入。使用版は`.node-version`と`package.json`で指定し、セットアップは[`docs/REQUIREMENTS.md`](docs/REQUIREMENTS.md)を参照
- Wranglerと依存パッケージ: `package.json`, `package-lock.json`
- 固定 Wrangler の導入と版確認: `npm ci`、`npm run wrangler -- --version`
- ローカルテスト: [`docs/TESTING.md`](docs/TESTING.md)
- リリース補助: `.release-please-config.json`
- Git/Fork/Upstream/Release運用: [`docs/fork-upstream-workflow.md`](docs/fork-upstream-workflow.md)
