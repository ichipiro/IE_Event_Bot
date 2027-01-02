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
  - [旧定例会の移行](#旧定例会の移行)専用。通常時は `404`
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

`CRON_ENABLE_AUTO_CLEAN=false` のときは、どちらのルートでも cleanup だけをスキップします。終了済み予定の取り込みとページ ID の修復は[単発取り込みの手順](#終了済みイベントの単発取り込み)を参照してください。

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
5. E2E の登録は、[公開版の試験用 Worker](#11-開発と運用) と対象コードの互換性を確認してから、GitHub Actions の **E2E Staging** で `deploy-and-register-calendar` を手動実行します。E2E Worker の `DISCORD_TOKEN`、`DISCORD_GUILD_ID`、`DISCORD_APPLICATION_ID` を使い、指定サーバーの `/calendar` を新規登録または更新します。`wrangler.e2e.jsonc` の `vars` にないダッシュボード設定はデプロイ時に保持します。[Discord のサーバー限定コマンド登録](https://docs.discord.com/developers/interactions/application-commands#create-guild-application-command)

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

**旧定例会がある場合は、新版で通常同期を始める前に[移行手順](#旧定例会の移行)を確認してください。** 件名だけでは非公開になりません。旧設定を引き継ぐ方法と、[登録・通知を止めて手動で開始する方法](#登録と通知を止めて手動で開始する場合)があります。通常画面の「初期化」は外部公開・Discord 登録・両通知を ON に戻す操作で、停止には使えません。

**設定待ちの定例会を開始するには**

1. 一括で設定待ちにする場合だけ、照合した開催前の Discord 予定を削除します。[未選出の個別保留](#未選出の旧定例会を個別に保留する場合)では削除しません。Google の予定、既存の Notion ページ、過去の投稿は残ります。設定待ちの間は新しい回が見つかっても Notion・Discord に登録せず、通知もしません。
2. 移行終了後、`/event-settings` から開始したいシリーズを選びます。両通知は初期状態で OFF です。必要な通知だけ ON にし、それぞれの宛先とリマインダーの時刻を選びます。ここまででは登録も通知も始まりません。
3. 開始前の回と通知先を確認し、**「設定を確定して開始」**を押します。両通知を OFF のまま登録だけ始めることもできます。選んだ系列だけ、次の同期から内部 Notion と Discord に登録し、外部には公開しません。削除前と同じ回の作成通知は再投稿しません。

通常系列は原則未設定です。意図的に削除し今後も掲載・通知しない通常系列だけは、[Discord 停止を引き継ぎます](#通常系列の-discord-停止を引き継ぐ場合)。Google と Notion 内外への掲載は維持します。単発予定の個別設定や過去の全開催回の一括変更はできません。

Google で選出中の登録済み予定が Discord の一覧から消えても、通常同期では元投稿と保留通知を残します。同じ ID が戻るまでリマインダーを見送り、時間の経過や一覧の欠落だけで再登録しません。移行前から記録がない場合は自動復元できません。[一覧欠落・送信成否不明時の対応](#一覧欠落と送信成否の確認)を参照してください。

**初回同期・照合待ちのとき**

- 「初回同期が完了していません」と表示された場合、設定は保存されていません。同期完了後に `/event-settings` を開き直して再設定します。
- 画面に「照合待ち」と表示された場合や、保存後の同期で `event_settings_binding_pending` が出た場合、設定は保存済みです。Discord との対応が確認できるまで、Google からの反映、Discord からの逆同期、イベント通知、内部 DB の日時変更の反映を保留します。内部公開の予定を識別できない間は公開カレンダーも表示しません。
- KV の反映を待って次回同期の結果を確認します。解消しない場合は、設定を無効化したり対応表を空にしたりせず、[照合エラーの復旧手順](#照合エラーの復旧)に従ってください。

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

[旧定例会の移行点検](#移行点検用の-google-認可)は例外です。設定済みのサービスアカウントで予定の読み取り専用認可を取得し、以下の通常同期の優先順は使いません。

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
- `MEETING_MIGRATION_START`、`MEETING_MIGRATION_EXPECTED`: [旧定例会の移行](#旧定例会の移行)時だけ指定する停止開始時刻と棚卸し件数。照合には旧 `REGULAR_MEETING_CHANNEL_ID` も必要
- `MEETING_MIGRATION_ENDED`: 未選出の通常系列を個別に終了確認した場合だけ指定する[確認値](#未選出の通常系列を終了確認する場合)。通常時は `MEETING_MIGRATION_*` をすべて未設定にする（空文字は不可）
- `MEETING_MIGRATION_DEFER`: 旧設定の引き継ぎで[未選出の旧定例会を1系列だけ保留](#未選出の旧定例会を個別に保留する場合)する確認値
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

## 11. 開発と運用

GitHub Actions、PR テンプレート、Release Please と [公開リリース履歴](CHANGELOG.md) はこのリポジトリで管理します。Python の開発依存は `pyproject.toml`、Node.js と npm の指定は `.node-version` と `package.json`、固定版 Wrangler を含む依存は `package-lock.json` にあります。`npm ci` で導入し、`npm run wrangler -- --version` で版を確認します。

公開 CI 用の Python テストはこのリポジトリの `tests/` で管理し、実装と同じ PR で更新します。追加の開発用テスト、E2E 用 Worker、ブラウザーテスト、設計図と開発文書は別の開発リポジトリで管理します。本番 Worker の実行に開発リポジトリは不要です。

- **公開 CI**：対象リビジョンの `tests/` をそのまま使い、テストが参照する `workers/src/e2e/` だけを[準備スクリプト](.github/scripts/prepare-public-inputs.sh)で公開済みの `v0.14.1` の固定 SHA から展開します。手動 E2E の事前検査も同じ `tests/` を使い、Node テストは固定版から展開します。試験用 Worker と PlantUML の入力も固定版です。外部 PR に非公開ファイルや取得用 Secret を渡しません。
- **開発版のテスト**：開発リポジトリの README に従い、レビュー済みの対象コミットを一時ディレクトリで組み合わせ、`ruff check .`、`pyright`、`pytest -q` を実行します。非公開側の変更は公開 CI に自動反映されません。

### 公開版のローカル検査

履歴の揃った使い捨ての checkout で、対象コミットを選んでから実行します。非公開の開発リポジトリは不要です。CI と同じ Python 3.12 と `.node-version` の Node.js を使います。

```bash
bash .github/scripts/prepare-public-inputs.sh ci
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]' -r workers/requirements.txt
ruff check .
pyright
pytest -q
```

Node の契約テストも行う場合は、別の新しい checkout で `ci` の代わりに `validation` を指定し、上記に加えて `npm ci`、`npm run test:mcp`、`node --test tools/run_cron_e2e.test.mjs tools/register_discord_calendar.test.mjs` を実行します。展開先に既存ファイルがあると準備は停止します。

**復元したファイルはコミットせず、この checkout から本番にデプロイしないでください。** 公開入力に互換性がない場合は手動 E2E を実行せず、公開可能な後継版をレビューして固定 SHA を更新します。

### 本番承認手順

正式タグ・コミット、対象アカウントと Worker、設定・Secret・KV・Durable Object・Cron の変更と保持範囲、検証結果と未解決事項、実行コマンドと切り戻し方針を提示し、明示承認後に限り反映します。版のアップロード・通信切替・切り戻しも対象です。対象や範囲が変われば再承認を得ます。反映後は稼働版と対象 SHA を照合します。データ変更には別途承認が必要です。

## 12. 移行と復旧

### 旧定例会の移行

件名で公開・通知を制限していた版から、シリーズ設定に移すときだけ使う。新しい版で先に同期すると、未設定の回が外部公開され、旧専用先の未送信通知が破棄され得る。Cron の停止だけでは手動同期や Webhook の Alarm は止まらない。

停止前に次のどちらかを選ぶ。**同じ移行で併用しない。**

- [登録と通知を止めて手動で開始](#登録と通知を止めて手動で開始する場合)：照合した開催前の Discord 予定を削除し、旧定例会と未選出の全系列を設定待ちにする。既存の Notion ページと投稿は残す。
- [旧設定を引き継いで再開](#停止から再開まで)：Discord 予定を残し、旧専用先への通知を維持する。未選出は、個別保留する旧定例会1系列と、終了を確認できた通常系列に限る。

#### 停止前の確認

- 旧版で Google・Discord のキュー、snapshot 内の保留操作、Notion の日時変更通知を消化する。全系列を棚卸しし、選出回・件名・対応する Discord 予定と作成投稿、内部 DB の日時と基準値、通常系列の外部ページを確認する。選出なし・未分類・旧専用先を使う単発・外部 DB に残る「定例会」があれば、先に個別の対応を決める。将来分の抽出件数を全系列数の代わりにしない。
- 全系列が `GOOGLE_APPLY_MAX_EVENTS_PER_RUN` 以内であること、同期ロックの有効時間とリクエスト上限内で全件照合できることを確認する。内部対応表の過去ページも通知印の読み取り対象。実際の Cron、watch の期限、Webhook の滞留、各 DB の共有範囲、専用先の閲覧・投稿・履歴参照・リアクション権限を確認する。移行中は予定や元投稿の編集、別経路の書き込みを避ける。
- 未送信の前日通知窓をまたがず、窓の開始まで10分を超える余裕を取る。デプロイ・切り戻しは[本番承認手順](#本番承認手順)、Discord 登録・設定保存やデータ修復はそれぞれの承認後に行う。

#### 旧3系列の停止前照合専用版

通常系列の Discord 予定が取り下げ済みで、旧定例会の選出中・個別保留が各1系列、snapshot が旧専用先の1件だけの場合に限る。通常の `src/entry.py` に照合ルートはない。**照合専用版を通常通信に配信しない。** 版のアップロードと、既存 Secret による外部照合・専用 DO への書き込みは別々に事前承認を受ける。

1. 旧版の Git オブジェクトがある検査環境で `tools.diagnose_legacy_meetings._install_offline_runtime()` を呼び、`tools.legacy_meeting_reader.load_scope()` と `read_ledger()` 2回の結果を使う。過去に確認した対象と一致しなければ中止。`tools.meeting_preflight_review.prepare_review(env, before, after, webhook)` に正式設定の `GCAL_WEBHOOK_URL` を渡す。戻り値は追加変数と単発の `observe` 関数。台帳・変数・認可値を端末やログに出さない。
2. 承認済みの正式版の専用 checkout で `main` を `src/meeting_preflight_entry.py`、`version_metadata.binding` を `MEETING_PREFLIGHT_VERSION` とする。追加変数は旧専用先と `MEETING_PREFLIGHT_PIN`、`MEETING_PREFLIGHT_EXPIRES_AT`、`MEETING_PREFLIGHT_AUTH_SHA256`。移行変数は設定しない。既存 Secret、KV・DO と通常通信の配信先を維持し、版別プレビューが有効な場合のみ `versions upload` する。トリガーや公開設定を変更しない。
3. 版の設定・注記・配信元を再照合し、準備から600秒以内に同じプロセスで `observe(version_id)` に完全な版 ID を渡す。版別 URL の `POST /admin/meeting-preflight` のみ。専用名の `SyncCoordinator` に900秒のロックを取得し、成否にかかわらず解放しない。期限後もロックの保存レコードは残り得る。失敗・応答不明時に再送しない。
4. `True` は Google 閲覧認可での親・差分・再選出、Discord の予定・投稿・専用先権限、Notion のページ・DB 検索と対象 KV の前後比較を通過したことだけを示す。KV は強整合なスナップショットではない。Notion の共有相手・継承権限と Webhook 滞留は別途確認が必要で、`migration_ready` は常に `false`。通常版・停止版に照合用の入口・バインディング・追加認可変数を残さない。

#### Google 差分に取消が残る場合

旧設定を引き継ぐ場合だけ、選出中の旧定例会の**別の開催回**の取消を許容する。更新日時が保存済みカーソルの2分前からカーソルまで（両端を含む）で、親 ID・iCalUID が一致し、取消を含む系列差分全体の指紋が台帳と一致することが必要。全系列を再選出し、選出回・内容・日程も照合する。

新しい取消、親・単発・選出回の取消、通常系列や設定待ちの取消は引き続き停止する。`check-reset` / `reset` には適用しない。取消回の削除や通知を再実行する機能ではなく、台帳の一致だけでは Discord・Notion への反映は分からない。

#### 移行点検用の Google 認可

Worker に設定済みの対象カレンダー専用サービスアカウント（`GOOGLE_SERVICE_ACCOUNT_JSON` または `GOOGLE_SERVICE_ACCOUNT_JSON_B64`）と Web Crypto で署名できる PKCS#8 鍵が必要。点検・操作時の再点検と旧設定の初回引き継ぎでは `calendar.events.readonly` だけを要求する。`status` は Google を呼ばない。通常同期やローカル診断の認証とは別の経路である。

- `check-reset` と `reset` は別々のリクエスト。各リクエストで OAuth 交換は最大1回とし、選出回の個別照合、差分取得、全系列の再選出、該当時の終了確認に同じ認可を使う。直接指定の Bearer、KV の認証キャッシュ、外部ブローカーは使わない。
- 署名・交換・照会の失敗、応答の不整合、認可の利用期限切れでは再取得せず停止する。`reset` 着手後は一部だけ反映済みの可能性があるため、再送しない。読み取り専用なのは Google へのアクセスであり、`reset` は Discord 予定の削除と DO・KV への保存を伴う。

#### 通常系列の Discord 停止を引き継ぐ場合

運用者が選出中の通常予定を意図的に Discord から削除し、**次回以降も同じ系列を掲載・通知しない**と確認した場合だけの例外。`hold` 中に `/event-settings` でその系列の「Discord停止」→「削除して停止」を確定する。外部公開・通知先など、ほかの項目は既定のままにする。個別の通知設定が ON でも、Discord 登録 OFF の間は作成・日程変更通知もリマインダーも送らない。

- 旧台帳と snapshot に件名がなければ「(タイトルなし)」と表示される。事前に確認した系列・選出日時と照合し、対象を一意に識別できなければ操作しない。一覧の欠落や個別取得の `404` だけで削除の意図を推定しない。
- 旧対応表と設定に同じ Discord 予定 ID があり、snapshot と一覧にはなく、個別取得が `404` の場合に限り、予定と元投稿の照合に代えて不在を確認する。検索用の Google 開催回 ID や Discord の ID 形式に合わない値は照会前に拒否する。Google の選出回、Notion 内外の所属・件名・リンク・日時、内部の日時基準と未処理操作の点検は省略しない。旧定例会の疑い、非公開指定、照合待ち、取得失敗や不一致があれば止める。未選出系列には適用しない。
- 初回は予定を復元・再削除せず、Google と Notion 内外を維持する。再開、初回、復旧、終了の点検でも旧 ID の不在を再確認する。`running` のポーリングで旧 ID が再出現したら逆同期前に停止する。通常の変更反映で Notion の「メッセージID」が検索用の Google 開催回 ID に変わっても、旧 Discord ID は逆同期・通知の抑止用に残す。旧回の変更なしで次回に進むと、旧回の対応表と Notion のリンクはそのまま残る。Discord の停止と Google での取消は別で、Google で選出回を取り消した場合は従来どおり Notion 内外の該当ページをアーカイブする。

#### 未選出の旧定例会を個別に保留する場合

旧設定を引き継ぐ際、運用者が特定した未選出の旧定例会1系列だけを設定待ちにできる。終了とはみなさない。既存の設定・選出回・日程・内容ハッシュ・反映待ちのある系列には使えない。`check-reset` / `reset` とは併用不可。

停止版の `MEETING_MIGRATION_DEFER` は次の関数で非公開の環境で計算する。実値は履歴やログに残さない。確認値は対象指定であり、操作の承認ではない。

```python
import hashlib
import json


def defer_review(calendar: str, guild: str, sid: str, uid: str) -> str:
    scope = hashlib.sha256(json.dumps([calendar.strip(), guild.strip()]).encode()).hexdigest()
    uid_hash = hashlib.sha256(json.dumps(uid).encode()).hexdigest()
    data = json.dumps(["defer", scope, sid, uid_hash], separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()
```

親の ID・iCalUID・`confirmed`・繰り返し・「定例会」を含む件名と親の版を照合する。全系列の再選出で次回が見つかる、親の版が変わる、他の系列の照合ができない場合は進めない。`check` は保存せず、`resume` で対象だけを非公開・登録と両通知 OFF として DO に保存する。応答喪失時は `status` と設定を照合し、`hold` に保留設定が残ったら再送せず停止する。通常版で次回が現れても、`/event-settings` で「設定を確定して開始」するまで Notion・Discord への登録と通知は行わない。

例：通常停止1・個別保留1・引き継ぐ定例会1では `MEETING_MIGRATION_EXPECTED=3:1`、`selected=2`、`private=1`、`discord_off=1`、`waiting=1`、`ended=0`。予定・投稿は削除しない。

#### 未選出の通常系列を終了確認する場合

個別保留を除く未選出は原則として移行を止める。終了確認の対象は、運用者が Google の親と開催回を調べ、**旧定例会でない、既に終了した通常系列**と個別に確認できた場合だけ。件名、次回検索の0件、翌日への再確認時刻の更新、親の `404` は終了の根拠にならない。

- 台帳は `selected_id` と `content_hash` が空文字、`schedule` が `null`、反映待ちなし。対象にシリーズ設定を作らない。終了系列も `MEETING_MIGRATION_EXPECTED` の全系列数と処理上限に含める。
- 個別保留を除く未選出がある場合はその全件を確認し、停止版に `MEETING_MIGRATION_ENDED` を指定する。該当がなければ指定しない。一部の系列だけの指定や、Calendar・Guild・系列 ID・iCalUID が異なる確認値では進めない。
- 次の関数は `settings_scope` と `digest` の JSON 形式を再現する。`reviewed` は確認済みの `(系列 ID, iCalUID)` の組だけを渡す。非公開の環境で計算し、実値をコード、コマンド履歴、ログに残さない。

```python
import hashlib
import json


def ended_review(calendar: str, guild: str, reviewed: list[tuple[str, str]]) -> str:
    scope = hashlib.sha256(json.dumps([calendar.strip(), guild.strip()]).encode()).hexdigest()
    data = json.dumps([scope, sorted(reviewed)], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()
```

Worker は親を取得し、`instances` を期間指定なし・`showDeleted=true` で最終ページまで照会する（250件ずつ最大4ページ）。親の繰り返し規則は単一の `RRULE` で、日・週・月・年単位、期限切れの `UNTIL` または実数と一致する `COUNT` に限定する。追加指定は `INTERVAL`、`WKST`、序数なしの `BYDAY` のみ。親と全回が通常の `confirmed` で終了済みであること、系列・UID・元日時・初回・重複の有無を確認する。取消、将来へ動いた例外回、非公開指定、定例会の疑い、Discord 一覧に残る対応、取得不備や上限超過があれば除外しない。

確認値は照合対象を指定するだけで、操作承認用の `digest` とは異なる。親・全開催回の指紋も承認に含め、再開、初回引き継ぎ、復旧、終了の各点検で再取得する。根拠が変われば以前の承認では進めない。終了系列は選出回の照合からだけ外し、台帳・対応表・過去ページを残す。

#### 登録と通知を止めて手動で開始する場合

1. [停止前の確認](#停止前の確認)と[停止手順の1〜2](#停止から再開まで)を行う。`MEETING_MIGRATION_EXPECTED` の左側は未選出を含む全系列数、右側は**選出中で削除を予定する旧定例会の系列数**（1以上）。`MEETING_MIGRATION_ENDED` と `MEETING_MIGRATION_DEFER` は指定しない。`hold` 中に `/event-settings` を登録し、必要なら[通常系列の Discord 停止](#通常系列の-discord-停止を引き継ぐ場合)だけを保存する。定例会と未選出系列には設定を作らない。
2. 停止開始から180〜3600秒の間に `check-reset` を実行する。同期ロック下の点検のみで、予定・投稿・設定・KV は変更しない。旧版の最終同期、両キュー・snapshot の残件、Google 差分と全系列の再選出、各対応表、Notion 内外と日時基準、Discord 一覧・元投稿を照合する。旧件名だけでは削除しない。旧専用先の Bot 投稿とリンクが一致し、一覧と個別取得の両方で Bot 作成・開催前・外部イベント形式・単一回と確認できた予定だけが対象。Discord 自体の繰り返し予定、未分類の予定、外部 DB の旧定例会行、取得失敗や不一致があれば止める。
3. `phase=hold`、`action=reset`、`target=closed`、`webhooks=0`、`ended=0` を確認する。`deletions`（`private` と同数）は削除予定数、`waiting` は削除対象と全未選出系列の合計。`selected` は `discord_off` を含む選出数。例えば全3系列で通常停止1・未選出1・旧定例会1なら、`selected=2`、`discord_off=1`、`deletions=1`、`waiting=2`。未選出の終了や正体を推定せず、全件を保留できる場合に限る。**件数だけで対象を決めず、事前に照合した対象と削除範囲について別途承認を得る。**
4. `check-reset` の `digest` を `X-Migration-Digest` に指定して `reset` を1回だけ実行する。再点検の一致後、DO に `resetting` と停止設定を保存し、削除直前にも個別予定、KV・設定、最終同期時刻、移行記録、Webhook 件数とロックを確認する。点検結果を返す前、着手前、各削除前と完了前には、Google 認可の利用期限、停止時間と前日通知窓までの余裕も再確認する。削除後も判定には点検時の予定を使う。DELETE は `204` のみ受理し、個別取得の `404` と削除後の一覧を照合する。該当の Discord 対応と snapshot を取り除き、選出台帳を保存して `closed` に進む。Google の予定・差分カーソル、Notion ページ・対応表、通知投稿は変更しない。
5. `closed` は通常運転ではない。`status` と反映結果を確認し、[停止手順の8](#停止から再開まで)に従って移行変数を外す。`resume`・`recover`・`complete` は使わない。**応答喪失・失敗・`resetting` では再実行しない。** 一部の削除だけ成功している可能性がある。停止を維持して現物と KV・DO を照合し、修復や切り戻しは別途承認を得る。版を戻しても削除した Discord 予定は復元されない。

通常運転に戻っても設定待ちの系列は Google の次回選出だけを続ける。取消・旧キューからの反映、内部 Notion の日時の書き戻し、登録・通知は行わない。既存ページは消さず、Notion の共有設定も変えない。別のシリーズ ID で作り直した予定には、この停止設定は自動継承されない。

[手動確定](#45-繰り返し予定の設定)した系列だけ内部 Notion・Discord 登録を開始する。待機中の内部日時編集は持ち込まず、再登録時には Google の日時を使う。同じ開催回の作成通知は再投稿しない。日程変更は旧宛先と一致する場合だけ元投稿に返信し、別の作成通知先への新規投稿は次回から。リマインダーは同じ回の送信記録を引き継ぎ、成否不明なら自動再送しない。

#### 停止から再開まで

1. 通常同期を許す版を間に挟まず、停止開始の Unix epoch 秒を `MEETING_MIGRATION_START`、`全系列数:選出中の旧定例会系列数`（両方とも正の整数）を `MEETING_MIGRATION_EXPECTED` に指定した版へ切り替える。旧 `REGULAR_MEETING_CHANNEL_ID` を保持し、通常の作成・リマインダー先とは分ける。`EVENT_SETTINGS_ENABLED`、`GOOGLE_RECURRING_NEXT_ONLY`、`SYNC_DO_LOCK_ENABLED`、`SYNC_ALL_INCLUDE_DISCORD_NOTION` と Discord 同期を有効にする。該当時は個別保留・終了確認の値も同時に指定する。移行変数が1つでも残れば、空文字や不正値でも通常運転に戻らない。途中で開始時刻や設定を書き換えない。
2. 以下の操作はすべて `POST /admin/meeting-migration/<操作>`、管理用 Bearer 必須、本文不要。`status` の `phase=hold` と `webhooks`（待機件数）を確認する。`GET /admin/migration-status` は別の診断。停止中は手動同期・ジョブ・履歴取り込み・watch 更新・トークン投入・公開 `/calendar` は利用不可。Cron は処理を見送り、認証済み Webhook は DO に保存して Alarm を再予約する。上限128件で新規受付は `503`。満杯になる前に中断方針を決める。
3. **ここから7までは旧設定を引き継ぐ場合だけ。** `hold` のまま[コマンドを登録](#45-繰り返し予定の設定)し、署名付き `/event-settings` で選出中の旧定例会だけに内部公開・Discord 登録 ON・作成と日程変更の通知 ON・前日リマインダー ON を保存し、両通知先を旧専用先にする。通常系列は[Discord 停止を引き継ぐ場合](#通常系列の-discord-停止を引き継ぐ場合)を除き未設定のままにする。旧件名は移行漏れの検出にだけ使い、設定対象は Calendar・Guild・シリーズ ID で識別する。
4. 停止開始から180〜3600秒の間に `check` を実行する。旧版の最終同期が停止開始後なら進めない。`selected`（選出数）、`waiting`（個別保留数、省略時0）、`ended`（終了確認数）の合計が全系列数に一致することを確認する。`private`（旧定例会数）と `discord_off`（Discord 停止を引き継ぐ通常系列数）は `selected` の内数で、それぞれ棚卸し結果と照合する。`webhooks`、`action=resume`、`target=ready` を確認し、返された `digest` を `X-Migration-Digest` ヘッダーに指定して `resume` する。点検は同期ロックを使うが、予定・投稿・KV を変更しない。操作時にも再点検し、承認時点と異なれば進めない。
5. `ready` からは設定保存を凍結する。次の全体同期（手動、Cron または Alarm）が初回引き継ぎを行う。Google の差分と再選出、Notion の所属・リンク・日時、Discord の一覧・個別予定・元投稿を照合する。全件取得への切り替え、未反映の単発や選出変更は許さない。**初回は外部予定の作成・更新・削除、逆同期、通知をせず**、KV の選出台帳と差分カーソルだけを引き継ぐ。`resume` 成功やクールダウンによるスキップを引き継ぎ完了とみなさず、`status` で `running` を確認する。
6. `running` では照合済みの状態から同期・通知・公開画面を再開する。設定保存は凍結したまま、滞留分を消化する。Google・Discord のどちらからの変更でも、未分類の定例会や Notion のリンクと対応表の競合を検出した場合は処理を止める。旧定例会の日程変更は専用先の元投稿への返信に限り、元投稿が消えても通常投稿に切り替えない。Google で次回に切り替わった場合も、次回がなく選出が終わった場合も、Discord に未完了の旧回が残れば、変更通知・リマインダーを送る前に処理を止める。移行中のリマインダーは開催予定の回だけを対象にする。
7. 外部掲載の有無、両通知先と返信先、残件を再確認する。`check` で `webhooks=0`、`action=complete`、`target=closed` を確認し、新しいダイジェストを指定して `complete` する。Webhook が空でも未取得の変更があり得るので、両操作で Google の差分と全系列の選出回を再照合する。差分取得に失敗した場合や、未反映の単発・選出回の切り替わりがあれば終了しない。
8. `closed` では再び同期・公開画面を停止し、設定も凍結したままにする。Webhook キューは別 DO なので、最終確認後にも新着はあり得る。`status` を再確認し、承認を受けた版で `MEETING_MIGRATION_START`、`MEETING_MIGRATION_EXPECTED` と、指定した場合は `MEETING_MIGRATION_ENDED`・`MEETING_MIGRATION_DEFER` を**削除**する。`--keep-vars` で残らないことを照合し、保存したシリーズ設定と既存のバインディングを維持する。通常版で移行管理の7入口が `404`、同期・公開範囲・通知・新着分の消化が正常であることを確認する。

#### 中断時の判断

以下の復旧操作は旧設定の引き継ぎ専用。[設定待ちへの初期化](#登録と通知を止めて手動で開始する場合)には使わない。

- タイムアウトや応答喪失では再実行の前に `status` を確認する。`409` は競合や照合不一致、`503` は確認不能や停止中など。ロックや KV 伝播を待ち、`hold` なら原因を解消して再点検する。`ready` なら `resume` を重ねず、初回全体同期の条件を確認する。
- ロック解放後、初回の `busy` で旧状態が一致すれば `check` は `action=recover`、`target=ready` を返す。`saving` で当初の保存計画を再現できれば `target=running` を返す。確認後、`X-Migration-Digest` にそのダイジェストを指定して `recover` する。後者は同じ台帳・カーソルの不足分だけを補う。
- 運転再開後の `busy`、送信成否不明、保存計画や現物の不一致、通知窓・容量・時間の不足は自動復旧しない。投稿履歴、予定、残件と状態を照合し、修復・切り戻しの対象を限定して再承認を得る。KV・DO の消去、移行変数の除去、設定無効化や強制再送で解除しない。Worker の版を戻しても外部データ・投稿・KV・DO は元に戻らない。

#### 一覧欠落と送信成否の確認

- **移行前・移行中**：[意図的な停止を確認した通常系列](#通常系列の-discord-停止を引き継ぐ場合)以外は、選出回の Discord 予定や元投稿が記録にない場合は引き継がない。`meeting_binding_missing` は対応 ID または snapshot の不足であり、実予定の削除を意味しない。`running` の同期で選出回が一覧から消えた場合は `503`・`busy` となり、snapshot を進めない。Google・Notion への先行反映の有無も調べる。
- **通常運転**：`missing_selected` が続く場合は、Google の選出回と対応表、Discord の一覧・個別予定の Guild・ID・日時、Bot の作成投稿と予定リンク、Notion 両 DB の所属・対応・公開範囲を突き合わせる。同期での一覧復帰を待ち、欠落や更新時の `404` だけで再作成しない。既に失った snapshot や元投稿 ID を推測で補わない。
- **移行完了後の旧定例会**：設定と DO の保護記録を維持する。日程変更は同じ宛先の元投稿への返信だけとし、返信不能なら通常投稿に替えない。新しい回の登録は Discord の個別取得で ID・Guild・予定内容を確認する。登録の成否が不明なら `meeting_registration_pending` で設定取得も止め、未照合の予定を通常予定として処理しない。
- **送信成否不明**：投稿やリマインダーの着手後に応答や保存結果を確認できなければ、自動再送を期待しない。専用先の投稿履歴・元投稿への返信・リアクション、DO の着手記録、両キュー・snapshot・通知済みキャッシュを確認する。未達の場合も、再送・修復は範囲を決めて別途承認を得る。`recover` は初回引き継ぎ専用であり、送信保留の解除には使えない。
- **終了系列の再開**：`google_recurring_review_required` が出たら、親と開催回の同一性、単発化・系列分割、反映キューの残件を確認する。同じ終了系列に次回が生じた場合は、通常運転で `/event-settings` から公開・登録・通知設定を明示してから再同期する。別系列や単発への設定の自動継承はしない。

#### 照合エラーの復旧

1. `event_settings_binding_pending` が設定操作で返った場合、選出台帳の `apply_pending` または反映キューに初回反映の残件がある。設定は未保存。同期完了後に `/event-settings` を開き直す。同期側で `google_recurring_queue_pending` が出た場合は、台帳に残件があるのに、同じ選出回がキューにも今回の取得結果にもない。キューを上書きせず Google 反映とカーソル更新を保留するので、KV の反映後に再確認する。長引く場合は `sync:google_apply_queue` の対象 ID と台帳を照合する。
2. 設定画面に「照合待ち」と表示された場合や、保存後の同期で同じエラーが出た場合は、設定を保存済みなので KV の反映を待つ。対応表の欠落・空・別の開催回だけの記録は未登録の証明にならない。対象 ID が読めるまで Google 反映とカーソル更新、内部 Notion の日時変更、Discord 逆同期とイベント通知を保留する。リマインダーは通常予定を含めて送信しない。内部公開の回を識別できなければ、公開カレンダーも Notion の照会前に停止する。
3. 長引く場合や `event_settings_registry_invalid` の場合は、対象 Calendar・Guild、`sync:google_recurring` の選出 ID、`map:gcal_discord` の対応と重複、DO の紐付けを確認する。実際の Discord 予定と両 Notion ページの所属・ID を照合し、矛盾があれば復旧対象を特定して承認を得る。編集可能な `メッセージID` だけで対応を推測しない。`event_settings_unavailable` なら KV・DO のバインディング、同期ロックと次回選出の有効化、読み取り障害を確認する。
4. 正しい対応の復旧後、次の全体同期で `google_apply`・`discord_notion`・有効な場合の `notion_schedule` の成功と残件を確認する。対象の Discord 予定数、外部掲載の有無、通知先を照合する。設定の再保存や初期化、KV・DO の消去で保留を解除しない。

### 終了済みイベントの単発取り込み

**移行中、または設定待ちの系列がある環境では独立 CLI を使わない。** CLI は Worker の KV・DO を参照せず、設定待ちを自動除外できない。通常運転時の Worker 管理 API は設定待ちの系列・開催回・旧 Discord ID・系列 UID を照合して取り込み対象から除き、設定を取得できなければ停止する。

リポジトリルートで `tools.backfill_event_history` を手動実行します。`GOOGLE_API_BEARER_TOKEN`、`GOOGLE_CALENDAR_ID`、`NOTION_TOKEN`、`NOTION_EVENT_INTERNAL_ID` は実行プロセスの環境変数から渡します。通常の自動アーカイブが稼働している環境では、取り込み前に `CRON_ENABLE_AUTO_CLEAN=false` を反映します。

2026年11月を対象にする場合のプレビューは次のとおりです。期間の開始日を含み、終了日を除きます。

```bash
.venv/bin/python -m tools.backfill_event_history --start-date 2026-11-01 --end-date 2026-12-01
```

Google カレンダーの終了済み予定を Notion の内部イベント DB に追加します。イベント名の前後の空白を除き、日本時間の開始日と合わせて照合します。アーカイブ済みやゴミ箱内のページも照合に使い、同名・同日のページが見つかった予定は登録を省略します。Google の繰り返し予定は開催回ごとに照合します。

プレビューには `create`（新規登録）、`existing`（登録済み）、`archived`（アーカイブ済み）、`conflict`（要確認）が表示されます。ゴミ箱内の照合範囲は Notion 検索で取得できるページに依存します。 [Notion の検索仕様](https://developers.notion.com/reference/search-optimizations-and-limitations)

Google の取得結果に ID だけのキャンセルがあっても、同じ ID の予定は対象外です。取得できない削除履歴までは判定できません。CLI、管理 API ともにアーカイブ済みのページを復元しません。

CLI では、同名・同日に有効なページが1件だけあり、Google イベント ID が一致し、`ページID` が空欄で編集時刻を確認できる場合、`repair`（自ページ ID の補完）も表示します。別の ID が入っていれば `conflict`（`page_id_mismatch`）として上書きしません。

同じ引数に `--apply-digest` とプレビューの `apply_digest` を追加すると、再照合して新規登録と補完を実行します。作成・補完後は所属先、表示状態、照合キー、Google イベント ID、自ページ ID を読み戻します。確認できた作成件数を `created`、補完があればその件数を `repaired` に返します。作成後の書き戻しに失敗した場合は、再度プレビューして `repair` を確認し、新しいダイジェストで空欄だけを補完します。

#### Worker の管理 API から実行する場合

`POST /admin/history-backfill` は Worker に設定済みの Google Calendar と Notion の認証を使います。既定では無効です。有効にする場合は、取り込み専用のランダムな Bearer トークンを作り、SHA-256 の16進表記を `HISTORY_BACKFILL_AUTH_SHA256`、最大1時間先の有効期限を UTC の Unix epoch 秒で `HISTORY_BACKFILL_EXPIRES_AT` に設定します。リクエストの `Authorization` ヘッダーにトークンを渡します。

Worker から実行する場合は、ゴミ箱検索に出ないページも既存の同期対応表に記録された ID から照合できます。管理 API は新規登録専用で、既存ページの `ページID` は補完しません。

本文は JSON で指定します。`start_date` は日本時間の開始日を含み、`end_date` は終了日を除きます。どちらも `YYYY-MM-DD` 形式です。

```json
{
  "start_date": "2026-11-01",
  "end_date": "2026-12-01"
}
```

`apply_digest` を省略すると、予定データを書き込まずにプレビューを返します。プレビューの結果を確認し、同じ本文に返された `apply_digest` を加えると再照合して新規登録を実行します。適用には `CRON_ENABLE_AUTO_CLEAN=false` と既存の `SYNC_COORDINATOR` の同期ロックが必要です。1回の適用で最大5件を作成し、`created` に作成件数、`remaining` に残件数を返します。残件の処理や途中エラーからの再開には、新しいプレビューで現状を照合します。適用前に現行版でも自動アーカイブが停止していることを確認し、取り込み中の手動クリーンアップは避けてください。

本番の通常通信を維持する運用では、現行版を100%、取り込み用の版を0%とするデプロイを作成します。通常の Worker URL へのリクエストに `Cloudflare-Workers-Version-Overrides` ヘッダーを付け、`ie-event-bot="<取り込み用の Version ID>"` を指定します。`HISTORY_BACKFILL_VERSION` を Version Metadata バインディングに設定した場合は、応答の `x-ie-backfill-version` ヘッダーで取り込み用の Version ID を照合します。実行後は現行版のみのデプロイに戻し、取り込み用の版を選択できなくします。アップロードと通信構成の変更は事前承認を受けてから実行します。 [Cloudflare のバージョン指定](https://developers.cloudflare.com/workers/versions-and-deployments/version-overrides/) · [本番デプロイの承認手順](#本番承認手順)
