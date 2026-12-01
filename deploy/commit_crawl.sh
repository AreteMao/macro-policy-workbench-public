#!/usr/bin/env bash
# 把一次抓取的结果提交到数据分支：原文、清单、已抓状态在同一个提交里，要么都到，要么都不到。
# 用法：bash deploy/commit_crawl.sh <数据分支的工作目录>      （.github/workflows/crawl.yml 和故障演练都用它）
# 只提交 inbox/ 和 state/，锁文件等运行时文件不提交。没有新内容就什么都不做。
set -euo pipefail
cd "${1:-.}"
branch="${CRAWL_DATA_BRANCH:-crawl-data}"
for d in inbox state; do
  if [ -e "$d" ]; then git add -A -- "$d"; fi
done
if git diff --cached --quiet; then
  echo "没有新内容"
  exit 0
fi
n=$(git diff --cached --name-only --diff-filter=A -- inbox/manifest | wc -l | tr -d ' ')
git -c user.name="crawl-bot" -c user.email="crawl-bot@users.noreply.github.com" \
    commit -q -m "crawl ${GITHUB_RUN_ID:-local}: ${n} 份清单"
for try in 1 2 3; do
  if git push -q origin "HEAD:${branch}"; then
    echo "已提交 ${n} 份清单"
    exit 0
  fi
  # 远端刚好有新提交（本机 fetcher.sync --push-state）：接到它后面再推；状态文件冲突就放弃，
  # 这次的结果不提交，下次运行会重新抓一遍
  git fetch -q --unshallow origin "$branch" 2>/dev/null || git fetch -q origin "$branch"
  if ! git -c user.name="crawl-bot" -c user.email="crawl-bot@users.noreply.github.com" rebase -q FETCH_HEAD; then
    git rebase --abort || true
    echo "数据分支有冲突，这次没有提交，下次运行会重新抓" >&2
    exit 1
  fi
done
echo "推送失败" >&2
exit 1
