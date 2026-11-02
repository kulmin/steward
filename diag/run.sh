# One timed pytest run: $1 a label, the rest pytest's extra arguments. Prints wall time and /proc/stat deltas.
set -u
label=$1; shift
out="$RUNNER_TEMP/probe-$label"; mkdir -p "$out"
read -r _ u0 n0 s0 i0 w0 _ < /proc/stat
start=$(date +%s.%N)
PROBE_OUT="$out" pytest -p diag.probe -p no:cacheprovider -q "$@" > "$out/log.txt" 2>&1; status=$?
end=$(date +%s.%N)
read -r _ u1 n1 s1 i1 w1 _ < /proc/stat
tail -3 "$out/log.txt"
python -c "import sys; a=[float(x) for x in sys.argv[1:]]; print(f'== $label: status $status wall {a[1]-a[0]:.1f} s; cpu user {(a[2]+a[3])/100:.0f} s sys {a[4]/100:.0f} s idle {a[5]/100:.0f} s iowait {a[6]/100:.0f} s')" \
  "$start" "$end" "$((u1 - u0))" "$((n1 - n0))" "$((s1 - s0))" "$((i1 - i0))" "$((w1 - w0))"
echo "$label $status" >> "$RUNNER_TEMP/statuses"
