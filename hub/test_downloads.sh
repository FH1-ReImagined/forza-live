#!/usr/bin/env bash
# The download host (compose.yaml, hub-downloads) run as compose runs it (read-only root, no
# capabilities, its config and downloads-real-ip.sh mounted), on a large test file, to check
# whose connections its per-visitor limit (4) counts:
#   - with no trusted proxy (the default) and with a trusted proxy that is not the caller: the
#     caller's own address, whatever X-Forwarded-For says (a fifth connection is refused for
#     anyone);
#   - with the caller's own address trusted as the proxy (as a deployment trusts its proxy):
#     the last address in X-Forwarded-For, the one a proxy writes (a fifth connection of one
#     visitor is refused, another visitor is served, and addresses before the last one change
#     nothing, also when the trusted networks hold the visitors' addresses, and on several lines
#     of the header the last line counts);
#   - the ceiling for the whole host (lowered to 6 in a copy of the config, and 200 in the real
#     one, as nginx -T shows it);
#   - FORZA_HUB_DOWNLOADS_PROXY values that are not an address or a network (a prefix of 0, an
#     octet over 255, a prefix over 32, IPv6 that is not a whole address, IPv4 written as IPv6)
#     are refused, and stop the container.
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
sed 's/limit_conn whole_host 200;/limit_conn whole_host 6;/' "$HERE/downloads.nginx.conf" > "$WORK/ceiling-6.conf"
grep -q "limit_conn whole_host 6;" "$WORK/ceiling-6.conf"
chmod -R a+rX "$WORK"
Z=""
if [ "$(basename "$ENGINE")" = podman ]; then Z=",Z"; fi
PORT="$(python3 -I -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"

# The download host as compose.yaml runs it; config <file> instead of downloads.nginx.conf.
options() {
    local conf="${1:-$HERE/downloads.nginx.conf}"
    OPTS=(--rm --read-only --cap-drop ALL --security-opt no-new-privileges --pids-limit 64
          --tmpfs /tmp:size=16m --tmpfs /etc/nginx/real-ip:size=64k,mode=1777
          -v "$WORK/public:/srv/hub:ro$Z"
          -v "$conf:/etc/nginx/conf.d/default.conf:ro$Z"
          -v "$HERE/downloads.http.conf:/etc/nginx/conf.d/00-limits.conf:ro$Z"
          -v "$HERE/downloads-real-ip.sh:/docker-entrypoint.d/15-forza-real-ip.sh:ro$Z")
}
options

client() {  # client <plan>: the requests of a plan (below) against the running download host
    python3 -I - "$PORT" "$SHA" "$1" <<'PY'
import socket, sys, time
port, sha, plan = int(sys.argv[1]), sys.argv[2], sys.argv[3]
request = "%%s /%s/Big-pack.zip HTTP/1.1\r\nHost: downloads.test\r\n%%sConnection: close\r\n\r\n" % sha

def connect(forwarded, method="GET"):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.settimeout(10)
    s.connect(("127.0.0.1", port))
    lines = "".join("X-Forwarded-For: %s\r\n" % part for part in forwarded.split("|"))  # | : another line
    s.sendall((request % (method, lines)).encode())
    return s

def status(forwarded):  # HEAD: answered at once, so it holds no connection afterwards
    s = connect(forwarded, "HEAD")
    try:
        return int(s.recv(64).split(b"\r\n", 1)[0].split()[1])
    finally:
        s.close()

def hold(forwarded, n):  # n downloads that read nothing: their connections stay open
    held = [connect(forwarded) for _ in range(n)]
    for s in held:
        assert s.recv(12).startswith(b"HTTP/1.1 200"), "a held download was not served"
    return held

for _ in range(150):  # the container starting
    try:
        status("198.51.100.99")
        break
    except (OSError, ValueError, IndexError):
        time.sleep(0.2)
else:
    sys.exit("the download host did not answer")
if plan == "probe":
    sys.exit(0)
A, B, C = "203.0.113.1", "203.0.113.2", "203.0.113.3"
held = hold(A, 4)
if plan == "ceiling":
    held += hold(B, 2)
time.sleep(0.5)
if plan == "ceiling":
    got = {"another visitor once the host has 6": status(C)}
    want = {"another visitor once the host has 6": 503}
else:
    got = {"the same visitor": status(A), "another visitor": status(B)}
    want = {"the same visitor": 503, "another visitor": 503 if plan == "caller" else 200}
    if plan == "proxy":
        # Addresses before the last one in the header (as a visitor may send them, the proxy
        # adding the visitor's own at the end) do not change whose connection it is.
        got["the same visitor, after other addresses"] = status("198.51.100.7, " + A)
        want["the same visitor, after other addresses"] = 503
        got["another visitor, after the first one's address"] = status(A + ", " + B)
        want["another visitor, after the first one's address"] = 200
        # The same with the addresses on two lines of the header: the last line counts.
        got["the same visitor, on a second line"] = status("198.51.100.7|" + A)
        want["the same visitor, on a second line"] = 503
        got["another visitor, on a second line"] = status(A + "|" + B)
        want["another visitor, on a second line"] = 200
for s in held:
    s.close()
for what in want:
    print("  fifth connection, %s: %d (want %d)" % (what, got[what], want[what]))
if got != want:
    sys.exit("the limits do not count what they should (%s)" % plan)
PY
}

