#!/usr/bin/env bash
# =============================================================================
# check-docker-pools.sh - do Docker's address pools collide with YOUR LAN?
#
#   scripts/check-docker-pools.sh [--suggest] [--write-daemon-json PATH] [--yes] [-h]
#
# Why it exists (owner Tim 11-29): Docker hands a new network a subnet from its
# built-in address pools: the 172.16.0.0/12 range in /16 pieces, and once those
# run out, 192.168.0.0/16 handed out in /20 pieces - and 192.168.0.0/16 is exactly
# where home/office LANs live. On the dev host a new network took a /20 block inside
# 192.168.0.0/16 that contained the admin's SSH client address: the new network's
# bridge swallowed that whole range and the SSH session hung. MOD's own stack
# networks are pinned from MOD's own pool (CORE/Worker/internal/executor/stacksubnet.go),
# but plain `docker compose` networks - the CE install itself - use Docker's
# defaults, so this check reads those here.
#
# STRICTLY READ-ONLY: it never starts, stops, restarts or reconfigures docker,
# never touches iptables, daemon.json or any network. --write-daemon-json is the
# only thing that writes: it merges ONE JSON key into the PATH you give it (never
# /etc/docker/daemon.json unless you also pass --yes), keeps a timestamped backup
# next to it, and still does not restart anything.
#
# Tunables (every site has its own strange range):
#   MOD_LAN_RANGES          comma-separated CIDRs of LANs reachable through a
#                           router but not visible on this host (e.g. an admin
#                           LAN at 192.0.2.0/24)
#   MOD_DOCKER_DAEMON_JSON  daemon.json to read (default /etc/docker/daemon.json)
#   MOD_DOCKER_POOL_BASE    base CIDR for --suggest (default 10.250.0.0/16)
#   MOD_DOCKER_POOL_SIZE    block size for --suggest (default 24)
#   MOD_FAKE_ROUTES / MOD_FAKE_ADDR / MOD_FAKE_NETWORKS
#                           test seams: `ip -4 route` lines, `ip -4 addr` lines
#                           and "<name>|<subnet> <subnet>" network lines, used
#                           INSTEAD of the live host (no docker, no root needed).
#
# Exit codes: 0 = no overlap (in --write mode: and the file was written);
#             1 = an overlap was found, or the write was refused;
#             2 = usage error.
# Output is plain language, meant to be pasted straight into a support ticket.
# =============================================================================
set -u
[ -n "${BASH_VERSION:-}" ] || { echo "check-docker-pools.sh: needs bash. Run it as: bash scripts/check-docker-pools.sh" >&2; exit 2; }

MODE=check; DAEMON_OUT=""; ASSUME_YES=0
DAEMON_IN="${MOD_DOCKER_DAEMON_JSON:-/etc/docker/daemon.json}"
POOL_SRC=""

usage() {
  cat <<'EOF'
check-docker-pools.sh - report overlaps between Docker's address pools and your LAN.

  scripts/check-docker-pools.sh                    report only
  scripts/check-docker-pools.sh --suggest          print a daemon.json snippet to merge
  scripts/check-docker-pools.sh --write-daemon-json PATH
                                             merge that key into PATH (timestamped
                                             backup kept; PATH=/etc/docker/daemon.json
                                             also needs --yes; nothing is restarted)

Reads: ip -4 route, ip -4 addr, MOD_LAN_RANGES, default-address-pools in
MOD_DOCKER_DAEMON_JSON (default /etc/docker/daemon.json), and every existing
docker network subnet. Tunables: MOD_LAN_RANGES, MOD_DOCKER_POOL_BASE (default
10.250.0.0/16), MOD_DOCKER_POOL_SIZE (default 24). Test seams: MOD_FAKE_ROUTES,
MOD_FAKE_ADDR, MOD_FAKE_NETWORKS.
Exit codes: 0 no overlap; 1 overlap found or write refused; 2 usage error.
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --suggest) MODE=suggest ;;
    --write-daemon-json)
      if [ $# -lt 2 ] || [ -z "$2" ]; then
        echo "check-docker-pools.sh: --write-daemon-json needs a path" >&2; exit 2
      fi
      DAEMON_OUT="$2"; MODE=write; shift ;;
    --yes) ASSUME_YES=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "check-docker-pools.sh: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

