# セキュリティ設計

## 適用範囲

この文書は、リポジトリ内のコードと設定から確認できる認証、シークレット、保存データ、外部 API の安全要件をまとめる。Cloudflare や各外部サービスの管理画面だけにある設定は、ローカル検査では確認できない。

## HTTP 認可

`workers/src/entry.py` の現行実装:

| ルート | 認証・認可 |
| --- | --- |
| `GET /health` | 公開 |
| `POST /gcal/webhook` | `X-Goog-Channel-Token` |
| `POST /discord/interactions` | Discord の Ed25519 署名と署名時刻、設定済みサーバー。`/event-settings` は管理者または指定ロールに限定 |
| `GET /calendar` | 設定した HTTPS オリジンで外部公開用 Notion の予定を表示 |
| Activity の `GET /activity` | Discord API で起動中のインスタンスと対象サーバーを照合 |
| `/sync/*`、`/gcal/sync` | `_authorized()` |
| `POST /admin/history-backfill` | 期限付きの専用 Bearer |
| `POST /admin/meeting-migration/*` | 移行時のみ `_authorized()`。`resume`・`recover`・`complete`・`reset` は対応する点検時の `X-Migration-Digest` も必須 |
| その他の `/admin/*` | `_authorized()` |
| `/jobs/*` | `_authorized()` |

`_authorized()` は `INTERNAL_API_TOKEN` が未設定、空、欠落、不一致のいずれでも認可に失敗し、処理開始前に `401` を返す。

