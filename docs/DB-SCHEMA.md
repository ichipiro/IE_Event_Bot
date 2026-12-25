# データ設計

## 概要

E2Eの通常KV検証では `e2e:discord_state:<run_id>:<scope_id>:discord:snapshot` と同prefixの `sync:discord_notion_queue` だけを使用する。scopeは準備時に生成する32桁hex、run IDと所有event ID一覧・対象fingerprintはDOの `e2e:manifest:discord_state` に保持する。DOはdirtyな所有権の差し替えとclean後の同run再利用を拒否する。回収後はrun IDとfingerprint、結果だけを残す。通常のKVキーと既存Discord差分checkpointは変更しない。

このシステムは、単一のリレーショナルデータベースを持たない。イベントの業務データは Notion、同期状態は Workers KV、競合しやすい小さな状態は Durable Object に保存する。

`workers/wrangler.jsonc` に Cloudflare D1 の `d1_databases` はない。`new_sqlite_classes` は `SyncCoordinator` Durable Object のマイグレーションであり、D1 スキーマではない。

## Notion イベントデータベース

既定のプロパティ:

| プロパティ | Notion 型 | 用途 |
| --- | --- | --- |
| `イベント名` | `title` | イベント名 |
| `内容` | `rich_text` | 説明 |
| `日時` | `date` | 開始・終了日時 |
| `場所` | `rich_text` | 開催場所 |
| `メッセージID` | `rich_text` | Discord 側識別子 |
| `作成者ID` | `rich_text` | Discord 作成者 |
| `ページID` | `rich_text` | 関連ページ識別子 |
| `イベントURL` | `url` | Discord などの参照 URL |
| `GoogleイベントID` | `rich_text` | Google Calendar 側識別子 |

`NOTION_EVENT_INTERNAL_ID` は内部向けデータベースを示す。`NOTION_EVENT_ID` が設定されている場合は、外部向けデータベースも同期対象になる。

内部と外部には別の DB を指定する。外部への掲載は名前でなく、シリーズの公開設定と日本時間の開始年で決まる。内部公開では選出回の外部ページをアーカイブする。Discord だけを停止した場合は、残すページの `メッセージID` に検索用の Google イベント ID を書き戻す。Notion の追加プロパティは不要。

日程変更の入力には、内部向け DB の既存の「日時」（`date`）を使う。Worker は内部ページと同期済みの単発予定、または選出中の繰り返し予定の対応を保存済みの対応表で照合する。

プロパティ名は `NOTION_PROP_*` 環境変数で上書きできる。スキーマ変更時は、作成、更新、検索、削除の全経路で同じプロパティ名を使うことを確認する。

## Notion Q&A データベース

| プロパティ | Notion 型 | 用途 |
| --- | --- | --- |
| `質問` | `title` | 質問本文 |
| `回答` | `rich_text` | 回答 |
| `質問番号` | `number` | 表示順の連番 |

## Workers KV

| キー | 値の概略 | 用途 |
| --- | --- | --- |
| `sync:updated_min` | RFC3339 文字列 | Google 差分取得カーソル |
| `sync:google_recurring` | Calendar ID とシリーズごとの選出状態 | 選出中の回・日程・翌日切替時刻。設定有効時は一覧用 `title` と反映判定用 `projection`（外部公開、Discord 登録、反映設定版）も保持 |
| `sync:notion_schedule_baseline:<page_id>` | Calendar ID、予定 ID、正規化した日時 | 逆同期と競合判定に使う、当該行の同期基準 |
| `sync:notion_schedule_notice:<page_id>` | Calendar ID、単発予定 ID、Google が確認した日時 | Discord への反映時に、変更通知を既存の通知キューへ引き継ぐための記録 |
| `sync:notion_schedule_scan` | 内部 DB ID、Calendar ID、Notion の取得カーソル | 最近の編集に加えて古い行も作成順に巡回するための位置 |
| `sync:last_epoch` | Epoch 秒 | Durable Object がない場合の最終同期時刻 |
| `map:gcal_discord` | JSON 対応表 | Google と Discord の ID 対応 |
| `map:gcal_notion` | JSON 対応表 | Google と Notion 内部・外部ページの対応 |
| `discord:snapshot` | JSON | Discord 差分検出用スナップショット |
| `sync:google_apply_queue` | JSON 配列 | Google 反映の繰り越し |
| `sync:google_applied` | 同期先の指紋とイベント ID ごとの適用済みの版 | Google 差分の重複反映を抑止 |
| `sync:discord_notion_queue` | JSON 配列 | Discord 同期の繰り越し |
| `google:access_token` | 文字列 | Google アクセストークン |
| `google:expires_at` | Epoch 秒 | Google トークン期限 |
| `gcal_watch_state` | JSON | Google watch の channel、resource、Calendar、期限、Webhook token の SHA-256 fingerprint |
| `qa_cache` | 初回フラグ、Q&A DB ID の指紋、ページ ID ごとの最終編集日時 | 未回答の質問の初回・重複通知を抑止 |
| `reminder_cache` | キーごとの送信時刻 | 設定有効時の選出回は `google:<scope>:<開催回ID>`、その他は Discord 予定 ID。旧 Discord ID 形式も照合 |
| `cleanup:last_epoch` | Epoch 秒 | クリーンアップ最終実行時刻 |
| `result:<処理名>` | JSON | 同期・ジョブの最新結果 |