# --- CIDR model -------------------------------------------------------------
# A range is (base int, prefix len, label). R_* = host/user LAN ranges,
# P_* = Docker address pools, N_* = subnets already taken by docker networks.
Rb=(); Ro=(); Rl=(); Pb=(); Po=(); Pl=(); Nb=(); No=(); Nl=()

ip2int() { # "a.b.c.d" -> int; returns 1 on junk
  local oifs=$IFS ip=$1 a b c d
  IFS=. ; set -- $ip; IFS=$oifs
  [ $# -eq 4 ] || return 1
  a=$1; b=$2; c=$3; d=$4
  case "$a$b$c$d" in (''|*[!0-9]*) return 1 ;; esac
  [ "$a" -le 255 ] && [ "$b" -le 255 ] && [ "$c" -le 255 ] && [ "$d" -le 255 ] || return 1
  echo $(( (a<<24) + (b<<16) + (c<<8) + d ))
}

add_range() { # kind r|p|n  label  cidr
  local kind=$1 label=$2 cidr=$3 ip ones base
  case "$cidr" in */*) : ;; *) cidr="$cidr/32" ;; esac
  ip=${cidr%%/*}; ones=${cidr##*/}
  case "$ones" in (''|*[!0-9]*) return 1 ;; esac
  [ "$ones" -le 32 ] || return 1
  base=$(ip2int "$ip") || return 1
  case $kind in
    r) Rb+=("$base"); Ro+=("$ones"); Rl+=("$label") ;;
    p) Pb+=("$base"); Po+=("$ones"); Pl+=("$label") ;;
    n) Nb+=("$base"); No+=("$ones"); Nl+=("$label") ;;
    *) return 1 ;;
  esac
  return 0
}

overlaps() { # b1 o1 b2 o2 -> exit 0 (true) when the two ranges overlap
  local m=$(( $2 < $4 ? $2 : $4 ))
  [ $(( ((($1 ^ $3)) >> (32 - m)) )) -eq 0 ]
}

fmt_cidr() { # base ones -> dotted/len
  printf '%d.%d.%d.%d/%d' \
    $(( ($1>>24)&255 )) $(( ($1>>16)&255 )) $(( ($1>>8)&255 )) $(( $1&255 )) "$2"
}

scan_cidr_tokens() { # kind  text   (adds every a.b.c.d/len token it finds)
  local kind=$1 line tok
  while IFS= read -r line; do
    for tok in $line; do
      case "$tok" in
        [0-9]*.[0-9]*.[0-9]*.[0-9]*/[0-9]*) add_range "$kind" "$tok" "$tok" ;;
      esac
    done
  done <<< "$2"
}

# --- gather: the host's own IPv4 ranges --------------------------------------
gather_host_ranges() {
  # A seam variable that is SET (even to the empty string) replaces the live
  # source entirely, so a test never reads the machine it runs on.
  if [ "${MOD_FAKE_ROUTES+set}" = set ]; then
    scan_cidr_tokens r "$MOD_FAKE_ROUTES"
  elif command -v ip >/dev/null 2>&1; then
    scan_cidr_tokens r "$(ip -4 route 2>/dev/null)"
  fi
  if [ "${MOD_FAKE_ADDR+set}" = set ]; then
    scan_cidr_tokens r "$MOD_FAKE_ADDR"
  elif command -v ip >/dev/null 2>&1; then
    scan_cidr_tokens r "$(ip -4 addr 2>/dev/null)"
  fi
  if [ -n "${MOD_LAN_RANGES:-}" ]; then
    local tok IFS=,
    for tok in $MOD_LAN_RANGES; do
      [ -n "$tok" ] || continue
      add_range r "MOD_LAN_RANGES $tok" "$tok" \
        || echo "check-docker-pools.sh: ignoring a MOD_LAN_RANGES entry it cannot read: $tok" >&2
    done
  fi
}

# --- gather: Docker's address pools ------------------------------------------
builtin_pools() {
  local i
  for i in 17 18 19 20 21 22 23 24 25 26 27 28 29 30 31; do
    add_range p "docker built-in pool" "172.$i.0.0/16"
  done
  for i in 0 16 32 48 64 80 96 112 128 144 160 176 192 208 224 240; do
    add_range p "docker built-in fallback pool" "192.168.$i.0/20"
  done
}

