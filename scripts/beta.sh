#!/usr/bin/env bash
# Free public beta from this machine: production web + API + worker behind a Cloudflare quick tunnel.
#
#   scripts/beta.sh start    # prints the public https://….trycloudflare.com link
#   scripts/beta.sh restart  # rebuild + reload code and .env, same link
#   scripts/beta.sh status
#   scripts/beta.sh stop     # takes the public link down (local Postgres/Redis keep running)
#
# Needs: docker compose (db + redis), uv, npm, cloudflared. No account or card: quick tunnels are free and
# anonymous, but the link changes on every start and only works while this machine is awake.
set -euo pipefail
cd "$(dirname "$0")/.."

RUN=data/beta
mkdir -p "$RUN"
export DATABASE_URL="${DATABASE_URL:-postgresql+psycopg://amc:amc@127.0.0.1:5434/amc}"
export REDIS_URL="${REDIS_URL:-redis://127.0.0.1:6379/0}"
ROOT="$PWD"  # every process is started and stopped by this project's full path, never touching other projects
API_PORT=8020
WEB_PORT=3010

stop_web() {
  # Next renames its process ("next-server"), so a name pattern can miss it: also stop whatever listens on the
  # web port, but only if that process runs from this project's web folder.
  pkill -f "$ROOT/web/node_modules/.bin/next dev -p $WEB_PORT" 2>/dev/null || true
  pkill -f "$ROOT/web/.next/standalone/server.js" 2>/dev/null || true
  for pid in $(lsof -tiTCP:"$WEB_PORT" -sTCP:LISTEN 2>/dev/null); do
    case "$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p')" in
      "$ROOT/web"*) kill "$pid" 2>/dev/null || true ;;
      *) echo "Port $WEB_PORT is used by another program (pid $pid); not touching it." >&2; exit 1 ;;
    esac
  done
  for _ in $(seq 1 10); do lsof -tiTCP:"$WEB_PORT" -sTCP:LISTEN >/dev/null 2>&1 || return 0; sleep 1; done
  echo "The web port $WEB_PORT is still busy." >&2
  exit 1
}

web_running() {
  local pid
  pid=$(lsof -tiTCP:"$WEB_PORT" -sTCP:LISTEN 2>/dev/null | head -1)
  [ -n "$pid" ] && case "$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p')" in "$ROOT/web"*) return 0 ;; esac
  return 1
}

stop_all() {
  pkill -f "cloudflared tunnel --no-autoupdate --url http://127.0.0.1:$WEB_PORT" 2>/dev/null || true
  pkill -f "uvicorn amc.api:app --port $API_PORT" 2>/dev/null || true
  pkill -f "$ROOT/.venv/bin/amc-worker" 2>/dev/null || true
  stop_web
  sleep 1
}

wait_for() {  # url, seconds
  for _ in $(seq 1 "$2"); do curl -sf -o /dev/null "$1" && return 0; sleep 1; done
  echo "Timed out waiting for $1" >&2
  return 1
}

build_web() {
  echo "· building the web app (production)…"
  (cd web && npm run build >/dev/null 2>&1) || { echo "web build failed: run 'cd web && npm run build'" >&2; exit 1; }
  rm -rf web/.next/standalone/.next/static web/.next/standalone/public
  cp -R web/.next/static web/.next/standalone/.next/static
  if [ -d web/public ]; then cp -R web/public web/.next/standalone/public; fi
}

start_app() {  # url: (re)start API, worker and web; the tunnel is left alone
  pkill -f "uvicorn amc.api:app --port $API_PORT" 2>/dev/null || true
  pkill -f "$ROOT/.venv/bin/amc-worker" 2>/dev/null || true
  stop_web
  sleep 1
  # PUBLIC_URL: links in bot comments and the GitHub login callback. TRUSTED_PROXIES=1: Cloudflare appends the
  # visitor's real IP as the last X-Forwarded-For entry (measured), so rate limits use it and fakes are ignored.
  export PUBLIC_URL="$1" TRUSTED_PROXIES=1
  echo "· starting API and worker…"
  nohup uv run uvicorn amc.api:app --port "$API_PORT" >"$RUN/api.log" 2>&1 &
  nohup "$ROOT/.venv/bin/amc-worker" >"$RUN/worker.log" 2>&1 &
  wait_for "http://127.0.0.1:$API_PORT/api/readyz" 90
  # server.js changes into its own folder (process.chdir), so its working directory is under $ROOT/web
  HOSTNAME=127.0.0.1 PORT=$WEB_PORT nohup node "$ROOT/web/.next/standalone/server.js" >"$RUN/web.log" 2>&1 &
  wait_for "http://127.0.0.1:$WEB_PORT/" 30
  web_running || { echo "The web server didn't start; see $RUN/web.log" >&2; exit 1; }
}

case "${1:-}" in
start)
  stop_all
  docker compose up -d db redis >/dev/null
  build_web

  echo "· opening the tunnel…"
  : >"$RUN/tunnel.log"
  nohup cloudflared tunnel --no-autoupdate --url "http://127.0.0.1:$WEB_PORT" >"$RUN/tunnel.log" 2>&1 &
  URL=""
  for _ in $(seq 1 60); do
    URL=$(grep -oE "https://[a-z0-9-]+\.trycloudflare\.com" "$RUN/tunnel.log" | head -1 || true)
    [ -n "$URL" ] && break
    sleep 1
  done
  [ -n "$URL" ] || { echo "cloudflared didn't return a link; see $RUN/tunnel.log" >&2; exit 1; }
  echo "$URL" >"$RUN/url"

  start_app "$URL"
  if grep -q "^GITHUB_APP_ID=." .env 2>/dev/null; then  # the PR bot exists: point its webhook at the new link
    uv run amc-bot-setup --update-webhook --webhook-url "$URL/api/github/webhook" || echo "  (couldn't update the bot's webhook)" >&2
  fi

  cat <<EOF

  ✅ Beta is live: $URL
     (a brand-new link can take up to a minute before it opens everywhere)

  PR bot webhook:      $URL/api/github/webhook
  GitHub login:        callback $URL/api/auth/github/callback  (only if you set up GitHub login)
  Logs:                $RUN/{api,worker,web,tunnel}.log
  Stop:                scripts/beta.sh stop
EOF
  ;;
restart)  # reload settings (e.g. after the bot setup wrote .env) and keep the same public link
  [ -f "$RUN/url" ] && pgrep -f "cloudflared tunnel --no-autoupdate --url http://127.0.0.1:$WEB_PORT" >/dev/null \
    || { echo "No tunnel running: use 'scripts/beta.sh start'." >&2; exit 1; }
  build_web
  start_app "$(cat "$RUN/url")"
  echo "Restarted. Same link: $(cat "$RUN/url")"
  ;;
stop)
  stop_all
  echo "Stopped. The public link no longer works."
  ;;
status)
  [ -f "$RUN/url" ] && echo "link:    $(cat "$RUN/url")"
  for p in "cloudflared tunnel --no-autoupdate --url http://127.0.0.1:$WEB_PORT" "uvicorn amc.api:app --port $API_PORT" "$ROOT/.venv/bin/amc-worker"; do
    if pgrep -f "$p" >/dev/null; then echo "running: $p"; else echo "STOPPED: $p"; fi
  done
  if web_running; then echo "running: web on port $WEB_PORT"; else echo "STOPPED: web on port $WEB_PORT"; fi
  curl -s "http://127.0.0.1:$API_PORT/api/readyz" && echo
  ;;
*)
  echo "usage: scripts/beta.sh start|restart|stop|status" >&2
  exit 2
  ;;
esac