start() {  # start [docker options...]
    "$ENGINE" run "${OPTS[@]}" -d --name "$NAME" -p "127.0.0.1:$PORT:8080" "$@" "$IMAGE" >/dev/null
}
stop() {
    "$ENGINE" rm -f "$NAME" >/dev/null
}

# The caller's address as the download host sees it (Docker's or Podman's port forwarding).
start
client probe
CALLER="$("$ENGINE" logs "$NAME" 2>/dev/null | sed -n 's/^\([0-9A-Fa-f.:]*\) - - .*"HEAD \/.*/\1/p' | tail -1)"
stop
[ -n "$CALLER" ] || { echo "the caller's address is not in the access log" >&2; exit 1; }

echo "-- no trusted proxy (the default): the caller's own address, the header is not read"
start
client caller
stop
echo "-- a trusted proxy that is not the caller: the header is not read"
start -e FORZA_HUB_DOWNLOADS_PROXY=192.0.2.1
client caller
stop
echo "-- the caller trusted as the proxy: the last address in X-Forwarded-For"
start -e "FORZA_HUB_DOWNLOADS_PROXY=$CALLER"
client proxy
stop
echo "-- the header's name given in lower case: read as X-Forwarded-For, every line of it"
start -e "FORZA_HUB_DOWNLOADS_PROXY=$CALLER" -e FORZA_HUB_DOWNLOADS_REAL_IP_HEADER=x-forwarded-for
client proxy
stop
echo "-- the caller and the visitors' network trusted: still only the last address counts"
start -e "FORZA_HUB_DOWNLOADS_PROXY=$CALLER 203.0.113.0/24"
client proxy
stop
echo "-- the ceiling for the whole host (6 in a copy of the config)"
options "$WORK/ceiling-6.conf"
start -e "FORZA_HUB_DOWNLOADS_PROXY=$CALLER"
client ceiling
stop
options
echo "-- the effective config"
"$ENGINE" run "${OPTS[@]}" -e "FORZA_HUB_DOWNLOADS_PROXY=$CALLER" "$IMAGE" nginx -T > "$WORK/effective.conf" 2>&1
for line in "limit_conn per_ip 4;" "limit_conn whole_host 200;" "real_ip_recursive off;" "real_ip_header X-Forwarded-For;"; do
    grep -qF "$line" "$WORK/effective.conf" || { cat "$WORK/effective.conf"; echo "not in the effective config: $line" >&2; exit 1; }
done
echo "  limit_conn per_ip 4, limit_conn whole_host 200, real_ip_recursive off"
"$ENGINE" run "${OPTS[@]}" -e "FORZA_HUB_DOWNLOADS_PROXY=$CALLER" -e FORZA_HUB_DOWNLOADS_REAL_IP_HEADER=x-forwarded-FOR \
    "$IMAGE" nginx -T 2>&1 | grep -qF "real_ip_header X-Forwarded-For;" \
    || { echo "x-forwarded-FOR is not written as X-Forwarded-For" >&2; exit 1; }
echo "  x-forwarded-FOR is written as X-Forwarded-For"

echo "-- values of FORZA_HUB_DOWNLOADS_PROXY"
"$ENGINE" run --rm --read-only --network none --entrypoint /bin/sh \
    -v "$HERE/downloads-real-ip.sh:/test/real-ip.sh:ro$Z" --tmpfs /tmp:size=1m "$IMAGE" -c '
bad=0
for v in "0.0.0.0/0" "::/0" "10.0.0.0/0" "999.1.1.1" "1.2.3.4/99" "1.2.3.4/33" ":" "dead:beef" "1::2::3" \
         "::ffff:10.0.0.1" "1.2.3.4; deny all" "localhost" "2001:db8::/129"; do
    if FORZA_REAL_IP_DIR=/tmp FORZA_HUB_DOWNLOADS_PROXY="$v" sh /test/real-ip.sh >/dev/null 2>&1; then
        echo "  accepted, should be refused: $v"; bad=1
    fi
done
for v in "10.0.0.0/8" "10.1.2.3" "fd00::/8" "2001:db8::1" "1:2:3:4:5:6:7:8/64" "10.0.0.1, 172.16.0.0/12"; do
    if ! FORZA_REAL_IP_DIR=/tmp FORZA_HUB_DOWNLOADS_PROXY="$v" sh /test/real-ip.sh >/dev/null 2>&1; then
        echo "  refused, should be accepted: $v"; bad=1
    fi
done
[ "$bad" = 0 ] && echo "  13 refused, 6 accepted"
exit "$bad"'

echo "-- a value that is not an address stops the container"
set +e
timeout 120 "$ENGINE" run "${OPTS[@]}" -e "FORZA_HUB_DOWNLOADS_PROXY=10.0.0.0/0" "$IMAGE" >"$WORK/bad.log" 2>&1
code=$?
set -e
if [ "$code" = 0 ] || [ "$code" = 124 ] || ! grep -q "has a prefix of 0" "$WORK/bad.log"; then
    cat "$WORK/bad.log"
    echo "a bad FORZA_HUB_DOWNLOADS_PROXY did not stop the container (exit $code)" >&2
    exit 1
fi
echo "download host test passed"
