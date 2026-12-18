#!/bin/sh
set -eu

if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet haproxy; then
    systemctl stop haproxy
fi
