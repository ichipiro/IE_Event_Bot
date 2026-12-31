# エージェント作業指示

## 目的

- この文書は、このリポジトリで作業する AI アシスタントが最初に読む案内である。
- 安全で最小限かつ検証可能な変更を優先する。
- 推測より、リポジトリ内で確認できるコード、設定、文書を優先する。
- 人間向けの説明、コメント、文書は原則として日本語で記述する。

## 分割後の参照先

公開 CI 用の `tests/` は実装と同じ PR で更新する。`docs/` の共有文書、非公開の追加テスト、`workers/src/e2e/`、Node のテストとブラウザー試験は開発リポジトリ（dev）で管理する。`.github/`、リリース設定、各種依存定義と運用ツールはこのリポジトリに残す。

開発文書は対応する dev 版を参照する。公開側だけで作業する場合、分割時の `docs/DEVELOPMENT.md` は `git --no-replace-objects show 0fb48fa643aa72844c9039c569463bf681413566:docs/DEVELOPMENT.md` で読める。必要な文書が読めない場合や、規則の改訂がある場合は作業前に該当版の提示を求める。

## 指示の優先順位

このリポジトリでは、以下の順序で指示を適用する。

1. `AGENTS.md`
2. `docs/DEVELOPMENT.md`
3. その他のプロジェクト文書
4. 既存コードから推測される慣習

上位の文書と下位の文書が競合する場合は、上位を優先する。
実装、修正、リファクタリング、テスト、コードレビュー、コミットメッセージ作成の前に、`docs/DEVELOPMENT.md` を読む。
既存コードの慣習だけを理由に、`docs/DEVELOPMENT.md` の規則を無視してはならない。

## ワークスペース境界

- ユーザーから明確な指示がない限り、WSL ワークスペース外のファイルへアクセスしない。
- WSL 外へのアクセスをユーザーが依頼した場合でも、実行前に対象を示して確認を得る。
- Windows 側のパス、マウントされたドライブ、現在の Linux ワークスペース外のホームディレクトリ、クラウド同期フォルダー、GUI で開かれたファイルは、依頼と確認の両方がない限り対象外とする。
- このリポジトリ内で完結できる作業は、`/home/products/Git_Products/IE/IE_Event_Bot_fork` の外へ広げない。
- `workers/service-account.json`、`.dev.vars*`、トークン、秘密鍵などの機密情報を読み取ったり、出力したり、コミットしたりしない。

## 実行環境

- 主な実行環境は Linux / WSL である。
- Python 作業にはリポジトリルートの `.venv` を使う。
- Node.jsとnpmはWSL本体へ導入した共通の実行環境を使い、`.venv`やリポジトリ内へ本体を導入しない。使用版は`.node-version`・`package.json`で指定し、依存パッケージだけを`npm ci`で導入する。
- Windows 専用の手順は、ユーザーが明示的に求めた場合だけ提示する。
- 主なアプリケーション対象は `workers/` 配下の Cloudflare Python Workers である。
- Cloudflare、Discord、Google、Notion の実環境状態は、ローカルの静的検査だけでは確定できない。

## セットアップ

既存の Linux 仮想環境を有効化する。

```bash
source .venv/bin/activate
```

