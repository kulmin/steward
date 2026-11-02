#!/bin/sh
# Measurement for #349 only, removed before the PR is final: every process, whether the runner's orphan
# cleanup would see it (RUNNER_TRACKING_ID in its environment), and whether its environ reads within 2 s.
echo "== $1 at $(date -u +%H:%M:%S)"
ps -eo pid,ppid,pgid,sid,stat,etimes,wchan:24,args --sort=pid | cut -c1-220
for p in /proc/[0-9]*; do
  pid=${p#/proc/}
  start=$(date +%s.%N)
  if timeout 2 cat "$p/environ" > /dev/null 2>&1; then read=ok; else read="failed:$?"; fi
  took=$(awk -v a="$start" -v b="$(date +%s.%N)" 'BEGIN { printf "%.3f", b - a }')
  tracked=-
  tr '\0' '\n' < "$p/environ" 2> /dev/null | grep -q '^RUNNER_TRACKING_ID=' && tracked=tracked
  home=$(tr '\0' '\n' < "$p/environ" 2> /dev/null | grep '^HOME=' | cut -c1-80)
  echo "env $pid $read ${took}s $tracked $home $(tr '\0' ' ' < "$p/cmdline" 2> /dev/null | cut -c1-120)"
done
