#!/usr/bin/env bash
# After the laptop slept, was restarted or changed place: put the container VM's clock right and bring the demo up.
#
#   tools/after-sleep.sh              checks, and restarts the nodes only when something calls for it
#   tools/after-sleep.sh --watch [N]  keeps checking every N seconds (ten unless said), so that a wake-up is put right by itself
#   FORCE=1 tools/after-sleep.sh      restarts the nodes in any case
#
# A Podman machine's clock stands still while the Mac sleeps and is put right later in one jump, anything from
# seconds to most of an hour after waking. Two things follow. Nodes that are running at that moment see each other
# hours apart and stop on purpose. And when the jump is longer than about two hours, the cluster's shared list of
# node addresses has expired: the nodes announce themselves only once an hour, so until then a node that restarts
# or joins cannot find the others. It sits there running and never live, the cluster moves its data away after 75
# seconds, and a node that is killed and recovered on stage in that hour is lost the same way.
#
# Restarting all the nodes cures both: they come up with one clock and announce themselves at once. So this stops
# the nodes, sets the clock from the Mac's when it has fallen behind, and has the control plane start them again:
# under a minute. Nothing is rebuilt and no data is touched. The control plane starts every node, so a node that
# chaos had stopped comes back with the rest.
#
# It is careful about when. A restart of every node in front of an audience is worse than most of what it repairs,
# so --watch acts on two things only: a clock that is behind beyond doubt, and an address list that is short at two
# checks in a row while no node is held by chaos. A node that is down, a cluster that is being built, a VM that
# answers slowly and a control plane that is stopped are all left alone, and a restart that did not help is not
# repeated. Asked by hand it also restarts when the cluster is not healthy, and it starts a control plane or a load
# balancer that is stopped without stopping any node.
set -euo pipefail
cd "$(dirname "$0")/.."

usage() {
  echo "Usage: tools/after-sleep.sh              check, and restart the nodes only when something calls for it"
  echo "       tools/after-sleep.sh --watch [N]  keep checking every N seconds (10 unless said)"
  echo "       FORCE=1 tools/after-sleep.sh      restart the nodes in any case"
}
watching=""
every=10
case "${1:-}" in
  "") ;;
  --watch) watching=1; every="${2:-10}"
           case "$every" in ''|*[!0-9.]*) usage >&2; exit 2;; esac;;
  -h|--help) usage; exit 0;;
  *) usage >&2; exit 2;;   # a misspelt --watch must not become the run by hand, which restarts when a node is down
esac

if [ -f .env ]; then set -a; . ./.env; set +a; fi   # the panel's port, read the way run.sh reads it
PANEL="http://localhost:${PANEL_PORT:-8088}"
LABEL="crdb-chaos.node=1"   # what the control plane puts on every node it starts
PLANE="crdb-chaos-control-plane"
LB="haproxy"

command -v podman >/dev/null 2>&1 || { echo "This is for Podman on a Mac. Docker Desktop keeps its VM's clock itself: ./run.sh status is enough there." >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "This needs python3, as ./run.sh does." >&2; exit 1; }
# A command's output, when it comes within so many seconds. After that the command and everything it started are
# stopped and the answer is 124: a podman that waits for a VM or a node that will never answer would hold this script.
within() { python3 -c '
import os, signal, subprocess, sys
p = subprocess.Popen(sys.argv[2:], stdin=subprocess.DEVNULL, start_new_session=True)
def stop(code):
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass
    sys.exit(code)
signal.signal(signal.SIGTERM, lambda *_: stop(143))
try:
    sys.exit(p.wait(timeout=float(sys.argv[1])))
except subprocess.TimeoutExpired:
    stop(124)
except KeyboardInterrupt:
    stop(130)' "$@"; }

# The machine this Mac's podman talks to: `podman machine ssh` without a name asks for one called podman-machine-default.
MACHINE="$(within 20 podman machine list --format '{{.Name}}|{{.Default}}' 2>/dev/null | awk -F'|' '$2 == "true" {sub(/\*$/, "", $1); print $1}' || true)"
[ -n "$MACHINE" ] || { echo "No Podman machine is set up here." >&2; exit 1; }

vm_now() { within 8 podman machine ssh "$MACHINE" "date +%s" 2>/dev/null | tr -d '\r\n'; }
# The VM's clock against this Mac's: "behind N" when it is at least N seconds behind, "ahead N", "together", "slow"
# when its answer took too long to tell, "none" when it did not answer. The VM's time is read over ssh and reaches
# this script a moment later, so it was read somewhere between `before` and `after`. Only a difference that holds
# at both ends counts: on a busy laptop a late answer would otherwise pass for a clock that fell behind.
clock_apart() {
  local before vm after
  before=$(date +%s); vm="$(vm_now || true)"; after=$(date +%s)
  case "$vm" in ''|*[!0-9]*) echo none; return 0;; esac
  if [ $((before - vm)) -gt 2 ]; then echo "behind $((before - vm))"
  elif [ $((vm - after)) -gt 2 ]; then echo "ahead $((vm - after))"
  elif [ $((after - before)) -gt 2 ]; then echo slow
  else echo together; fi
}