仮想環境がない場合は作成する。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
python -m pip install -r workers/requirements.txt
```

`docs/REQUIREMENTS.md` に記載された `.venv/bin/python` などの直接実行も同じ仮想環境を使用する方法として扱う。

## プロジェクト構成

- `workers/src/entry.py`: Worker の入口、HTTP ルーティング、Cron、同期ディスパッチ。
- `workers/src/google_calendar_sync.py`: Google カレンダーの差分取得。
- `workers/src/google_apply_sync.py`: Google の変更を Notion と Discord へ反映。
- `workers/src/discord_notion_sync.py`: Discord から Notion および Google への同期。
- `workers/src/google_auth.py`: Google トークンの解決とキャッシュ。
- `workers/src/google_watch.py`: Google watch の登録、更新、維持。
- `workers/src/jobs.py`: Q&A、リマインド、クリーンアップの定期ジョブ。
- `workers/src/health_checks.py`: 外部サービスへの疎通確認。
- `workers/src/state.py`: Workers KV と Durable Object を介した状態管理。
- `workers/src/sync_lock_do.py`: 排他、最終同期時刻、Webhook 重複抑止を扱う Durable Object。
- `workers/src/e2e/`: E2E 専用の入口、検証シナリオ、所有状態の管理。
- `workers/wrangler.jsonc`: Cloudflare Workers のバインディング、変数、Cron 設定。
- `tests/`: 外部通信を遮断したローカル単体テストと Workers API の代替実装。
- `pyproject.toml`: Python パッケージ情報と開発依存。
- `docs/REQUIREMENTS.md`: 実行環境、Python仮想環境とNode.jsの依存・セットアップ。

## リポジトリ固有の規則

- 目的に必要な小さな変更だけを行い、無関係な整形やリファクタリングを混ぜない。
- ユーザーが明示的に変更を求めない限り、既存の振る舞いを保つ。
- ユーザーファイル、KV 関連文書、生成物を無断で削除しない。
- 開始時に未コミット変更を確認し、既存変更をユーザーの作業として保持する。
- 環境・セットアップ手順は、確認済みの Linux / WSL の挙動に合わせる。
- 依存関係を変更した場合、必要に応じて `docs/REQUIREMENTS.md` も更新する。
- Worker の挙動を変更した場合、`workers/wrangler.jsonc` と、該当する HTTP ルートまたは Cron の入口を併せて確認する。
- 状態管理を変更した場合、Workers KV の `STATE_KV` と Durable Object の `SYNC_COORDINATOR` の責務分担を保つ。
- `new_sqlite_classes` は Durable Object のマイグレーションであり、Cloudflare D1 のバインディングではない。
- コミットと Pull Request のタイトルには、`docs/DEVELOPMENT.md` で定める Conventional Commits 形式を使う。
- 文書の記述とコードが食い違う場合は、コードと設定を現行実装として確認し、文書の不確実性を明記する。

## 本番Workerのデプロイ

- 本番Workerへのデプロイは、準備・検証後に必ずユーザーへ確認し、明示的な承認を受けてからエージェントが実行する。
- 確認前に、対象アカウント・Worker、正式タグとcommit SHA、設定の変更・保持範囲、検証結果と未解決事項、実行コマンドと切り戻し方針を提示できる状態にする。
- GitHub Release、E2E、認証の完了や、一般的な作業依頼を本番デプロイの承認として扱わない。このフローを定める依頼自体もデプロイ承認には含めない。
- 本番へのversion upload、通信の切り替え、切り戻しも承認の対象とする。承認済みの対象・版・設定・実行範囲が変わった場合は、変更内容を示して再確認する。同じ承認範囲での確認は繰り返さない。
- 承認後はエージェントが反映と稼働版の照合を行い、実行結果を報告する。[本番承認手順](README.md#本番承認手順)と開発リポジトリの `docs/fork-upstream-workflow.md` 第20節を参照する。

## 検証

以下の静的検査・単体テストは、[公開版の準備手順](README.md#公開版のローカル検査)に従った使い捨ての checkout、または dev の `tools/prepare_workspace.py` で作った一時ディレクトリで行う。公開 CI のテストには試験用 Worker の展開が必要。本番デプロイ用の checkout には展開しない。Git の差分は各リポジトリの作業ツリーで確認する。

依存関係の基本確認:

```bash
source .venv/bin/activate
python - <<'PY'
import rsa
import google.auth
print("imports ok")
PY
```

静的検査:

```bash
source .venv/bin/activate
ruff check .
pyright
```

ローカル単体テスト:

```bash
source .venv/bin/activate
pytest -q
```

テストは外部 API をスタブ化しており、Cloudflare、Discord、Google、Notion の実環境動作を証明しない。詳細は `docs/TESTING.md` を参照する。
文書だけの変更でも、相対リンクの解決、`git diff --check`、意図しないファイル変更の有無を確認する。
実行できなかった検証は、実行済みとして報告しない。

## 既知の注意点

- このリポジトリは Windows ネイティブではなく、Linux / WSL ワークスペースとして扱う。
- Cloudflare の実行時挙動は `workers/wrangler.jsonc` のバインディングと管理画面側の状態にも依存する。
- Python仮想環境の導入対象とNode.jsの要件は `docs/REQUIREMENTS.md` にまとめる。
- `docs/work/` は作業履歴・認証メモのローカル保存先であり、Git管理外とする。共有文書はこの配下のファイルだけに依存しない。
- `docs/Event_Bot仕様書.md`、`docs/KV.md`、`docs/Operations.md`、`docs/do-kv-design.md` は既存の `.gitignore` 対象である。ローカルでは保持し、標準文書には必要な内容を統合するが、追跡方針は別の明示的な変更なしに変えない。
- Git のマージ、GitHub Release、Cloudflare Worker のデプロイは別々の工程である。

# Markdown目次

## 入口

- [`README.md`](README.md)
  - リポジトリの概要、機能、設定、初期確認。
- `docs/DEVELOPMENT.md`
  - 開発ルール、変更方針、コミット規則。

## 設計・要件

- `docs/REQUIREMENTS.md`
  - 実行環境、依存パッケージ、外部サービス、検証要件。
- `docs/FRONTEND.md`
  - フロントエンドの有無と HTTP インターフェースの境界。
- `docs/BACKEND.md`
  - Cloudflare Python Workers の構成と同期フロー。
- `docs/SECURITY.md`
  - 認証、シークレット、外部 API、運用上の安全対策。
- `docs/DB-SCHEMA.md`
  - Notion、Workers KV、Durable Object のデータ設計。
- `docs/REFERENCES.md`
  - 実装根拠となるリポジトリ内資料と外部仕様。

## 詳細資料

- `docs/TESTING.md`
  - 外部通信を遮断したローカル単体テストの構成、実行方法、検証境界。
- `docs/e2e/E2E-PLAN.md`
  - E2E の計画。検証記録と監査資料は `docs/e2e/` にまとめる。
- `docs/Event_Bot仕様書.md`
  - 追跡対象外で維持するローカル機能仕様書。
- `docs/KV.md`
  - 追跡対象外で維持する Workers KV のローカル補助。
- `docs/Operations.md`
  - 追跡対象外で維持する運用上のローカル補助。
- `docs/do-kv-design.md`
  - 追跡対象外で維持する状態設計のローカル補助。
- `docs/fork-upstream-workflow.md`
  - Fork、Upstream、Pull Request、Release、同期の運用。
- [`CHANGELOG.md`](CHANGELOG.md)
  - Release Please が更新する公開リリース履歴。

## 作業管理

- `docs/ISSUES.md`
  - コードと設定から確認できる未解決事項。
- `docs/GOAL.md`
  - プロジェクトの目標と完了条件。
- `docs/work/WORKLOG.md`
  - 文書化を含むローカル作業履歴。Git管理外。
- `docs/work/AUTH.md`
  - 認証方式・保存先・確認状態のローカル整理。認証情報の値は保存せず、Git管理外とする。
- `docs/CHANGELOG.md`
  - プロジェクト文書の変更履歴。
