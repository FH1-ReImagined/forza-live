#!/bin/sh
# The download host's visitor address (compose.yaml, hub-downloads; README.md, "Running it"): run
# by the nginx image's entrypoint before nginx starts. With FORZA_HUB_DOWNLOADS_PROXY set to the
# TLS proxy's address or network (several: spaces or commas between them), nginx takes the
# visitor's address from FORZA_HUB_DOWNLOADS_REAL_IP_HEADER (default X-Forwarded-For) on
# connections from there only, so the per-visitor limits count visitors, not the proxy. Unset,
# nothing is written: every connection counts as the address it comes from, and the header is
# never read. A value that is not an address, a network or a header name stops the container.
set -euf
OUT="${FORZA_REAL_IP_DIR:-/etc/nginx/real-ip}/real-ip.conf"
PROXIES="$(printf '%s' "${FORZA_HUB_DOWNLOADS_PROXY:-}" | tr ',' ' ')"
HEADER="${FORZA_HUB_DOWNLOADS_REAL_IP_HEADER:-X-Forwarded-For}"
ADDRESS='^([0-9]{1,3}(\.[0-9]{1,3}){3}|[0-9A-Fa-f:]*:[0-9A-Fa-f:.]*)(/[0-9]{1,3})?$'

rm -f "$OUT"
[ -n "$(printf '%s' "$PROXIES" | tr -d ' \t\n')" ] || exit 0
case "$HEADER" in
    "" | *[!A-Za-z0-9-]*) bad_header=1 ;;
    *) bad_header=0 ;;
esac
if [ "$bad_header" = 1 ] || [ "${#HEADER}" -gt 64 ]; then
    echo "$0: FORZA_HUB_DOWNLOADS_REAL_IP_HEADER is not a header name" >&2
    exit 1
fi
for p in $PROXIES; do
    case "$p" in
        *[!0-9A-Fa-f:./]*) bad=1 ;;
        *) if printf '%s' "$p" | grep -Eq "$ADDRESS"; then bad=0; else bad=1; fi ;;
    esac
    if [ "$bad" = 1 ]; then
        echo "$0: FORZA_HUB_DOWNLOADS_PROXY: \"$p\" is not an address or a network" >&2
        exit 1
    fi
done
{
    for p in $PROXIES; do
        echo "set_real_ip_from $p;"
    done
    echo "real_ip_header $HEADER;"
    echo "real_ip_recursive on;"
} > "$OUT.part"
mv "$OUT.part" "$OUT"
echo "$0: visitor addresses from $HEADER, on connections from: $PROXIES"