running() { within 15 podman ps --format '{{.Names}}' 2>/dev/null || true; }
# The demo's nodes that are running, by the control plane's label. Not by network: another container may be on the
# demo's network, and a node that chaos has cut off is not.
nodes() { within 15 podman ps --filter "label=$LABEL" --format '{{.Names}}' 2>/dev/null || true; }

# The cluster as the control plane sees it, in two lines. First its status, the nodes that are live, all its nodes,
# and the nodes that chaos holds right now (stopped, or cut off from the others). Then the names of the nodes that
# can be asked a question, the live ones first.
status() { curl -fsS -m 5 "$PANEL/api/state" 2>/dev/null | python3 -c '
import json, re, sys
s = json.load(sys.stdin)
c = s.get("cluster") or {"status": "empty"}   # no cluster has been built
nodes = [n for n in s.get("nodes") or [] if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", str(n.get("name")))]
held = lambda n: n.get("runtime") != "running" or n.get("partitioned") or n.get("isolated")
print(c.get("status") or "none", c.get("live_nodes") or 0, c.get("total_nodes") or 0, sum(1 for n in nodes if held(n)))
print(" ".join(n["name"] for n in sorted((n for n in nodes if not held(n)), key=lambda n: n.get("liveness") != "live")))' 2>/dev/null \
  || printf 'none 0 0 0\n\n'; }
healthy() {
  local state live total held
  read -r state live total held <<<"$(status | sed -n 1p)"
  [ "$state" = "healthy" ] && [ "$live" = "$total" ] && [ "$total" != "0" ]
}

# How many nodes are on the cluster's shared address list, asked of up to three of the nodes named until one answers;
# nothing when none does. A failing first statement does not stop the second: a version before v26 does not know the
# setting, and does not need it.
announced() {
  local node count tried=0
  for node in "$@"; do
    [ "$tried" -lt 3 ] || break
    tried=$((tried + 1))
    count="$(within 5 podman exec "$node" /cockroach/cockroach sql --insecure --host="$node:26257" --format=tsv \
      --set errexit=false -e "SET allow_unsafe_internals = true" \
      -e "SELECT count(DISTINCT address) FROM crdb_internal.gossip_nodes" 2>/dev/null | tail -1 | tr -d '\r\n' || true)"
    case "$count" in ''|*[!0-9]*) ;; *) echo "$count"; return 0;; esac
  done
  return 0
}

