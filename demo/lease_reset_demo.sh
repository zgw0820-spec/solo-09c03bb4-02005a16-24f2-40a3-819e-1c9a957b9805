#!/usr/bin/env bash
# Demo of the lease / reset consistency fixes:
#
#   Scenario 1  慢批过期 + 接手: a slow claim outlives its lease while
#               computing; another worker takes the batch over.  The slow
#               claim ends as `superseded` (recorded voided in the batch
#               history), its response reports no lease of its own, and the
#               takeover's lease/result are unaffected.
#   Scenario 2  计算中重置: /admin/reset while a claim is still computing.
#               The in-flight claim ends as `superseded` (training_reset),
#               the new round's batch history stays clean, and the old job id
#               is rejected as unknown_job (404).
#
# Requires: curl, python3 (JSON pretty-printing / timing helpers).
# The timings derive from the service's configured lease, so the script works
# with any TRAIN_CLAIM_LEASE_MS.  For a quick run start the service with a
# short lease, e.g.:  TRAIN_CLAIM_LEASE_MS=1000 docker compose up --build -d
set -euo pipefail

API="${PUMP_API:-http://localhost:8000}"
pp() { python3 -m json.tool; }
jget() { python3 -c "
import sys, json
v = json.load(sys.stdin)$1
print(json.dumps(v) if isinstance(v, (dict, list)) else v)"; }
msleep() { python3 -c "import time; time.sleep($1 / 1000)"; }

LEASE=$(curl -s "$API/config" | jget '["claim_lease_ms"]')
SLOW=$(( LEASE * 2 + 200 ))        # slow compute: outlives the lease
WAIT=$(( LEASE + LEASE / 2 ))      # reclaim moment: lease surely lapsed

echo "== config: claim_lease_ms=${LEASE}  slow_compute_ms=${SLOW} =="
curl -s "$API/config" | pp

# ---------------------------------------------------------------- scenario 1
echo
echo "########## Scenario 1: slow batch lease expires, worker B takes over"
curl -s -X POST "$API/admin/reset" > /dev/null
TMP1=$(mktemp)

echo "-- 1. worker A claims batch-000 (compute ${SLOW} ms > lease ${LEASE} ms)"
curl -s -X POST "$API/claim" -H 'content-type: application/json' \
  -d "{\"worker_id\":\"worker-A\",\"batch_id\":\"batch-000\",\"delay_ms\":${SLOW}}" \
  > "$TMP1" &
A_CURL=$!
msleep 300   # let A's claim register

echo "-- 2. worker B claims while the lease is valid -> already_pending"
curl -s -X POST "$API/claim" -H 'content-type: application/json' \
  -d '{"worker_id":"worker-B","batch_id":"batch-000"}' | pp

echo "-- 3. lease lapses during A's compute; worker B takes the batch over"
msleep "$WAIT"
B_CLAIM=$(curl -s -X POST "$API/claim" -H 'content-type: application/json' \
  -d '{"worker_id":"worker-B","batch_id":"batch-000"}')
echo "$B_CLAIM" | pp
B_JOB=$(echo "$B_CLAIM" | jget '["job_id"]')

echo "-- 4. A's slow claim finishes -> superseded (no lease of its own)"
wait "$A_CURL"
cat "$TMP1" | pp
A_JOB=$(cat "$TMP1" | jget '["job_id"]')

echo "-- 5. A submits the voided job -> superseded"
curl -s -X POST "$API/submit" -H 'content-type: application/json' \
  -d "{\"worker_id\":\"worker-A\",\"job_id\":\"${A_JOB}\"}" | pp

echo "-- 6. worker B (the takeover) submits -> applied"
curl -s -X POST "$API/submit" -H 'content-type: application/json' \
  -d "{\"worker_id\":\"worker-B\",\"job_id\":\"${B_JOB}\"}" | pp

echo "-- 7. batch-000 history: A's job voided, B's job applied"
curl -s "$API/batches/batch-000" | jget '["index"]' | pp
rm -f "$TMP1"

# ---------------------------------------------------------------- scenario 2
echo
echo "########## Scenario 2: reset while a claim is still computing"
curl -s -X POST "$API/admin/reset" > /dev/null
TMP2=$(mktemp)

echo "-- 1. worker A claims batch-001 (compute ${SLOW} ms)"
curl -s -X POST "$API/claim" -H 'content-type: application/json' \
  -d "{\"worker_id\":\"worker-A\",\"batch_id\":\"batch-001\",\"delay_ms\":${SLOW}}" \
  > "$TMP2" &
A_CURL=$!
msleep 300

echo "-- 2. meanwhile worker B claims + submits batch-002 (unaffected)"
B_JOB=$(curl -s -X POST "$API/claim" -H 'content-type: application/json' \
  -d '{"worker_id":"worker-B","batch_id":"batch-002"}' | jget '["job_id"]')
curl -s -X POST "$API/submit" -H 'content-type: application/json' \
  -d "{\"worker_id\":\"worker-B\",\"job_id\":\"${B_JOB}\"}" | pp

echo "-- 3. reset while A is still computing (returns immediately)"
RESET_OUT=$(curl -s -X POST "$API/admin/reset")
echo "reset -> version=$(echo "$RESET_OUT" | jget '["version"]') generation=$(echo "$RESET_OUT" | jget '["generation"]')"

echo "-- 4. A's pre-reset claim finishes -> superseded (training_reset)"
wait "$A_CURL"
cat "$TMP2" | pp
A_JOB=$(cat "$TMP2" | jget '["job_id"]')

echo "-- 5. submitting the old job id -> 404 unknown_job"
curl -s -w '\nHTTP %{http_code}\n' -X POST "$API/submit" \
  -H 'content-type: application/json' \
  -d "{\"worker_id\":\"worker-A\",\"job_id\":\"${A_JOB}\"}"

echo "-- 6. new round's batch-001 history holds no old-round jobs"
curl -s "$API/batches/batch-001" | jget '["index"]' | pp

echo "-- 7. new round accepts a fresh claim of batch-001"
C_JOB=$(curl -s -X POST "$API/claim" -H 'content-type: application/json' \
  -d '{"worker_id":"worker-B","batch_id":"batch-001"}' | jget '["job_id"]')
curl -s -X POST "$API/submit" -H 'content-type: application/json' \
  -d "{\"worker_id\":\"worker-B\",\"job_id\":\"${C_JOB}\"}" | pp
curl -s "$API/batches/batch-001" | jget '["index"]' | pp
rm -f "$TMP2"

echo
echo "-- protocol events (voided claims, lease expiry, reset) --"
curl -s "$API/events?limit=50" | jget '["events"]' | pp
