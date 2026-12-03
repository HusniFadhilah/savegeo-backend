#!/usr/bin/env bash
set -euo pipefail

# Restrict host-local Ollama and OpenCode ports to the SaveGeo containers that
# need them. Container IPs can change after recreation, so refresh these rules
# on deployment and after Docker starts at boot.
BACKEND_DIR="${SAVEGEO_BACKEND_DIR:-/home/ubuntu/savegeo/backend}"
COMPOSE_FILE="$BACKEND_DIR/docker-compose.prod.yml"
IPTABLES_CHAIN="SAVEGEO_AI_PROVIDER"
IP6TABLES_CHAIN="SAVEGEO_AI_PROVIDER6"
PORTS="11434,4096"
MODE="${1:-refresh}"

case "$MODE" in
  refresh|--deny-only) ;;
  *) echo "Usage: $0 [--deny-only]" >&2; exit 2 ;;
esac

command -v iptables >/dev/null 2>&1 || { echo "iptables is required" >&2; exit 1; }
command -v ip6tables >/dev/null 2>&1 || { echo "ip6tables is required" >&2; exit 1; }
command -v docker >/dev/null 2>&1 || { echo "Docker is required" >&2; exit 1; }
[[ -f "$COMPOSE_FILE" ]] || { echo "Compose file not found: $COMPOSE_FILE" >&2; exit 1; }

# Install a deny-first guard before discovering containers. If discovery fails
# during boot or a partial deployment, provider access stays closed except for
# local host checks instead of retaining stale container addresses.
iptables -w -N "$IPTABLES_CHAIN" 2>/dev/null || true
iptables -w -F "$IPTABLES_CHAIN"
iptables -w -A "$IPTABLES_CHAIN" -i lo -p tcp -m multiport --dports "$PORTS" -j ACCEPT
iptables -w -A "$IPTABLES_CHAIN" -p tcp -m multiport --dports "$PORTS" -j DROP
iptables -w -A "$IPTABLES_CHAIN" -j RETURN
while iptables -w -C INPUT -j "$IPTABLES_CHAIN" 2>/dev/null; do
  iptables -w -D INPUT -j "$IPTABLES_CHAIN"
done
iptables -w -I INPUT 1 -j "$IPTABLES_CHAIN"

# Refuse non-loopback access over IPv6; production container access uses the
# IPv4-only host.docker.internal mapping.
ip6tables -w -N "$IP6TABLES_CHAIN" 2>/dev/null || true
ip6tables -w -F "$IP6TABLES_CHAIN"
ip6tables -w -A "$IP6TABLES_CHAIN" -i lo -p tcp -m multiport --dports "$PORTS" -j ACCEPT
ip6tables -w -A "$IP6TABLES_CHAIN" -p tcp -m multiport --dports "$PORTS" -j DROP
ip6tables -w -A "$IP6TABLES_CHAIN" -j RETURN
while ip6tables -w -C INPUT -j "$IP6TABLES_CHAIN" 2>/dev/null; do
  ip6tables -w -D INPUT -j "$IP6TABLES_CHAIN"
done
ip6tables -w -I INPUT 1 -j "$IP6TABLES_CHAIN"

if [[ "$MODE" == "--deny-only" ]]; then
  echo "AI provider firewall deny rules active pending container refresh"
  exit 0
fi

container_ips=()
for service in api analysis-worker; do
  container_id=""
  for attempt in $(seq 1 30); do
    container_id="$(docker compose -f "$COMPOSE_FILE" ps -q "$service" 2>/dev/null || true)"
    if [[ -n "$container_id" ]] && [[ "$(docker inspect --format '{{.State.Running}}' "$container_id" 2>/dev/null || true)" == "true" ]]; then
      break
    fi
    container_id=""
    sleep 2
  done
  [[ -n "$container_id" ]] || { echo "SaveGeo service is not running: $service" >&2; exit 1; }

  read -r -a service_ips <<< "$(docker inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' "$container_id")"
  for ip in "${service_ips[@]}"; do
    [[ "$ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || continue
    container_ips+=("$ip")
  done
done

mapfile -t allowed_ips < <(printf '%s\n' "${container_ips[@]}" | sort -u)
(( ${#allowed_ips[@]} > 0 )) || { echo "No SaveGeo container addresses found" >&2; exit 1; }

# Put exact SaveGeo container addresses before the deny rule. The chain is
# already active at the front of INPUT, so other host firewall rules cannot
# widen access to these ports.
for ip in "${allowed_ips[@]}"; do
  iptables -w -I "$IPTABLES_CHAIN" 2 -s "$ip" -p tcp -m multiport --dports "$PORTS" -j ACCEPT
done

printf 'AI provider firewall active; allowed SaveGeo container IPv4 addresses: %s\n' "${allowed_ips[*]}"
