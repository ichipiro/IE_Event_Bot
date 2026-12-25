# バックエンド設計

## 概要

IE Event Bot は Cloudflare Python Workers 上で動作し、Discord、Google Calendar、Notion のイベント情報を同期する。HTTP リクエストと Cron を入口に、外部 API 呼び出し、状態保存、通知、保守ジョブを実行する。

```text
HTTP / Cron
    │
    ▼
workers/src/entry.py
    │
    ├── Google Calendar 差分取得
    ├── Notion / Discord への反映
    ├── Discord 差分取得と Google / Notion への反映
    └── Q&A・リマインド・クリーンアップ
    │
    ▼
StateStore
    ├── Workers KV: カーソル、対応表、キュー、キャッシュ、診断結果
    └── Durable Object: ロック、最終同期時刻、Webhook 重複抑止、E2E cleanup 所有権
```

## モジュール

| ファイル | 責務 |
| --- | --- |
| `workers/src/entry.py` | HTTP ルーティング、Cron、認可、同期ディスパッチ |
| `workers/src/google_calendar_sync.py` | `updatedMin` を使う Google Calendar 差分取得 |
| `workers/src/google_apply_sync.py` | Google イベントの Notion / Discord 反映 |
| `workers/src/discord_notion_sync.py` | Discord の差分検出、Notion / Google 反映 |
| `workers/src/google_event_content.py` | 往復同期の内容比較 |
| `workers/src/google_auth.py` | Google アクセストークンの優先順位、取得、KV キャッシュ |
| `workers/src/google_watch.py` | Google Calendar watch の登録・更新・期限確認 |
| `workers/src/jobs.py` | Q&A 通知、前日・当日リマインダー、Notion クリーンアップ |
| `workers/src/event_settings.py` | シリーズ設定の検証、版管理、開催回と Discord 予定の照合 |
| `workers/src/discord_event_settings.py` | `/event-settings` の操作権限、一覧・詳細・確認画面 |
| `workers/src/meeting_migration.py`、`meeting_migration_check.py` | 旧定例会の現物照合、初回引き継ぎと復旧、設定待ちへの初期化 |
| `workers/src/external_events.py` | 外部公開の開始年判定、外部 DB 整理候補の読み取り |
| `workers/src/notion_calendar_data.py` | Notion の内部・外部公開イベント DB から月表示を取得 |
| `workers/src/health_checks.py` | Notion、Discord、Google の疎通診断 |
| `workers/src/state.py` | 状態ストアの抽象化 |
| `workers/src/sync_lock_do.py` | `SyncCoordinator` Durable Object |
| `workers/src/e2e/e2e_entry.py` | E2E 専用 route allowlist、run ID、status、Cron 無効化 |
| `workers/src/e2e/e2e_*_probe.py` | 専用外部資源の CRUD、所有権確認、cleanup |

## HTTP ルート

`workers/src/entry.py` で確認できるルート:

- `GET /health`
- `POST /gcal/webhook`
- `POST /discord/interactions`
- `GET /calendar`
- `GET /`、`GET /activity`（Discord Activity が有効な場合）
- `GET /activity.js`、`GET /activity.css`（Discord Activity が有効な場合）
- `GET|POST /sync/all`
- `GET|POST /gcal/sync`
- `GET|POST /sync/discord-notion`
- `POST /admin/google-token`
- `POST /admin/gcal/watch/ensure`
- `POST /admin/discord/calendar/register`（本番 Worker）
- `POST /admin/discord/event-settings/register`（本番 Worker）
- `POST /admin/external-events/preview?through_year=2025`（通常 Worker の設定では2026年を残す）
- `POST /admin/history-backfill`（単発取り込み時のみ有効）
- `POST /admin/meeting-migration/{status,check,resume,recover,complete,check-reset,reset}`（旧定例会の移行時のみ）
- `GET /admin/migration-status`
- `GET|POST /jobs/qa-check`
- `GET|POST /jobs/reminder`
- `GET|POST /jobs/cleanup`
- `GET|POST /jobs/run-all`

一部ルートはコード上で HTTP メソッドを厳密に限定していない。クライアントは上記の意図されたメソッドを使用する。

同期、通常の管理 API、ジョブは `INTERNAL_API_TOKEN` を照合し、未設定の場合も拒否する。履歴取り込みの認可は下記を参照する。`/gcal/webhook` は Bearer 認可ではなく、Google watch に設定した `GCAL_WEBHOOK_TOKEN` と受信した `X-Goog-Channel-Token` を照合する。

`POST /admin/discord/calendar/register` は `Authorization: Bearer <INTERNAL_API_TOKEN>` で認可する。リクエスト本文は不要。Worker に設定した `DISCORD_TOKEN`、`DISCORD_APPLICATION_ID`、`DISCORD_GUILD_ID` で、指定サーバーの `/calendar` だけを登録・更新する。E2E は `/admin/e2e/calendar/register` を使う。

| HTTP ステータス | 結果 |
| --- | --- |
| `200` | 登録・更新成功。`{"ok":true,"command":"calendar","command_id":"<Discord コマンド ID>"}` |
| `401` | 管理 API の Bearer 認可失敗 |
| `405` | メソッドが `POST` 以外 |
| `502` | Discord API への通信・登録失敗、または応答が不正 |
| `503` | Worker の登録用設定が未設定または不正 |
| `504` | Discord API の呼び出しがタイムアウト |

`POST /admin/discord/event-settings/register` は同じ認可と登録先で `/event-settings` だけを登録・更新する。成功応答の `command` は `event-settings`。機能が無効なら `503 event_settings_disabled` を返す。

