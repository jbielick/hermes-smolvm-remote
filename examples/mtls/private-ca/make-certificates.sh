#!/bin/sh
# Makes a certificate authority (CA) and the certificates it signs, in the current directory.
#
#   make-certificates.sh ca                                  ca.crt and ca.key
#   make-certificates.sh server smolvm.example 192.0.2.10    server/, for the smolvm server
#   make-certificates.sh client hermes laptop                laptop/, for the plugin's certificates setting
#
# For a server, list each name and address that Hermes may use in the plugin's url setting.
# For a client, the first word is the name in the certificate, which --mtls-client-cn checks. The
# second is the directory, so that several computers can have the same name.
set -eu

usage() { sed -n '4,6s/^# *//p' "$0" >&2; exit 2; }
new_key="-newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -sha256"

umask 077
config=$(mktemp)
request=$(mktemp)
log=$(mktemp)
trap 'rm -f "$config" "$request" "$log"' EXIT

# openssl reports its progress like errors, so show that only if it fails
quietly() { "$@" 2> "$log" || { cat "$log" >&2; exit 1; }; }

make_ca() {
    [ ! -e ca.key ] || { echo "ca.key exists already" >&2; exit 1; }
    {
        printf '[req]\nprompt = no\ndistinguished_name = name\nx509_extensions = extensions\n'
        printf '[name]\nCN = smolvm CA\n'
        printf '[extensions]\nbasicConstraints = critical, CA:TRUE, pathlen:0\n'
        printf 'keyUsage = critical, keyCertSign, cRLSign\nsubjectKeyIdentifier = hash\n'
    } > "$config"
    # shellcheck disable=SC2086 # several arguments
    quietly openssl req -x509 $new_key -days 3650 -config "$config" -keyout ca.key -out ca.crt
    chmod 644 ca.crt
    echo "Made ca.crt and ca.key. Whoever has ca.key can make certificates that the server accepts."
}

# sign <directory> <server or client> <name>, with more extensions on standard input
sign() {
    [ -e ca.key ] || { echo "There is no ca.key here. Make the CA first." >&2; exit 1; }
    mkdir "$1"
    {
        printf '[req]\nprompt = no\ndistinguished_name = name\n[name]\nCN = %s\n' "$3"
        printf '[extensions]\nbasicConstraints = critical, CA:FALSE\nkeyUsage = critical, digitalSignature\n'
        printf 'subjectKeyIdentifier = hash\nauthorityKeyIdentifier = keyid\nextendedKeyUsage = %sAuth\n' "$2"
        cat
    } > "$config"
    # shellcheck disable=SC2086
    quietly openssl req -new $new_key -config "$config" -keyout "$1/$2.key" -out "$request"
    quietly openssl x509 -req -sha256 -in "$request" -CA ca.crt -CAkey ca.key -set_serial "0x$(openssl rand -hex 16)" \
        -days "${DAYS:-825}" -extfile "$config" -extensions extensions -out "$1/$2.crt"
    cp ca.crt "$1/ca.crt"
    chmod 644 "$1/$2.crt" "$1/ca.crt"
    echo "Made $1/ with ca.crt, $2.crt and $2.key."
}

addresses() {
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
}

[ $# -ge 1 ] || usage
kind=$1
shift
case $kind in
    ca) [ $# -eq 0 ] || usage; make_ca ;;
    server) [ $# -ge 1 ] || usage; addresses "$@" | sign server server "$1" ;;
    client) [ $# -eq 2 ] || usage; sign "$2" client "$1" < /dev/null ;;
    *) usage ;;
esac
