set -u
grep -m1 "model name" /proc/cpuinfo
git log -1 --format='branch at %H'
for n in 1 2; do
    began=$(date +%s)
    pytest -n 3 --basetemp="$RUNNER_TEMP/bt-$n" -q -p no:cacheprovider -rfE --durations=15 > "$RUNNER_TEMP/out-$n.txt" 2>&1
    echo "PASS $n -n 3: exit $?, $(( $(date +%s) - began )) s wall"
    grep -v '^\.*\(s\|\.\)*  *\[ *[0-9]*%\]$' "$RUNNER_TEMP/out-$n.txt" | tail -400
done
