# Private CA

One key, `ca.key`, signs the certificates of the server and of all clients. The server accepts every
client certificate that the CA signed, so a new client needs no change there.

`smolvm.example` is the smolvm server here. Use the name or address that Hermes reaches it by.

## 1. Make the certificates

On a computer that you trust with `ca.key`. It doesn't have to be the server or run Hermes.

```
mkdir -p ~/smolvm-ca && cd ~/smolvm-ca
/path/to/make-certificates.sh ca
/path/to/make-certificates.sh server smolvm.example
/path/to/make-certificates.sh client hermes laptop
/path/to/make-certificates.sh client hermes desktop
```

Both clients are called `hermes` in their certificates, which step 3 makes use of. `laptop` and `desktop`
are only directories.

## 2. Copy them

```
scp -r server smolvm.example:smolvm-certificates
ssh laptop.example 'mkdir -p ~/.config'
scp -r laptop laptop.example:.config/smolvm
```

`ca.key` stays where it is. Delete the copies of the other keys here once they have arrived.

## 3. Start smolvm

```
cd ~/smolvm-certificates
SMOLVM_SERVE_TLS_CERT=$PWD/server.crt \
SMOLVM_SERVE_TLS_KEY=$PWD/server.key \
SMOLVM_SERVE_TLS_CLIENT_CA=$PWD/ca.crt \
smolvm serve start --listen 0.0.0.0:8443 --mtls-client-cn hermes
```

`--mtls-client-cn` only lets in certificates with that name. Leave it out if the CA is just for this. It
matters if the CA also signs certificates for other things, which could otherwise use smolvm too.

## 4. Point the plugin at it

On each Hermes computer, [check the connection](../README.md#check-the-connection) first, then:

```
hermes config set plugins.entries.smolvm_remote.settings.url https://smolvm.example:8443
hermes config set plugins.entries.smolvm_remote.settings.certificates ~/.config/smolvm
hermes config set terminal.backend smolvm_remote
```

## Remove a computer

smolvm can't revoke a single certificate. There are two ways to shut one out before it expires:

- Make certificates with a new name for the others, and restart smolvm with that name in `--mtls-client-cn`.
- Make a new CA and new certificates for everything.

If you expect to do this, use [pinned certificates](../pinned) instead.
