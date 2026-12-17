#!/bin/bash
set -eu
cd "$(dirname "$0")"
export LAB_PORT="${LAB_PORT:-15071}"
export LAB_PASSWORD="${LAB_PASSWORD:-$(openssl rand -hex 18)}"
if docker image inspect aigw-upstream:1.113.0rc2 >/dev/null 2>&1; then
  export LAB_IMAGE="${LAB_IMAGE:-aigw-upstream:1.113.0rc2}"
fi
compose() { docker compose -f compose.yaml "$@"; }
restore() {
  local ids
  ids=$(compose ps --all --quiet --status exited)
  if [ -n "$ids" ]; then docker start $ids; fi
}
case "${1:-}" in
  up)
    if compose ps -aq db | grep -q .; then restore; exit; fi
    if [ -z "${LAB_IMAGE:-}" ]; then docker build -t holmes-lab-app:1 - < Dockerfile; fi
    compose up -d --wait --wait-timeout 90
    echo "http://127.0.0.1:$LAB_PORT/" ;;
  fail)
    case "${2:-db}" in
      db|cache|orders|inventory|gateway) compose stop "${2:-db}" ;;
      both) compose stop db cache ;;
      *) exit 2 ;;
    esac ;;
  recover) restore ;;
  status) curl -fsS "http://127.0.0.1:$LAB_PORT/status" | python3 -m json.tool ;;
  down) compose down -v ;;
  *) echo 'lab.sh up | fail [db|cache|orders|inventory|gateway|both] | recover | status | down'; exit 2 ;;
esac
