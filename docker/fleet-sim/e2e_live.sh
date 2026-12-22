#!/usr/bin/env bash
# End-to-end check of one live simulated robot, for CI (the fleet-sim workflow) on an
# amd64 host. Run from the repository root. It owns compose project tb3fleet-e2e and
# removes it, volumes included, when it ends; it touches nothing else. No enroll URL is
# set, so the robot never contacts a fleet service.
#
#  1. build both images and start the robot (sim, rosbridge, Bagel);
#  2. wait until Bagel has subscribed to the robot's rosbridge and the recorder has
#     deleted a segment to stay under a small cap (short segments, small cap);
#  3. check the segments, the cap and the recorded topics (e2e_check.py recordings);
#  4. write a marker into the identity directory, down (keeping volumes), up again, and
#     check the marker, the directory's owner and mode, and the pairing show command;
#  5. check that Bagel reads the recordings over its MCP endpoint (e2e_check.py bagel).
set -euo pipefail

export COMPOSE_PROJECT_NAME=tb3fleet-e2e
export FLEET_SIM_ROBOT=sim-tb3-e2e FLEET_SIM_SEED=1 FLEET_SIM_MCP_PORT=8199
export FLEET_SIM_PLATFORM="${FLEET_SIM_PLATFORM:-linux/amd64}"
export FLEET_SIM_SEGMENT_S="${FLEET_SIM_SEGMENT_S:-20}"
export FLEET_SIM_RECORD_MAX_BYTES="${FLEET_SIM_RECORD_MAX_BYTES:-8388608}"
export FLEET_SIM_E2E_OUT="${FLEET_SIM_E2E_OUT:-fleet-sim-out}"
unset FLEET_ENROLL_URL
WAIT_S="${FLEET_SIM_E2E_WAIT_S:-1500}"
PYTHON="${PYTHON:-python3}"
mkdir -p "$FLEET_SIM_E2E_OUT"

dc() { docker compose -f docker/fleet-sim/compose.yaml "$@"; }

finish() {
  dc ps -a > "$FLEET_SIM_E2E_OUT/ps.txt" 2>&1 || true
  dc logs --no-color --timestamps > "$FLEET_SIM_E2E_OUT/compose.log" 2>&1 || true
  dc down -v --timeout 60 > /dev/null 2>&1 || true
}
trap finish EXIT

wait_for() {  # wait_for SERVICE PATTERN WHAT
  local deadline=$(( SECONDS + WAIT_S ))
  until dc logs --no-color "$1" 2>/dev/null | grep -q -- "$2"; do
    if (( SECONDS > deadline )); then
      echo "timed out after ${WAIT_S}s waiting for $3" >&2
      dc logs --no-color --tail 80 "$1" >&2 || true
      return 1
    fi
    sleep 10
  done
  echo "$3 after ${SECONDS}s"
}

dc build
dc up -d
wait_for bagel "Startup subscription active" "Bagel subscribed to the robot's rosbridge"
wait_for sim "over the recording cap" "a segment deleted under the cap"
"$PYTHON" docker/fleet-sim/e2e_check.py recordings
"$PYTHON" docker/fleet-sim/e2e_check.py identity-before

dc down --timeout 60
dc up -d
wait_for bagel "Startup subscription active" "Bagel subscribed again after down and up"
"$PYTHON" docker/fleet-sim/e2e_check.py identity-after
sessions=$(dc exec -T sim sh -c 'ls -d /recordings/*/ | wc -l')
(( sessions >= 2 )) || { echo "expected a second recording folder after up, got $sessions" >&2; exit 1; }

# Give the new session one closed segment, then read everything through Bagel.
sleep $(( FLEET_SIM_SEGMENT_S + 10 ))
"$PYTHON" docker/fleet-sim/e2e_check.py bagel
echo "live robot end-to-end: ok"
