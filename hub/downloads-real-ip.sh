#!/bin/sh
# The download host's visitor address (compose.yaml, hub-downloads; README.md, "Running it"): run
# by the nginx image's entrypoint before nginx starts. With FORZA_HUB_DOWNLOADS_PROXY set to the
# TLS proxy's address or network (several: spaces or commas between them), nginx takes the
# visitor's address from FORZA_HUB_DOWNLOADS_REAL_IP_HEADER (default X-Forwarded-For) on
# connections from there only, so the per-visitor limits count visitors, not the proxy. With one
# proxy in front, nginx takes the last address in the header (real_ip_recursive off): the one
# the proxy wrote, whatever came before it. Unset, nothing is written: every connection counts
# as the address it comes from, and the header is never read. A value that is not an address or
# a network (IPv4, or IPv6 in a full or shortened form, with a prefix of 1-32 or 1-128), or not a
# header name, stops the container.
set -euf
OUT="${FORZA_REAL_IP_DIR:-/etc/nginx/real-ip}/real-ip.conf"
PROXIES="$(printf '%s' "${FORZA_HUB_DOWNLOADS_PROXY:-}" | tr ',' ' ')"
HEADER="${FORZA_HUB_DOWNLOADS_REAL_IP_HEADER:-X-Forwarded-For}"

fail() {
    echo "$0: $1" >&2
    exit 1
}

number() {  # number <text> <most>: a decimal number of 1-3 digits, at most <most>
    case "$1" in
        "" | *[!0-9]*) return 1 ;;
    esac
    [ "${#1}" -le 3 ] && [ "$1" -le "$2" ]
}

ipv4() {  # four numbers of 0-255 between dots
    case "$1" in
        *[!0-9.]* | .* | *. | *..*) return 1 ;;
    esac
    old_ifs="$IFS"
    IFS=.
    set -- $1
    IFS="$old_ifs"
    [ "$#" -eq 4 ] || return 1
    for octet in "$@"; do
        number "$octet" 255 || return 1
    done
}

ipv6() {  # eight groups of 1-4 hex digits, or fewer with one "::" in their place
    case "$1" in
        "" | *[!0-9A-Fa-f:]* | *:::* | :[!:]* | *[!:]: | :) return 1 ;;
    esac
    rest="${1#*::}"
    if [ "$rest" != "$1" ]; then
        case "$rest" in
            *::*) return 1 ;;
        esac
        most=7
    else
        most=8
    fi
    old_ifs="$IFS"
    IFS=:
    set -- $1
    IFS="$old_ifs"
    groups=0
    for group in "$@"; do
        [ -z "$group" ] && continue
        [ "${#group}" -le 4 ] || return 1
        groups=$((groups + 1))
    done
    if [ "$most" = 8 ]; then [ "$groups" -eq 8 ]; else [ "$groups" -le 7 ]; fi
}

check() {  # check <address or network>: nothing, or the reason it is refused
    address="${1%/*}"
    prefix=""
    [ "$address" != "$1" ] && prefix="${1#*/}"
    case "$address" in
        *:*.*)
            case "$(printf '%s' "$address" | tr 'A-F' 'a-f')" in
                ::ffff:*) echo "is an IPv4 address written as IPv6: give its IPv4 form (the download host listens on IPv4)" ;;
                *) echo "is not an address or a network" ;;
            esac
            return ;;
        *:*) ipv6 "$address" || { echo "is not an address or a network"; return; }; most=128 ;;
        *) ipv4 "$address" || { echo "is not an address or a network"; return; }; most=32 ;;
    esac
    if [ "$address" != "$1" ]; then
        if ! number "$prefix" "$most"; then
            echo "has a prefix that is not 1-$most"
        elif [ "$prefix" -lt 1 ]; then
            echo "has a prefix of 0, which would trust every address: give the proxy's own address or network"
        fi
    fi
}

rm -f "$OUT"
[ -n "$(printf '%s' "$PROXIES" | tr -d ' \t\n')" ] || exit 0
case "$HEADER" in
    "" | *[!A-Za-z0-9-]*) fail "FORZA_HUB_DOWNLOADS_REAL_IP_HEADER is not a header name" ;;
esac
[ "${#HEADER}" -le 64 ] || fail "FORZA_HUB_DOWNLOADS_REAL_IP_HEADER is not a header name"
# nginx reads every line of the header (the last one counts) only for this exact spelling, and
# just the first line of any other header.
if [ "$(printf '%s' "$HEADER" | tr 'A-Z' 'a-z')" = "x-forwarded-for" ]; then
    HEADER=X-Forwarded-For
fi
for p in $PROXIES; do
    why="$(check "$p")"
    [ -z "$why" ] || fail "FORZA_HUB_DOWNLOADS_PROXY: \"$p\" $why"
done
{
    for p in $PROXIES; do
        echo "set_real_ip_from $p;"
    done
    echo "real_ip_header $HEADER;"
    echo "real_ip_recursive off;"
} > "$OUT.part"
mv "$OUT.part" "$OUT"
echo "$0: visitor addresses from $HEADER, on connections from: $PROXIES"
