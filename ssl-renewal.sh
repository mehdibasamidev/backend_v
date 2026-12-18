#!/bin/sh
set -eu

cd "$(dirname "$0")"

read_env_var() {
    key="$1"
    env_file="${2:-.env}"
    [ -f "$env_file" ] || return 0
    awk -v k="$key" '
        /^[[:space:]]*#/ || /^[[:space:]]*$/ { next }
        {
            line = $0
            sub(/^[[:space:]]*export[[:space:]]+/, "", line)
            idx = index(line, "=")
            if (idx == 0) next
            name = substr(line, 1, idx - 1)
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", name)
            if (name != k) next
            val = substr(line, idx + 1)
            sub(/\r$/, "", val)
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", val)
            if ((substr(val, 1, 1) == "\"" && substr(val, length(val), 1) == "\"") ||
                (substr(val, 1, 1) == "'"'"'" && substr(val, length(val), 1) == "'"'"'")) {
                val = substr(val, 2, length(val) - 2)
            }
            found = val
        }
        END { if (found != "") print found }
    ' "$env_file"
}

has_renewal_confs() {
    for f in /etc/letsencrypt/renewal/*.conf; do
        [ -f "$f" ] && return 0
    done
    return 1
}

SSL_DOMAINS="${SSL_DOMAINS:-$(read_env_var SSL_DOMAINS .env)}"
SSL_CERT_EMAIL="${SSL_CERT_EMAIL:-$(read_env_var SSL_CERT_EMAIL .env)}"

if [ "$(id -u)" -eq 0 ]; then
    SUDO=""
else
    SUDO="sudo"
fi

if ! command -v certbot >/dev/null 2>&1; then
    if [ -n "$SSL_DOMAINS" ] && command -v apt-get >/dev/null 2>&1; then
        $SUDO apt-get update
        $SUDO apt-get install -y certbot
    else
        echo "Certbot is not installed on this host; skipping SSL setup."
        exit 0
    fi
fi

if [ -z "$SSL_DOMAINS" ] && ! has_renewal_confs; then
    echo "No existing Certbot certificates and SSL_DOMAINS is not set; skipping SSL setup."
    exit 0
fi

$SUDO install -d -m 755 \
    /etc/letsencrypt/renewal-hooks/pre \
    /etc/letsencrypt/renewal-hooks/deploy \
    /etc/letsencrypt/renewal-hooks/post

$SUDO install -m 700 certbot-hooks/pre/stop-haproxy.sh \
    /etc/letsencrypt/renewal-hooks/pre/stop-haproxy.sh
$SUDO install -m 700 certbot-hooks/deploy/update-haproxy-certs.sh \
    /etc/letsencrypt/renewal-hooks/deploy/update-haproxy-certs.sh
$SUDO install -m 700 certbot-hooks/post/start-haproxy.sh \
    /etc/letsencrypt/renewal-hooks/post/start-haproxy.sh

if command -v systemctl >/dev/null 2>&1 && systemctl cat certbot.timer >/dev/null 2>&1; then
    $SUDO systemctl enable --now certbot.timer
fi

if [ "${1:-}" = "--dry-run" ]; then
    $SUDO certbot renew --dry-run
    exit 0
fi

stopped_haproxy=0
issued_any=0

restore_haproxy() {
    if [ "$stopped_haproxy" -eq 1 ]; then
        $SUDO /etc/letsencrypt/renewal-hooks/post/start-haproxy.sh || true
        stopped_haproxy=0
    fi
}
trap restore_haproxy EXIT INT TERM

ensure_haproxy_stopped_for_issue() {
    if [ "$stopped_haproxy" -eq 0 ] && command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet haproxy; then
        $SUDO /etc/letsencrypt/renewal-hooks/pre/stop-haproxy.sh
        stopped_haproxy=1
    fi
}

issue_cert_group() {
    group="$1"
    old_ifs="$IFS"
    IFS=','
    set -f
    # shellcheck disable=SC2086
    set -- $group
    set +f
    IFS="$old_ifs"

    cert_name=""
    domains=""
    for raw_domain in "$@"; do
        d=$(printf '%s' "$raw_domain" | tr -d '[:space:]')
        [ -n "$d" ] || continue
        if [ -z "$cert_name" ]; then
            cert_name="$d"
        fi
        domains="${domains}${domains:+ }$d"
    done

    [ -n "$cert_name" ] || return 0

    if [ -f "/etc/letsencrypt/live/$cert_name/fullchain.pem" ]; then
        return 0
    fi

    ensure_haproxy_stopped_for_issue

    set -- certbot certonly --standalone --non-interactive --agree-tos \
        --keep-until-expiring --cert-name "$cert_name"
    if [ -n "$SSL_CERT_EMAIL" ]; then
        set -- "$@" --email "$SSL_CERT_EMAIL"
    else
        set -- "$@" --register-unsafely-without-email
    fi
    set -f
    for d in $domains; do
        set -- "$@" -d "$d"
    done
    set +f

    $SUDO "$@"
    issued_any=1
}

if [ -n "$SSL_DOMAINS" ]; then
    old_ifs="$IFS"
    IFS=';'
    set -f
    # shellcheck disable=SC2086
    set -- $SSL_DOMAINS
    set +f
    IFS="$old_ifs"

    for group in "$@"; do
        issue_cert_group "$group"
    done
fi

if [ "$issued_any" -eq 1 ]; then
    $SUDO /etc/letsencrypt/renewal-hooks/deploy/update-haproxy-certs.sh
    if [ "$stopped_haproxy" -eq 1 ]; then
        restore_haproxy
    elif command -v haproxy >/dev/null 2>&1 && [ -f /etc/haproxy/haproxy.cfg ] \
        && $SUDO haproxy -c -f /etc/haproxy/haproxy.cfg >/dev/null 2>&1; then
        $SUDO /etc/letsencrypt/renewal-hooks/post/start-haproxy.sh
    fi
fi

if has_renewal_confs; then
    $SUDO certbot renew
    $SUDO /etc/letsencrypt/renewal-hooks/deploy/update-haproxy-certs.sh
fi