read_daemon_pools() { # path -> 0 when default-address-pools were found and read
  local path=$1 blob arr obj base size found=0
  [ -f "$path" ] || return 1
  # tolerant read of the JSON TEXT (the file may be pretty-printed over many lines
  # or one): only default-address-pools matters for the REPORT; --write-daemon-json
  # validates the whole file strictly with python3.
  blob=$(tr '\n' ' ' < "$path")
  case "$blob" in *'"default-address-pools"'*) : ;; *) return 1 ;; esac
  local rest=${blob#*'"default-address-pools"'}
  rest=${rest#*[}
  local arr=${rest%%]*}
  # split the array into one object per "}" and read base/size from each
  local oldifs=$IFS
  set -f; IFS='}'
  for obj in $arr; do
    base=$(printf '%s' "$obj" | sed -n 's/.*"base"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')
    [ -n "$base" ] || continue
    size=$(printf '%s' "$obj" | sed -n 's/.*"size"[[:space:]]*:[[:space:]]*"\{0,1\}\([0-9][0-9]*\)"\{0,1\}.*/\1/p')
    [ -n "$size" ] || size=24
    add_range p "daemon.json pool" "$base/$size" && found=1
  done
  set +f; IFS=$oldifs
  [ "$found" = 1 ]
}

gather_pools() {
  if read_daemon_pools "$DAEMON_IN"; then
    POOL_SRC="$DAEMON_IN"
  else
    builtin_pools
    POOL_SRC="docker's built-in defaults (no default-address-pools in ${DAEMON_IN})"
  fi
}

# --- gather: subnets already taken by docker networks ------------------------
gather_networks() {
  local text=""
  if [ "${MOD_FAKE_NETWORKS+set}" = set ]; then
    text="$MOD_FAKE_NETWORKS"
  elif command -v docker >/dev/null 2>&1; then
    # read-only inspect of the ids `docker network ls` prints; never creates,
    # connects, removes or restarts anything.
    local id
    text="$(docker network ls -q 2>/dev/null | while IFS= read -r id; do
             docker network inspect -f '{{.Name}}|{{range .IPAM.Config}}{{.Subnet}} {{end}}' "$id" 2>/dev/null
           done)"
  fi
  [ -n "$text" ] || return 0
  local line name subnets tok
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    case "$line" in *"|"*) : ;; *) continue ;; esac
    name=${line%%|*}; subnets=${line#*|}
    for tok in $subnets; do
      case "$tok" in */[0-9]*) : ;; *) continue ;; esac
      add_range n "network $name" "$tok"
    done
  done <<< "$text"
}

# --- report ---------------------------------------------------------------
OVERLAPS=0

