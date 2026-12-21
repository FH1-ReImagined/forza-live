#!/usr/bin/env bash
# The download host (compose.yaml, hub-downloads) run as compose runs it (read-only root, no
# capabilities, its config and downloads-real-ip.sh mounted), on a large test file, to check
# whose connections its per-visitor limit (4) counts:
#   - with no trusted proxy (today's default) and with one that is not the caller: the caller's
#     own address, whatever X-Forwarded-For it sends (a fifth connection is refused for anyone);
#   - with the caller trusted as the proxy: each visitor named in X-Forwarded-For (a fifth
#     connection of one visitor is refused, another visitor is served);
#   - a FORZA_HUB_DOWNLOADS_PROXY that is not an address stops the container.
#   hub/test_downloads.sh        (docker, or podman when there is no docker)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ENGINE="${ENGINE:-$(command -v docker || command -v podman)}"
IMAGE="${IMAGE:-$(sed -n 's/^ *image: *\(nginxinc\/nginx-unprivileged[^ ]*\).*/\1/p' "$HERE/compose.yaml" | head -1)}"
WORK="$(mktemp -d)"
NAME="forza-hub-downloads-test-$$"
SHA=0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
cleanup() {
    "$ENGINE" rm -f "$NAME" >/dev/null 2>&1 || true
    rm -rf "$WORK"
}
trap cleanup EXIT
mkdir -p "$WORK/public/$SHA"
truncate -s 1G "$WORK/public/$SHA/Big-pack.zip"   # sparse: big enough that a client that reads nothing holds its connection
chmod -R a+rX "$WORK"
Z=""
if [ "$(basename "$ENGINE")" = podman ]; then Z=",Z"; fi
PORT="$(python3 -I -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"

# The download host as compose.yaml runs it.
OPTS=(--rm --read-only --cap-drop ALL --security-opt no-new-privileges --pids-limit 64
      --tmpfs /tmp:size=16m --tmpfs /etc/nginx/real-ip:size=64k,mode=1777
      -v "$WORK/public:/srv/hub:ro$Z"
      -v "$HERE/downloads.nginx.conf:/etc/nginx/conf.d/default.conf:ro$Z"
      -v "$HERE/downloads.http.conf:/etc/nginx/conf.d/00-limits.conf:ro$Z"
      -v "$HERE/downloads-real-ip.sh:/docker-entrypoint.d/15-forza-real-ip.sh:ro$Z")

check() {  # check <what to expect: proxy|caller> [docker options...]
    local expect="$1"
    shift
    "$ENGINE" run "${OPTS[@]}" -d --name "$NAME" -p "127.0.0.1:$PORT:8080" "$@" "$IMAGE" >/dev/null
    python3 -I - "$PORT" "$SHA" "$expect" <<'PY'
import socket, sys, time
port, sha, expect = int(sys.argv[1]), sys.argv[2], sys.argv[3]
request = "%%s /%s/Big-pack.zip HTTP/1.1\r\nHost: downloads.test\r\nX-Forwarded-For: %%s\r\nConnection: close\r\n\r\n" % sha

def connect(visitor, method="GET"):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.settimeout(10)
    s.connect(("127.0.0.1", port))
    s.sendall((request % (method, visitor)).encode())
    return s

def status(visitor):  # HEAD: answered at once, so it holds no connection afterwards
    s = connect(visitor, "HEAD")
    try:
        line = s.recv(64).split(b"\r\n", 1)[0]
        return int(line.split()[1])
    finally:
        s.close()

for _ in range(150):  # the container starting
    try:
        status("198.51.100.99")
        break
    except (OSError, ValueError, IndexError):
        time.sleep(0.2)
else:
    sys.exit("the download host did not answer")
held = [connect("203.0.113.1") for _ in range(4)]   # four downloads that read nothing
for s in held:
    assert s.recv(12).startswith(b"HTTP/1.1 200"), "a held download was not served"
time.sleep(0.5)
same, other = status("203.0.113.1"), status("203.0.113.2")
for s in held:
    s.close()
want = (503, 200) if expect == "proxy" else (503, 503)
print("fifth connection of the same visitor: %d, of another visitor: %d (want %d, %d)" % (same, other, *want))
if (same, other) != want:
    sys.exit("the limit does not count what it should (%s)" % expect)
PY
    "$ENGINE" rm -f "$NAME" >/dev/null
}

echo "-- no trusted proxy (the default): the caller's own address, the header is not read"
check caller
echo "-- a trusted proxy that is not the caller: the header is not read"
check caller -e FORZA_HUB_DOWNLOADS_PROXY=192.0.2.1
echo "-- the caller trusted as the proxy: each visitor in X-Forwarded-For"
check proxy -e "FORZA_HUB_DOWNLOADS_PROXY=0.0.0.0/0, ::/0"
echo "-- a value that is not an address stops the container"
set +e
timeout 120 "$ENGINE" run "${OPTS[@]}" -e "FORZA_HUB_DOWNLOADS_PROXY=192.0.2.1; deny all" "$IMAGE" >"$WORK/bad.log" 2>&1
code=$?
set -e
if [ "$code" = 0 ] || [ "$code" = 124 ] || ! grep -q "is not an address or a network" "$WORK/bad.log"; then
    cat "$WORK/bad.log"
    echo "a bad FORZA_HUB_DOWNLOADS_PROXY did not stop the container (exit $code)" >&2
    exit 1
fi
echo "download host test passed"
