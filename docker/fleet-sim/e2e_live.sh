#!/usr/bin/env bash
# End-to-end check of one live simulated robot, for CI (the fleet-sim workflow) on an
# amd64 host. Run from the repository root. It owns compose projects tb3fleet-e2e and
# tb3replay-e2e and removes them, volumes included, when it ends; it touches nothing
# else. No enroll URL is set, so no robot ever contacts a fleet service.
#
#  1. build both images and start the robot (sim, rosbridge, Bagel);
#  2. wait until Bagel has subscribed to the robot's rosbridge and the recorder has
#     deleted a segment to stay under a small cap (short segments, small cap);
#  3. check the segments, the cap and the recorded topics (e2e_check.py recordings);
#  4. write a marker into the identity directory, down (keeping volumes), up again, and
#     check the marker, the directory's owner and mode, and the pairing show command;
#  5. check that Bagel reads the recordings over its MCP endpoint (e2e_check.py bagel);
#  6. replay one closed segment as replay robot replay-tb3-e2e and check its labels: its
#     own /fleet_sim/source says replay with the file and the loop, the recorded one is
#     moved to /fleet_sim/recorded/source, its Bagel's hostname and build id say replay,
#     and that Bagel sees the replayed topics live and reads the file (e2e_check.py replay).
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

REPLAY_SOURCE="$FLEET_SIM_E2E_OUT/replay-source"

dc() { docker compose -f docker/fleet-sim/compose.yaml "$@"; }
rc() {
  COMPOSE_PROJECT_NAME=tb3replay-e2e FLEET_SIM_ROBOT=replay-tb3-e2e FLEET_SIM_MCP_PORT=8599 \
  FLEET_SIM_REPLAY_SOURCE="$REPLAY_SOURCE" \
    docker compose -f docker/fleet-sim/compose.replay.yaml "$@"
}

finish() {
  dc ps -a > "$FLEET_SIM_E2E_OUT/ps.txt" 2>&1 || true
  dc logs --no-color --timestamps > "$FLEET_SIM_E2E_OUT/compose.log" 2>&1 || true
  dc down -v --timeout 60 > /dev/null 2>&1 || true
  if [[ -d "$REPLAY_SOURCE" ]]; then
    rc logs --no-color --timestamps > "$FLEET_SIM_E2E_OUT/compose-replay.log" 2>&1 || true
    rc down -v --timeout 60 > /dev/null 2>&1 || true
  fi
}
trap finish EXIT

wait_for() {  # wait_for COMPOSE SERVICE PATTERN WHAT
  local deadline=$(( SECONDS + WAIT_S ))
  until "$1" logs --no-color "$2" 2>/dev/null | grep -q -- "$3"; do
    if (( SECONDS > deadline )); then
      echo "timed out after ${WAIT_S}s waiting for $4" >&2
      "$1" logs --no-color --tail 80 "$2" >&2 || true
      return 1
    fi
    sleep 10
  done
  echo "$4 after ${SECONDS}s"
}

dc build
dc up -d
wait_for dc bagel "Startup subscription active" "Bagel subscribed to the robot's rosbridge"
wait_for dc sim "over the recording cap" "a segment deleted under the cap"
"$PYTHON" docker/fleet-sim/e2e_check.py recordings
"$PYTHON" docker/fleet-sim/e2e_check.py identity-before

dc down --timeout 60
dc up -d
wait_for dc bagel "Startup subscription active" "Bagel subscribed again after down and up"
"$PYTHON" docker/fleet-sim/e2e_check.py identity-after
sessions=$(dc exec -T sim sh -c 'ls -d /recordings/*/ | wc -l')
(( sessions >= 2 )) || { echo "expected a second recording folder after up, got $sessions" >&2; exit 1; }

# Give the new session one closed segment, then read everything through Bagel.
sleep $(( FLEET_SIM_SEGMENT_S + 10 ))
"$PYTHON" docker/fleet-sim/e2e_check.py bagel
echo "live robot end-to-end: ok"

# The live robot's newest closed segment, replayed in a loop.
mkdir -p "$REPLAY_SOURCE"
segment=$(dc exec -T sim sh -c 'ls /recordings/*/*_[0-9][0-9][0-9][0-9][0-9].mcap | tail -1')
dc cp "sim:$segment" "$REPLAY_SOURCE/"
dc down --timeout 60
rc up -d
wait_for rc bagel "Startup subscription active" "the replay's Bagel subscribed to its rosbridge"
wait_for rc replay "loop 2:" "the replay started its second loop"
FLEET_SIM_COMPOSE_FILE=docker/fleet-sim/compose.replay.yaml COMPOSE_PROJECT_NAME=tb3replay-e2e \
  FLEET_SIM_ROBOT=replay-tb3-e2e FLEET_SIM_MCP_PORT=8599 FLEET_SIM_REPLAY_SOURCE="$REPLAY_SOURCE" \
  "$PYTHON" docker/fleet-sim/e2e_check.py replay
echo "replay robot end-to-end: ok"
