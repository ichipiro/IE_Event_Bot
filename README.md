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
- Discord 予定イベントのリマインダー（既定は前日。繰り返し予定は当日の時刻も選択可）
- Notion イベントページの自動アーカイブ
- まとめ実行ジョブ（`/jobs/run-all`）

### 1.4 Discord カレンダー

- `/calendar` で月間の予定と日別の詳細を表示
- `/event-settings` で Google の繰り返し予定ごとに公開範囲・Discord 登録・通知を設定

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
  - `/calendar`、`/event-settings` と各画面のボタン・メニューを処理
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
- `POST /admin/discord/event-settings/register`
  - 指定サーバーの `/event-settings` を登録・更新
- `POST /admin/external-events/preview?through_year=2025`（2026年は対象外）
  - 外部公開用 Notion DB の整理候補を確認（読み取りのみ）
- `POST /admin/meeting-migration/{status,check,resume,recover,complete,check-reset,reset}`
  - [旧定例会の移行](docs/BACKEND.md#旧定例会の移行)専用。通常時は `404`
- `GET /admin/migration-status`
  - 設定・状態・最終結果を診断表示
  - `?include_checks=1` で外部接続テストを追加
- `GET|POST /jobs/qa-check`
  - Q&A 未回答更新通知
- `GET|POST /jobs/reminder`
  - 前日・当日リマインダー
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

Google カレンダーから同期する繰り返し予定は、シリーズごとに次の1回を選び、設定に従って Discord と Notion に登録します。現在の回の開催最終日の翌日に、その回の開始時刻（日本時間）を迎えてから、次の同期で次回分を登録します。終日予定は翌日0時を基準にします。

### 4.1 Notion からの日程変更

内部イベント DB の「日時」を直接編集します。`NOTION_SCHEDULE_REQUESTS_ENABLED=true` で受付を有効にします。同期済みの Google 起点の単発予定と、現在登録されている繰り返し予定の1回が対象です。

全体同期で前回同期時の日時と照合し、Notion 側の変更を Google カレンダーと、登録が ON の場合は Discord に反映します。両方で日程が変更された場合は Google を優先し、Notion の「日時」に書き戻します。既存行の初回同期は Google の日時を基準にします。時刻付きの予定は開始・終了時刻を指定します。終日の1日だけの予定は開始日のみで指定でき、終了日を入力する場合は現在と同じく開催最終日の翌日を指定します。

日時を空欄にした場合や、終了が開始以前の場合は、次の同期で Google の日時が表示されます。編集直後は内部 DB を参照する Discord カレンダーにも編集中の日時が表示されます。日程変更で次に開催される回が入れ替わると、元の Notion ページは通常の同期でアーカイブされます。

日程変更通知は作成通知と同じ設定で送ります。元の作成通知が同じチャンネルにあれば返信し、通知先が変わった場合や元の投稿を参照できない場合は通常のメッセージで送ります。ただし、旧定例会は移行中も移行完了後も、同じチャンネルの元投稿に返信できなければ送信を保留します。参加表明の案内と ✅ リアクションは作成通知だけに付きます。

### 4.2 Discord のカレンダー表示

`/calendar 年:2026 月:11` を実行すると、Activity が有効な環境では指定月を Discord 内で直接開きます。Activity が無効な環境では、実行した本人に月間カレンダーと日付メニューを表示します。指定範囲は年が1900〜9998、月が1〜12です。年・月を省略した場合は現在年・現在月を使います。前月・今月・翌月への切り替えと更新ができ、予定がある日を選ぶと件名、日時、場所、紐付いている Discord イベントへのリンクを確認できます。「予定なし」と取得エラーは別々に表示します。

通常の表示元は Notion の内部イベント DB（`NOTION_EVENT_INTERNAL_ID`）です。E2E では `NOTION_DISCORD_CALENDAR_ID` に指定した手動テスト用 DB を `/calendar` と Activity で共通して読み取ります。外部に公開しない予定や Discord 登録を停止した予定も、内部 DB にあれば表示されます。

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

対象 Worker の `DISCORD_CALENDAR_ORIGIN` に配信先の HTTPS オリジン、`NOTION_EVENT_ID` に外部公開用データベース ID を設定します。読み取りには既存の `NOTION_TOKEN` を使います。表示するのは外部公開用データベースの件名・日時・場所です。件名では公開を制限しません。内部公開に切り替えた選出回と掲載期間外の予定は表示しません。

### 4.4 Discord Activity のカレンダー

`/calendar` を実行すると、Discord アプリ内でカレンダーが直接開きます。7列のカレンダー上で日付を押すと、コマンドと同じ Notion DB の予定を表示します。Worker は Discord API で対象サーバーの起動中の Activity を照合します。起動時は、照合したチャンネルで直近のコマンドが指定した年月を使います。

1. Discord Developer Portal で、`/calendar` と同じアプリの **Enable Activities** を有効にします。[起動と URL Mapping](https://docs.discord.com/developers/activities/building-an-activity#step-4-running-your-app-in-discord)
2. **URL Mappings** でプレフィックス `/` のターゲットに Worker のホスト名を指定します。
3. Worker に `DISCORD_CALENDAR_ACTIVITY_ENABLED=true`、`DISCORD_APPLICATION_ID`、`DISCORD_GUILD_ID` と、同じアプリの Bot トークン `DISCORD_TOKEN` を設定します。予定の取得には既存の `NOTION_TOKEN` を使います。E2E の手動テスト用 DB にもこの Notion インテグレーションの読み取り権限が必要です。[Activity インスタンスの確認](https://docs.discord.com/developers/activities/development-guides/multiplayer-experience#using-the-activity-instance-api)

### 4.5 繰り返し予定の設定

1. 4.2 と同じ Discord アプリ、署名検証、Interactions Endpoint URL を使います。`EVENT_SETTINGS_ENABLED=true`、`GOOGLE_RECURRING_NEXT_ONLY=true`、`SYNC_DO_LOCK_ENABLED=true`、`STATE_KV`、`SYNC_COORDINATOR` が必要です。
2. 承認を受けたデプロイ後、4.2 の登録例の URL を `https://<worker-domain>/admin/discord/event-settings/register` に替えて POST します。`/calendar` の登録だけでは追加されません。Discord の既定権限は管理者限定です。サーバー設定の「連携サービス」で対象アプリの `/event-settings` に、`workers/wrangler.jsonc` の `EVENT_SETTINGS_ROLE_IDS` に指定した2ロールをそれぞれ許可してください。Worker は管理者、またはどちらかのロールを持つ人にだけ操作を許可します。
3. Google との同期後に `/event-settings` を実行し、件名と次回日時でシリーズを選びます。画面は本人だけに表示されます。内部公開への変更・Discord 停止・初期化は確認後に保存します。同期中や他の人が保存した後はコマンドを開き直してください。

| 項目 | 既定 | 変更したときの動作 |
| --- | --- | --- |
| 公開範囲 | 外部公開 | 内部公開にすると、選出回の外部 Notion ページをアーカイブし、以後の外部登録を停止。Discord 登録は変更しない |
| Discord 予定イベント | ON | OFF では登録済みの予定イベントを削除し、以後の登録と全通知を停止。Google、内部 Notion、公開範囲、個別通知設定は維持 |
| 作成・日程変更通知 | ON | 投稿の有無とチャンネルを指定。既定先は `EVENT_CREATE_CHANNEL_ID` |
| リマインダー | ON・前日 | 投稿の有無とチャンネルを独立して指定。既定先は `REMINDER_CHANNEL_ID`。当日は日本時間の0〜23時から1時間刻みで選択（初期値9時） |

公開・登録の変更は次回以降の同期で反映します。両通知を OFF にしても登録は維持できます。通知先は同じサーバーのテキスト・アナウンスチャンネルです。Bot の投稿権限を確認してください。個別指定先で失敗しても別のチャンネルには転送しません。

前日は開始24時間前を基準に従来の通知窓で判定します。当日は指定時刻から通知窓内の実行で送ります。時刻付き予定は開始時刻以降に送りません。終日予定は当日も対象です。Discord に登録される前に通知窓を過ぎた回には遡って送りません。

**旧定例会がある場合は、新版で通常同期を始める前に[移行手順](docs/BACKEND.md#旧定例会の移行)を確認してください。** 件名だけでは非公開になりません。旧設定を引き継ぐ方法と、[登録・通知を止めて手動で開始する方法](docs/BACKEND.md#登録と通知を止めて手動で開始する場合)があります。通常画面の「初期化」は外部公開・Discord 登録・両通知を ON に戻す操作で、停止には使えません。

**設定待ちの定例会を開始するには**

1. 移行時に照合した開催前の Discord 予定だけを削除します。Google の予定、既存の Notion ページ、過去の投稿は残ります。設定待ちの間は新しい回が見つかっても Notion・Discord に登録せず、通知もしません。
2. 移行終了後、`/event-settings` から開始したいシリーズを選びます。両通知は初期状態で OFF です。必要な通知だけ ON にし、それぞれの宛先とリマインダーの時刻を選びます。ここまででは登録も通知も始まりません。
3. 開始前の回と通知先を確認し、**「設定を確定して開始」**を押します。両通知を OFF のまま登録だけ始めることもできます。選んだ系列だけ、次の同期から内部 Notion と Discord に登録し、外部には公開しません。削除前と同じ回の作成通知は再投稿しません。

通常系列は原則未設定です。意図的に削除し今後も掲載・通知しない通常系列だけは、[Discord 停止を引き継ぎます](docs/BACKEND.md#通常系列の-discord-停止を引き継ぐ場合)。Google と Notion 内外への掲載は維持します。単発予定の個別設定や過去の全開催回の一括変更はできません。

Google で選出中の登録済み予定が Discord の一覧から消えても、通常同期では元投稿と保留通知を残します。同じ ID が戻るまでリマインダーを見送り、時間の経過や一覧の欠落だけで再登録しません。移行前から記録がない場合は自動復元できません。[一覧欠落・送信成否不明時の対応](docs/BACKEND.md#一覧欠落と送信成否の確認)を参照してください。

**初回同期・照合待ちのとき**

- 「初回同期が完了していません」と表示された場合、設定は保存されていません。同期完了後に `/event-settings` を開き直して再設定します。
- 画面に「照合待ち」と表示された場合や、保存後の同期で `event_settings_binding_pending` が出た場合、設定は保存済みです。Discord との対応が確認できるまで、Google からの反映、Discord からの逆同期、イベント通知、内部 DB の日時変更の反映を保留します。内部公開の予定を識別できない間は公開カレンダーも表示しません。
- KV の反映を待って次回同期の結果を確認します。解消しない場合は、設定を無効化したり対応表を空にしたりせず、[照合エラーの復旧手順](docs/BACKEND.md#照合エラーの復旧)に従ってください。

### 4.6 外部公開用 DB の整理候補を確認する

対象は**日本時間で2025年12月31日までに始まった予定**です。2026年1月1日 00:00 以降に始まる予定は残します。年をまたぐ予定も開始日で判定します。

4.2 の認証付き POST の宛先を `/admin/external-events/preview?through_year=2025` に替えます。通常 Worker の設定では `through_year=2026` は拒否されます。

`preview_only: true`、`count`、`targets`（ページ ID と開始日時）、`invalid_dates`（開始日を判定できないページ ID）を確認します。外部 DB だけを照会し、アーカイブや設定変更は行いません。`/jobs/cleanup` は内部 DB 用なので使いません。

`workers/wrangler.jsonc` の `EXTERNAL_EVENT_EXCLUDE_THROUGH_YEAR=2025` は、承認を受けたデプロイ後に外部 DB への再登録と公開画面への掲載を防ぎます。既存行を自動でアーカイブする設定ではありません。候補の確認後、別途承認を受けた行だけをアーカイブし、同期後に再度プレビューして候補が戻らないことを確認します。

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

通常同期の Google 認証ソースの優先順:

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

[旧定例会の移行点検](docs/BACKEND.md#移行点検用の-google-認可)は例外です。設定済みのサービスアカウントで予定の読み取り専用認可を取得し、以下の通常同期の優先順は使いません。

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
- `EVENT_SETTINGS_ENABLED`: シリーズ設定の管理と適用。通常 Worker で有効。無効にすると保存した公開・通知制限も参照されないため、移行後の一時停止には使わない
- `EVENT_SETTINGS_ROLE_IDS`: 管理者以外に設定操作を許可する Discord ロール ID（カンマ区切り、いずれか1つで可）。空欄・形式不正なら管理者のみ。変数自体がない場合だけ旧 `EVENT_SETTINGS_ROLE_ID` を参照
- `MEETING_MIGRATION_START`、`MEETING_MIGRATION_EXPECTED`: [旧定例会の移行](docs/BACKEND.md#旧定例会の移行)時だけ指定する停止開始時刻と棚卸し件数。照合には旧 `REGULAR_MEETING_CHANNEL_ID` も必要
- `MEETING_MIGRATION_ENDED`: 未選出の通常系列を個別に終了確認した場合だけ指定する[確認値](docs/BACKEND.md#未選出の通常系列を終了確認する場合)。通常時は `MEETING_MIGRATION_*` の3変数すべてを未設定にする（空文字は不可）
- `EXTERNAL_EVENT_EXCLUDE_THROUGH_YEAR`: 外部 DB への作成・更新と公開画面から除く最終年。通常 Worker では `2025`。未指定なら制限なし
- `NOTION_SCHEDULE_REQUESTS_ENABLED` は内部 DB の「日時」から Google 予定の日程変更を受け付ける。初期値は `false`。Discord 同期、KV、Durable Object の排他が必要。繰り返し予定の受付には `GOOGLE_RECURRING_NEXT_ONLY` も必要

### 7.4 Cron / watch / ジョブ
- `CRON_ENABLE_SYNC`: cron で `/sync/all` 相当を実行するか
- `CRON_ENABLE_DISCORD_NOTION_SYNC`: cron で Discord->Notion 同期を実行するか
- `CRON_ENABLE_GCAL_WATCH_ENSURE`: watch を「期限確認して必要時のみ register/renew」するか
- `CRON_ENABLE_QA`: Q&A 通知ジョブ実行可否
- `CRON_ENABLE_REMINDER`: 前日・当日リマインダー実行可否
- `CRON_ENABLE_AUTO_CLEAN`: Cron と手動ジョブで終了済み予定をアーカイブするか（未設定時は有効）
- `GCAL_WATCH_RENEW_THRESHOLD_SECONDS`: watch 残り期限がこの秒数未満なら renew
- `WATCH_CHANNEL_ID`: Google watch 登録時の channel ID（未指定時は自動生成）
- `CLEANUP_INTERVAL_SECONDS`: cleanup ジョブの最小実行間隔
- `REMINDER_WINDOW_MINUTES`: 前日は「実行の24時間後」からの開始時刻の幅、当日は指定時刻からの実行時刻の幅（既定15分、下限を含み上限を含まない）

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
- `REMINDER_CHANNEL_ID`: リマインダーの既定チャンネル ID
- `REMINDER_ROLE_ID`: リマインダーに必要なメンション先ロール ID

Q&A の初回実行時、参照 DB の変更時、旧キャッシュからの移行時は、既存の質問を Discord に通知しません。質問番号の補完後に一覧を最後まで取得できた時点で、各ページの更新日時を記録します。以降は新規・更新された未回答の質問だけを通知します。一覧取得に失敗しても前回の記録は消えません。

シリーズごとに通知先を変更しても、メンション先は共通の `EVENT_CREATE_ROLE_ID`、`REMINDER_ROLE_ID` を使います。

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
