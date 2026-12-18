#!/usr/bin/env bash
# CI uses a private runner directory, a fresh random project and no delivery service.
set -euo pipefail
umask 077
[[ ${DIGEST:-} =~ ^sha256:[a-f0-9]{64}$ ]]
image="ghcr.io/wanchurk/wanchurk-studio@$DIGEST"
work=$(mktemp -d "${RUNNER_TEMP:?}/studio-smoke.XXXXXXXX")
cd "$work"
touch empty.env
compose() { docker compose --env-file empty.env -f compose.json "$@"; }
docker pull "$image"
for mode in studio.example.com local; do
  docker run --rm --log-driver=none --pull never --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true \
    "$image" python -I /app/selfhost/plan.py "$image" "$mode" > compose.json
  compose config -q
  if [[ $mode == studio.example.com ]]; then
    compose run --rm --no-deps -T app python manage.py check --deploy --fail-level WARNING
    compose run --rm --no-deps -T caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
    compose down -v
  fi
done
trap 'compose down -v' EXIT
compose up -d --no-build --wait --wait-timeout 200 app
compose exec -T app python manage.py migrate --check
challenge=$(compose exec -T app python manage.py selfhost_code --challenge </dev/null)
[[ $challenge =~ ^[0-9a-f]{64}$ ]]
status=$(curl -q --noproxy '*' --proto '=http' --max-filesize 64 --max-time 10 -fsS -H "X-Studio-Challenge: $challenge" \
    -o reply -w '%{http_code}' http://127.0.0.1:8765/setup/instance/)
[[ $status == 200 && $(wc -c < reply) -eq 64 ]]
compose exec -T app python manage.py selfhost_code --issue < reply >/dev/null
curl --noproxy '*' -fsS http://127.0.0.1:8765/health/ -o health.json
curl --noproxy '*' -fsS http://127.0.0.1:8765/setup/ -o setup.html
grep -q '"ok"' health.json
grep -q 'name="code"' setup.html
[[ -z $(compose ps -q worker) ]]