外部 DB の整理候補は `POST /admin/external-events/preview` に `through_year` だけを1回指定して確認する。指定可能な年は `2025` / `2026` で、`EXTERNAL_EVENT_EXCLUDE_THROUGH_YEAR` があればその年を上限とする。上限超過（`through_year_exceeds_cutoff`）などの引数不正は `400`、除外年・DB の設定不備は `503`、照会失敗や別 DB の行が混入した場合は部分結果を返さず `502`。日付不明の行は `invalid_dates` に分ける。[確認手順](../README.md#46-外部公開用-db-の整理候補を確認する)を参照。以下の履歴取り込みとは別で、適用 API はない。

### 旧定例会の移行

件名で公開・通知を制限していた版から、シリーズ設定に移すときだけ使う。新しい版で先に同期すると、未設定の回が外部公開され、旧専用先の未送信通知が破棄され得る。Cron の停止だけでは手動同期や Webhook の Alarm は止まらない。

停止前に次のどちらかを選ぶ。**同じ移行で併用しない。**

- [登録と通知を止めて手動で開始](#登録と通知を止めて手動で開始する場合)：照合した開催前の Discord 予定を削除し、旧定例会と未選出の全系列を設定待ちにする。既存の Notion ページと投稿は残す。
- [旧設定を引き継いで再開](#停止から再開まで)：Discord 予定を残し、旧専用先への通知を維持する。未選出は終了を確認できた通常系列に限る。

#### 停止前の確認

- 旧版で Google・Discord のキュー、snapshot 内の保留操作、Notion の日時変更通知を消化する。全系列を棚卸しし、選出回・件名・対応する Discord 予定と作成投稿、内部 DB の日時と基準値、通常系列の外部ページを確認する。選出なし・未分類・旧専用先を使う単発・外部 DB に残る「定例会」があれば、先に個別の対応を決める。将来分の抽出件数を全系列数の代わりにしない。
- 全系列が `GOOGLE_APPLY_MAX_EVENTS_PER_RUN` 以内であること、同期ロックの有効時間とリクエスト上限内で全件照合できることを確認する。内部対応表の過去ページも通知印の読み取り対象。実際の Cron、watch の期限、Webhook の滞留、各 DB の共有範囲、専用先の閲覧・投稿・履歴参照・リアクション権限を確認する。移行中は予定や元投稿の編集、別経路の書き込みを避ける。
- 未送信の前日通知窓をまたがず、窓の開始まで10分を超える余裕を取る。デプロイ・切り戻しは[本番承認手順](fork-upstream-workflow.md#20-本番workerのデプロイ)、Discord 登録・設定保存やデータ修復はそれぞれの承認後に行う。

#### 移行点検用の Google 認可

Worker に設定済みの対象カレンダー専用サービスアカウント（`GOOGLE_SERVICE_ACCOUNT_JSON` または `GOOGLE_SERVICE_ACCOUNT_JSON_B64`）と Web Crypto で署名できる PKCS#8 鍵が必要。点検・操作時の再点検と旧設定の初回引き継ぎでは `calendar.events.readonly` だけを要求する。`status` は Google を呼ばない。通常同期やローカル診断の認証とは別の経路である。

- `check-reset` と `reset` は別々のリクエスト。各リクエストで OAuth 交換は最大1回とし、選出回の個別照合、差分取得、全系列の再選出、該当時の終了確認に同じ認可を使う。直接指定の Bearer、KV の認証キャッシュ、外部ブローカーは使わない。
- 署名・交換・照会の失敗、応答の不整合、[認可の利用期限](SECURITY.md#外部-api)切れでは再取得せず停止する。`reset` 着手後は一部だけ反映済みの可能性があるため、再送しない。読み取り専用なのは Google へのアクセスであり、`reset` は Discord 予定の削除と DO・KV への保存を伴う。

#### 旧版の欠落回・未選出系列の読み取り診断

[ローカル診断ツール](../tools/diagnose_legacy_meetings.py)は、v0.12.1 の3系列（Discord の記録が欠けた選出回 A、未選出 B、旧専用先の記録がある残り1系列）専用。リポジトリルートで `.venv/bin/python -m tools.diagnose_legacy_meetings --help` は通信しない。**本番参照は別途承認後のみ**。`--help` を `--read-kv` に替えると、[読み取りアダプター](../tools/legacy_meeting_reader.py)が固定版 Wrangler の既存認証で `STATE_KV` の台帳・対応表2件・snapshot・両キューを読む。旧版の Git オブジェクトがローカルにない、対象設定や台帳構成が異なる、照合前後で KV の値が変わる場合は結果を返さない。2回の一致は KV の最新性や同時更新の不在を保証しない。

##### 診断用の認証準備

**認証の確認・更新と本番データの照合は別々に承認を得る。** 読み取り専用なのは診断の操作であり、Wrangler の OAuth や Discord の Bot 自体に書き込み権限がないという意味ではない。

1. **Cloudflare の接続先を確認する。** 診断は `workers/wrangler.jsonc` の `account_id` と `STATE_KV` の本番 `id` を使う。別アカウントの MCP や `preview_id` で代用しない。診断には `CLOUDFLARE_API_TOKEN` を渡さず、Wrangler の自動再認証も許可しない。
2. **既存セッションの更新を承認した場合のみ**、運用者が診断と同じ WSL ユーザーの非公開端末で、環境変数による Cloudflare 認証を使わず、ルートから `CI=true node_modules/.bin/wrangler whoami --config workers/wrangler.jsonc --env-file /dev/null` で対象アカウントへの所属を確認する。非対話でも期限切れの OAuth を更新・保存し得る。出力は共有しない。所属だけでは KV の読み取り権限は分からない。
3. **未認証なら停止する。** 再ログインは権限と保存先を確認し、別途承認後に本人が行う。固定版の `node_modules/.bin/wrangler login` は既定プロファイルを更新するため、`workers/` に別プロファイルが割り当てられている場合は使わない。4.127.1 の KV 用 OAuth スコープは `workers_kv:write` で、`workers_kv:read` は選べない。読み取り権限だけの認可が必要なら、権限を広げず `Workers KV Storage Read` 限定の別経路を検討する。現行の診断はその API トークンには未対応。

外部サービスは、承認済みの認証元から次の条件を満たすものだけを用意する。Worker の Secret、KV の Google 認証キャッシュ、秘密鍵は取り出さない。認証の新規発行・権限変更・共有先追加が必要ならその手前で止める。

| オプション | 診断プロセス専用の環境変数 | 必要なアクセス |
| --- | --- | --- |
| `--google` | `IE_DIAG_GOOGLE_TOKEN` | 対象カレンダーに限定した主体の短期アクセストークン。`calendar.events.readonly` で予定の詳細・親・開催回を読めること。更新トークンは渡さない。 |
| `--discord` | `IE_DIAG_DISCORD_TOKEN` | 対象サーバーの予定を読める認可済み Bot。通常先・旧専用先の両方で `VIEW_CHANNEL` と `READ_MESSAGE_HISTORY`、元投稿の本文を確認できること。個人トークンの使用や稼働中の Bot トークンの再発行はしない。 |
| `--notion` | `IE_DIAG_NOTION_TOKEN` | 内部・外部の対象2 DB にのみ接続し、対象ページと DB 検索結果を読める `Read content` のみのインテグレーション。 |

##### 承認後の照合

まず `--read-kv` だけで台帳を確認し、失敗時は停止する。`ledger_unavailable` は取得や解析の失敗で、認証期限切れや台帳の消失を断定できない。外部照合時は承認したオプションだけを追加し、対応する値だけを `Bearer`・`Bot` 接頭辞なしで実行プロセスに一時注入する。引数・設定ファイル・シェル履歴・ログ・チャットに残さない。`auth_missing` はそのサービスを照会できていないことを示す。

- Google：A の選出回と、B の親・開催回を照合する。`evidence_matched` は下記の Google 側の検査を通ったことだけを示す。`pages_read` は取得ページ数。取消・未終了の観測フラグがないことは全回の確認を意味しない。
- Discord：予定一覧、A の個別取得、通常先と旧専用先の作成投稿候補（各最新400件まで）を分けて確認する。Google も指定した場合は A の予定内容と B の対応 ID の一覧掲載も照合する。
- Notion：A の内外ページと各 DB のリンク検索を照合する。検索だけは `POST` を使う。`public_url` の有無だけでは公開・共有範囲は分からないため、画面でも確認する。

出力は匿名の所見のみ。終了コード `0` でも `manual_review_required` で、未指定・認証不足・HTTP エラー（404 を含む）・一覧や履歴の欠落から削除や終了を推定しない。移行点検の代替にはならず、修復・同期・通知・設定変更は行わない。

#### 通常系列の Discord 停止を引き継ぐ場合

運用者が選出中の通常予定を意図的に Discord から削除し、**次回以降も同じ系列を掲載・通知しない**と確認した場合だけの例外。`hold` 中に `/event-settings` でその系列の「Discord停止」→「削除して停止」を確定する。外部公開・通知先など、ほかの項目は既定のままにする。個別の通知設定が ON でも、Discord 登録 OFF の間は作成・日程変更通知もリマインダーも送らない。

- 旧台帳と snapshot に件名がなければ「(タイトルなし)」と表示される。事前に確認した系列・選出日時と照合し、対象を一意に識別できなければ操作しない。一覧の欠落や個別取得の `404` だけで削除の意図を推定しない。
- 旧対応表と設定に同じ Discord 予定 ID があり、snapshot と一覧にはなく、個別取得が `404` の場合に限り、予定と元投稿の照合に代えて不在を確認する。検索用の Google 開催回 ID や Discord の ID 形式に合わない値は照会前に拒否する。Google の選出回、Notion 内外の所属・件名・リンク・日時、内部の日時基準と未処理操作の点検は省略しない。旧定例会の疑い、非公開指定、照合待ち、取得失敗や不一致があれば止める。未選出系列には適用しない。
- 初回は予定を復元・再削除せず、Google と Notion 内外を維持する。再開、初回、復旧、終了の点検でも旧 ID の不在を再確認する。`running` のポーリングで旧 ID が再出現したら逆同期前に停止する。通常の変更反映で Notion の「メッセージID」が検索用の Google 開催回 ID に変わっても、旧 Discord ID は逆同期・通知の抑止用に残す。旧回の変更なしで次回に進むと、旧回の対応表と Notion のリンクはそのまま残る。Discord の停止と Google での取消は別で、Google で選出回を取り消した場合は従来どおり Notion 内外の該当ページをアーカイブする。

#### 未選出の通常系列を終了確認する場合

旧設定を引き継ぐ経路では、未選出は原則として移行を止める。例外は、運用者が Google の親と開催回を調べ、**旧定例会でない、既に終了した通常系列**と個別に確認できた場合だけ。件名、次回検索の0件、翌日への再確認時刻の更新、親の `404` は終了の根拠にならない。

- 台帳は `selected_id` と `content_hash` が空文字、`schedule` が `null`、反映待ちなし。対象にシリーズ設定を作らない。終了系列も `MEETING_MIGRATION_EXPECTED` の全系列数と処理上限に含める。
- 未選出がある場合は全件を確認し、停止版に `MEETING_MIGRATION_ENDED` を指定する。未選出がなければ指定しない。一部の系列だけの指定や、Calendar・Guild・系列 ID・iCalUID が異なる確認値では進めない。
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

1. [停止前の確認](#停止前の確認)と[停止手順の1〜2](#停止から再開まで)を行う。`MEETING_MIGRATION_EXPECTED` の左側は未選出を含む全系列数、右側は**選出中で削除を予定する旧定例会の系列数**（1以上）。`MEETING_MIGRATION_ENDED` は指定しない。`hold` 中に `/event-settings` を登録し、必要なら[通常系列の Discord 停止](#通常系列の-discord-停止を引き継ぐ場合)だけを保存する。定例会と未選出系列には設定を作らない。
2. 停止開始から180〜3600秒の間に `check-reset` を実行する。同期ロック下の点検のみで、予定・投稿・設定・KV は変更しない。旧版の最終同期、両キュー・snapshot の残件、Google 差分と全系列の再選出、各対応表、Notion 内外と日時基準、Discord 一覧・元投稿を照合する。旧件名だけでは削除しない。旧専用先の Bot 投稿とリンクが一致し、一覧と個別取得の両方で Bot 作成・開催前・外部イベント形式・単一回と確認できた予定だけが対象。Discord 自体の繰り返し予定、未分類の予定、外部 DB の旧定例会行、取得失敗や不一致があれば止める。
3. `phase=hold`、`action=reset`、`target=closed`、`webhooks=0`、`ended=0` を確認する。`deletions`（`private` と同数）は削除予定数、`waiting` は削除対象と全未選出系列の合計。`selected` は `discord_off` を含む選出数。例えば全3系列で通常停止1・未選出1・旧定例会1なら、`selected=2`、`discord_off=1`、`deletions=1`、`waiting=2`。未選出の終了や正体を推定せず、全件を保留できる場合に限る。**件数だけで対象を決めず、事前に照合した対象と削除範囲について別途承認を得る。**
4. `check-reset` の `digest` を `X-Migration-Digest` に指定して `reset` を1回だけ実行する。再点検の一致後、DO に `resetting` と停止設定を保存し、削除直前にも個別予定、KV・設定、最終同期時刻、移行記録、Webhook 件数とロックを確認する。点検結果を返す前、着手前、各削除前と完了前には、Google 認可の利用期限、停止時間と前日通知窓までの余裕も再確認する。削除後も判定には点検時の予定を使う。DELETE は `204` のみ受理し、個別取得の `404` と削除後の一覧を照合する。該当の Discord 対応と snapshot を取り除き、選出台帳を保存して `closed` に進む。Google の予定・差分カーソル、Notion ページ・対応表、通知投稿は変更しない。
5. `closed` は通常運転ではない。`status` と反映結果を確認し、[停止手順の8](#停止から再開まで)に従って移行変数を外す。`resume`・`recover`・`complete` は使わない。**応答喪失・失敗・`resetting` では再実行しない。** 一部の削除だけ成功している可能性がある。停止を維持して現物と KV・DO を照合し、修復や切り戻しは別途承認を得る。版を戻しても削除した Discord 予定は復元されない。

通常運転に戻っても設定待ちの系列は Google の次回選出だけを続ける。取消・旧キューからの反映、内部 Notion の日時の書き戻し、登録・通知は行わない。既存ページは消さず、Notion の共有設定も変えない。別のシリーズ ID で作り直した予定には、この停止設定は自動継承されない。

[手動確定](../README.md#45-繰り返し予定の設定)した系列だけ内部 Notion・Discord 登録を開始する。待機中の内部日時編集は持ち込まず、再登録時には Google の日時を使う。同じ開催回の作成通知は再投稿しない。日程変更は旧宛先と一致する場合だけ元投稿に返信し、別の作成通知先への新規投稿は次回から。リマインダーは同じ回の送信記録を引き継ぎ、成否不明なら自動再送しない。

#### 停止から再開まで

1. 通常同期を許す版を間に挟まず、停止開始の Unix epoch 秒を `MEETING_MIGRATION_START`、`全系列数:旧定例会系列数`（両方とも正の整数）を `MEETING_MIGRATION_EXPECTED` に指定した版へ切り替える。旧 `REGULAR_MEETING_CHANNEL_ID` を保持し、通常の作成・リマインダー先とは分ける。`EVENT_SETTINGS_ENABLED`、`GOOGLE_RECURRING_NEXT_ONLY`、`SYNC_DO_LOCK_ENABLED`、`SYNC_ALL_INCLUDE_DISCORD_NOTION` と Discord 同期を有効にする。該当時は終了確認値も同時に指定する。移行変数が1つでも残れば、空文字や不正値でも通常運転に戻らない。途中で開始時刻や設定を書き換えない。
2. 以下の操作はすべて `POST /admin/meeting-migration/<操作>`、管理用 Bearer 必須、本文不要。`status` の `phase=hold` と `webhooks`（待機件数）を確認する。`GET /admin/migration-status` は別の診断。停止中は手動同期・ジョブ・履歴取り込み・watch 更新・トークン投入・公開 `/calendar` は利用不可。Cron は処理を見送り、認証済み Webhook は DO に保存して Alarm を再予約する。上限128件で新規受付は `503`。満杯になる前に中断方針を決める。
3. **ここから7までは旧設定を引き継ぐ場合だけ。** `hold` のまま[コマンドを登録](../README.md#45-繰り返し予定の設定)し、署名付き `/event-settings` で旧定例会だけに内部公開・Discord 登録 ON・作成と日程変更の通知 ON・前日リマインダー ON を保存し、両通知先を旧専用先にする。通常系列は[Discord 停止を引き継ぐ場合](#通常系列の-discord-停止を引き継ぐ場合)を除き未設定のままにする。旧件名は移行漏れの検出にだけ使い、設定対象は Calendar・Guild・シリーズ ID で識別する。
4. 停止開始から180〜3600秒の間に `check` を実行する。旧版の最終同期が停止開始後なら進めない。`selected`（選出数）と `ended`（終了確認数）の合計が全系列数に一致することを確認する。`private`（旧定例会数）と `discord_off`（Discord 停止を引き継ぐ通常系列数）は `selected` の内数で、それぞれ棚卸し結果と照合する。`webhooks`、`action=resume`、`target=ready` を確認し、返された `digest` を `X-Migration-Digest` ヘッダーに指定して `resume` する。点検は同期ロックを使うが、予定・投稿・KV を変更しない。操作時にも再点検し、承認時点と異なれば進めない。
5. `ready` からは設定保存を凍結する。次の全体同期（手動、Cron または Alarm）が初回引き継ぎを行う。Google の差分と再選出、Notion の所属・リンク・日時、Discord の一覧・個別予定・元投稿を照合する。全件取得への切り替え、未反映の単発や選出変更は許さない。**初回は外部予定の作成・更新・削除、逆同期、通知をせず**、KV の選出台帳と差分カーソルだけを引き継ぐ。`resume` 成功やクールダウンによるスキップを引き継ぎ完了とみなさず、`status` で `running` を確認する。
6. `running` では照合済みの状態から同期・通知・公開画面を再開する。設定保存は凍結したまま、滞留分を消化する。Google・Discord のどちらからの変更でも、未分類の定例会や Notion のリンクと対応表の競合を検出した場合は処理を止める。旧定例会の日程変更は専用先の元投稿への返信に限り、元投稿が消えても通常投稿に切り替えない。Google で次回に切り替わった場合も、次回がなく選出が終わった場合も、Discord に未完了の旧回が残れば、変更通知・リマインダーを送る前に処理を止める。移行中のリマインダーは開催予定の回だけを対象にする。
7. 外部掲載の有無、両通知先と返信先、残件を再確認する。`check` で `webhooks=0`、`action=complete`、`target=closed` を確認し、新しいダイジェストを指定して `complete` する。Webhook が空でも未取得の変更があり得るので、両操作で Google の差分と全系列の選出回を再照合する。差分取得に失敗した場合や、未反映の単発・選出回の切り替わりがあれば終了しない。
8. `closed` では再び同期・公開画面を停止し、設定も凍結したままにする。Webhook キューは別 DO なので、最終確認後にも新着はあり得る。`status` を再確認し、承認を受けた版で `MEETING_MIGRATION_START`、`MEETING_MIGRATION_EXPECTED` と、指定した場合は `MEETING_MIGRATION_ENDED` を**削除**する。`--keep-vars` で残らないことを照合し、保存したシリーズ設定と既存のバインディングを維持する。通常版で移行管理の7入口が `404`、同期・公開範囲・通知・新着分の消化が正常であることを確認する。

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

本番の通常通信を維持する運用では、現行版を100%、取り込み用の版を0%とするデプロイを作成します。通常の Worker URL へのリクエストに `Cloudflare-Workers-Version-Overrides` ヘッダーを付け、`ie-event-bot="<取り込み用の Version ID>"` を指定します。`HISTORY_BACKFILL_VERSION` を Version Metadata バインディングに設定した場合は、応答の `x-ie-backfill-version` ヘッダーで取り込み用の Version ID を照合します。実行後は現行版のみのデプロイに戻し、取り込み用の版を選択できなくします。アップロードと通信構成の変更は事前承認を受けてから実行します。 [Cloudflare のバージョン指定](https://developers.cloudflare.com/workers/versions-and-deployments/version-overrides/) · [本番デプロイの承認手順](fork-upstream-workflow.md#20-本番workerのデプロイ)

## 同期フロー

### 全体同期

1. `SYNC_INTERVAL_SECONDS` と最終同期時刻からクールダウンを判定する。
2. 有効な場合は `SYNC_COORDINATOR` のロックを取得する。
3. Google Calendar の差分を取得する。
4. Google の変更を Notion と Discord へ反映し、対応表・残件・適用済みの版を保存する。Google の取得と適用に成功したらカーソルを更新する。
5. `SYNC_ALL_INCLUDE_DISCORD_NOTION` が有効なら、Discord の差分を Notion と Google へ反映する。
6. 全体の成功時に最終同期時刻を更新する。
7. 実行結果を `result:*` へ保存し、最後にロックを解放する。

Google は取りこぼしを防ぐためカーソルの2分前から取得する。繰り越した予定と同じ ID の新しい変更・キャンセルはキュー内の元の位置で差し替える。通常の差分では [適用済みの版](DB-SCHEMA.md#workers-kv) を件数上限の適用前に除き、同時刻の別予定や内容の変更は処理する。

Google・Discord 起点の同期で Notion ページ作成後の `ページID` 書き戻しに失敗した場合は、残件として再試行する。Google 起点では作成済み ID を対応表に残し、Discord 起点ではメッセージ ID で再検索する。既存ページの更新時は、`ページID` が空欄と確認できた場合だけ補完する。

### 繰り返し予定の反映

`GOOGLE_RECURRING_NEXT_ONLY` で選出した回に対し、`EVENT_SETTINGS_ENABLED` が有効なら `recurringEventId` で設定を引く。初回移行・初回保存・公開範囲や Discord 登録の変更時は、Google の差分がなくても対象を再選出する。保存済み設定が読めない場合は公開の既定値で反映せず、Google のカーソルも進めない。

- 内部公開では選出回の外部ページをアーカイブする。掲載除外年はこれとは別に、Google・Discord 双方からの外部ページ作成・更新と公開画面に適用する。判定は日本時間の開始年で、過去行の一括アーカイブはしない。
- Discord 登録 OFF では対応表・設定・Notion のリンクを照合し、競合時は削除を保留する。取り下げ前後の ID を DO に記録し、古い snapshot や queue からの逆同期と通知を抑止する。Google と内部ページは維持し、内部 DB からの日程変更も受け付ける。
- 削除結果が不明なまま ON に戻した場合は、対象予定を Discord で再照会する。存在確認できれば再利用し、HTTP 404 なら再作成する。照会失敗や ID の不一致では新規作成せず保留する。

#### 照合エラーの復旧

1. `event_settings_binding_pending` が設定操作で返った場合、選出台帳の `apply_pending` または反映キューに初回反映の残件がある。設定は未保存。同期完了後に `/event-settings` を開き直す。同期側で `google_recurring_queue_pending` が出た場合は、台帳に残件があるのに、同じ選出回がキューにも今回の取得結果にもない。キューを上書きせず Google 反映とカーソル更新を保留するので、KV の反映後に再確認する。長引く場合は `sync:google_apply_queue` の対象 ID と台帳を照合する。
2. 設定画面に「照合待ち」と表示された場合や、保存後の同期で同じエラーが出た場合は、設定を保存済みなので KV の反映を待つ。対応表の欠落・空・別の開催回だけの記録は未登録の証明にならない。対象 ID が読めるまで Google 反映とカーソル更新、内部 Notion の日時変更、Discord 逆同期とイベント通知を保留する。リマインダーは通常予定を含めて送信しない。内部公開の回を識別できなければ、公開カレンダーも Notion の照会前に停止する。
3. 長引く場合や `event_settings_registry_invalid` の場合は、対象 Calendar・Guild、`sync:google_recurring` の選出 ID、`map:gcal_discord` の対応と重複、DO の紐付けを確認する。実際の Discord 予定と両 Notion ページの所属・ID を照合し、矛盾があれば復旧対象を特定して承認を得る。編集可能な `メッセージID` だけで対応を推測しない。`event_settings_unavailable` なら KV・DO のバインディング、同期ロックと次回選出の有効化、読み取り障害を確認する。
4. 正しい対応の復旧後、次の全体同期で `google_apply`・`discord_notion`・有効な場合の `notion_schedule` の成功と残件を確認する。対象の Discord 予定数、外部掲載の有無、通知先を照合する。設定の再保存や初期化、KV・DO の消去で保留を解除しない。

### Discord単独同期

`/sync/discord-notion` とDiscord単独Cronは、全体同期と同じ `SYNC_COORDINATOR` のglobalロックを取得し、差分適用と結果保存を終えてから解放する。手動HTTPは競合時に `409 sync_in_progress`、ロック取得エラー時に `503 sync_lock_unavailable` を返す。Cronも同期を開始せずエラー結果を返し、実行中の最終結果を上書きしない。明示的なロック無効化とDO binding欠落時の既存動作は維持する。

通常の差分処理は、失敗・上限超過の操作を `sync:discord_notion_queue` に保存してから `discord:snapshot` を進める。queue保存が失敗した場合は旧snapshotから差分を再検出でき、snapshot保存が失敗した場合は保存済みqueueから再試行できる。外部反映後の保存失敗では成功済み操作が再実行され得る。

Google同期が有効なときの認証欠落と、Notion検索のHTTP失敗・不正応答は成功や0件と扱わず、未処理操作をqueueへ残す。既存Google予定の由来情報を保持し、内容を照合して重複反映を抑止する。Googleの実編集は反映し、既存の誤ったorigin属性は自動移行しない。Calendar設定が保存済みwatchと異なる場合もwatchを更新する。今回の検証範囲は[回帰記録](e2e/E2E-SYNC-REGRESSIONS-20261109.md)を参照する。

作成通知が有効な新規イベントは、通知先をqueueの `notification` に保持する。上限超過や同期失敗で繰り越しても、同期成功後に通知する。通知だけが失敗した場合は `op=notify` として保存し、イベントに新しい変更がなければGoogle・Notionを再適用しない。投稿済みのmessage IDがあれば、そのメッセージへの✅リアクションだけを再試行する。通知操作も通常の処理件数上限に含める。通常の単発予定が一覧から消えた場合は削除処理へ切り替え、保留通知を送らない。通知待ちの完了イベントが一覧から消えた場合は、同期先を削除せず保留通知だけを取り除く。

Google で選出中の既存回が一覧にない場合は、削除・逆同期せず `missing_selected` に数える。欠落自体は失敗とせず、元の指紋・作成投稿・残件を維持する。保留操作は `pending_changes` に含めるが処理枠を消費しない。時限で破棄せず、ポーリングで照合するまでリマインダーも送らない。同一 ID の復帰は新規作成とせず、保留分と日程変更を処理する。初回掲載待ち、完了、Google の正式な取消・選出切り替え、Discord 登録 OFF とは区別する。

初回の一覧欠落から前回の選出記録を台帳・対応表と照合する。親の行が消えたことや `selected_id` が空になったことだけでは、取消・終了と判断しない。通常同期では、削除候補と、DO に紐付いたまま一覧から消えた未完了の最終回を次のように確認する。

- Notion 内外のリンクを突き合わせる。前回の選出回の対応が消えても、どちらかのページが残っていれば取消済みとみなさない。
- Google の予定を確認し、繰り返し回を過去回として扱うには親と切替時刻を照合する。対応表にない単発は、内部ページに保存済みの同期基準があれば参照し、Google 側の Discord 由来情報が同じ予定を指す場合だけ Google の削除を許す。
- 対応表になく Google の予定も特定できないときは、Discord の個別取得で `404` または同一 Guild・ID の取消を確認する。一覧から消えただけでは元投稿の記録を捨てない。

この読み取りは Discord から Google への書き込みが OFF でも行う。照合できなければ Discord 差分の適用前に停止し、snapshot と queue を進めない。処理枠に入らなかった未照合の削除候補は削除操作に変換せず、元の記録を維持して `pending_changes` に含める。

シリーズ設定が有効な場合、作成・日程変更通知の設定版か宛先が現在と違う保留通知は破棄する。別チャンネルへの転送や過去の作成通知の再投稿はしない。同時に発生した予定自体の変更は処理する。設定機能が無効な場合、既定先の変更で送れない従来の保留通知は失敗として保持する。投稿結果を取得できない場合やKVの保存失敗・古い値の参照では重複投稿があり得るため、一度だけの配信は保証しない。

これは複数キーの原子的更新や厳密な一度限りの適用を保証しない。[Workers KVの結果整合性](https://developers.cloudflare.com/kv/concepts/how-kv-works/)による古い値の参照、既存のロックTTLを超える処理の競合は残る。

### Google Webhook

1. `/gcal/webhook` で通知を受け、`X-Goog-Channel-Token` を検証する。
2. `SYNC_COORDINATOR` の `gcal-webhook` インスタンスへ通知とAlarm予約を保存してから `204` を返す。保存失敗・キュー満杯は `503` とする。token値は保存しない。
3. Alarmが通常Webhook handlerを呼ぶ。`global` の通知単位の短期leaseで処理中を区別し、同期成功後だけ処理済みにする。
4. 同期中・クールダウン・失敗時は通知を保持してAlarmを再予約する。成功した通知だけ永続キューから除去する。

通知キューは最大128件、失敗時の通常再試行は60秒後。送信元のHTTP接続終了に依存せず継続する。[CloudflareのAlarm仕様](https://developers.cloudflare.com/durable-objects/api/alarms/)は少なくとも一度の実行であり、外部API反映とDO保存の間の応答喪失を含め、厳密に一度だけの外部書込みは保証しない。DOなしの旧構成は従来の同期HTTP処理とKV重複記録を維持し、通知の永続キューと強整合leaseは利用できない。

重複抑止レコードは通知操作時に最大100件ずつ掃除する。有効claimとE2E所有値を保護し、巡回位置は`gcal_gc:cursor`へ保存する。50msはループ内予算で、処理全体の厳密な時間上限ではない。既存Alarmは変更せず、無通信中の期限切れ値は次の通知操作まで残る。

### Cron

`workers/wrangler.jsonc` の Cron は、各 `CRON_ENABLE_*` 変数に従って同期、watch 確認、Q&A、リマインド、クリーンアップを実行する。

`CRON_ENABLE_AUTO_CLEAN=false` は `/jobs/cleanup` と `/jobs/run-all` にも適用する。cleanup は `skipped: true`、`reason: disabled` を返し、期限判定用の Notion 照会・アーカイブと `cleanup:last_epoch` の更新を行わない。一括実行の他ジョブや、同期によるキャンセルの反映は止めない。

## 状態管理

- 即時整合性と競合回避が必要な小さな状態は Durable Object に置く。
- 比較的広い参照用状態、対応表、キュー、キャッシュ、診断結果は Workers KV に置く。
- Durable Object バインディングがない場合、一部の状態処理は KV へフォールバックする。
- シリーズ設定と E2E cleanup manifest は Durable Object が必須であり、KV に代替保存しない。
- `STATE_KV` 自体がない場合、永続状態を使う処理は無効または限定動作になる。
- 現行構成は Workers KV と Durable Object であり、Cloudflare D1 は使用していない。

追跡対象の正本は `docs/DB-SCHEMA.md` とコードである。`docs/do-kv-design.md` は追跡対象外のローカル補助であり、文書の分類は `docs/REFERENCES.md` を参照する。

## 外部 API と失敗処理

- 各同期モジュールは Cloudflare Workers の `fetch` を介して外部 API を呼ぶ。
- 同期件数の上限を超えた項目や失敗した項目は、KV のキューへ繰り越す。
- 管理診断は `/admin/migration-status`、外部疎通を含む診断は `include_checks=1` で行う。
- 外部 API の実行結果は、ローカルの Lint や型検査では保証できない。

### ロック解放失敗の記録と復旧

手動・Cron・Webhookの通常同期でロック解放に失敗すると、JSONログを1件出力する。
Cloudflareの対象Workerのログで `sync_lock_release_failed` を検索する。
`workers/wrangler.jsonc` は `observability.enabled: true` を設定済み。

```json
{"event":"sync_lock_release_failed","level":"error","stage":"rpc_call","error_type":"JsException"}
```

- `stage`: `get_stub`（接続取得）、`rpc_call`（解放RPC）、`decode_rpc`（応答解析）、`release_response`（成功応答でない）のいずれか。
- `error_type`: 許可した例外名のみ。未分類は `other`、例外を伴わない失敗応答は `none`。
- 例外本文、owner、トークン、応答本文は出力しない。`level` はJSON内の分類フィールドであり、ログ検索はイベント名を使う。

同期本体の成功結果・失敗例外は維持するため、HTTP成功時にもこのログが出る場合がある。
このログは解放の完了を確認できなかったことを示し、ロック残留そのものを確定しない。
通常同期のglobalロックとGoogle同期E2Eの制御ロックは、失敗後に別接続で状態を確認する。
自分のロックがなければ復旧成功とし、残っている場合だけ同じownerを指定して解放を再送する。
確認と再送の間に所有者が交代しても、DO側のowner一致条件により別の処理のロックを消さない。

- 初回の解放RPC、およびE2Eの初回状態確認は各2秒でタイムアウトする。
- 復旧は0.1秒・0.2秒・0.4秒待機後の最大3回の状態確認と、最大2回の解放再送。各RPCも2秒でタイムアウトする。
- 各確認で接続を取り直す。最後の確認は読取り専用とし、解放の応答喪失も判定する。解放RPCが成功を返しただけでは復旧成功としない。
- 過負荷、または `retryable: false` が例外で明示された場合は再試行を打ち切る。
- 復旧成功は `sync_lock_release_recovered`、復旧失敗は `sync_lock_release_recovery_failed` を記録する。`scope`、確認回数 `attempts`、解放再送回数 `release_attempts`、最終段階・例外種別を含む。

通常同期は復旧に失敗しても本体の結果・例外を維持し、残留ロックは既存のTTLで失効する。
E2Eは復旧成功なら元の段階の結果を返してclean管理記録の保存へ進む。
復旧失敗なら従来どおり `google_sync_release_failed` と診断を返し、cleanとは記録しない。
外部へのアラート通知は追加していない。
実環境でのログ収集は、変更をデプロイした後に確認する。

`deploy-and-watch-shared-smoke` は `workers/src/e2e/e2e_lock_release_probe.py` でrun専用DOを使い、
通常解放・E2E制御解放それぞれの「解放前の失敗」「解放後の応答喪失」「再試行上限」「所有者交代」を検証する。
通常コードの呼出先を専用DOへ限定し、実際のRPC前後で固定例外を注入する。実際の回線障害を起こす検証ではない。
別接続から所有者・解放結果を読み戻し、RPC回数と接続取得回数を照合する。
各ケースの管理記録、run開始以降の固定分類ログ、probe用ロックの回収をworkflowで確認する。
既存の通常watch・実Webhook→共有状態同期も続けて実行する。

## E2E 専用 Worker

通常StateStoreの検証用 `discord_state` は、`E2E_STATE_SCOPE` 設定時だけ専用の保存・検証・回収routeを公開する。KV bindingをrun ID・一意なscope・snapshot / queueの固定キーへ制限し、読書きのたびにDO manifestの所有権を確認する。snapshot / queueは通常どおり別々のKV書込みであり、DOには所有メタデータだけを保存する。外部イベントの同期は行わず、通常経路と接続する前段の基盤として扱う。

`workers/wrangler.e2e.jsonc` は `workers/src/e2e/e2e_entry.py` を入口にする。E2E CRUD、Google→Notion / Discord、Discord→Notion / Google、QA通知、前日リマインド、Notion期限cleanup、Webhook simulation、Google Webhook初回実配信、Google変更起因Webhookの専用 scenario、cleanup、status の route だけを明示的に公開する。管理用の書き込みrouteには Bearer 認証、`POST`、所定形式の `X-E2E-Run-ID` を要求する。Googleが呼ぶ実配信callbackだけはBearerとrun IDを受け取れないため、`X-Goog-Channel-Token`とrun所有channel / resourceのDurable Object照合で認証・認可する。

Google→Notion scenario は、専用 Calendar の event を `apply_google_events` へ渡し、専用 Notion 内部 DB の page を確認後に両方を cleanup する。外部 Notion DB と Discord 反映を事前に拒否し、一時状態により通常の同期対応表と queue を変更しない。Google event ID、Notion page ID、対象 fingerprint は `google_notion` の Durable Object manifest で管理する。

Google→Discord scenario は、専用 Calendar の event を読み戻して既存の `_sync_to_discord` へ1件だけ渡し、作成された Scheduled Event の名前、説明中の run marker、Guild、場所を確認後に両方を cleanup する。通常設定の `DISCORD_SYNC_ENABLED=false` は維持し、この適用呼び出しだけを一時的な env view で有効化する。Notion、通常 KV の同期対応表、queue は変更しない。両 event ID と対象 fingerprint は `google_discord` の Durable Object manifest で管理する。

Discord→Notion scenario は、専用 Guild に一意な Scheduled Event を作成して読み戻し、既存の `_sync_discord_event_upsert` へ1件だけ渡し、専用 Notion 内部 DB の page を確認後に両方を cleanup する。Google 同期、外部 Notion DB、通常の Discord snapshot / queue、作成通知は使用しない。Discord event ID、Notion page ID、対象 fingerprint は `discord_notion` の Durable Object manifest で管理する。

Discord差分 scenario は、通常の一覧取得後にrun所有event 1件だけを選び、通常同期と共通の `_apply_discord_event_diff` で作成・無変更・更新・キャンセル・削除を判定する。snapshot / queueは `discord_delta` manifest内へ1組のcheckpointとして保存し、差分処理のたびに読み直す。専用DO actionは所有run・対象fingerprint・event IDを検証し、直前revisionが一致する更新だけを受け付ける。通知先と共有state bindingを隠したenv viewを使う。外部のDiscord eventとNotion pageは同manifestで所有し、既存のDiscord→Notion fixture / cleanup処理を再利用する。dirty管理記録の更新ではcheckpointを保持し、cleanup成功時のclean置換で消去する。HTTPをまたぐ続行は準備完了と説明更新の反映・読戻し完了の2境界から行う。`/prepare` がrevision 1の `delta_prepared`、`/advance` がrevision 3の `delta_updated` を保存し、`/resume` が残りを実行する。各続行は所有資源を読み戻してDOで段階・revision一致時だけ `delta_resuming` を取得する。更新完了の保存でも取得したrevisionを照合し、前段階の遅延要求で次段階のclaimを解除しない。更新完了後の `advance` 再送では説明更新を繰り返さない。 手動workflowは更新完了後に専用Workerを再deployし、異なるversion IDのSHA-256を確認して後続要求のheaderへ付ける。同runの更新完了checkpointと他資源のclean状態が再deployの条件になる。tagだけでなくversion IDも外部操作前に照合する。DO bindingは変えず、DOプロセスの強制再起動は検証対象としない。手動workflowは最初のadvanceのHTTP 200受信後、MCP側で本文を未読のまま破棄する。結果不明の状態から別のstatus取得で更新完了checkpointを照合して再deployし、advanceを再送する。本文破棄は障害注入として監査へ記録し、回線断やWorker停止とは区別する。手動workflowでは同versionのresumeを2要求並行送信し、1件の通常完了と1件の入口同期ロック拒否だけを成功とする。両要求の終了を待ってから回収する。入口ロックによる拒否とDO claimのローカル競合検証を区別する。手動workflowで更新後と完了後の再送を明示実行し、MCP応答の固定statusとdirty状態を判定する。監査とmanifestにも固定の `execution_status` だけを保持する。続行中断時はcleanup対象とし、成功後の再送は外部操作を行わない。キャンセル後の一覧に残るeventは更新、消えたeventは削除として扱う現行動作を保つ。明示削除後は個別GETの404と一覧消失を確認してから所有pageだけをarchiveし、cleanup前に結果を読み戻す。共有snapshot / queue、全Guildへの適用、実Cronは含まない。2026-09-11の[実サービス検証](https://github.com/lycanthr0pes/IE_Event_Bot_fork/actions/runs/34581609741)では、prepare / resumeと自己cleanupまで成功した。追加の更新完了境界も[実行34588410907](https://github.com/lycanthr0pes/IE_Event_Bot_fork/actions/runs/34588410907)で3リクエスト実行・自己cleanupまで成功した。明示再送は[実行34589842665](https://github.com/lycanthr0pes/IE_Event_Bot_fork/actions/runs/34589842665)でupdated・already_completed応答とcleanupまで確認した。更新完了後の再deployは[実行34593390627](https://github.com/lycanthr0pes/IE_Event_Bot_fork/actions/runs/34593390627)で異なるversion IDへの続行とcleanupまで確認した。同時resumeは[実行34594293913](https://github.com/lycanthr0pes/IE_Event_Bot_fork/actions/runs/34594293913)で通常完了1件・入口ロック拒否1件とcleanupまで確認した。MCP側の本文破棄は[実行34597932061](https://github.com/lycanthr0pes/IE_Event_Bot_fork/actions/runs/34597932061)で破棄記録・再deploy後のupdated応答・cleanupまで確認した。実際の回線断、DO claimそのものの競合、DOプロセスの強制再起動は実環境未検証。専用入口は `/admin/e2e/discord-delta-sync` と同path配下の `/prepare`、`/advance`、`/resume`、`/cleanup` である。

Discord→Google scenario は、専用 Guild に一意な Scheduled Event を作成して読み戻し、既存の `_sync_discord_event_upsert` へ1件だけ渡し、専用 Calendar に作成された event の内容と private extended property を確認後に両方を cleanup する。通常設定の `DISCORD_TO_GOOGLE_SYNC_ENABLED=false` は維持し、この適用呼び出しだけを一時的な env view で有効化すると同時に内部・外部 Notion DB を隠す。通常の Discord snapshot / queue、作成通知、Notion は使用しない。Google 認証 token の取得・更新に伴う認証 cache は更新され得る。両 event ID と対象 fingerprint は `discord_google` の Durable Object manifest で管理する。

QA通知 scenario は、専用 Q&A DB に run marker 付きの未回答 page を1件作成し、初回抑止用 cache を probe 内へ初期化した後、pageを更新して読み戻す。実行内 cache に更新前 marker を保持してから、通常ジョブと共通の `_run_qa_notification_pages` へその1件だけを渡す。作成された Discord message を検証後、messageを削除しpageをarchiveする。通常の全件取得、質問番号補完、共有KVの `qa_cache` は使用せず、page ID、message ID、対象 fingerprint は `qa_notification` の Durable Object manifest で管理する。

前日リマインド scenario は、通知ウィンドウ内に開始する run marker 付き外部 Scheduled Event を専用 Guild へ1件作成し、通常ジョブと共通の `_run_reminder_events` へその1件だけを渡す。Discord message の本文と role mention、実行内 cache 更新、2回目の重複抑止を検証後、message と event を削除する。通常の Guild event 一覧処理、共有 KV の `reminder_cache`、実 Cron は使用せず、event ID、message ID、対象 fingerprint は `reminder` の Durable Object manifest で管理する。

Notion期限cleanup scenario は、専用内部 DB に期限到来・将来日時の run marker 付き page を1件ずつ作成し、通常ジョブと共通の `_run_auto_clean_pages` へその2件だけを渡す。期限到来 page だけの archive、将来日時 page の維持、2回目の interval guard を検証後、残る page も archive する。通常の内部 DB 全件取得、共有 KV の `cleanup:last_epoch`、実 Cron は使用せず、両 page ID と対象 fingerprint は `notion_cleanup` の Durable Object manifest で管理する。

Webhook simulation scenario は、通常Workerと共通のWebhook ingress handlerへ内部requestを渡し、channel token不一致が重複状態とdispatchを変更せず`401`になること、正しいtokenの1回目だけがdispatchされ、同じchannel IDとmessage numberの2回目が抑止されることを確認する。専用Calendarのrun marker付きeventをGoogle差分取得へ通し、event IDとrun markerが一致する1件だけを`apply_google_events`で専用Notion内部DBへ反映する。同期cursor、最終実行時刻、最終結果、Google認証cacheはrequest内状態へ閉じ込め、通常KVの対応表とqueueも変更しない。Google event ID、Notion page ID、run所有の重複状態と対象fingerprintは`webhook_dispatch`のDurable Object manifestで管理し、同じrun IDとfingerprintの一致後だけcleanupする。これはGoogleから実際に`/gcal/webhook`へ届く配信やwatch channel作成の確認ではない。

Google Webhook実配信 scenario は、専用Calendarへ有効期間600秒のrun所有`events.watch`を登録し、Googleが送る初回`sync`通知の`X-Goog-Channel-ID`、`X-Goog-Resource-ID`、`X-Goog-Resource-State`、`X-Goog-Message-Number`を専用callbackで確認した後、直ちに`channels.stop`する。Googleはwatch作成応答より先に初回通知を送る場合があるため、manifestを外部request前にdirty化し、watch応答のresource ID紐付けと通知記録を同じDurable Objectで原子的に行う。停止成功後は生IDをfingerprintへ置換し、停止または所有権解決に失敗した場合だけdirtyを維持する。callbackは通常の同期dispatch、重複抑止、共有KV、`gcal_watch_state`を変更しない。このscenarioが確認するのはwatch APIとGoogleから専用Workerへの初回通知到達だけであり、変更通知の`exists`、通常同期、実Cron、通常watch維持は確認しない。

Google変更起因Webhook scenario は、専用Calendarにrun marker付きeventを作成した後に600秒のrun所有watchを登録し、初回`sync`を確認してからそのeventを更新する。実際の`exists` callbackはchannel tokenとchannel / resource IDを検証し、Durable Objectで最初の1通知だけを原子的にclaimして通常Workerと共通のWebhook ingressと同期dispatchへ渡す。Google差分取得の結果からevent IDとrun markerが一致する1件だけを`apply_google_events`へ渡し、専用Notion内部DBのpageを確認する。同期cursor、最終時刻、最終結果、Google認証cache、Notion対応表とqueueはrequest内状態へ閉じ込める。cleanupはwatch停止とrun所有dedupe削除をevent削除より先に行い、停止に失敗すれば下流資源を削除せずdirtyを維持する。これは共有状態と全Calendarを使う通常運用のwatch更新、全件適用、Discord反映、Cronを確認するものではない。

通常の全体同期、共有状態と全件適用を伴う通常Webhook同期、通常のジョブ route の下流資源と共有状態はまだ run ID で所有できないため、`E2E_ORCHESTRATED_WRITES_ENABLED` の既定値を `false` とし、該当 route を `404` で隠す。所有資源限定 route の `E2E_GOOGLE_NOTION_SYNC_ENABLED`、`E2E_GOOGLE_DISCORD_SYNC_ENABLED`、`E2E_DISCORD_NOTION_SYNC_ENABLED`、`E2E_DISCORD_DELTA_ENABLED`、`E2E_DISCORD_GOOGLE_SYNC_ENABLED`、`E2E_QA_NOTIFICATION_ENABLED`、`E2E_REMINDER_ENABLED`、`E2E_NOTION_CLEANUP_ENABLED`、`E2E_WEBHOOK_SIMULATION_ENABLED`、`E2E_GOOGLE_WEBHOOK_DELIVERY_ENABLED`、`E2E_GOOGLE_WEBHOOK_CHANGE_ENABLED` とは別の境界である。

通常 Worker の token 登録、通常watch ensure、通常Webhookの同期dispatch、migration status は E2E entry から公開しない。scheduled handler も設定値にかかわらず空結果を返す。E2E status は実 ID や Secret を返さず、worker version、watch、外部資源を SHA-256 fingerprint と真偽値だけで要約する。

## 設定の正本

- Worker、バインディング、変数、Cron: `workers/wrangler.jsonc`
- Python 依存: `pyproject.toml`、`workers/requirements.txt`
- Wrangler: `package.json`、`package-lock.json`
- HTTP と Cron の実装: `workers/src/entry.py`
- 機能一覧: `README.md`
- 追跡対象外のローカル補助: `docs/REFERENCES.md` の分類を参照

通常KVと外部fixtureの接続は専用 `discord_kv` シナリオで段階的に検証する。所有Discord event 1件を通常差分処理へ渡し、snapshot / queueはrun・scope別KVへ、外部資源のIDと所有メタデータはDOへ保存する。別HTTPで読戻し、外部資源・KVの回収後だけcleanとする。固定2件の `discord_batch` は上限1件で適用し、KVの残件を別HTTPで確認・消化する。通常ポーリング入口の一覧取得後、DOで所有する2件のID・run marker・初期内容を検証して差分処理へ渡す。Google同期・通知・通常Guild全件の適用は未接続。詳細は [TESTING.md](TESTING.md) を参照。

通常ポーリングからGoogleも作成する `discord_batch_google` は、同じ2件の所有・KV残件処理を再利用する。各fixtureのGoogle固定IDとCalendar fingerprintをDOへ保存し、GoogleとNotionの作成直前に着手を記録する。Google作成が完了してからNotionへ対応IDを書き込み、別HTTPで両サービスを照合する。通常のGoogle同期設定は変えず、専用env viewで有効化する。


`discord_batch_notification` は通常ポーリングの作成通知を所有2件へ接続する。通知runnerと送信・リアクション関数の差し替え口を使い、E2Eの投稿前後にDO所有記録と読戻しを行う。通常の呼出しではこれらを指定せず既存処理を使う。1件目は投稿後のリアクションをAPI呼出し前に1回だけ失敗させ、次のHTTPで同じmessageに再試行してから2件目へ進む。snapshot / queueはrun・scope別KV、message ID・投稿着手・回収完了はDOへ置く。専用route・MCP・手動workflowを接続済みで、検証手順と実サービス未検証の境界は [TESTING.md](TESTING.md) に記録する。


### 通常同期ロックの専用E2E

`workers/src/e2e/e2e_sync_lock_probe.py` はE2E入口から通常の `_run_discord_sync` / `_run_sync_dispatch` を呼び、globalロックと結果保存の処理を通す。省略可能なrunner引数で同期本体だけを検査処理へ差し替える。通常HTTP・Cronは引数を省略し、従来の外部同期を実行する。結果StateStoreはrun別KVへ限定し、最終同期時刻も通常DOへ保存しない。制御用DOはE2E自身の直列化だけを担う。検証範囲は [TESTING.md](TESTING.md) を参照する。


### 状態障害と期限切れの検査

通常の単独同期・全体同期は、同期の段階間でDOのownerと期限を再確認し、失効・確認不能なら409 `sync_lock_lost` として後続の結果保存を止める。確認とKV書込みは原子的ではなく、同期本体内の状態保存や既に開始した外部処理の排他を保証しない。

`workers/src/e2e/e2e_sync_fault_probe.py` は通常差分処理に古いsnapshot / queueと保存前後の固定失敗を注入し、実KVへ書いた証拠を別HTTPで照合・回収する。TTLケースは同一HTTP内で共通処理の旧実行を待機させ、期限切れ後の新実行と競合させる。外部同期は代替runnerであり、実Cronは含めない。操作経路と保証境界は [TESTING.md](TESTING.md) に記載する。

`workers/src/e2e/e2e_google_sync_probe.py` は通常 `_run_sync_dispatch` → `run_google_delta_fetch` → `apply_google_events` を接続する。取得後に所有2件へ限定し、通常StateStoreをrun別の6つのKVキーへ向ける。初回上限1件、残件消化・更新・削除は上限2件で、各段階の別HTTP読戻しを必須とする。共有状態の形式と共通同期ロックを使うが、通常Google認証cache・Notion外部DB・Discord通常ポーリングへは接続しない。


通常Discord差分同期は `discord_retry_state.py` でsnapshot内の未処理操作とqueueを統合する。指紋には観測内容と残件情報を同時保存し、比較時は両者を分離する。これにより最新snapshotと古い空queueの組合せでも残件を復元する。通知の設定版が違えば新しい版を優先する。同じ版では投稿済みのmessage IDを保持し、矛盾した通知先は拒否する。KVの両キーが古い場合と旧形式の境界は [TESTING.md](TESTING.md) を参照する。

Google→Discordの作成・更新で同期が有効なのにIDを得られない場合は、失敗した予定を通常queueへ保存する。通常dispatchは500となりcursor・最終成功時刻を進めない。専用Google E2EはNotion更新後のDiscord失敗をcallbackで固定注入し、次のHTTPでは保存queueだけを同じIDへ適用して回復を確認する。
