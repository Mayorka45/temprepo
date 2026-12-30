#!/usr/bin/env bash
# reçu × BeeSpace: install (or update) on this server, in one command, from this folder:
#   bash install.sh             the API answers on this server only (BeeSpace on this server, or your HTTPS proxy)
#   bash install.sh --network   the API answers other machines too (then allow TCP 4100 from BeeSpace's IP only)
# Safe to run again: an existing .env (and so the data and the keys) is kept.
set -euo pipefail
cd "$(dirname "$0")"

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
die() { printf '\n\033[31m%s\033[0m\n' "$*" >&2; exit 1; }

command -v docker >/dev/null || die "Docker isn't installed. On Ubuntu/Debian:  curl -fsSL https://get.docker.com | sudo sh"
docker info >/dev/null 2>&1 || die "Docker isn't running, or this user can't use it: start Docker, or run  sudo bash install.sh"
docker compose version >/dev/null 2>&1 || die "The Docker Compose plugin is missing: install the package docker-compose-plugin"

say "1/4  Loading the images (1-2 minutes)"
docker load -i recu-beespace-images.tar

say "2/4  Settings (.env)"
secret() { head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n'; }
if [ -f .env ]; then
  echo "     .env already exists: kept"
else
  sed -e "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$(secret)|" \
      -e "s|^MUNISYS_SIGNING_MASTER=.*|MUNISYS_SIGNING_MASTER=$(secret)|" .env.example > .env
  chmod 600 .env
  echo "     .env created with 2 new random secrets. Keep a copy of it with your backups."
fi
if [ "${1:-}" = "--network" ]; then
  if grep -q '^API_BIND=' .env; then sed -i "s|^API_BIND=.*|API_BIND=0.0.0.0|" .env; else echo "API_BIND=0.0.0.0" >> .env; fi
  echo "     API_BIND=0.0.0.0: reachable from the network"
fi

say "3/4  Starting (the first start takes about a minute)"
docker compose up -d --wait

say "4/4  Checking"
health=$(docker compose exec -T api node -e "fetch('http://127.0.0.1:4100/beespace/v1/health').then(r=>r.text()).then(t=>console.log(t))")
echo "     $health"
case "$health" in *'"ok":true'*) ;; *) die "Not healthy yet: see  docker compose logs api ocr";; esac

port=$(grep -E '^API_PORT=' .env | cut -d= -f2); port=${port:-4100}
bind=$(grep -E '^API_BIND=' .env | cut -d= -f2); bind=${bind:-127.0.0.1}
host=$bind; [ "$bind" = "0.0.0.0" ] && host="<this server IP>"
say "Installed. The API: http://${host}:${port}/beespace/v1"
cat <<EOF

Last step: BeeSpace's key (printed once: send the key and the secret to BeeSpace's developer, securely):

  docker compose exec api node keys.mjs create "BeeSpace production"

EOF
