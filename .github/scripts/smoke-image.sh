#!/usr/bin/env bash
set -euo pipefail

engine=${CONTAINER_ENGINE:-docker}
image=${1:?pass the image to test}
volume=$("$engine" volume create "gateway-smoke-$$-$RANDOM")
cleanup() {
    if [[ -n ${container:-} ]]; then
        "$engine" logs "$container"
        "$engine" rm -f "$container" >/dev/null
    fi
    "$engine" volume rm "$volume" >/dev/null
}
trap cleanup EXIT
args=(--network none -v "$volume:/data" -e MCP_GATEWAY_CONFIG=/data/test.yaml "$image")
"$engine" run --rm "${args[@]}" /usr/bin/python3 -c '
import os, pathlib, secrets
assert os.getuid() == 10001 and not pathlib.Path("/bin/sh").exists()
pathlib.Path("/data/test.yaml").write_text(f"""
server:
  public_url: http://127.0.0.1:8000
auth:
  encryption_key: {secrets.token_hex(32)}
  users:
    - username: smoke
      password: {secrets.token_hex(32)}
storage:
  path: /data/gateway.db
""")
'
"$engine" run --rm "${args[@]}" mcp-gateway check
container=$("$engine" run -d "${args[@]}")
"$engine" exec "$container" /usr/bin/python3 -c '
import re, time, urllib.request
def get(path):
    return urllib.request.urlopen("http://127.0.0.1:8000" + path, timeout=3)
for _ in range(60):
    try:
        get("/healthz")
        break
    except OSError:
        time.sleep(0.5)
else:
    raise SystemExit("Gateway did not become healthy")
asset = re.search(r"/ui/assets/[^\"]+\.js", get("/ui/").read().decode())
assert asset and "javascript" in get(asset.group()).headers["Content-Type"]
'
"$engine" stop "$container" >/dev/null
"$engine" run --rm "${args[@]}" mcp-gateway migrate
