# smallstep

[step-ca](https://smallstep.com/docs/step-ca/) is a private CA that runs as a server. Each computer asks it
for a certificate and renews it by itself, so no key is copied and certificates can be short-lived. Tried
with step-ca 0.31.0 and step 0.31.1.

`smolvm.example` is the smolvm server and `ca.example` the computer with step-ca. They can be the same one.
Skip step 1 if you have a step-ca already.

## 1. Set up the CA

```
step ca init --name smolvm --dns ca.example --address :9443 --provisioner admin --deployment-type standalone
step ca provisioner update admin --x509-default-dur 2160h --x509-max-dur 2160h
step certificate fingerprint "$(step path)/certs/root_ca.crt"
step-ca "$(step path)/config/ca.json"
```

The second command makes certificates last 90 days instead of 24 hours. [Renewal](#5-renew-the-certificates)
says why.

## 2. On the smolvm server

Use the fingerprint from step 1. `step` asks for the password that you chose there.

```
step ca bootstrap --ca-url https://ca.example:9443 --fingerprint <fingerprint>
mkdir -p ~/smolvm-certificates && cd ~/smolvm-certificates
step ca certificate smolvm.example server.crt server.key
step ca root ca.crt
```

If Hermes uses several names or addresses, add each one with `--san`, including the first.

```
SMOLVM_SERVE_TLS_CERT=$PWD/server.crt \
SMOLVM_SERVE_TLS_KEY=$PWD/server.key \
SMOLVM_SERVE_TLS_CLIENT_CA=$PWD/ca.crt \
smolvm serve start --listen 0.0.0.0:8443 --mtls-client-cn hermes
```

**Don't leave out `--mtls-client-cn`.** step-ca's certificates work for clients and servers alike, so
without it, every certificate from this CA gives access to all microVMs. Even with it, anyone who can get a
certificate with the name `hermes` from the CA has that access, so keep the password to yourself.

## 3. On each Hermes computer

```
step ca bootstrap --ca-url https://ca.example:9443 --fingerprint <fingerprint>
mkdir -p ~/.config/smolvm && cd ~/.config/smolvm
step ca certificate hermes client.crt client.key
step ca root ca.crt
```

## 4. Point the plugin at it

[Check the connection](../README.md#check-the-connection) first, then:

```
hermes config set plugins.entries.smolvm_remote.settings.url https://smolvm.example:8443
hermes config set plugins.entries.smolvm_remote.settings.certificates ~/.config/smolvm
hermes config set terminal.backend smolvm_remote
```

## 5. Renew the certificates

Keep this running on each Hermes computer, for example as a service:

```
step ca renew --daemon --force ~/.config/smolvm/client.crt ~/.config/smolvm/client.key
```

And this on the smolvm server, if smolvm runs as a systemd service called `smolvm`:

```
step ca renew --daemon --force --exec 'systemctl restart smolvm' \
  ~/smolvm-certificates/server.crt ~/smolvm-certificates/server.key
```

They renew after about two thirds of a certificate's life. Neither side notices a new file right away:

- smolvm only reads its certificates when it starts, hence the restart.
- A chat keeps the certificate it connected with until it has been idle for a while, 5 minutes by default.
  With 90 days, the old certificate is good for about another 30 after the renewal. With 24 hours, a chat
  that stays busy could lose its connection.

## Remove a computer

On that computer, or with a copy of its two files:

```
step ca revoke --cert client.crt --key client.key
```

This only stops the renewal. smolvm doesn't ask step-ca about revoked certificates, so the certificate works
until it expires. To shut a computer out at once, give the others certificates with a new name and restart
smolvm with that name in `--mtls-client-cn`.