Durable Object がない場合、`gcal_msg:<channel_id>:<message_number>` を KV の Webhook 重複抑止キーとして使用する。

KV の JSON は安定した文字列表現で保存し、同じ内容の不要な再書き込みを避ける。KV は最終的整合性であり、厳密な一意制約や複数キーのトランザクションを提供する前提ではない。

`qa_cache` の `_qa_db_sha256` は `NOTION_QA_ID` の前後の空白とハイフンを除き、小文字に統一した値の SHA-256。`_first_qa_run` が `false` で、かつ指紋が一致するときだけ前回の記録を使う。指紋のない旧形式や別 DB の記録は、一覧を最後まで取得してから通知なしで置き換える。空の一覧でも初期化は完了し、以後の新規質問は通知判定の対象になる。

`sync:google_applied` は `{"scope":"…","events":{"<イベントID>":{"updated":"…","hash":"…"}}}` の形式で保存する。`scope` はカレンダー、内部・外部 DB、Discord サーバーと同期可否、繰り返し選出・日時追跡の有無の SHA-256。`hash` は取消状態を含む反映内容の SHA-256。スコープが異なる記録や不完全な版は使わない。

通常の Google 差分適用で、残件保存後に成功分だけを記録する。カーソルの2分前より古い版は適用成功時に除き、更新日時のない版は入力または繰越にある間だけ保持する。失敗時はカーソルを進めず、記録の削除も見送る。キューの再試行、Notion からの日時確定、繰り返し台帳による選出をこの記録で抑止しない。KV の反映遅延や部分的な保存失敗による再実行はあり得る。

Google予定のprivate属性 `ie_discord_content_hash` は、最後にDiscordへ反映した内容の指紋を保持する。Google側への指紋更新が失敗した場合は、`sync:google_apply_queue` の当該予定に内部項目 `_ie_discord_ack_pending` としてDiscordへ適用済みの指紋を保持し、同じ内容は再適用せず指紋更新だけを再試行する。待機中に届いた別内容・取消・取消解除はqueue内の内容より優先する。後続の適用が失敗しても、最後に適用した指紋を保持して復元編集を判定し、完了時に内部項目を取り除く。

繰り返し予定の選出状態は、適用できなかった回を `sync:google_apply_queue` に保存した後に更新する。設定有効時は、件数上限や失敗で繰り越した選出回の台帳にも `apply_pending: true` を記録する。その回がキューにも今回の取得結果にもなければ、キュー・選出台帳・カーソルを更新しない。反映に成功するか選出が終わったら印を外す。開催後に残る旧回の履歴や、切替前に登録済みの将来回は自動で一括削除しない。

