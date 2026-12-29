# Pinned certificates

Each computer makes its own certificate and keeps its key. Then the two sides swap certificates, which
aren't secret. There is no CA to look after.

`smolvm.example` is the smolvm server here. Use the name or address that Hermes reaches it by.

## 1. On the smolvm server

```
mkdir -p ~/smolvm-certificates && cd ~/smolvm-certificates
/path/to/make-certificate.sh server smolvm.example
```

## 2. On the Hermes computer

```
mkdir -p ~/.config/smolvm && cd ~/.config/smolvm
/path/to/make-certificate.sh client hermes-laptop
```

## 3. Swap the certificates

From the Hermes computer, over a connection you trust, such as SSH:

```
scp smolvm.example:smolvm-certificates/server.crt ca.crt
ssh smolvm.example 'cat >> smolvm-certificates/clients.crt' < client.crt
```

## 4. Start smolvm

```
cd ~/smolvm-certificates
SMOLVM_SERVE_TLS_CERT=$PWD/server.crt \
SMOLVM_SERVE_TLS_KEY=$PWD/server.key \
SMOLVM_SERVE_TLS_CLIENT_CA=$PWD/clients.crt \
smolvm serve start --listen 0.0.0.0:8443
```

## 5. Point the plugin at it

[Check the connection](../README.md#check-the-connection) first, then:

```
hermes config set plugins.entries.smolvm_remote.settings.url https://smolvm.example:8443
hermes config set plugins.entries.smolvm_remote.settings.certificates ~/.config/smolvm
hermes config set terminal.backend smolvm_remote
```

## Add or remove a computer

To add one, repeat steps 2, 3 and 5 on it. To remove one, delete its certificate from `clients.crt`.
Restart smolvm after either.

`clients.crt` is a list of certificates without names. This shows whose they are, in order:

```
openssl crl2pkcs7 -nocrl -certfile clients.crt | openssl pkcs7 -print_certs -noout
```
