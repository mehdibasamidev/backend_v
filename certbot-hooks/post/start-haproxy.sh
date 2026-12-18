#!/bin/sh
set -eu

if command -v systemctl >/dev/null 2>&1 && systemctl cat haproxy >/dev/null 2>&1; then
    systemctl start haproxy
fi
