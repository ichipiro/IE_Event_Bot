#!/usr/bin/env bash
# 使い捨ての checkout 専用。非公開 dev には接続せず、公開済みの入力だけを復元する。
set -euo pipefail
readonly revision=0fb48fa643aa72844c9039c569463bf681413566  # upstream v0.14.1
cd "$(git rev-parse --show-toplevel)"
case "${1:-}" in
  # pytest は対象コミットの tests/ を使う。試験用 Worker は本番の配布対象に含めない。
  ci|worker) paths=(workers/src/e2e) ;;
  validation)
    paths=(workers/src/e2e tools/e2e_mcp_server.test.mjs tools/run_e2e_workflow.test.mjs
           tools/diagnose_google_lock.test.mjs tools/diagnose_event_notifications.test.mjs
           tools/run_cron_e2e.test.mjs tools/register_discord_calendar.test.mjs)
    ;;
  plantuml) paths=(docs/architecture/plantuml) ;;
  *) echo 'expected ci, validation, worker or plantuml' >&2; exit 2 ;;
esac

for path in "${paths[@]}"; do
  if [[ -e "$path" || -L "$path" ]]; then
    echo "Refusing to overwrite $path" >&2
    exit 1
  fi
  parent=$(dirname "$path")
  while [[ "$parent" != . ]]; do
    if [[ -L "$parent" ]]; then
      echo "Refusing symlink: $parent" >&2
      exit 1
    fi
    parent=$(dirname "$parent")
  done
done
if [[ "$1" == plantuml ]]; then
  # 成果物には今回再生成した SVG だけを含める。
  paths+=(':(exclude)docs/architecture/plantuml/rendered')
fi
echo "Public inputs: $1 @ $revision"
git --no-replace-objects restore --source="$revision" --worktree --overlay -- "${paths[@]}"