[移行時に終了を確認した通常系列](BACKEND.md#未選出の通常系列を終了確認する場合)では、`sync:google_recurring` に親と全開催回の SHA-256 指紋 `ended_proof` と親の件名を保持する。選出 ID・内容ハッシュは空文字、日程は `null` のままにする。移行後、次回を選出する際は明示的な設定を要求し、選出できたら印を外す。

Notion の日程変更は通常の同期ロック内で処理する。最近編集された行から確認し、作成順の巡回で古い行も確認する。前回の日時と Notion の現在値が異なる場合は、Google の現在値を確認し、日時が変わっていなければ GET で取得した ETag により条件付き更新する。Google の日時が変わっていれば、その現在値を Notion に反映する。基準がない既存行は Google の日時で初期化する。

`sync:discord_notion_queue` の各要素は `id` と `op`（`upsert` / `delete` / `notify`）を持つ。新規イベントの通知が未完了なら `notification: {channel_id, message_id?, settings_revision?}` を付加する。`message_id` は投稿結果を取得した後だけ記録し、リアクションの再試行に使う。同期未完了は `upsert`、同期成功後の通知未完了は `notify` として保存する。完了後はqueueから取り除く。通知なしの従来の `upsert` / `delete` 要素も読み込めるが、旧queueに失われた通知の要否は復元できない。旧実装は `notify` を理解しないため、保留通知がある状態での旧版への切戻しは再同期・通知消失の可能性がある。

作成通知の投稿後は、元のチャンネルとメッセージの ID を `discord:snapshot` のイベントごとの `_creation_notice` に保存する。この情報を除いた指紋でイベントの差分を判定する。日程変更通知は同じチャンネルの元投稿だけに返信し、返信先の ID が確定した未送信の通知は `reply_to` として保持する。未投稿の変更通知は最新の日程だけを残し、投稿が成功した時点で完了とする。

選出中の回は `discord:snapshot` の該当行に `_selected_occurrence: [scope, シリーズID, Google開催回ID]` を保存する。`scope` はシリーズ設定と同じ Calendar・Guild の指紋。初めて一覧から消えた時点でも前回の選出と台帳・対応表を照合できる。旧形式の行にこの項目がないことは、単発予定の証明にならない。`map:gcal_discord` に対応がない場合も、編集可能な Notion の `GoogleイベントID` だけを根拠に Google 予定を削除しない。内外ページのリンク、内部ページの日時基準、Google の `extendedProperties.private` にある `ie_origin` と `ie_discord_event_id` を[削除前の照合](BACKEND.md#discord単独同期)に使う。

選出中の既存回が Discord 一覧から欠落した場合、`_missing_selected` に同じ Google 開催回 ID を記録する。イベント指紋からは `_selected_occurrence`、`_missing_selected`、`_creation_notice`、`_pending_sync` を除く。保留操作は `_pending_sync` と `sync:discord_notion_queue` の両方に残す。初回掲載待ちには欠落印を付けない。旧版は選出記録や欠落印を解釈しないため、切り戻し前に snapshot と queue を確認する。

旧E2E実装の `e2e:google_calendar_crud`、`e2e:discord_crud`、`e2e:notion_crud` がKVに残っている場合、新しいE2E probeは外部操作前に停止する。値を応答へ出さず、既存資源のcleanup状態を人が確認して旧キーを処理するまで自動移行しない。

## Durable Object

`SYNC_COORDINATOR` の名前付きインスタンス `global` を使用する。

シリーズ設定の `scope` は Google Calendar ID と Discord Guild ID の組の SHA-256。`recurringEventId` ごとに公開・登録・通知設定と `revision` を保持し、保存時は画面の版と照合する。同期ロック中の設定変更は拒否する。`notice_revision` は Discord 登録・作成通知・作成通知先の変更時に、`projection_revision` は初回保存・公開範囲・登録の変更時に更新する。

`google_id`、`discord_id`、`all_day` は開催回の紐付け、`withdrawn_id` は取り下げ対象を識別するための ID。設定は次回の選出や改名でリセットしない。

[Discord 停止を引き継ぐ通常系列](BACKEND.md#通常系列の-discord-停止を引き継ぐ場合)の初回は `projection` を `[true, false, projection_revision]` とし、対応表・Notion のリンクは変更しない。移行中の変更反映時、遅くとも `complete` で旧 Discord 予定 ID を `withdrawn_id` に残し、`discord_id` を空にする。`meeting` や `retired` は付けず、通常系列の過去の公開行を隠さない。

旧定例会は移行中の切り替えから `retired` に過去の Google 開催回 ID と Discord 予定 ID の組を残す。旧 ID は逆同期・通知に使わず、公開画面でもどちらかの ID が一致する行を隠す。`complete` で `event-settings:<scope>` の該当設定に `meeting` を追加する。移行変数を外しても残る。

- `uid_hash`、`original`、`schedule`：iCalUID、作成投稿のチャンネルとメッセージ ID の組、日程の各指紋。新規掲載待ちでは後者2つは空。
- `registering`、`posting`：それぞれ登録と投稿の着手を識別する値。登録は現物照合後の紐付け、投稿は応答と queue・snapshot 保存後の確定で解除する。成否不明時に時間だけで解除しない。
- `reminder_started`：旧キャッシュの送信済み記録を引き継ぎ、以後は送信前に立てる。同じ Google 開催回を再登録しても維持する。到達の証明ではない。
- `reset_message`：初期化で削除した Discord 予定の作成通知メッセージ ID。Notion の「メッセージID」（予定 ID）とは別。再登録した同じ回の作成通知は抑止し、宛先と投稿 ID が `original` に一致するときだけ返信先として使う。別の回への紐付けで空に戻す。

[設定待ちへの初期化](BACKEND.md#登録と通知を止めて手動で開始する場合)では `setup_pending=true`、公開・Discord 登録・両通知 OFF、台帳の `projection` は `[false, false, projection_revision]` から始める。未選出も含めて `meeting.uid_hash` を保持し、削除対象には `withdrawn_id` と `retired` を残す。待機中は DO の紐付けを更新せず、台帳の選出回だけが変わる。期限整理ではリンク欄に加え `map:gcal_notion.internal` のページ ID でも保護する。

`setup_pending` と `reset_message` のない旧形式はそれぞれ `false` と空文字として読む。通知設定の保存では待機を解除しない。明示確定時に台帳・Discord 対応表・Google 反映キューと DO の UID・停止版を照合し、該当系列の `setup_pending` を解除して Discord 登録と反映版を更新する。

初回保存では `sync:google_recurring` の選出回を `map:gcal_discord` と照合する。Discord ID がなく、台帳の `apply_pending` または `sync:google_apply_queue` のいずれかが同じ回の繰り越しを示す場合は保存を拒否し、初回反映を優先する。それ以外で選出回の Discord ID がない場合、次の登録記録で未登録と照合待ちを区別する。

- `skipped:<google_id>`：既存の対応がなく、開始済みまたは Discord 同期無効で登録を見送った。同じ回の記録だけを未登録の根拠とする。
- `attempted:<google_id>`：登録を試行するか、既存の対応がある。作成要求より先に記録し、同じ回の見送りで上書きしない。登録成功を示す値ではない。

記録なし・別の回・試行済みなら `binding_pending=true` として保存する。このとき `google_id` は必須で、`discord_id` と `withdrawn_id` は空。旧設定では `false` として読む。設定の再保存では解除せず、同期で対応を確定したときに解除する。

通常Webhookの通知キューは同じbindingの別インスタンス `gcal-webhook` に置く。キー `gcal_webhook_queue` は通知識別子のSHA-256をキーとした最大128件のJSONで、channel、message number、resource、stateを保持する。Webhook tokenは保持しない。Alarm予約後に通知を保存し、両方の完了を確認してから受信HTTPへ成功を返す。共有Webhook E2Eは `e2e:gcal-webhook:<run_id>` を使い、run・stepも保持する。所有run以外の通知がある場合は回収を拒否し、所有通知とAlarmの回収を完了条件に含める。

| ストレージキー | 値 | 用途 |
| --- | --- | --- |
| `lock` | 所有者と期限の JSON | 同期の排他 |
| `meeting-migration:<停止開始秒>` | 移行段階・構成と状態の指紋・所有者。初回 `busy` では初回フラグ、`saving` では旧状態と台帳保存後の指紋・確定カーソルも保持 | [旧定例会の移行](BACKEND.md#旧定例会の移行)の再開・復旧・終了判定 |
| `event-settings:<scope>` | シリーズ ID ごとの JSON | 設定・版・開催回・Discord 予定との紐付け・照合待ち・移行済み定例会の送信保護 |
| `event-registration:<scope>:<series_sha256>` | `skipped:<google_id>` または `attempted:<google_id>` | 初回設定前の登録記録。末尾は `recurringEventId` の SHA-256 |
| `sync:last_epoch` | 最終時刻の JSON | クールダウン |
| `gcal_msg:<channel_id>:<message_number>` | 期限、処理中のclaim所有者、任意のE2E所有run IDのJSON | 処理中leaseと成功済み通知を区別する。成功後はclaimを除去し、従来の期限形式と互換を保つ |
| `gcal_gc:cursor` | 最後に走査した`gcal_msg:`キー | 通知操作に便乗する期限切れレコード掃除の巡回位置 |
| `e2e:manifest:google` | E2E cleanup manifest の JSON | Google fixture の所有権と復旧 |
| `e2e:manifest:discord` | E2E cleanup manifest の JSON | Discord fixture の所有権と復旧 |
| `e2e:manifest:notion` | E2E cleanup manifest の JSON | Notion fixture の所有権と復旧 |
| `e2e:manifest:discord_google` | E2E cleanup manifest の JSON | Discord→Google scenario の両資源の所有権と復旧 |
| `e2e:manifest:discord_notion` | E2E cleanup manifest の JSON | Discord→Notion scenario の両資源の所有権と復旧 |
| `e2e:manifest:google_discord` | E2E cleanup manifest の JSON | Google→Discord scenario の両資源の所有権と復旧 |
| `e2e:manifest:google_notion` | E2E cleanup manifest の JSON | Google→Notion scenario の両資源の所有権と復旧 |
| `e2e:manifest:qa_notification` | E2E cleanup manifest の JSON | QA通知 scenario のNotion pageとDiscord messageの所有権と復旧 |
| `e2e:manifest:reminder` | E2E cleanup manifest の JSON | 前日リマインド scenario の Discord Scheduled Event と message の所有権と復旧 |
| `e2e:manifest:notion_cleanup` | E2E cleanup manifest の JSON | Notion期限cleanup scenario の期限到来・将来日時 page の所有権と復旧 |
| `e2e:manifest:webhook_dispatch` | E2E cleanup manifest の JSON | Webhook simulation scenario の Google event、Notion page、重複状態の所有権と復旧 |
| `e2e:manifest:webhook_delivery` | E2E cleanup manifest の JSON | 短命なGoogle watch channel、resource ID、初回sync通知の所有権と復旧 |
| `e2e:manifest:webhook_change` | E2E cleanup manifest の JSON | Google event更新、短命watch、最初のexists通知、Notion page、重複状態の所有権と復旧 |

E2E manifest は cleanup が必要な間だけ実 ID を保持し、clean 化後は SHA-256 fingerprint へ置き換える。`google_notion`、`webhook_dispatch`、`webhook_change` は Google event ID と Notion page ID、`google_discord` と `discord_google` は Google event ID と Discord Scheduled Event ID、`discord_notion` は Discord Scheduled Event ID と Notion page ID、`qa_notification` は Notion Q&A page ID と Discord message ID、`reminder` は Discord Scheduled Event ID と message ID、`notion_cleanup` は期限到来 page ID と将来日時 page ID を同じ run ID で保持し、片方でも cleanup または所有権確認に失敗すれば dirty を維持する。`webhook_dispatch` はさらにrun専用channel IDとmessage numberを保持し、同じrun IDが所有するDurable Object重複状態だけを削除する。`webhook_delivery`は外部request前にrun専用channel IDを保持し、watch応答と初回通知のどちらが先でも同一resource IDだけを原子的に紐付ける。`webhook_change`はさらにevent更新前cursor、最初の`exists` message number、dispatch要約を保持し、後続の`exists`通知は新たなdispatchへ進めない。watch停止とrun所有重複状態の削除が成功してからeventとpageを回収し、channel / resource / message numberと外部資源IDをfingerprintへ置き換える。run ID、service、kind、サイズを Durable Object 側でも検証し、`SYNC_COORDINATOR` がない場合は KV へフォールバックせず失敗させる。

旧定例会の移行記録は `global` に置く。未作成を `hold` とする。初期化は `hold → resetting → closed`。`resetting` には承認対象の状態・再選出結果・停止設定を含む指紋と所有者を残し、同じ所有者による完了しか許可しない。Discord 側の削除と KV 保存は DO と一体の取引ではない。中断時に着手印を消さない。

旧設定を引き継ぐ場合は `hold → ready → busy → saving → running → closed` と進む。`running` の全体同期・Discord 単独同期・リマインダーは `busy` を経て成功時に基準を更新する。指紋には全シリーズ設定、選出台帳、両対応表、Discord snapshot、両同期キュー、適用済み版、カーソル、リマインダーキャッシュに加え、snapshot に対応する回と Discord 停止を引き継ぐ回の内部ページの日時基準・通知印を含める。KV 伝播中に値が揃わなければ処理を見送る。移行記録はバックアップではなく、終了してもシリーズ設定や Webhook キューを消去しない。

`mark_google_message_seen`・`claim_google_message`・`finish_google_message`は、当該DOの`gcal_msg:`を最大100件ずつ走査する。期限切れの通常値だけを削除し、有効claim・E2E所有値・判定不能な形式を保持する。50msは一覧取得後のループ内予算で、I/Oを含む全処理の時間上限ではない。cursorで次回へ続行し、既存WebhookキューのAlarmは変更しない。通知操作がなければ期限切れ値は残る。詳細は[今回の検証記録](e2e/E2E-SYNC-REGRESSIONS-20261109.md)を参照する。

Durable Object は高頻度かつ整合性が必要な状態に限定し、イベント本文や大きな対応表は KV または外部サービスへ置く。Workers KV は結果整合で同一キーの短時間連続更新にも不向きなため、E2E の cleanup 所有権には使わない。

## データの正本

- Google Calendar、Discord、Notion のどれを各属性の唯一の正本とするかは同期方向によって異なる。
- サービス間の ID 対応は KV と Notion プロパティで補助する。
- 削除は、Google の `cancelled`、Discord の消失、Notion のアーカイブとして各サービス固有の表現へ変換する。
- キューに残った項目は未処理または再試行対象であり、完了データとして扱わない。

## 通常Google同期E2Eの状態

通常Google同期E2Eの `google_sync` はDOの `e2e:manifest:google_sync` にrun・scope・対象fingerprint、2件の固定Google ID・作成着手・発見済みの下流ID、生成fixture、段階、cursor期待値、KV hashを保持する。KVは `e2e:google_sync:<run_id>:<scope_id>:` 配下の `sync:updated_min`、`map:gcal_notion`、`map:gcal_discord`、`sync:google_apply_queue`、`sync:last_epoch`、`result:sync_all` の6キーだけを許可する。通常StateStoreの形式を保持し、通常キーへの書込みと認証cacheを隔離する。DOはrun・対象・固定IDの差替え、着手済みflagの巻戻し、検証前のadvance、clean後の同run再実行を拒否する。clean後はfixture・実ID・cursor・状態hashを削除し、対象fingerprintと結果を保持する。`e2e:google-sync-control` は既存クラスの別名で、binding・migrationの追加はない。

## スキーマ変更の手順

1. 読み取り元と書き込み先の全モジュールを確認する。
2. 既存データとの互換性と移行方法を定義する。
3. `workers/wrangler.jsonc` のバインディングまたはマイグレーション要否を確認する。
4. `README.md`、この文書、必要なら詳細 KV 文書を更新する。
5. 静的検査に加え、許可された検証環境で作成・更新・削除・再試行を確認する。

`discord_kv` manifestは外部Discord event・Notion pageのIDとrun・scope・対象fingerprintを保持する。ID確定後の差し替えとscope変更はDOで拒否する。通常StateStoreは `e2e:discord_kv:<run_id>:<scope_id>:` の固定2キーへ書き込み、DOへsnapshot / queueを複製しない。外部回収後のKV削除が失敗した場合もdirtyと所有情報を保持する。

`discord_batch` manifestは固定2組のrun marker・外部ID・初期内容fingerprint・回収完了フラグを所有する。確定済みID・scopeの変更と回収完了の巻戻しをDOで拒否する。snapshot / queueは `e2e:discord_batch:<run_id>:<scope_id>:` の固定2キーだけに保存し、DOには複製しない。外部資源ごとに回収完了を記録し、全外部資源とKVの回収後にIDを除いた集約fingerprintへ置き換える。

`discord_batch_google` は別のDO manifestと `e2e:discord_batch_google:<run_id>:<scope_id>:` の固定2KVキーを使う。対象fingerprintにCalendarを加え、各fixtureへrun由来の `google_event_id`、Google作成着手、Google回収完了を保存する。通常の `discord_batch` とは所有manifest・KV prefixを共有しない。tokenやsnapshot / queueをDO所有manifestへ保存しない。


`discord_batch_notification` は `e2e:manifest:discord_batch_notification` と `e2e:discord_batch_notification:<run_id>:<scope_id>:` の固定2KVキーを使う。対象fingerprintへchannelとroleを追加する。各fixtureは `create_attempted.message`、`message_content_sha256`、取得後の `message_id`、`reaction_deferred`、`reaction_done`、`message_cleanup_done` を保持する。DOは取得済みID・本文hash・通知先の差し替えと完了フラグの巻戻しを拒否し、未回収messageがあるclean化を拒否する。KV adapterは所有event ID・通知先hash・DO記録済みmessage IDだけを受け入れる。snapshot / queueをDOへ複製せず、clean後はmessage IDもfixture fingerprintへまとめる。


`sync_lock` はDOの `e2e:manifest:sync_lock` にrun・scope・接続対象fingerprint・段階・6 roundの結果hashを保持する。KVは `e2e:sync_lock:<run_id>:<scope_id>:<round>:` 配下の `result:sync_discord_notion`、`result:sync_all`、`sync:last_epoch` だけを許可する。DOは所有情報と既存hashの差し替え、段階の巻戻し、clean後の同run再利用を拒否する。回収時は6×3キーを列挙なしで削除し、clean後はhash一覧とscope実値を取り除く。`e2e:sync-lock-control` という別名の既存 `SyncCoordinator` オブジェクトはE2E制御ロックだけを保持し、終了時に所有ownerを指定して解放する。binding・migrationの追加はない。


`sync_faults` はDOの `e2e:manifest:sync_faults` にrun・scope・対象fingerprint・段階・8ケースの証拠hashを保持する。KVは `e2e:sync_faults:<run_id>:<scope_id>:<case>:` 配下で `discord:snapshot`、`sync:discord_notion_queue`、`result:sync_discord_notion`、`result:sync_all`、`sync:last_epoch`、`evidence` の6キーだけを許可する。証拠には固定の適用回数・注入回数・残件回復結果・状態hashを保存する。DOは所有者・既存hashの変更とclean後の同run再利用を拒否する。1ケースの着手を `fault_testing`、確定を `fault_partial`（途中）または `fault_prepared`（全8件完了）に記録し、hashは固定順に1件ずつだけ追加できる。途中失敗した `fault_testing` からの再実行は拒否する。cleanupは8×6候補を列挙せず削除し、clean後はscope実値とhash一覧を除く。制御DO `e2e:sync-fault-control` は既存クラスの別名オブジェクトであり、binding・migrationを増やさない。


通常Discord snapshotの値は従来どおりevent IDからJSON文字列への辞書である。残件のある指紋JSONだけに `_pending_sync: {op, id, notification?}` を追加し、queueと同じ未処理操作を保持する。`notification` は通知先と投稿済みmessage IDを含む。削除待ちでは対象IDの記録を保持し、成功後に除く。DOへ通常queue本体を移さず、KVとDOの役割と既存bindingは維持する。E2Eの各KV adapterとdelta checkpointは、指紋内の残件についても許可ID・操作・通知先を検査する。

Google E2Eの新規manifestは `retry_enabled=true` を保持し、途中での変更を拒否する。検証済みdeletedの後にretry_pending・retriedを通した場合だけpassedを許可する。旧manifestは4段階の回収条件を維持する。追加のbinding・KVキーはない。
