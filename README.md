# smolvm_remote

A [Hermes](https://github.com/NousResearch/hermes-agent) plugin that runs terminal, file and code
tools in microVMs on another computer that runs `smolvm serve`. Each chat gets its own microVM,
which stops when idle and keeps its files.

Adapted from [hermes-smolmachines](https://github.com/smol-machines/hermes-smolmachines), which
runs microVMs on the same computer as Hermes.

## Before you install

- **Hermes doesn't ask before dangerous commands here.** It treats the microVM as a sandbox, as it does its
  own container backends, so a command such as `rm -rf` runs in the microVM without a prompt. Your deny
  rules still apply.
- **MicroVMs reach every public site**, unless you turn on [site approvals](#site-approvals).
- **Commands, files and output go to the smolvm server** that you set, and are readable to whoever runs it.
  So are the secrets that you name in [`credentials`](#credentials), which the server adds to requests.
- **MicroVMs stay on the server until you delete them there**, with their files. With
  `terminal.container_persistent` set to `false`, each is deleted **with its files** once its chat has been
  idle for a while, 5 minutes by default.
- The plugin sends no telemetry, and contacts nothing but that server.

## Set it up

You need a computer that runs `smolvm serve` with client certificates required. This was made for
smolvm 1.46.3.

```
hermes plugins install jbielick/hermes-smolvm-remote
hermes plugins enable smolvm_remote
hermes config set plugins.entries.smolvm_remote.settings.url https://smolvm.example:8443
hermes config set plugins.entries.smolvm_remote.settings.certificates ~/.config/smolvm
hermes config set terminal.backend smolvm_remote
```

`certificates` is a directory with `ca.crt`, `client.crt` and `client.key`. `plugin.yaml` describes
the other settings.

## Certificates

The plugin and smolvm prove who they are to each other with certificates. [examples/mtls](examples/mtls)
shows how to make them and start smolvm with them, and how to check the connection:

- [Pinned certificates](examples/mtls/pinned): each computer makes its own, without a CA. Start here.
- [Private CA](examples/mtls/private-ca): one key signs all of them.
- [smallstep](examples/mtls/smallstep): computers get and renew them from step-ca.
- [Public server certificate](examples/mtls/README.md#public-server-certificate): from Let's Encrypt or
  Tailscale, for example.

Whichever you use:

- **Every client that smolvm accepts can use every microVM on the server**, also those of other clients.
- Several Hermes computers can use one server, and each gets its own microVMs. The plugin tells them apart
  by an ID in Hermes' `plugin-data` directory. If you copy a Hermes home to another computer, delete the
  plugin's `installation` file there, or both use the same microVMs.
- smolvm only reads its certificates when it starts. Restart it after you add, remove or renew one there.
- A chat keeps the client certificate it connected with until it has been idle for a while, 5 minutes by
  default. Renew certificates well before they expire.
- Hermes' Python can refuse a certificate that `curl` accepts, for example one from your own CA without an
  Authority Key Identifier. The examples make certificates that work.

## Rename a profile

`hermes profile rename` changes the names that the plugin gives to microVMs. Existing chats keep the
microVM they had, because Hermes remembers a profile's earlier names. There are two exceptions, and both
leave a line in Hermes' log:

- If a chat has a microVM from before the rename and another from after it, it uses the newer one.
  Nothing is merged or deleted. Once you delete the newer one, the chat goes back to the older one.
- If another profile has or had the same earlier name, for example a copy made with `--clone-all`,
  chats don't get the earlier microVMs, because they could be the other profile's.

## Open a shell

Type `/shell` in a chat. It answers with the command for that chat's microVM, to run in a terminal on the
computer that runs Hermes, such as Hermes' Terminal tab when it's connected to that computer:

```
hermes smolvm shell hermes-session-agent-main-teleg-23dabead7890
```

- You get a shell of your own, next to the agent's commands, with the same files, sites and credentials.
- It starts the microVM if needed. When you leave and nothing else uses the microVM, it stops.
- After a dropped connection, it goes on where it stopped, for up to 2 minutes.
- It doesn't ask about new sites, so they stay blocked. The agent's next command can ask about them.
- Turning site approvals on or off ends the shell, because that restarts the microVM.
- `hermes smolvm shell` without a name lets you choose, and `hermes smolvm list` shows all of this Hermes'
  microVMs. One from an older version is missing there until its chat, or `/shell` in it, uses it again.
- It needs Linux or macOS.

## Site approvals

```
hermes config set plugins.entries.smolvm_remote.settings.site_approvals true
hermes config set plugins.entries.smolvm_remote.settings.allowed_sites "github.com pypi.org files.pythonhosted.org"
```

A microVM then only reaches the allowed sites, and Hermes asks about any other in the chat where the
command runs. This needs a Hermes with `request_approval` for plugins, which came after 1.1.2. An
older one keeps new sites blocked and says so.

smolvm does the blocking, with the allow list it has for each microVM. It refuses to look up other
names and logs them. While a command runs, the plugin reads that log every 2 seconds and asks. If you
say yes, it adds the site to the list of the running microVM.

**The first attempt has failed by then.** The command's output tells the agent that the site is open
now, and the agent decides what to run again. A program that retries by itself gets through. List the
sites you use often in `allowed_sites` to avoid this.

| Answer | The site is reachable |
| --- | --- |
| once | for 10 minutes, so that the agent can try again. If Hermes isn't running by then, until it starts again |
| session | in this chat |
| always | in every chat |
| deny | not at all, and the next command that tries asks again |

- A microVM forgets its approved sites when it stops, for example after a chat was idle. After
  "session" or "always", the first attempt then fails again, and Hermes opens the site without asking.
- An approved site is that one name. `example.com` doesn't include `www.example.com`. In
  `allowed_sites`, `*.example.com` means every name below it.
- The command's result waits for your answer, for up to `approvals.timeout` (5 minutes by default).
  That time doesn't count toward the command's timeout.
- A command can ask about 10 sites. The others stay blocked, and the agent is told why.
- Only foreground commands ask. A background process reaches what is on the list at that moment.
- With approvals off in Hermes, or in a scheduled job, nobody is asked and new sites stay blocked. The
  command's output then says that Hermes didn't ask, so that it doesn't look like your "no".

Changes to both settings apply at a chat's next command. Turning approvals on or off restarts its microVM
for that. Files are kept and processes end.

### What it doesn't protect against

- **Hermes' own web tools.** `web_extract`, `web_search` and `vision_analyze` run in Hermes, not in the
  microVM, so they reach sites without these questions. The same goes for connected services (MCP).
  Hermes can ask before each use, for example with `web_extract: ask` under `approvals.tools`.
- **The computer that the Hermes desktop app runs on**, if you allow the agent to use it. Hermes asks once.
- **Sending data to an allowed site.** Think twice about sites where anyone can receive data, such as
  a code host or a paste site.
- **Connections that are open already.** When a site's time is up, smolvm refuses new connections to it.
- **Other sites at the same address.** smolvm checks names when they are looked up, and addresses when
  they are connected to. A program that is out to get around the list can use an allowed site's address
  to reach another site there, which matters for the large content networks. smolvm has a stricter
  setting, `--enforce-sni`, but 1.46.3 doesn't offer it over its API.

## Credentials

smolvm can add a token to a microVM's requests, so that the agent can use it but never has it. The
token stays out of the microVM, and smolvm only sends it to the hosts you list. This works with and
without site approvals, and for any service that takes a token in a request header.

Save the token in Hermes, under any name in capitals, digits and underscores:

```
hermes config set EXAMPLE_TOKEN <token>
```

Then say where it goes, in Hermes' `config.yaml`. `hermes config edit` opens it:

```yaml
plugins:
  entries:
    smolvm_remote:
      settings:
        credentials:
          example:
            secret: EXAMPLE_TOKEN
            hosts: [api.example.com]
            env: API_TOKEN
```

Programs in the microVM now find a stand-in in `API_TOKEN`, and smolvm swaps it for the token in requests to
`api.example.com`.

`example` can be any name in lowercase letters, digits and dashes. Under it go:

| Setting | |
| --- | --- |
| `hosts` | Where the token is sent. They are always allowed sites. |
| `secret` | The token's name in Hermes, and never the token itself |
| `env` | Programs find a stand-in for the token in this variable, and smolvm swaps it in requests |
| `basic_user` | Without `env`, smolvm adds a sign-in to every request to the hosts: this user name with the token as its password, or a bearer token if this is left out |
| `methods` | Only for requests with these HTTP methods |

`git` signs in with a user name and password, so it needs `basic_user`. This makes `git` and `gh` work with
GitHub, for example:

```yaml
        credentials:
          github-git:
            secret: AGENT_GITHUB_TOKEN
            hosts: [github.com]
            methods: [GET, POST]
            basic_user: x-access-token
          github-api:
            secret: AGENT_GITHUB_TOKEN
            hosts: [api.github.com]
            env: GH_TOKEN
```

A name of its own keeps the agent's token apart from a `GITHUB_TOKEN` that Hermes itself uses.

A changed token is used from your next message on. In the `hermes` command line, run `/reload` first.
Changes to `credentials` count from the microVM's next start.

- **The agent can do anything the token allows**, on every host listed for it. Give it an account or
  token of its own that reaches only what it needs.
- Each Hermes profile has its own secrets and settings, so do both steps in every profile that needs the
  token, with `hermes -p <profile> config`.
- Hermes keeps the token in the profile's `.env`. Tools that run on the Hermes computer as the same user can
  read that file.
- Commits need a name and an email address too. See [Git](#git).
- Use `https://` addresses for git. smolvm can't add a token to SSH.
- A single `git push` can carry about 8 MB, because smolvm refuses larger requests to these hosts. git
  then reports `the remote end hung up unexpectedly`. Push fewer commits at a time.
- smolvm decrypts the traffic to these hosts to add the token. It makes most programs in the microVM
  trust its certificate, but one that brings its own list of certificates may refuse the connection.
- smolvm holds the tokens in memory only. The plugin sends them again after a restart.

## Environment variables

`env` sets variables for every command in every microVM:

```yaml
plugins:
  entries:
    smolvm_remote:
      settings:
        env:
          TZ: Europe/Berlin
          CI: true
```

**The agent can read them**, so don't put a token here. That's what [credentials](#credentials) are for, and
a variable that a credential uses can't be in `env` too.

- A command that sets one of the variables itself still wins, so they are defaults.
- An open chat takes over a change once it has been idle for a while, 5 minutes by default.
- Put quotes around values such as `"3.10"`, or YAML makes the number 3.1 of it.

### Git

The default image, `python:3.12-slim`, doesn't include git. The larger `python:3.12` does. Only new
chats get a changed image.

```
hermes config set plugins.entries.smolvm_remote.settings.image python:3.12
```

These variables give commits in every microVM a name and an email address. git prefers them over
`git config user.name` and `user.email`:

```yaml
        env:
          GIT_AUTHOR_NAME: Example Agent
          GIT_AUTHOR_EMAIL: agent@example.com
          GIT_COMMITTER_NAME: Example Agent
          GIT_COMMITTER_EMAIL: agent@example.com
```

## Test it

```
PYTHONPATH=<hermes-agent> python -m unittest tests.test_approvals
```

Run this here, with the Python environment of a Hermes checkout. It uses a stand-in for the smolvm
server, and needs OpenSSL. The `openssl` that comes with macOS is LibreSSL, which doesn't work.

## Release a version

Change `version` in `plugin.yaml` and merge that into `main`. GitHub runs the tests, then creates the tag
and the release. Don't push the tag yourself.

## License

MIT
