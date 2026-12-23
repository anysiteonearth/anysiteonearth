#!/usr/bin/env bash
# Run the backend tests and a health check against a built Scale image.
set -euo pipefail

image=${1:?usage: verify_image.sh IMAGE}
root=$(cd "$(dirname "$0")/.." && pwd)

docker run --rm --user 0 --volume "$root/tests:/app/tests:ro" "$image" \
  sh -c 'pip install --quiet ".[test]" && python -m pytest -p no:cacheprovider'

container=$(docker run --detach --env SCALE_EMBEDDED_WORKER=false "$image")
trap 'docker rm --force "$container" >/dev/null' EXIT

for _ in $(seq 30); do
  if docker exec "$container" python -c \
    'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=2).read().decode())' \
    2>/dev/null; then
    exit 0
  fi
  sleep 1
done

docker logs "$container"
exit 1
