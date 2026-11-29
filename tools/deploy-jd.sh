#!/usr/bin/env bash
set -euo pipefail

archive=${1:?Source archive required}
mode=${2:?Proxy mode required}
proxy=${3:--}
python_image=${4:--}
domain=practice.codeflux.top
target=/opt/practice-tool
project=practice-tool
edge_network=practice-edge

case "$mode" in caddy|existing|shared) ;; *) exit 2 ;; esac
if [ "$python_image" != - ] && [[ ! "$python_image" =~ ^[A-Za-z0-9][A-Za-z0-9._/:@-]*$ ]]; then
    echo 'Invalid Python image reference.' >&2
    exit 2
fi
docker compose version
docker info --format '{{.ServerVersion}}'

if [ -e "$target" ] && [ ! -f "$target/.practice-managed" ]; then
    echo "$target already exists. Review that installation before using this script." >&2
    exit 1
fi
if [ ! -f "$target/.practice-managed" ] && [ -n "$(docker ps -aq --filter "label=com.docker.compose.project=$project")" ]; then
    echo "The Docker Compose project $project already exists. Review it before deploying here." >&2
    exit 1
fi
if [ -f "$target/.practice-managed" ] && [ "$(cat "$target/.practice-managed")" != "$mode" ]; then
    echo "The existing deployment uses a different proxy mode." >&2
    exit 1
fi

if [ "$mode" = caddy ]; then
    command -v ss >/dev/null || { echo 'ss is required to check ports 80 and 443.' >&2; exit 1; }
    previous_proxy=$(docker ps -q --filter "label=com.docker.compose.project=$project" \
        --filter 'label=com.docker.compose.service=caddy')
    if [ -z "$previous_proxy" ] && [ -n "$(ss -H -ltn '( sport = :80 or sport = :443 )')" ]; then
        echo 'Ports 80 or 443 are already in use. Use the existing reverse proxy.' >&2
        exit 1
    fi
elif [ "$mode" = shared ]; then
    if [[ ! "$proxy" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] ||
            [ "$(docker inspect --type container --format '{{.State.Running}}' "$proxy")" != true ]; then
        echo 'The existing Caddy container must be running.' >&2
        exit 1
    fi
    if ! docker network inspect "$edge_network" >/dev/null 2>&1; then
        docker network create --label org.practice-tool.edge=true "$edge_network"
    fi
    if [ "$(docker network inspect --format '{{.Driver}} {{index .Labels "org.practice-tool.edge"}}' "$edge_network")" != 'bridge true' ]; then
        echo "Network $edge_network is not the dedicated PracticeTool bridge." >&2
        exit 1
    fi
fi

install -d -m 0750 "$target"
printf '%s\n' "$mode" > "$target/.practice-managed"
tar -xzf "$archive" -C "$target" --no-same-owner --no-same-permissions
cd "$target"

if [ ! -e .env ]; then
    umask 077
    token=$(od -An -N32 -tx1 /dev/urandom | tr -d '[:space:]')
    printf 'PRACTICE_SETUP_TOKEN=%s\nPRACTICE_BIND=127.0.0.1\nPRACTICE_PORT=18765\nPRACTICE_PUBLIC_ORIGIN=https://%s\nPRACTICE_DOMAIN=%s\n' \
        "$token" "$domain" "$domain" > .env
    if [ "$python_image" != - ]; then
        printf 'PRACTICE_PYTHON_IMAGE=%s\n' "$python_image" >> .env
    fi
fi
if [ "$python_image" != - ]; then
    export PRACTICE_PYTHON_IMAGE="$python_image"
fi

compose=(docker compose -p "$project" -f docker-compose.yml)
if [ "$mode" = caddy ]; then
    compose+=(-f docker-compose.public.yml)
elif [ "$mode" = shared ]; then
    compose+=(-f docker-compose.proxy.yml)
fi
"${compose[@]}" config --quiet
"${compose[@]}" up -d --build --wait --wait-timeout 180
"${compose[@]}" ps
port=$("${compose[@]}" port practice-tool 8765)
curl -fsS --max-time 5 "http://$port/healthz"
printf '\n'

if [ "$mode" = shared ]; then
    if [ "$(docker inspect --format '{{if index .NetworkSettings.Networks "practice-edge"}}connected{{end}}' "$proxy")" != connected ]; then
        docker network connect --gw-priority -1 "$edge_network" "$proxy"
    fi
    docker exec "$proxy" wget -qO- http://practice-tool:8765/healthz
    printf '\nRoute https://%s to http://practice-tool:8765 with the original Host header.\n' "$domain"
elif [ "$mode" = existing ]; then
    printf 'Route https://%s to http://%s with the original Host header.\n' "$domain" "$port"
elif curl -fsS --max-time 10 "https://$domain/healthz"; then
    printf '\nPublic HTTPS verified.\n'
else
    printf '\nPublic HTTPS is not ready. Check inbound TCP 80/443 and Caddy logs.\n' >&2
fi
printf 'For first-run setup at https://%s, retrieve PRACTICE_SETUP_TOKEN securely from %s/.env.\n' "$domain" "$target"
