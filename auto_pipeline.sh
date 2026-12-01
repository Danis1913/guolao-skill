#!/usr/bin/env bash
set -u
export GEMINI_MODEL="${GEMINI_MODEL:-gemini-3.5-flash-lite}"
while true; do
  CRAWLER_PID=$(pgrep -f "zhaojiantiqu.py" || true)
  python3 -u zhaojiantiqu-distill.py
  if [ -n "$(git status --porcelain)" ]; then
    git add articles_clean.jsonl crawler_state.json excluded_log.jsonl master_log.jsonl SKILL.md rules/ cases_index.jsonl zhaojiantiqu-distill.py auto_pipeline.sh && git commit -m "chore: auto crawl & distill sync" && git push || true
  fi
  echo "[$(date '+%H:%M:%S')] Crawled: $(wc -l < articles_clean.jsonl) | Distilled batches: $(wc -l < master_log.jsonl) | SKILL lines: $(wc -l < SKILL.md) | Crawler: ${CRAWLER_PID:-STOPPED}"
  [ -z "$CRAWLER_PID" ] && echo "Crawler finished. Pipeline exiting." && break
  sleep 120
done
