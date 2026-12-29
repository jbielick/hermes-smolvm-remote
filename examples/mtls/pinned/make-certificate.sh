#!/bin/sh
# Makes a certificate that signs itself, and its key, in the current directory.
#
#   make-certificate.sh server smolvm.example 192.0.2.10    server.crt and server.key
#   make-certificate.sh client hermes-laptop                client.crt and client.key
#
# For a server, list each name and address that Hermes may use in the plugin's url setting.
set -eu

usage() { sed -n '4,5s/^# *//p' "$0" >&2; exit 2; }
[ $# -ge 2 ] || usage
kind=$1 name=$2
shift
case $kind in
    server) purpose=serverAuth ;;
    client) purpose=clientAuth; [ $# -eq 1 ] || usage ;;
    *) usage ;;
esac
for file in "$kind.crt" "$kind.key"; do
    [ ! -e "$file" ] || { echo "$file exists already" >&2; exit 1; }
done

umask 077
config=$(mktemp)
log=$(mktemp)
trap 'rm -f "$config" "$log"' EXIT
{
    printf '[req]\nprompt = no\ndistinguished_name = name\nx509_extensions = extensions\n'
    printf '[name]\nCN = %s\n' "$name"
    printf '[extensions]\nbasicConstraints = critical, CA:FALSE\nkeyUsage = critical, digitalSignature\n'
    printf 'extendedKeyUsage = %s\nsubjectKeyIdentifier = hash\n' "$purpose"
    if [ "$kind" = server ]; then
        printf 'subjectAltName = @addresses\n[addresses]\n'
        number=0
        for address in "$@"; do
            number=$((number + 1))
            case $address in
                *:*) type=IP ;;
                *[!0-9.]*) type=DNS ;;
                *) type=IP ;;
            esac
            printf '%s.%s = %s\n' "$type" "$number" "$address"
        done
    fi
} > "$config"

openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -sha256 -days "${DAYS:-825}" \
    -config "$config" -keyout "$kind.key" -out "$kind.crt" 2> "$log" || { cat "$log" >&2; exit 1; }
chmod 644 "$kind.crt"
echo "Made $kind.crt and $kind.key. The key stays on this computer."