# What was found, as "kind|words". The kinds that call for a restart of the nodes are clock, list and, asked by hand
# only, unhealthy: under --watch a node may be down because the presenter took it down. A node that chaos has held
# for more than two hours also drops off the address list, the way every node does after a jump, so while a node is
# held --watch does not read the list at all. When nothing calls for anything, --watch gets nothing, and a run by
# hand gets "ok|" with what the clock and the list were found to be, so that it can say what it could not check.
reason() {
  local mode="${1:-}" clock up view state live total held askable known="" try
  clock="$(clock_apart)"
  case "$clock" in
    none) echo "machine|the Podman machine $MACHINE does not answer"; return 0;;
    behind*) echo "clock|the VM's clock is at least ${clock#behind } s behind this Mac's"; return 0;;
  esac
  up="$(running)"
  if ! printf '%s\n' "$up" | grep -qx "$PLANE" || ! printf '%s\n' "$up" | grep -qx "$LB"; then
    echo "down|the control plane or the load balancer is not running"; return 0
  fi
  for try in 1 2 3; do   # a control plane that has just started takes a moment to answer
    view="$(status)"
    case "$view" in none*) [ "$mode" = watch ] && break; [ "$try" = 3 ] || sleep 2;; *) break;; esac
  done
  read -r state live total held <<<"$(printf '%s\n' "$view" | sed -n 1p)"
  askable="$(printf '%s\n' "$view" | sed -n 2p)"
  case "$state" in
    provisioning) echo "building|the cluster is being built"; return 0;;
    empty) echo "empty|no cluster is built yet"; return 0;;
    none) if [ "$mode" != watch ]; then echo "unhealthy|the control plane does not answer"; fi; return 0;;
  esac
  if [ "$mode" != watch ] || [ "$held" = "0" ]; then
    # shellcheck disable=SC2086  # the names, one word each
    known="$(announced $askable)"
    if [ -n "$known" ] && [ "$total" != "0" ] && [ "$known" -lt "$total" ]; then
      echo "list|only $known of $total nodes are on the cluster's address list: its clock jumped while it ran"; return 0
    fi
  fi
  if [ "$mode" != watch ] && ! { [ "$state" = "healthy" ] && [ "$live" = "$total" ] && [ "$total" != "0" ]; }; then
    echo "unhealthy|the cluster is $state with $live of $total nodes live"; return 0
  fi
  if [ "$mode" != watch ]; then
    if [ -n "$known" ]; then echo "ok|$clock|full"; else echo "ok|$clock|unread"; fi
  fi
  return 0
}

# The load balancer and the control plane, which starts the nodes.
start_stack() {
  if within 90 podman start "$LB" "$PLANE" >/dev/null; then return 0; fi
  echo "The load balancer or the control plane did not start: podman says why, above. When another project on this" >&2
  echo "laptop holds their ports (8080, 8404, 26257 or the panel's), stop that first and run this again." >&2
  return 2
}
wait_healthy() {
  printf 'Waiting for the cluster'
  for _ in $(seq 1 90); do
    if healthy; then echo; ./run.sh status || true; return 0; fi
    printf '.'; sleep 2
  done
  echo; echo "Not healthy after three minutes:" >&2
  ./run.sh status >&2 || true
  return 1
}

# Stop the demo's containers, set the clock when it is behind, start them; "clock" as the first word when the clock
# is why. Nothing in here may end the script while they are stopped: whatever happens, they are started again.
restart() {
  local why="${1:-}" up name clock rc=0
  trap 'podman start "$LB" "$PLANE" >/dev/null 2>&1' EXIT
  trap 'wait 2>/dev/null; exit 130' INT TERM
  up="$(running)"
  # The control plane first, so that it does not start again what is being stopped. Then the nodes and the load
  # balancer, all at once: one after the other, the last nodes wait out their whole timeout for a majority that is
  # already gone. Only what the demo started is stopped.
  if printf '%s\n' "$up" | grep -qx "$PLANE"; then
    within 60 podman stop -t 15 "$PLANE" >/dev/null 2>&1 || echo "Note: $PLANE did not stop." >&2
  fi
  for name in $(nodes) $(printf '%s\n' "$up" | grep -x "$LB" || true); do
    within 60 podman stop -t 25 "$name" >/dev/null 2>&1 &
  done
  wait
  clock="$(clock_apart)"   # again, with the nodes stopped
  case "$clock" in
    behind*)
      if within 8 podman machine ssh "$MACHINE" "sudo date -u -s @$(date +%s)" >/dev/null 2>&1; then
        echo "Clock set: it was at least ${clock#behind } s behind."
      else
        echo "The VM's clock could not be set and is still at least ${clock#behind } s behind: the nodes are started on it as it is." >&2
        rc=1
      fi;;
    none|slow)
      echo "The VM's clock could not be compared with this Mac's again (no answer in time): left as it is." >&2
      if [ "$why" = clock ]; then rc=1; fi;;   # it was behind a moment ago, and still is
  esac
  start_stack || rc=2
  trap - EXIT INT TERM   # only now: until the start has been tried, whatever ends the script still starts the demo
  if [ "$rc" = 2 ]; then return 2; fi
  wait_healthy || rc=1
  return "$rc"
}

