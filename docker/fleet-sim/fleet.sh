#!/usr/bin/env bash
# Start, inspect and stop simulated fleet robots, one compose project per robot.
#
#   fleet.sh build                 build the simulator and Bagel images (once)
#   fleet.sh up COUNT [FIRST]      start robots FIRST..FIRST+COUNT-1 (FIRST defaults to 1),
#                                  FLEET_SIM_STAGGER_S seconds apart (default 20)
#   fleet.sh code N                show robot N's pairing code (Bagel's --show)
#   fleet.sh ps                    list this script's robots and their state
#   fleet.sh logs N [SERVICE]      follow robot N's logs (sim or bagel)
#   fleet.sh down COUNT [FIRST]    stop and remove robots' containers; volumes (identity,
#                                  state, recordings) are kept, so `up` brings back the
#                                  same paired robot
#   fleet.sh replay COUNT SOURCE [FIRST]
#                                  start replay robots FIRST..FIRST+COUNT-1, each playing
#                                  SOURCE (an MCAP file or a folder of them) in a loop
#   fleet.sh replay-code N | replay-logs N [SERVICE] | replay-down COUNT [FIRST]
#                                  as code, logs and down, for replay robots
#
# Robot N is compose project tb3fleet-NNN, named sim-tb3-NNN (Bagel reports that name as
# its hostname when it pairs), seeded with N, with its MCP endpoint on
# 127.0.0.1:$((FLEET_SIM_MCP_BASE + N)) (base 8100). Its identity lives in the volume
# tb3fleet-NNN_state; `docker compose -p tb3fleet-NNN -f docker/fleet-sim/compose.yaml
# down -v` forgets it (the robot must then pair again).
# Replay robot N is project tb3replay-NNN, named replay-tb3-NNN, MCP on
# 127.0.0.1:$((FLEET_SIM_REPLAY_MCP_BASE + N)) (base 8500), labelled replay throughout.
# FLEET_ENROLL_URL, FLEET_PAIRING_DEVICE_ENABLED, FLEET_SIM_PLATFORM,
# FLEET_SIM_RECORD_MAX_BYTES and FLEET_SIM_SEGMENT_S
# pass through to every robot.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="$HERE/compose.yaml"
REPLAY_FILE="$HERE/compose.replay.yaml"
PREFIX="tb3fleet"
REPLAY_PREFIX="tb3replay"
STAGGER_S="${FLEET_SIM_STAGGER_S:-20}"
MCP_BASE="${FLEET_SIM_MCP_BASE:-8100}"
REPLAY_MCP_BASE="${FLEET_SIM_REPLAY_MCP_BASE:-8500}"

usage() {
  sed -n '2,28p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit 1
}

number() {
  if ! [[ "$1" =~ ^[0-9]+$ ]] || (( 10#$1 < 1 || 10#$1 > 999 )); then
    echo "robot numbers run from 1 to 999, got '$1'" >&2
    exit 1
  fi
  echo $(( 10#$1 ))
}

robot_compose() {  # robot_compose N compose-args...
  local n="$1"; shift
  local id; id="$(printf '%03d' "$n")"
  FLEET_SIM_ROBOT="sim-tb3-$id" \
  FLEET_SIM_SEED="$n" \
  FLEET_SIM_MCP_PORT="$(( MCP_BASE + n ))" \
    docker compose -p "$PREFIX-$id" -f "$COMPOSE_FILE" "$@"
}

replay_compose() {  # replay_compose N SOURCE compose-args...
  local n="$1" source="$2"; shift 2
  local id; id="$(printf '%03d' "$n")"
  local name=""; if [[ -f "$source" ]]; then name="$(basename "$source")"; fi
  FLEET_SIM_ROBOT="replay-tb3-$id" \
  FLEET_SIM_REPLAY_SOURCE="$source" \
  FLEET_SIM_REPLAY_NAME="$name" \
  FLEET_SIM_MCP_PORT="$(( REPLAY_MCP_BASE + n ))" \
    docker compose -p "$REPLAY_PREFIX-$id" -f "$REPLAY_FILE" "$@"
}

command="${1:-}"
[[ -n "$command" ]] || usage
shift
case "$command" in
  build)
    robot_compose 1 build
    ;;
  up)
    count="$(number "${1:-}")"; first="$(number "${2:-1}")"
    for (( n = first; n < first + count; n++ )); do
      robot_compose "$n" up -d --no-build
      echo "started sim-tb3-$(printf '%03d' "$n")"
      # The fleet service admits about 5 pairing starts per minute per IP: keep starts apart.
      if (( n + 1 < first + count )); then sleep "$STAGGER_S"; fi
    done
    ;;
  code)
    n="$(number "${1:-}")"
    robot_compose "$n" exec bagel uv run python -m bagel_mcp.sink.publish.pairing_device --show
    ;;
  ps)
    docker ps -a --filter "label=com.docker.compose.project" \
      --format '{{.Label "com.docker.compose.project"}}\t{{.Names}}\t{{.Status}}' \
      | grep -E "^($PREFIX|$REPLAY_PREFIX)-" | sort || true
    ;;
  logs)
    n="$(number "${1:-}")"
    robot_compose "$n" logs -f "${@:2}"
    ;;
  down)
    count="$(number "${1:-}")"; first="$(number "${2:-1}")"
    for (( n = first; n < first + count; n++ )); do
      robot_compose "$n" down
    done
    ;;
  replay)
    count="$(number "${1:-}")"; first="$(number "${3:-1}")"
    [[ -e "${2:-}" ]] || { echo "replay needs an MCAP file or folder, got '${2:-}'" >&2; exit 1; }
    source="$(cd "$(dirname "$2")" && pwd)/$(basename "$2")"
    for (( n = first; n < first + count; n++ )); do
      replay_compose "$n" "$source" up -d --no-build
      echo "started replay-tb3-$(printf '%03d' "$n") playing $source"
      if (( n + 1 < first + count )); then sleep "$STAGGER_S"; fi
    done
    ;;
  replay-code)
    n="$(number "${1:-}")"
    replay_compose "$n" /dev/null \
      exec bagel uv run python -m bagel_mcp.sink.publish.pairing_device --show
    ;;
  replay-logs)
    n="$(number "${1:-}")"
    replay_compose "$n" /dev/null logs -f "${@:2}"
    ;;
  replay-down)
    count="$(number "${1:-}")"; first="$(number "${2:-1}")"
    for (( n = first; n < first + count; n++ )); do
      replay_compose "$n" /dev/null down
    done
    ;;
  *)
    usage
    ;;
esac
