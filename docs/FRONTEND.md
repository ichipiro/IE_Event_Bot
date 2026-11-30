# フロントエンド設計

## 現在の状態

カレンダーは Discord の `/calendar`、Discord Activity、ブラウザーから直接開ける外部公開用の画面で利用できる。HTML、CSS、日付選択用の JavaScript は Cloudflare Python Worker が配信する。

## HTTP インターフェース

`workers/src/entry.py` が各ルートを処理する。

| 種別 | 主なパス | 用途 |
| --- | --- | --- |
| 状態確認 | `GET /health` | Worker と KV バインディングの基本確認 |
| Webhook | `POST /gcal/webhook` | Google Calendar 通知の受信 |
| Discord | `POST /discord/interactions` | 内部イベント DB の月表示、ボタン・日付メニューの操作 |
| カレンダー | `GET /calendar` | 外部公開予定の月表示と日別詳細 |
| Discord Activity | `GET /`、`GET /activity` | 内部イベント DB の月表示と日別詳細 |
| 同期 | `/sync/*`、`/gcal/sync` | 手動同期 |
| 管理 | `/admin/*` | トークン投入、watch、診断 |
| ジョブ | `/jobs/*` | Q&A、リマインド、クリーンアップ |

認可要件は `docs/SECURITY.md` を参照する。

## 表示責務

- 運用者は状態確認、同期、管理、ジョブの HTTP API を使う。実行結果は HTTP ステータスと、必要に応じて JSON の `ok`、`error`、詳細項目で表す。
- 外部サービスへ送る日時や通知本文の表示形式は、Discord、Google Calendar、Notion へ送るデータの組み立て処理で決まる。

## 専用カレンダー

- 月間カレンダーは7列で表示する。日付を選ぶと、その日の予定を同じ画面に表示する。
- 月を切り替えると対象月を取得する。取得エラーでは「更新」から再試行できる。
- Worker は Notion の外部公開用データベースから件名・日時・場所を読み取り、HTML に組み込む。日付の切り替えはブラウザー内で処理する。
- Activity が有効なら `/calendar` で指定月を直接開く。7列のカレンダーの日付を押すと、Discord 内の同じ画面で内部イベント DB の予定を表示する。

## フロントエンドを追加・拡張する場合

追加前に、少なくとも次を明文化する。

1. 対象利用者と操作範囲
2. Worker API の認証方式
3. CORS、Cookie、セッション、CSRF の扱い
4. シークレットをブラウザーへ渡さない設計
5. API エラーと再試行の表示
6. アクセシビリティと対応ブラウザー
7. ビルド、Lint、型検査、テストの追加要件