if [ -n "$watching" ]; then
  echo "Watching the VM's clock and the cluster's address list every $every seconds. Ctrl-C to stop."
  seen="" tried="" gave_up="" owed=""
  while true; do
    if [ -n "$owed" ]; then
      # This script stopped the demo and could not start it: just after a wake-up a start can be refused.
      if start_stack 2>/dev/null; then owed=""; echo "$(date '+%H:%M:%S') The load balancer and the control plane are started now."; fi
    elif [ -n "$(nodes)" ]; then
      found="$(reason watch)"; kind="${found%%|*}"; words="${found#*|}"
      case "$kind" in
        clock|list)
          if [ "$kind" = list ] && [ "$seen" != list ]; then
            seen=list   # a node that has just come back takes a moment to announce itself
            echo "$(date '+%H:%M:%S') Seen once: $words. The nodes are restarted if the next check finds the same."
          elif [ "$gave_up" = "$kind" ]; then
            :
          elif [ "$tried" = "$kind" ]; then
            gave_up="$kind"
            echo "$(date '+%H:%M:%S') Still: $words. Restarting the nodes did not put that right, so it is not tried again. ./run.sh status says more."
          else
            tried="$kind"
            echo "$(date '+%H:%M:%S') Restarting the nodes: $words."
            rc=0; restart "$kind" || rc=$?
            if [ "$rc" = 2 ]; then owed=1; echo "$(date '+%H:%M:%S') The demo is stopped and did not start. Trying again at every check."
            elif [ "$rc" != 0 ]; then echo "$(date '+%H:%M:%S') That did not put it right."; fi
          fi;;
        *) seen="" tried="" gave_up="";;
      esac
    fi
    sleep "$every"
  done
fi

found="$(reason)"; kind="${found%%|*}"; words="${found#*|}"
if [ "$kind" = machine ]; then echo "${words}. Start it first: podman machine start $MACHINE" >&2; exit 1; fi
rc=0
if [ -n "${FORCE:-}" ]; then
  echo "Restarting the nodes: asked to."
  restart asked || rc=$?
  exit "$rc"
fi
started=""
if [ "$kind" = down ]; then
  # Start what is stopped and stop nothing: the nodes may be a healthy cluster whose control plane was stopped.
  echo "The control plane or the load balancer is not running: starting them. No node is stopped for that."
  start_stack || exit 1
  started=1
  for _ in $(seq 1 90); do   # until the control plane has taken the cluster up again
    case "$(status | sed -n 1p)" in none*|provisioning*) sleep 2;; *) break;; esac
  done
  found="$(reason)"; kind="${found%%|*}"; words="${found#*|}"
  case "$kind" in machine|down) echo "After that: ${words}." >&2; exit 1;; esac
fi
case "$kind" in
  clock|list|unhealthy)
    echo "Restarting the nodes: $words."
    restart "$kind" || rc=$?
    exit "$rc";;
  building)
    echo "The cluster is being built, so nothing was restarted. Run this again when it is ready.";;
  empty)
    echo "No cluster is built yet, so there is nothing to restart: ./run.sh up builds one."
    exit 0;;
  *)
    # Healthy, and nothing calls for a restart. Say what was checked, and what could not be.
    clock="${words%%|*}"; list="${words#*|}"
    case "$clock" in
      slow) said="The VM answered too slowly for its clock to be compared with this Mac's (run this again when the laptop is less busy)";;
      ahead*) said="The VM's clock is ${clock#ahead } s ahead of this Mac's, which a sleep does not do (look at this Mac's clock: a clock is not set back under a database)";;
      *) said="The VM's clock is right";;
    esac
    case "$list" in
      unread) said="$said, no node answered when asked for the cluster's address list, so that could not be read";;
      *) said="$said, every node is on the cluster's address list";;
    esac
    said="$said, and the cluster is healthy."
    if [ "$clock" != together ] || [ "$list" != full ]; then said="$said Nothing was restarted."
    elif [ -z "$started" ]; then said="$said Nothing to do."; fi
    echo "$said";;
esac
./run.sh status || true
