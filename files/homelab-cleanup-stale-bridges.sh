#!/usr/bin/env bash
# Managed by Homelab-Ansible
# Safely removes orphaned Docker bridge interfaces (br-<12hex>) and their stale
# NAT POSTROUTING MASQUERADE rules so they can never shadow active Docker
# bridge subnets (e.g. 172.18.0.0/16 on homelab-bridge).
#
# Usage:
#   homelab-cleanup-stale-bridges.sh [--daemon-stopped] [--dry-run]

set -euo pipefail

DAEMON_STOPPED=false
DRY_RUN=false

for arg in "$@"; do
  case "$arg" in
    --daemon-stopped)
      DAEMON_STOPPED=true
      ;;
    --dry-run)
      DRY_RUN=true
      ;;
    *)
      echo "Unknown argument: $arg" >&2
      exit 2
      ;;
  esac
done

# Safety guard: if --daemon-stopped was passed while dockerd is still running,
# downgrade to live-daemon mode so active network bridges are never touched.
if [[ "$DAEMON_STOPPED" == "true" && "${HOMELAB_ALLOW_STOPPED_MODE:-0}" != "1" ]]; then
  if pgrep -x dockerd >/dev/null 2>&1; then
    DAEMON_STOPPED=false
  fi
fi

declare -A ACTIVE_NETS=()
if [[ "$DAEMON_STOPPED" == "false" ]]; then
  if ! command -v docker >/dev/null 2>&1; then
    echo "NO_STALE_BRIDGES"
    exit 0
  fi
  if ! net_ids=$(docker network ls -q --no-trunc 2>/dev/null); then
    # Daemon unavailable while in live mode: fail safe without deleting bridges.
    echo "NO_STALE_BRIDGES"
    exit 0
  fi
  while IFS= read -r nid; do
    [[ -n "$nid" ]] && ACTIVE_NETS["${nid:0:12}"]=1
  done <<< "$net_ids"
fi

removed_any=false

# Enumerate Linux bridge interfaces whose name matches Docker's br-<12hex> format.
mapfile -t bridges < <(
  ip -o link show type bridge 2>/dev/null \
    | awk -F': ' '{print $2}' \
    | awk -F'@' '{print $1}' \
    | grep -E '^br-[0-9a-f]{12}$' || true
)

for br in "${bridges[@]}"; do
  [[ -z "$br" ]] && continue
  short_id="${br#br-}"

  # In live mode, skip any bridge owned by an active Docker network.
  if [[ "$DAEMON_STOPPED" == "false" && -n "${ACTIVE_NETS[$short_id]:-}" ]]; then
    continue
  fi

  # Safety check: never delete a bridge that still has enslaved ports (veths).
  if [[ -n "$(ip -o link show master "$br" 2>/dev/null || true)" ]]; then
    echo "SKIPPED_BRIDGE_IN_USE=$br"
    continue
  fi

  # Remove any stale NAT POSTROUTING MASQUERADE rule referencing this bridge.
  if command -v iptables >/dev/null 2>&1; then
    while IFS= read -r rule; do
      [[ -z "$rule" ]] && continue
      if [[ "$rule" == *"! -o ${br} "* && "$rule" == *"-j MASQUERADE"* ]]; then
        delete_args="${rule#-A }"
        if [[ "$DRY_RUN" == "true" ]]; then
          echo "WOULD_REMOVE_IPTABLES=$delete_args"
        else
          # shellcheck disable=SC2086
          iptables -t nat -D $delete_args 2>/dev/null || true
          echo "REMOVED_IPTABLES=$delete_args"
        fi
      fi
    done < <(iptables -t nat -S POSTROUTING 2>/dev/null || true)
  fi

  if [[ "$DRY_RUN" == "true" ]]; then
    echo "WOULD_REMOVE_BRIDGE=$br"
  else
    ip link delete "$br"
    echo "REMOVED_BRIDGE=$br"
  fi
  removed_any=true
done

if [[ "$removed_any" == "false" ]]; then
  echo "NO_STALE_BRIDGES"
fi