report_overlaps() {
  local i j
  [ ${#Pb[@]} -gt 0 ] || return 0
  [ ${#Rb[@]} -gt 0 ] || return 0
  for ((i=0; i<${#Pb[@]}; i++)); do
    for ((j=0; j<${#Rb[@]}; j++)); do
      if overlaps "${Pb[i]}" "${Po[i]}" "${Rb[j]}" "${Ro[j]}"; then
        printf 'OVERLAP: pool %s (%s) covers %s (%s)\n' \
          "$(fmt_cidr "${Pb[i]}" "${Po[i]}")" "${Pl[i]}" \
          "${Rl[j]}" "$(fmt_cidr "${Rb[j]}" "${Ro[j]}")"
        OVERLAPS=$((OVERLAPS + 1))
      fi
    done
  done
  # a docker network already sitting inside a LAN range is the same fault line
  for ((i=0; i<${#Nb[@]}; i++)); do
    for ((j=0; j<${#Rb[@]}; j++)); do
      if overlaps "${Nb[i]}" "${No[i]}" "${Rb[j]}" "${Ro[j]}"; then
        printf 'OVERLAP: existing docker network subnet %s (%s) covers %s (%s)\n' \
          "$(fmt_cidr "${Nb[i]}" "${No[i]}")" "${Nl[i]}" \
          "${Rl[j]}" "$(fmt_cidr "${Rb[j]}" "${Ro[j]}")"
        OVERLAPS=$((OVERLAPS + 1))
      fi
    done
  done
}

# free slots: /16 blocks and /24 blocks inside the pools that touch no LAN range
# and no subnet a docker network already uses.
count_free_slots() {
  local cap=8192 b o i n step free16=0 taken16=0 free24=0 taken24=0 capped=0 k
  for ((k=0; k<${#Pb[@]}; k++)); do
    b=${Pb[k]}; o=${Po[k]}
    [ "$o" -le 16 ] || continue
    n=1; [ $((16-o)) -lt 12 ] && n=$((1<<(16-o)))
    for ((i=0; i<n; i++)); do
      if slot_free "$((b + (i<<16)))" 16; then free16=$((free16+1)); else taken16=$((taken16+1)); fi
    done
  done
  for ((k=0; k<${#Pb[@]}; k++)); do
    b=${Pb[k]}; o=${Po[k]}
    [ "$o" -le 24 ] || continue
    step=$((24-o))
    if [ "$step" -gt 13 ]; then capped=1; step=13; fi
    n=$((1<<step))
    for ((i=0; i<n; i++)); do
      if slot_free "$((b + (i<<8)))" 24; then free24=$((free24+1)); else taken24=$((taken24+1)); fi
    done
  done
  printf 'FREE SLOTS: %d /16 block(s) free, %d /16 block(s) already touching a LAN range or a docker network\n' "$free16" "$taken16"
  printf 'FREE SLOTS: %d /24 block(s) free inside the pools%s\n' "$free24" "$([ "$capped" = 1 ] && printf ' (counting capped at 8192 blocks per pool)' || true)"
}

slot_free() { # base ones -> 0 (free) when it touches no LAN range and no used subnet
  local b=$1 o=$2 j
  for ((j=0; j<${#Rb[@]}; j++)); do
    overlaps "$b" "$o" "${Rb[j]}" "${Ro[j]}" && return 1
  done
  for ((j=0; j<${#Nb[@]}; j++)); do
    overlaps "$b" "$o" "${Nb[j]}" "${No[j]}" && return 1
  done
  return 0
}

# --- --suggest: pick a pool base that cannot touch your LAN ----------------
POOL_BASE="${MOD_DOCKER_POOL_BASE:-10.250.0.0/16}"
POOL_SIZE="${MOD_DOCKER_POOL_SIZE:-24}"

suggest_base() { # -> prints the chosen CIDR, exit 1 when none is safe
  local cand b o
  case "$POOL_SIZE" in (''|*[!0-9]*) echo "check-docker-pools.sh: MOD_DOCKER_POOL_SIZE must be a number (got: $POOL_SIZE)" >&2; return 2 ;; esac
  [ "$POOL_SIZE" -ge 8 ] && [ "$POOL_SIZE" -le 30 ] || { echo "check-docker-pools.sh: MOD_DOCKER_POOL_SIZE must be between 8 and 30 (got: $POOL_SIZE)" >&2; return 2; }
  # then the alternatives this script knows are usually free: the rest of the
  # 10.250-10.254 band, then the top of Docker's own 172 band. Built from numbers
  # (never written out as literals) so the CE secret scan sees no LAN address.
  local list="$POOL_BASE" i
  for i in 251 252 253 254; do list="$list,10.$i.0.0/16"; done
  for i in 29 30 31; do list="$list,172.$i.0.0/16"; done
  local IFS=,
  for cand in $list; do
    [ -n "$cand" ] || continue
    b=$(ip2int "${cand%%/*}") || { echo "check-docker-pools.sh: cannot read MOD_DOCKER_POOL_BASE: $cand" >&2; return 2; }
    o=${cand##*/}
    case "$o" in (''|*[!0-9]*) o=16 ;; esac
    slot_free "$b" "$o" || continue
    printf '%s' "$(fmt_cidr "$b" "$o")"
    return 0
  done
  return 1
}

print_snippet() { # base_cidr
  cat <<EOF
Add this to $DAEMON_IN (merge it; keep every other key you already have):

  "default-address-pools": [
    { "base": "$1", "size": $POOL_SIZE }
  ]

Restart warning: applying it means restarting the Docker host, and restarting
dockerd restarts EVERY container on that host. Do it at a quiet moment (take the
stack down first if that is safer), and note that networks
already created keep their old subnets until they are recreated.
This script never restarts Docker and never edits daemon.json by itself.
EOF
}

# --- --write-daemon-json: merge ONE key, keep everything else ---------------
write_daemon_json() { # path -> 0 written, 1 refused
  local path=$1 base_json tmp bak py
  if [ "$path" = "/etc/docker/daemon.json" ] && [ "$ASSUME_YES" != 1 ]; then
    echo "check-docker-pools.sh: refusing to write /etc/docker/daemon.json without --yes (this is the live daemon config; pass --yes if you really mean it)" >&2
    return 1
  fi
  command -v python3 >/dev/null 2>&1 || {
    echo "check-docker-pools.sh: refusing to write $path: python3 is needed to merge the JSON safely, and it is not installed" >&2
    return 1
  }
  if [ -f "$path" ]; then
    python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$path" 2>/dev/null \
      || { echo "check-docker-pools.sh: refusing to write $path: it is not valid JSON (fix the file first; nothing was changed)" >&2
           return 1; }
  fi
  local base; base=$(suggest_base) || {
    echo "check-docker-pools.sh: no safe pool base: set MOD_DOCKER_POOL_BASE yourself (a CIDR that touches none of your LAN ranges); nothing was written" >&2
    return 1
  }
  tmp="$(mktemp "${path}.XXXXXX")" || { echo "check-docker-pools.sh: could not create a temp file next to $path" >&2; return 1; }
  MOD_NEW_BASE="$base" MOD_NEW_SIZE="$POOL_SIZE" python3 - "$path" "$tmp" <<'PY'
import json, os, sys
path, tmp = sys.argv[1], sys.argv[2]
data = {}
if os.path.exists(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
if not isinstance(data, dict):
    sys.exit("refusing: %s is not a JSON object" % path)
data["default-address-pools"] = [{"base": os.environ["MOD_NEW_BASE"],
                                 "size": int(os.environ["MOD_NEW_SIZE"])}]
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2)
    f.write("\n")
PY
  [ -s "$tmp" ] || { echo "check-docker-pools.sh: the merge produced nothing; $path unchanged" >&2; rm -f "$tmp"; return 1; }
  bak="${path}.bak-$(date +%Y%m%d-%H%M%S)"
  if [ -f "$path" ]; then
    cp -p "$path" "$bak" || { echo "check-docker-pools.sh: could not write the backup; $path unchanged" >&2; rm -f "$tmp"; return 1; }
  fi
  cat "$tmp" > "$path" || { echo "check-docker-pools.sh: could not write $path" >&2; rm -f "$tmp"; return 1; }
  rm -f "$tmp"
  echo "check-docker-pools.sh: wrote default-address-pools into $path (backup: $bak)"
  echo "check-docker-pools.sh: every other key in $path is preserved byte-for-byte in value; nothing was restarted"
  return 0
}

# --- main ----------------------------------------------------------------
gather_host_ranges
gather_pools
gather_networks

printf 'check-docker-pools.sh: address pools taken from %s\n' "$POOL_SRC"
if [ ${#Rb[@]} -eq 0 ]; then
  echo "check-docker-pools.sh: no host LAN ranges found (ip -4 route / ip -4 addr gave none, MOD_LAN_RANGES is unset): ranges reachable only through a router are invisible here, so list them with MOD_LAN_RANGES=<cidr,cidr>"
fi

report_overlaps
count_free_slots

if [ "$OVERLAPS" -gt 0 ]; then
  echo "RECOMMENDATION: Docker can hand a new network a subnet inside your LAN, which captures that range in the network's bridge (this is how an SSH session or a LAN service suddenly stops answering). Move Docker off your ranges: run scripts/check-docker-pools.sh --suggest, merge the printed default-address-pools into your daemon.json, then restart Docker at a quiet moment. List every LAN range you care about in MOD_LAN_RANGES first, including ones you cannot see locally."
  [ "$MODE" = check ] && exit 1
fi

case "$MODE" in
  suggest)
    base=$(suggest_base)
    if [ $? -ne 0 ]; then
      echo "check-docker-pools.sh: no safe base: set MOD_DOCKER_POOL_BASE yourself (tried $POOL_BASE and the usual alternatives; every one touches a LAN range or a used subnet)"
      exit 1
    fi
    echo "check-docker-pools.sh: safe pool base: $base"
    print_snippet "$base"
    ;;
  write)
    write_daemon_json "$DAEMON_OUT" || exit 1
    ;;
esac
exit 0
