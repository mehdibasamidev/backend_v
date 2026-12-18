#!/bin/sh
set -eu

LIVE_DIR="${LIVE_DIR:-/etc/letsencrypt/live}"
CERTS_DIR="${CERTS_DIR:-/etc/haproxy/certs}"
mkdir -p "$CERTS_DIR"
changed=0

map_pem_name() {
    case "$1" in
        api.spacedigital.top) printf '%s\n' "spacedigital.pem" ;;
        bodyremix.ir) printf '%s\n' "bodyremix.pem" ;;
        *) printf '%s.pem\n' "$1" ;;
    esac
}

build_pem() {
    src_dir="$1"
    dest_file="$2"
    if [ -f "$src_dir/fullchain.pem" ] && [ -f "$src_dir/privkey.pem" ]; then
        tmp_file="${dest_file}.tmp"
        umask 077
        cat "$src_dir/fullchain.pem" "$src_dir/privkey.pem" > "$tmp_file"
        chmod 600 "$tmp_file"
        if [ ! -f "$dest_file" ] || ! cmp -s "$tmp_file" "$dest_file"; then
            mv "$tmp_file" "$dest_file"
            changed=1
        else
            rm -f "$tmp_file"
        fi
    fi
}

if [ -d "$LIVE_DIR" ]; then
    for lineage_dir in "$LIVE_DIR"/*; do
        [ -d "$lineage_dir" ] || continue
        cert_name=$(basename "$lineage_dir")
        pem_name=$(map_pem_name "$cert_name")
        build_pem "$lineage_dir" "$CERTS_DIR/$pem_name"
    done
fi

if [ "$changed" -eq 1 ] && command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet haproxy; then
    systemctl reload haproxy
fi