[旧定例会の移行](BACKEND.md#旧定例会の移行)の管理応答は `no-store`。`status` は段階と Webhook 件数、`check` はさらに照合件数・次の操作・遷移先・ダイジェストを返す。ダイジェストは認証の代替ではない。別の操作や実行世代に流用せず、公開ログに残さない。停止中も `/event-settings` の登録には管理用 Bearer、保存には通常の署名・権限検証が必要。`resume` 後・`reset` 着手後の設定変更は移行中の DO が拒否する。公開画面の停止は Notion の共有や Discord サーバー内での閲覧を制限しない。

[設定待ちへの初期化](BACKEND.md#登録と通知を止めて手動で開始する場合)は `check-reset` で削除数・待機数と専用ダイジェストを取得する。点検は削除の承認ではない。削除対象と範囲を別途承認した後に限り `reset` を実行する。旧 Bot が作成した開催前の単一予定と元投稿を照合し、削除の前に着手を記録する。成否不明時は `reset` の再送、`recover`、着手記録の消去で続行しない。手動開始には署名・権限検証に加えて、選出回、設定版と有効にした通知の明示的な宛先が必要。

`MEETING_MIGRATION_ENDED` は[終了系列の確認値](BACKEND.md#未選出の通常系列を終了確認する場合)であり、認証情報でも実際に終了した証明でもない。計算元の Calendar・Guild・系列 ID、iCalUID と Google の照合結果を公開しない。移行後も元投稿を確認できない日程変更は通常投稿に切り替えず、登録・送信の成否不明時は DO の記録を消して再試行しない。

`/admin/history-backfill` は専用 Bearer の SHA-256 と有効期限で認証する。設定がない場合や認証に失敗した場合は `404` を返す。プレビューに内部イベントの情報が含まれるため、応答のキャッシュを無効にする。適用前に同期ロックを取得し、各書き込み直前にロックの所有者と残存時間を確認する。[単発取り込みの実行手順](BACKEND.md#worker-の管理-api-から実行する場合)

`/gcal/webhook` は `GCAL_WEBHOOK_TOKEN` と `X-Goog-Channel-Token` を処理開始前に定時間比較する。Secret 未設定時は `503`、ヘッダーの欠落または不一致時は `401` を返し、重複状態の更新や同期を行わない。Google watch の登録要求にも同じ token を含める。

watch 状態には Secret の生値ではなく SHA-256 fingerprint だけを保存し、既存 watch に fingerprint がない場合や token を変更した場合は再登録する。fingerprint からの推測を避けるため、`GCAL_WEBHOOK_TOKEN` は十分長いランダム値とし、fingerprint もログへ出さない。重複抑止、クールダウン、Durable Object ロック、Cloudflare 側のレート制限は多層防御であり、token 検証の代替ではない。

Google watch API のエラー時は、外部応答本文を管理 API 応答や `last_result` へ流さず、HTTP status から作る内部エラーコードだけを返す。これにより、外部サービスが channel token をエラー本文へ反映した場合も保存・再応答しない。

`/discord/interactions` は設定したアプリの公開鍵で、署名時刻と受信本文の組を検証する。設定したサーバーからの `/calendar` には Notion の内部イベント DB の予定を返す。カレンダーの個人向け応答は操作した本人に表示し、ボタンとメニューも同じ利用者の操作に限定する。返信用の Interaction token はそのリクエストの返信に使う。

`/event-settings` は既定のコマンド権限を管理者（`8`）とし、Worker でも毎回アプリとサーバーを照合し、管理者または `EVENT_SETTINGS_ROLE_IDS` のいずれかの ID と完全一致するロールの保有者だけを許可する。リストが空または不正なら管理者だけに限定し、変数がない場合のみ単一の旧 `EVENT_SETTINGS_ROLE_ID` を参照する。操作は本人の ephemeral メッセージに限定する。指定ロールには Discord 側でも個別にコマンド利用を許可する。通知先は同じサーバーのテキスト・アナウンスチャンネルを選び、投稿先の閲覧範囲を運用者が確認する。内部公開にしても Discord 登録・通知は独立している。

`GET /calendar` は認証なしで閲覧できる。外部 DB に属する有効な行から件名・日時・場所だけを表示し、内部 DB または手動テスト用 DB と同じ ID なら公開を無効にする。件名では除外しない。期間外の予定や、内部公開に変更した選出回は非表示とし、旧形式の行も `メッセージID` で照合する。必要な設定を取得できないときは公開画面の読み取りを止める。公開設定は Notion 自体の共有権限を変更しない。

`POST /admin/external-events/preview` は通常の管理用 Bearer を必須とし、外部 DB の所属を検証する。件名は返さず、ページ ID と開始日時を含む応答は `no-store` とする。結果を公開ログや共有チャンネルに貼らない。

Activity の `/` は起動情報が揃っているときに Discord との接続を初期化する HTML を返す。予定は、`/activity` が Discord Activity Instance API を Bot トークンで呼び、起動中のインスタンス、アプリ、対象サーバー、チャンネルを照合した後に取得する。照合できない場合は `401` を返す。予定の応答はキャッシュを無効にする。照合はインスタンス単位なので、同じ有効なインスタンス ID を提示したリクエストには同じ結果が適用される。[Discord のインスタンス照会](https://docs.discord.com/developers/activities/development-guides/multiplayer-experience#using-the-activity-instance-api)

## シークレット

主なシークレット:

- `INTERNAL_API_TOKEN`
- `GCAL_WEBHOOK_TOKEN`
- `NOTION_TOKEN`
- `DISCORD_TOKEN`
- `GOOGLE_API_BEARER_TOKEN`
- `GOOGLE_TOKEN_BROKER_AUTH`
- `GOOGLE_SERVICE_ACCOUNT_JSON`
- `GOOGLE_SERVICE_ACCOUNT_JSON_B64`
- GitHub Actions の `RELEASE_AUTOMATION_TOKEN`

規則:

1. シークレットは `workers/wrangler.jsonc` の `vars`、Markdown、ログ、コミットへ保存しない。
2. Cloudflare のシークレットは `wrangler secret put` で登録する。
3. 値をチャット、画面共有、エラー本文へ出さない。
4. 漏えいの可能性がある場合は、対象サービスで失効・再発行する。
5. `workers/service-account.json` は `.gitignore` 対象だが、存在自体を安全性の保証とは扱わない。

## 保存データ

- Workers KV の `google:access_token` は機密情報である。
- `result:*`、キュー、スナップショット、対応表には外部サービス由来の識別子や内容が含まれ得る。
- `/admin/migration-status?include_checks=1` は外部サービスへ実際に接続するため、認可済みの運用者だけが実行する。
- KV は厳密なトランザクションストアではなく、最終的整合性を前提にする。
- Durable Object のロックと重複抑止は可用性・整合性対策であり、認証の代替ではない。
- E2E cleanup manifest は強整合な `SYNC_COORDINATOR` に保存し、KV の古い読み取りで dirty 所有権を上書きしない。
- 旧KV manifest が1件でも見つかった場合は、新しいE2E実行を止めて移行レビューを要求する。旧キーを自動削除・自動clean化しない。

## 外部 API

- Discord、Google、Notion へ送るトークンには、必要最小限の権限を付与する。
- Google サービスアカウントは対象カレンダーだけへ必要な権限を付与する。
- Notion インテグレーションは同期対象データベースだけへ接続する。
- Discord Bot は必要な Guild、チャンネル、Scheduled Event 操作に限定する。
- API エラーを記録するときも、Authorization ヘッダーやレスポンス中の機密値を残さない。

通常同期の Google サービスアカウントの JWT 署名は Web Crypto の RS256 を優先する。PKCS#8 鍵は取り出し不可・署名専用としてメモリに読み込み、永続化しない。未対応の環境・鍵や署名失敗時は既存の google-auth 経路へ戻る。

[旧定例会の移行点検](BACKEND.md#移行点検用の-google-認可)では Web Crypto 以外の署名に切り替えない。`calendar.events.readonly` だけではカレンダーを限定できないため、Worker でも設定したカレンダーの `events.list`・`events.get`・`events.instances` の GET のみ許可する。OAuth 交換と Calendar 照会はリダイレクトを追わない。

点検用 JWT の有効期間は600秒。アクセストークンはリクエスト内のメモリだけで扱い、署名準備の開始から600秒と Google が返す `expires_in` の短い方を利用上限とする。**Google 側でアクセストークンが600秒後に失効する保証ではない。** トークンや交換時のエラー本文は KV・DO・管理応答・ログに残さない。

## E2E MCP 境界

- Worker origin は `ie-event-bot-e2e.*.workers.dev` の形だけでなく、別管理値 `E2E_WORKER_URL_SHA256` と完全一致した場合だけ利用する。
- MCP の書き込み tool は固定 route と run ID だけを受け取り、任意 URL や外部資源 ID を入力にしない。
- HTTP 200 でも `cooldown_skip` または `in_progress_skip` なら未実行として失敗扱いにする。
- status と run manifest は実 URL、Worker version ID、watch ID、外部資源 ID、token を返さず fingerprint だけを残す。
- create の成否を確定できず検索結果も 0 件の場合、clean と推測せず dirty を維持する。
- Google→Notion scenario は外部 Notion DB、Discord 反映、Notion プロパティ名の上書きを実行前に拒否し、同期対応表と queue を永続化しない。
- Google→Discord scenario は通常設定の Discord 同期を無効のまま保ち、専用 event 1件の適用呼び出しだけを有効化する。Notion と通常 KV の同期状態は変更しない。
- Discord→Notion scenario は Google 同期と外部 Notion DB を明示的に無効化し、専用 event 1件の適用呼び出しだけを行う。通常の Discord snapshot / queue と作成通知は変更しない。
- Discord→Google scenario は通常設定の Google 同期を無効のまま保ち、専用 event 1件の適用呼び出しだけを有効化し、内部・外部 Notion DB を一時 env view から隠す。通常の Discord snapshot / queue と作成通知は変更しない。
- QA通知 scenario は専用 Q&A page 1件だけを通常ジョブと共通の通知判定へ渡し、初回抑止 cache を実行内へ閉じ込める。Q&A DB 全件取得、質問番号補完、共有KVの `qa_cache` は変更しない。
- 前日リマインド scenario は専用 Scheduled Event 1件だけを通常ジョブと共通の通知判定へ渡し、通知済み cache を実行内へ閉じ込める。通常の Guild event 一覧処理、共有 KV の `reminder_cache`、実 Cron は変更しない。
- Notion期限cleanup scenario は専用内部 DB に作成した期限到来・将来日時の page 2件だけを通常ジョブと共通の期限判定へ渡し、最終実行時刻を実行内へ閉じ込める。通常の内部 DB 全件取得、共有 KV の `cleanup:last_epoch`、実 Cron は変更しない。
- Webhook simulation scenario は通常Workerと共通のingress handlerでchannel token不一致の事前拒否、正しいtokenによる1回目のdispatch、同じchannel IDとmessage numberによる2回目の重複抑止を確認する。重複状態はrun ID付きでDurable Objectに所有し、fingerprint一致後だけ削除する。Google差分取得結果からevent IDとrun markerが一致する1件だけを適用し、同期cursor、最終実行時刻、最終結果、Google認証cacheはrequest内へ閉じ込め、共有KVの対応表とqueueは変更しない。これはGoogleからの実配信やwatch channel作成の確認ではない。
- Google Webhook実配信 scenario は外部request前にrun所有channelをdirty manifestへ記録し、600秒のTTLを付けたwatchだけを作成する。Googleからのcallbackは共通channel tokenを定時間比較した後、Durable Object内のchannel ID、resource ID、`sync`、message number `1`が一致する場合だけ`204`を返す。watch応答と初回通知の競合は同じDurable Objectで解決し、通常の同期dispatchと共有状態には接続しない。停止または所有権解決に失敗した場合はcleanと推測せずdirtyを維持する。
- Google変更起因Webhook scenario は、所有eventを更新する前にcursorとwatch所有権をDurable Objectへ記録する。callbackはchannel token、channel / resource ID、`exists`、message numberを検証し、最初の通知だけを原子的にclaimする。共通Webhook ingressの差分取得結果からevent IDとrun markerが一致する1件だけをNotionへ適用し、cursor、最終時刻、最終結果、認証cache、対応表はrequest内へ閉じ込める。cleanupはwatch停止とrun所有dedupe削除をevent削除より先に必須とし、失敗時はdirtyを維持する。
- Notion page の cleanup は DB、page、source event ID、run ID 入り title または content marker の一致を確認してから archive する。Google event も private source event ID、run ID 入り summary と description marker の一致を確認してから削除する。
- Discord Scheduled Event の cleanup は Guild、event ID、run ID 入りの名前と説明 marker がすべて一致した場合だけ削除する。
- deploy は Worker origin fingerprint を含む MCP 設定がすべて正常な場合だけ Wrangler を起動する。Wranglerへrun IDをversion tagとして固定指定し、同じtagを専用Workerのversion metadataから読み戻せるまで外部書き込みscenarioを開始しない。規定回数内に反映を確認できなければ、旧revisionでscenarioを実行せず失敗させる。
- preflight は旧 KV manifest だけでなく、service / scenario の現行 Durable Object manifest が1件でも dirty なら失敗する。
- `trigger_sync` は任意 URL を受け取らず、所有資源限定の Google→Notion / Discord と Discord→Notion / Google routeを固定列挙から呼ぶ。通常 `/sync/all` は下記の通常HTTP全体同期モードだけで、準備済み所有runに限定して呼ぶ。
- `trigger_job` の `qa_check`、`reminder`、`cleanup` は通常の `/jobs/*` ではなく、所有資源限定の `/admin/e2e/qa-notification`、`/admin/e2e/reminder`、`/admin/e2e/notion-cleanup` を呼ぶ。run-all は通常 route のまま既定拒否を維持する。
- 下記の通常HTTP全体同期を除く通常同期、共有状態と全件適用を伴う通常Webhook同期、通常ジョブ route は下流資源と共有状態の cleanup 所有権が未実装であるため、E2E Worker では専用フラグを既定無効にし、preflight でも無効状態を確認する。所有資源限定の Webhook simulation、初回実配信、変更起因実配信は、それぞれ専用フラグと route で分離する。

## E2E GitHub Actions 境界

`google_sync` は通常Google取得・適用を専用ルートから呼び、全Calendarの取得結果のうちrun由来の固定ID・markerが一致する2件だけを適用する。Notion外部DBと通常通知先を隠し、認証tokenはrequest内で使用する。DOへ外部作成着手を先に保存し、回収は同run・対象fingerprint・外部資源の所有確認を必須とする。Calendar削除後の最小tombstoneは固定IDと削除着手記録が一致する場合だけ扱う。MCPとartifactは既存の固定形式によるマスクを通す。通常HTTP同期と実Cronの有効化は行わない。

- E2E workflow は手動起動だけを許可し、既定の `preflight` は read-only とする。
- Secret を使う job は required reviewer 付きの `e2e` Environment を参照し、`GITHUB_TOKEN` は `contents: read` に限定する。
- Worker URLとfingerprintはActionsログへの露出を防ぐため、GitHub Environment secretからだけ渡す。
- Cloudflare account ID と API token は deploy step だけへ渡し、cleanup と evidence へ継承しない。
- 外部 action は完全な commit SHA へ固定し、checkout 後の Git credential 永続化を無効にする。
- run ID と監査開始記録が一致する service / scenario だけを `always()` cleanup の対象にする。
- artifact は固定フィールドでマスクした監査要約と manifest に限定し、14日で失効させる。

## 設定値の扱い

`workers/wrangler.jsonc` にある Calendar、Notion、Discord、KV の ID は通常トークンではないが、運用対象を特定する情報である。不要な転載を避け、変更時は対象環境を確認する。

## 変更時の確認

- 新しいルートは、公開する理由がない限り `_authorized()` で保護する。
- 認可失敗は処理開始前に返す。
- 新しいログや診断レスポンスへシークレットを含めない。
- 新しい保存キーは、保持期間、機密性、整合性、削除方法を定義する。
- 依存関係を追加した場合は、供給元、保守状況、ライセンス、既知の脆弱性確認方法を記録する。

## 本番確認

次はローカル静的検査では未確認となるため、デプロイ時に別途確認する。

2026-09-02の専用E2Eでは、共通channel tokenを付けた600秒の短命watch、Googleからの初回`sync`通知、所有event更新後の実`exists`通知、共通Webhook ingressと同期dispatchによるその1件だけのNotion適用、watchと全所有資源のcleanupを実サービスで確認した。cursor、最終時刻、最終結果、認証cache、Notion対応表とqueueは実行内へ閉じ込めた。この結果は、次に挙げる通常運用の共有状態や全件処理を証明しない。

- Cloudflare 上の Secret 登録
- KV と Durable Object の実バインディング
- Webhook URL と外部サービス側の登録
- 通常Workerにおけるtoken付きwatchの再登録・更新、共有cursorと全Calendarの全件適用を伴う通常同期dispatch
- 必要に応じた Cloudflare WAF とレート制限の設定
- API トークンの権限と有効期限
- GitHub の Secret、Actions 権限、branch protection、ruleset
- 実際の疎通と監査ログ


通常同期ロックのE2Eは専用の認証付き `sync-lock` routeだけから実行する。同期本体を検査用runnerへ差し替えて外部サービスへの書込みを防ぎ、結果KVをDOで所有するrun・scope・固定キーへ限定する。globalロックを競合側やcleanupが強制解放することはない。所有情報・結果hashの改変、未回収資源、制御ロック解放の未確認があれば成功扱いしない。実Cronを有効化せず、固定例外は検査用本体のみに注入する。

### 通常HTTP全体同期の所有境界

`E2E_ALL_HTTP_ENABLED` の専用モードに限り、認証・run・version・DO所有manifestを確認して `/sync/all` を開く。準備は `/admin/e2e/google-sync/http`、進行は通常HTTP入口、読戻しと回収は既存Google同期routeを使う。通常名の共有KVへ書く前にdigestをDOへ保存し、初期の既存値、所有外の入力、回収時の未知の値を拒否する。通常同期runnerの差し替えは行わない。専用環境の空状態を前提に2件を往復し、作成資源と所有KVだけを回収する。通常のglobal DO最終成功時刻は実行履歴として残す。従来の隔離全体同期と、この共有状態を使うモードの証拠を区別する。
