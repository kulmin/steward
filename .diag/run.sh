set -eu
grep -m1 "model name" /proc/cpuinfo; nproc
mkdir -p "$RUNNER_TEMP/diag"
python .diag/procstat.py > "$RUNNER_TEMP/before.json"
DIAG_OUT="$RUNNER_TEMP/diag" PYTHONPATH=.diag pytest -p probe --durations=40 || status=$?
python .diag/procstat.py "$RUNNER_TEMP/before.json"
python .diag/summary.py "$RUNNER_TEMP/diag"
exit "${status:-0}"
