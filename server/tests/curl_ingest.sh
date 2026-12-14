#!/usr/bin/env bash
# Stage 1 acceptance test: one curl check per row of SPEC section 5,
# against the real waitress server on localhost.
#
# Usage: PYTHON=/path/to/python-with-waitress bash server/tests/curl_ingest.sh
set -u

PYTHON="${PYTHON:-python3}"
SERVER_DIR="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
DB="$WORK/humiditylid.db"
TOKEN="curl-test-token"
PORT="$("$PYTHON" -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')"
URL="http://127.0.0.1:$PORT/api/v2/write?org=someorg&bucket=humidity&precision=s"
GOOD='environment,location=bucket temperature=21.30,humidity=12.40,battery_pct=71.0,battery_voltage=3.89 1797196800'
FAILS=0
SERVER_PID=""

cleanup() {
  chmod -R u+w "$WORK" 2>/dev/null
  [ -n "$SERVER_PID" ] && kill "$SERVER_PID" 2>/dev/null && wait "$SERVER_PID" 2>/dev/null
  rm -rf "$WORK"
}
trap cleanup EXIT

rows() { "$PYTHON" -c 'import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute("select count(*) from readings").fetchone()[0])' "$DB"; }

row() { "$PYTHON" -c 'import sqlite3,sys; r=sqlite3.connect(sys.argv[1]).execute("select temperature,humidity,battery_pct,battery_voltage from readings where ts=?",(int(sys.argv[2]),)).fetchone(); print("|".join(map(str,r)) if r else "missing")' "$DB" "$1"; }

# post <token> <body-file-or-string>   -> prints HTTP status code
post() {
  local token="$1" body="$2"
  local auth=()
  [ -n "$token" ] && auth=(-H "Authorization: Token $token")
  curl -s -o /dev/null -w '%{http_code}' -X POST "$URL" \
    "${auth[@]}" -H 'Content-Type: text/plain; charset=utf-8' --data-binary "$body"
}

check() {  # check <name> <expected code> <actual code> <expected rows>
  local got_rows; got_rows="$(rows)"
  if [ "$2" = "$3" ] && [ "$4" = "$got_rows" ]; then
    printf 'PASS  %-46s HTTP %s  rows=%s\n' "$1" "$3" "$got_rows"
  else
    printf 'FAIL  %-46s HTTP %s (want %s)  rows=%s (want %s)\n' "$1" "$3" "$2" "$got_rows" "$4"
    FAILS=$((FAILS + 1))
  fi
}

# --- start server ---
(cd "$SERVER_DIR" && WRITE_TOKEN="$TOKEN" DB_PATH="$DB" NTFY_HOST="http://127.0.0.1:9" NTFY_TOPIC="curl-test" exec "$PYTHON" app.py --host 127.0.0.1 --port "$PORT") \
  >"$WORK/server.log" 2>&1 &
SERVER_PID=$!
for _ in $(seq 50); do
  curl -s -o /dev/null "http://127.0.0.1:$PORT/" && break
  sleep 0.1
done

echo "Server on port $PORT, DB $DB"
echo

# Stored
check "Stored -> 204"                                204 "$(post "$TOKEN" "$GOOD")" 1
# Duplicate (location, ts)
check "Duplicate (location, ts) -> 204, ignored"     204 "$(post "$TOKEN" "${GOOD/humidity=12.40/humidity=50.00}")" 1
# Bad token
check "Bad token -> 401"                             401 "$(post "wrong-token" "${GOOD/1797196800/1797198600}")" 1
check "Missing token -> 401"                         401 "$(post "" "${GOOD/1797196800/1797198600}")" 1
# Unreadable or out-of-range values (including nan): only the bad values are dropped.
# Each uses its own timestamp so we can see the rest of the reading is stored.
T=1797100000
bad() {  # bad <name> <search> <replace> <expected stored row>
  T=$((T + 1))
  local before; before="$(rows)"
  local code; code="$(post "$TOKEN" "$(echo "${GOOD/1797196800/$T}" | sed "s/$2/$3/")")"
  check "$1" 204 "$code" $((before + 1))
  local got; got="$(row "$T")"
  if [ "$got" = "$4" ]; then printf 'PASS  %-46s %s\n' "  stored row" "$got"
  else printf 'FAIL  %-46s %s (want %s)\n' "  stored row" "$got" "$4"; FAILS=$((FAILS + 1)); fi
}
bad "nan humidity -> 204, humidity dropped"          'humidity=12.40' 'humidity=nan'           "21.3|None|71.0|3.89"
bad "nan temperature -> 204, temp dropped"           'temperature=21.30' 'temperature=nan'     "None|12.4|71.0|3.89"
bad "humidity 100.01 -> 204, humidity dropped"       'humidity=12.40' 'humidity=100.01'        "21.3|None|71.0|3.89"
bad "temperature -41 -> 204, temp dropped"           'temperature=21.30' 'temperature=-41.00'  "None|12.4|71.0|3.89"
bad "battery_pct 121 -> 204, pct dropped"            'battery_pct=71.0' 'battery_pct=121.0'    "21.3|12.4|None|3.89"
bad "voltage 5.01 -> 204, voltage dropped"           'battery_voltage=3.89' 'battery_voltage=5.01' "21.3|12.4|71.0|None"
bad "3 bad values -> 204, humidity kept"             'temperature=21.30,humidity=12.40,battery_pct=71.0,battery_voltage=3.89' \
                                                     'temperature=nan,humidity=12.40,battery_pct=nan,battery_voltage=9.99' "None|12.4|None|None"
# Nothing storable: whole line dropped
N="$(rows)"
check "all 4 values nan -> 204, dropped"             204 "$(post "$TOKEN" "environment,location=bucket temperature=nan,humidity=nan,battery_pct=nan,battery_voltage=nan 1797099999")" "$N"
check "bad location -> 204, dropped"                 204 "$(post "$TOKEN" "${GOOD/location=bucket/location=a.b}")" "$N"
check "garbage body -> 204, dropped"                 204 "$(post "$TOKEN" "this is not line protocol")" "$N"
check "empty body -> 204"                            204 "$(post "$TOKEN" "")" "$N"
check "timestamp a day ahead -> 204, dropped"        204 "$(post "$TOKEN" "${GOOD/1797196800/$(( $(date +%s) + 86400 ))}")" "$N"
# Body over 4 KB
head -c 4097 /dev/zero | tr '\0' 'x' > "$WORK/big.txt"
check "Body 4097 bytes -> 413"                       413 "$(post "$TOKEN" "@$WORK/big.txt")" "$N"
# A second, new reading still stores (sanity before the DB error test)
check "New timestamp -> 204, stored"                 204 "$(post "$TOKEN" "${GOOD/1797196800/1797198600}")" $((N + 1))
# Database error: make the DB files read-only while the server runs
chmod 444 "$DB" "$DB-wal" "$DB-shm" 2>/dev/null
chmod 555 "$WORK"
CODE="$(post "$TOKEN" "${GOOD/1797196800/1797200400}")"
chmod 755 "$WORK"; chmod 644 "$DB" "$DB-wal" "$DB-shm" 2>/dev/null
check "Database error -> 500, not stored"            500 "$CODE" $((N + 1))
check "Same reading after DB recovers -> 204"        204 "$(post "$TOKEN" "${GOOD/1797196800/1797200400}")" $((N + 2))

echo
echo "--- server log ---"
cat "$WORK/server.log"
echo
if [ "$FAILS" -eq 0 ]; then echo "ALL PASSED"; else echo "$FAILS FAILED"; fi
exit "$FAILS"
