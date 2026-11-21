#!/usr/bin/env bash
# Registrar nightly hand-off and grading, for cron (docs/usage.md 3.4).
#
# Steps, in order; the first failing step stops the run with its exit code:
#   1. analysts --home H filing pending   -> BUNDLES_DIR/bundle_<UTC>.json
#      (count 0 in the envelope: steps 2 and 3 are skipped)
#   2. registrar filing ingest --from BUNDLE --receipts-out RECEIPTS
#   3. analysts --home H filing confirm --receipts-file RECEIPTS
#   4. registrar track
#   5. registrar label
#
# Configuration, environment only; no path has a default (refused if unset):
#   ANALYSTS_BIN    the `analysts` executable (absolute path)
#   REGISTRAR_BIN   the `registrar` executable (absolute path)
#   ANALYSTS_HOME   the Analysts data home, passed as --home
#   REGISTRAR_HOME  the Registrar data home (archives, secrets/db.env)
#   BUNDLES_DIR     where bundles and receipts are kept (never deleted here)
#   REGISTRAR_DSN   the registrar_app DSN; may instead be a line
#                   REGISTRAR_DSN=... in $REGISTRAR_HOME/secrets/db.env
# Options: --dry-run prints the steps and runs nothing; -h|--help.
# A lock directory BUNDLES_DIR/.nightly.lock prevents two runs at once.
# Exit codes: 0 ok, 1 refused/failed (or the failing step's code), 2 usage.
set -euo pipefail

log() { printf '%s nightly: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { log "REFUSED: $*"; exit 1; }

DRY_RUN=0
for arg in ${1+"$@"}; do   # ${1+...}: safe under set -u in old bash
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    -h|--help)
      awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' \
        "$0"
      exit 0 ;;
    *) printf 'usage: nightly.sh [--dry-run]\n' >&2; exit 2 ;;
  esac
done

missing=""
for var in ANALYSTS_BIN REGISTRAR_BIN ANALYSTS_HOME REGISTRAR_HOME \
           BUNDLES_DIR; do
  if [[ -z "${!var:-}" ]]; then missing="$missing $var"; fi
done
[[ -z "$missing" ]] || die "required environment not set:$missing"

dsn_file="$REGISTRAR_HOME/secrets/db.env"
dsn_line='^[[:space:]]*REGISTRAR_DSN[[:space:]]*=[[:space:]]*[^[:space:]]'
if [[ -z "${REGISTRAR_DSN:-}" ]] \
   && ! grep -Eq "$dsn_line" "$dsn_file" 2>/dev/null; then
  die "REGISTRAR_DSN is not set and $dsn_file has no REGISTRAR_DSN line"
fi
for var in ANALYSTS_BIN REGISTRAR_BIN; do
  [[ -x "${!var}" ]] || die "$var=${!var} is not an executable file"
done
[[ -d "$ANALYSTS_HOME" ]] \
  || die "ANALYSTS_HOME=$ANALYSTS_HOME is not a directory"
[[ -d "$BUNDLES_DIR" ]] || die "BUNDLES_DIR=$BUNDLES_DIR is not a directory"
export REGISTRAR_HOME

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
bundle="$BUNDLES_DIR/bundle_$stamp.json"
receipts="$BUNDLES_DIR/receipts_$stamp.json"
A=("$ANALYSTS_BIN" --home "$ANALYSTS_HOME")
R=("$REGISTRAR_BIN")

if [[ "$DRY_RUN" == 1 ]]; then
  log "dry run: nothing is executed"
  log "step 1: ${A[*]} filing pending > $bundle"
  log "        (envelope count 0: steps 2 and 3 are skipped)"
  log "step 2: ${R[*]} filing ingest --from $bundle --receipts-out $receipts"
  log "step 3: ${A[*]} filing confirm --receipts-file $receipts"
  log "step 4: ${R[*]} track"
  log "step 5: ${R[*]} label"
  exit 0
fi

lock="$BUNDLES_DIR/.nightly.lock"
if ! mkdir "$lock" 2>/dev/null; then
  other="$(cat "$lock/pid" 2>/dev/null || true)"
  if [[ -n "$other" ]] && kill -0 "$other" 2>/dev/null; then
    die "another run holds $lock (pid $other)"
  fi
  die "stale lock $lock (pid ${other:-unknown} not running):" \
      "remove it by hand if no run is active"
fi
trap 'rm -rf "$lock"' EXIT
echo "$$" > "$lock/pid"

# the names carry the UTC second only: a rerun within it must not replace
# an earlier bundle or receipts file (mv and --receipts-out would overwrite)
for f in "$bundle" "$bundle.partial" "$receipts"; do
  [[ ! -e "$f" ]] || die "$f already exists: run again in a second"
done

run_step() {
  local name="$1"; shift
  log "start $name: $*"
  local rc=0
  "$@" || rc=$?
  if [[ $rc -ne 0 ]]; then
    log "FAILED $name (exit $rc); later steps not run"
    exit "$rc"
  fi
  log "done $name"
}

# 1. the outbox, written to a new file (never overwrite an earlier bundle)
log "start pending: ${A[*]} filing pending > $bundle"
set -o noclobber
rc=0
"${A[@]}" filing pending > "$bundle.partial" || rc=$?
set +o noclobber
if [[ $rc -ne 0 ]]; then
  rm -f "$bundle.partial"
  log "FAILED pending (exit $rc); later steps not run"
  exit "$rc"
fi
mv "$bundle.partial" "$bundle"
# keys are sorted (analysts-outbox/1): the line starts with the envelope
head_line="$(head -c 300 "$bundle")"
re='^[{]"envelope": [{]"bundle_sha256": "[0-9a-f]{64}", "count": ([0-9]+),'
if [[ ! "$head_line" =~ $re ]]; then
  die "$bundle does not start like an analysts-outbox/1 envelope"
fi
count="${BASH_REMATCH[1]}"
log "done pending: count $count in $bundle"

if [[ "$count" == 0 ]]; then
  log "skip ingest and confirm: nothing pending"
else
  run_step ingest "${R[@]}" filing ingest --from "$bundle" \
    --receipts-out "$receipts"
  [[ -f "$receipts" ]] || die "ingest wrote no receipts file $receipts"
  run_step confirm "${A[@]}" filing confirm --receipts-file "$receipts"
fi
run_step track "${R[@]}" track
run_step label "${R[@]}" label
log "finished"
