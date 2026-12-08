#!/usr/bin/env bash
# Control script for the weather hub. Works on Raspberry Pi OS and macOS.
# On the Pi, run it with sudo:  sudo ./run.sh live
#
#   ./run.sh init        create the .env settings file (first time only)
#   ./run.sh live        start everything for real data from the ESP32
#   ./run.sh test        start everything with a simulated node (no hardware needed)
#   ./run.sh node-login  show the settings to put in the ESP32 firmware
#   ./run.sh restart     apply changes made in .env (e.g. a new site)
#   ./run.sh status      show what is running and the dashboard address
#   ./run.sh logs        follow the hub's log (Ctrl+C to exit)
#   ./run.sh broker-logs follow the MQTT broker's log (see the ESP32 connect)
#   ./run.sh backup      export all data to CSV files in backups/
#   ./run.sh stop        stop everything (data is kept)

set -euo pipefail
cd "$(dirname "$0")"

MOSQUITTO_IMAGE="eclipse-mosquitto:2.0.20"
TEST_DASH="/d/weather-live?var-bucket=weather_test"

need_env() {
  if [[ ! -f .env ]]; then
    echo "No .env file yet. Run: ./run.sh init"
    exit 1
  fi
}

env_val() {
  grep -E "^$1=" .env | tail -1 | cut -d= -f2-
}

# Adds broker passwords to an older .env that does not have them yet
ensure_env() {
  if [[ -z "$(env_val MQTT_HUB_PASS)" ]]; then
    printf "\n# MQTT broker on the Pi (added automatically)\nMQTT_HUB_PASS=%s\n" "$(openssl rand -hex 24)" >> .env
  fi
  if [[ -z "$(env_val MQTT_NODE_PASS)" ]]; then
    printf "MQTT_NODE_PASS=%s\n" "$(openssl rand -hex 8)" >> .env
  fi
  chmod 600 .env
}

# Writes the broker's password file from the passwords in .env
write_broker_logins() {
  local hub node
  hub="$(env_val MQTT_HUB_PASS)"
  node="$(env_val MQTT_NODE_PASS)"
  docker run --rm -v "$PWD/mosquitto:/m" -e HUBP="$hub" -e NODEP="$node" "$MOSQUITTO_IMAGE" \
    sh -c 'rm -f /m/passwd && mosquitto_passwd -b -c /m/passwd hub "$HUBP" && mosquitto_passwd -b /m/passwd node1 "$NODEP" && chmod 644 /m/passwd' \
    >/dev/null 2>&1
  chmod -R a+rX mosquitto grafana 2>/dev/null || true
}

local_ip() {
  if command -v ipconfig >/dev/null 2>&1; then
    ipconfig getifaddr en0 2>/dev/null || echo "localhost"
  else
    hostname -I 2>/dev/null | awk '{print $1}'
  fi
}

current_mode() {
  if docker compose --profile test ps --services --status running 2>/dev/null | grep -q simulator; then
    echo test
  else
    echo live
  fi
}

case "${1:-}" in
  init)
    if [[ -f .env ]]; then
      echo ".env already exists. Delete it first if you really want a new one."
      exit 1
    fi
    while IFS= read -r line || [[ -n "$line" ]]; do
      while [[ "$line" == *"__RANDOM_SHORT__"* ]]; do
        line="${line/__RANDOM_SHORT__/$(openssl rand -hex 8)}"
      done
      while [[ "$line" == *"__RANDOM__"* ]]; do
        line="${line/__RANDOM__/$(openssl rand -hex 24)}"
      done
      printf '%s\n' "$line"
    done < .env.example > .env
    chmod 600 .env
    echo "Created .env with random passwords."
    echo "Next: ./run.sh live   (or ./run.sh test for a simulated node)"
    ;;

  live)
    need_env
    ensure_env
    write_broker_logins
    docker compose --profile test down --remove-orphans >/dev/null 2>&1 || true
    docker compose up -d --build
    echo
    echo "Live mode running. Waiting for the ESP32 on port 1883."
    echo "Dashboard: http://$(local_ip):3000   (anywhere via Tailscale: http://weatherhub:3000)"
    echo "ESP32 settings: ./run.sh node-login"
    ;;

  test)
    need_env
    ensure_env
    write_broker_logins
    docker compose --profile test down --remove-orphans >/dev/null 2>&1 || true
    INFLUX_BUCKET=weather_test SITE_NAME="TEST (simulated node)" \
      docker compose --profile test up -d --build
    echo
    echo "Test mode running. Simulated readings arrive every 10 seconds."
    echo "Dashboard: http://localhost:3000${TEST_DASH}"
    ;;

  node-login)
    need_env
    ensure_env
    echo "Settings for the ESP32 firmware:"
    echo "  MQTT broker:   weatherhub.local   (on this Wi-Fi the Pi is also $(local_ip))"
    echo "  Port:          1883"
    echo "  Username:      node1"
    echo "  Password:      $(env_val MQTT_NODE_PASS)"
    echo "  Topic:         weather/node1/data"
    ;;

  restart)
    need_env
    if [[ "$(current_mode)" == "test" ]]; then
      "$0" test
    else
      "$0" live
    fi
    ;;

  status)
    docker compose --profile test ps
    echo
    echo "Mode: $(current_mode)"
    echo "Dashboard: http://$(local_ip):3000"
    ;;

  logs)
    docker compose logs -f --tail 50 hub
    ;;

  broker-logs)
    docker compose logs -f --tail 50 mosquitto
    ;;

  backup)
    need_env
    mkdir -p backups
    docker compose exec hub python export_csv.py
    echo "CSV files are in the backups/ folder."
    ;;

  stop)
    docker compose --profile test down
    echo "Stopped. All stored data is kept."
    ;;

  *)
    sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
    ;;
esac
