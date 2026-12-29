# Client certificates between the plugin and smolvm

The plugin and `smolvm serve` prove who they are to each other with certificates (mutual TLS, or mTLS).
There is no password or token.

| | Shows | Checks the other side with |
| --- | --- | --- |
| smolvm server | `SMOLVM_SERVE_TLS_CERT`, `SMOLVM_SERVE_TLS_KEY` | `SMOLVM_SERVE_TLS_CLIENT_CA` |
| Hermes, in the `certificates` directory | `client.crt`, `client.key` | `ca.crt` |

**Every client that the server accepts can use every microVM on it**, also those of other clients. Only
give a certificate to a computer that you trust with all of them.

## Which one to use

| | |
| --- | --- |
| [Pinned certificates](pinned) | Each computer makes its own certificate, and the other side gets a copy. No key is ever sent, and you can remove one computer. Start here. |
| [Private CA](private-ca) | One key signs all certificates, so the server doesn't need to know each new client. For many computers, or if you have a CA already. |
| [smallstep](smallstep) | A private CA that runs as a server. Computers get and renew their certificates themselves. |
| [Public server certificate](#public-server-certificate) | The server has a certificate from Let's Encrypt or Tailscale, for example. Clients still need one of the above. |

The first two have a script that needs `openssl`. The scripts use the current directory and never overwrite a key. Certificates last
825 days, or as many as you set in `DAYS`.

## Public server certificate

Set up the clients in one of the ways above, and change two things:

- On the server, `SMOLVM_SERVE_TLS_CERT` is the public certificate with its intermediates (`fullchain.pem`
  from certbot), and `SMOLVM_SERVE_TLS_KEY` is its key.
- For Hermes, `ca.crt` is the list of public CAs, `/etc/ssl/certs/ca-certificates.crt` on Debian and
  Ubuntu or `/etc/ssl/cert.pem` on macOS:

  ```
  cp /etc/ssl/certs/ca-certificates.crt ~/.config/smolvm/ca.crt
  ```

`SMOLVM_SERVE_TLS_CLIENT_CA` stays your own file. **Never put a public CA there**, because the server would
then accept certificates that the CA gives to other people.

Restart smolvm whenever the certificate is renewed.

## Check the connection

On the Hermes computer, with the same address as in the plugin's `url` setting:

```
cd ~/.config/smolvm
curl --cacert ca.crt --cert client.crt --key client.key https://smolvm.example:8443/health
```

It answers with `"status":"ok"`. Without `--cert` and `--key`, it has to fail.

| Message | Cause |
| --- | --- |
| `certificate required` | The client sent no certificate. |
| `unknown ca` | The server doesn't know the client's certificate or its CA. Restart smolvm if you just added it. |
| `access denied` | The name in the client's certificate isn't the one in `--mtls-client-cn`. |
| `certificate expired`, `certificate has expired` | Renew the client's or the server's certificate. If you did, restart smolvm, or let the chat be idle for a few minutes. |
| `unable to get local issuer certificate` | `ca.crt` doesn't belong to the server's certificate, or a public certificate comes without its intermediates. |
| `Hostname mismatch`, or `no alternative certificate subject name` from `curl` | The server's certificate doesn't list the address in `url`. |
| `Missing Authority Key Identifier` or similar, but `curl` works | Hermes' Python is stricter than `curl` about certificates from your own CA. The scripts here show the extensions it needs. |

## Good to know

- smolvm reads its certificates when it starts. After any change, restart it at a quiet moment. The
  microVMs keep running, but a command that is under way may fail.
- With certificates set, smolvm also opens a port without them on the server itself, one above the main
  one (8444 here). It is only for health and usage figures, and has no access to microVMs.
- `smolvm serve` refuses to listen on a network address without certificates, unless you pass
  `--insecure-no-auth`. Don't use that with this plugin, which only connects with certificates.
