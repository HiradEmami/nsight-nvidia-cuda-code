# Email notifications

A session can email you when it reaches a milestone, needs a decision, or stops. Email goes
through your own SMTP server, set up once per host with `nsight configure notify`. This page
covers setting it up, where the settings are kept, what the agent can send, and when a session
picks up a change. Email is optional: without it a session reports in the terminal only.

## Set up

```sh
nsight configure notify                     # asks for each value
nsight configure notify --preset gmail --to you@gmail.com --user you@gmail.com   # asks for the password
nsight configure notify --test              # send a test message to --to
nsight configure notify --show              # the saved settings, the password shown as (set)
```

A server that wants a login:

```sh
printf '%s\n' "$SMTP_PASSWORD" | nsight configure notify --host smtp.example.com \
    --security starttls --to you@example.com --user you --secret-stdin
```

A server that wants no login, such as a mail relay on your network:

```sh
nsight configure notify --no-login --host mailgw.example.com --port 25 --security none --to you@example.com
```

Without a terminal, give every value as a flag and the password with `--secret-stdin`.

### Presets

| Preset | Server |
|---|---|
| `gmail` | `smtp.gmail.com`, port 587, STARTTLS |
| `smtp` | Any server that takes STARTTLS on port 587; give `--host` |

A preset fills in the host, port and security; the flags override it.

### Flags

| Flag | Sets |
|---|---|
| `--preset NAME` | The server's host, port and security from a preset |
| `--host H` | The SMTP server |
| `--port N` | Its port |
| `--security starttls\|ssl\|none` | The connection's encryption |
| `--to ADDR` | The address notifications go to (required) |
| `--user U` | The login; the password is prompted for, or read with `--secret-stdin` |
| `--secret-stdin` | Reads the password from the first line of standard input |
| `--no-login` | Drops a saved login, for a server that wants none |
| `--from ADDR` | The sender's address (default: `--user`, else `--to`) |
| `--from-name NAME` | The name shown with the sender: up to 64 letters, digits, spaces and `. _ ' -` |
| `--max-messages N` | The most messages one session may send, 1 to 100000 (default 100) |
| `--no-check` | Saves without connecting to the server |
| `--test` | After saving, sends a test message (subject `nsight: test message`) to `--to` |
| `--show` | Prints the saved settings without the password, and changes nothing |

A later run keeps every value it does not name, a saved login included. A login is refused on a
connection with `--security none`: the password would travel in the clear.

### The server check

Before saving, `nsight configure notify` connects to the server, sets up its encryption and logs
in, sending nothing:

| Result | Outcome |
|---|---|
| The server accepts | Saved; prints `<host> accepts the connection.` |
| The server answers but refuses the encryption or the login | Nothing saved; the command exits 1 |
| The server is unreachable | Saved, with a warning |

`--no-check` skips the connection.

### Gmail

Turn on 2-Step Verification for the Google account, create an
[app password](https://support.google.com/accounts/answer/185833), and give the app password, not
your account password:

```sh
nsight configure notify --preset gmail --to you@gmail.com --user you@gmail.com --test
```

## Where the settings are kept

| Path | Holds | Mode |
|---|---|---|
| `~/.nsight/credentials/notify/notify.json` | The server, login, password and addresses | directory `0700`, file `0600` |
| `~/.nsight/notify/sessions/<name>/` | Each session's sent count and a log of its sends | |

`nsight configure` shows the `notify` row as `ok` with `<host> -> <to>` once settings are saved.
It does not connect to the server; `--test` does.

## What the agent can send

Each session gets a notify broker on the host, which alone reads `notify.json`. The agent asks the
broker to send a message and gives a subject and a body, nothing else. The recipient, the sender
and the server are always the ones you saved; the agent never sees the password.

A session sends at most `--max-messages` messages, counted across restarts. Past the limit the
broker refuses to send; raise it with `nsight configure notify --max-messages N`. A send that
fails shows in the session as `Email not sent: <reason>`, and the session carries on.

## What you receive

The orchestrator emails you on:

- a change accepted as the new best version (a new checkpoint);
- a rejection that ends an approach;
- a cycle that made the gate stricter;
- an operator limit reached, such as `max_cycles` or a cost budget;
- a question it needs you to answer, sent before it asks, since the session waits for the answer;
- every stop: the final email, with the close-out review.

Each subject starts with `nsight:`, then the session name and its substrate.

### API-error email

When the orchestrator's turn ends on an API error (a usage limit, a billing or login problem, a
server error), a Claude Code session emails you with no model involved. The email gives the
session, the time, the error type, the provider's message, and the `nsight session resume`
commands that continue the session. Its subject is `nsight: <name> -- session paused (<error>)`.

One email goes out per error type per 30 minutes. Further failures of the same type within that
window are counted and reported in the next email of that type. A send that fails starts no
window. These emails count toward `--max-messages`.

A Codex session sends no API-error email.

## When a session picks up a change

| Change | Takes effect |
|---|---|
| Settings changed while a session that has email runs | Its next message |
| Email set up after a session started without it | Quit the agent, then `nsight session resume <name>` |

A session started without email says so once at the start and sends nothing until it is resumed
as above.

## Notifications in Slack

1. In Slack: your workspace name, then **Preferences**, **Notifications**, **Notification
   email**. Copy your personal Slack email address.
2. In your mail client, add a rule: subject contains `nsight:`, forward to that address.
