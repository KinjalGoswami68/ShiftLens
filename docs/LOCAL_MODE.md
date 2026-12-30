# Local mode

Local mode runs ShiftLens's detection on your own machine. Answers, baselines, incidents and
investigation notes stay in a file on that machine, and nothing reaches our systems. The detection
code is the same code the hosted server runs (`shiftlens.engine`).

## Getting started

Local mode needs Python 3.10 or newer.

```
pip install "shiftlens[local]"
shiftlens local setup          # downloads the model once (about 70 MB)
shiftlens local demo           # optional: see an alert in about a minute
```

`shiftlens local demo` is a demo, clearly marked as one: it creates a throwaway bot called
"ShiftLens demo (throwaway)", sends it 40 made-up normal support answers and then 20 in a very
different style with a new `prompt_version`, and sends the incident message with its note to the
destination you connected with `shiftlens local alerts` (or prints it, with `--print` or when none is
set). Each message starts with "Demo from shiftlens local demo", and a webhook's JSON has
`"demo": true`. Then it deletes the throwaway bot's file, also after an error or Ctrl+C. Your own
bots are not touched.

Why a demo: a real bot alerts only after it has learned what normal looks like, which needs at
least 30 answers spread over at least 2 different clock hours (counted in UTC) and a threshold that
has settled. So 60 answers sent in one minute only teach it, and it stays "still learning" until
answers arrive in a second clock hour. The demo does not change that rule: it gives its made-up answers times
spread over the last two hours, so the rule is already met. `shiftlens local status` shows a real
bot's earliest possible ready time.

Then, in your app:

```python
import shiftlens
shiftlens.auto(mode="local", name="support bot")   # or set SHIFTLENS_MODE=local
```

`name` is optional. Without it the bot is named after your program and computer (for example
"app on my-laptop").

If `shiftlens local setup` says it could not check Hugging Face's security certificate, antivirus
software or a company network is inspecting secure connections. Allow `huggingface.co` there, or set
`SSL_CERT_FILE` to a file that contains that software's certificate and run the command again.

## Commands

Times are shown in your computer's time zone. When something is missing, each command says what to
run next. `BOT` is your bot's name, and you can leave it out when there is only one bot on this
computer.

| Command | What it does |
|---|---|
| `shiftlens local setup` | Downloads the model once. |
| `shiftlens local status [BOT]` | Shows whether the model is there, whether ShiftLens is still learning what normal looks like (and, if so, when the bot can be ready at the earliest), anything waiting, where alerts go, and open incidents. |
| `shiftlens local demo [--print]` | Shows an alert in about a minute on a throwaway bot, then deletes it (see above). |
| `shiftlens local alerts [BOT] slack` | Sends alerts to Slack. It asks for the webhook URL (hidden while you paste it), sends a test message, and saves the URL only if the test arrives. Use `discord` or `webhook` instead of `slack` for those. |
| `shiftlens local alerts [BOT] off` | Stops sending alerts there; they are printed in your app's error output again. |
| `shiftlens local alerts --all-bots slack` | Sets a default destination for every local bot. |
| `shiftlens local run [BOT]` | Checks waiting answers and sends waiting messages now, without your app (waits up to 90 s for a note; `--wait` changes that). |
| `shiftlens incidents [BOT]` | Lists incidents, newest first. |
| `shiftlens incident N [BOT]` | Shows one incident: what ShiftLens saw, the note, and where each message went. |

`python -m shiftlens ...` works too.

## Where local mode does not run

On AWS Lambda, Google Cloud Functions, Google Cloud Run, Azure Functions, Vercel and Netlify, the
disk is wiped between runs and background work is paused between requests. ShiftLens would never
learn what normal looks like there. So local mode does not start on those platforms: it prints one
line saying why, and answers are not recorded. Use hosted mode there instead. If you have mounted a
disk that is kept between runs, set `SHIFTLENS_HOME` to it and `SHIFTLENS_LOCAL_ANYWAY=1`.

## What leaves your machine

- **Alerts**, if you connect a destination: they go straight from your machine to your Slack,
  Discord or webhook (see below). Without a destination they are printed to your program's error
  output.
- **The model download**, once: `shiftlens local setup` downloads the embedding model
  (`BAAI/bge-small-en-v1.5`) from Hugging Face. After that the model is loaded from the files on
  your machine only; it never downloads again, and Hugging Face and onnxruntime telemetry are
  switched off. Your own app's use of Hugging Face is left as it is (ShiftLens does not switch your
  program offline).

Nothing else. There is no registration, no API key and no request to ShiftLens's servers.

This is tested on every change to the SDK (`.github/workflows/local-network.yml`): a fresh
`pip install "shiftlens[local]"` and `shiftlens local setup`, then a real run (learning, an
incident, its alert, your app's `track` and exit) in a network namespace with only loopback, under
`strace`, which records every connection the program makes, including from native code. The only
connections allowed are to the alert receiver; the test fails on any other. The check is in the
repository, `scripts/local_network_probe.py`, if you want to run it on your own machine.

## Where the data is

Everything local mode writes is in one folder, `~/.shiftlens` (`SHIFTLENS_HOME` changes it):

- `<bot name>.sqlite` (with `-wal` and `-shm` files next to it while it is in use): one file per bot
  with its answers, baselines, incidents and notes;
- `config.json`: where alerts go (the same file where hosted mode keeps its key; each keeps the
  other's part). On Linux and macOS it is readable by your user only (mode 0600). On Windows it gets
  your user folder's normal permissions;
- `models/`: the embedding model;
- `hf/`: small files the model download library keeps for itself (download logs, settings).
  `shiftlens` commands point that library here (`HF_HOME`) for their own run only, so it does not
  write to `~/.cache/huggingface`. In your app ShiftLens does not change `HF_HOME`: that is your
  app's setting, and there the model is only loaded from `models/`, never downloaded.

To remove local mode, delete that folder (and `pip uninstall shiftlens`). If you also use hosted
mode on this computer, `config.json` holds its key too. Turn off any Slack or Discord webhook you
connected in Slack or Discord itself: deleting the file does not switch the URL off.

## How answers are handled

1. Your program's calls are recorded in the background and written to the file's queue. This takes
   about a millisecond and needs no model.
2. One process at a time (a lock in the file, renewed every second, taken over after 60 s if
   its holder stops) runs the queued answers through the detection code. Each answer is marked done
   in the same transaction that stores it.

## Alerts

Each incident sends at most three messages: opened, escalated and resolved. The words are the same
as the hosted service's.

- **Opened**: waits 60 seconds for more of the incident to arrive, then goes out with an
  investigation note. In local mode the note is written by rules only (no language model).
- **Escalated**: sent at once.
- **Resolved**: sent when an incident has had no new signal for 30 minutes. The check runs every
  2 minutes while your program is running.

### Connecting a destination

Run `shiftlens local alerts [BOT] slack` (or `discord`, `webhook`). A test message must arrive
before anything is saved. The URL is never printed afterwards, only its last 4 characters.

For a plain webhook the command shows a signing secret once. Use it to check
`X-ShiftLens-Signature`, the same scheme as the hosted plain webhook (docs/API.md).
In local mode `bot.id` is `null` and `incident.url` is `null`, because there is no hosted page.

### Webhook addresses in local mode

The hosted service accepts only https on port 443 to public addresses, because it calls addresses
that strangers typed in. In local mode you are the only one choosing the address, and it is called
from your own machine. So the local rules are:

- **https**: any host and port, including your own network and `localhost`. The certificate is
  always checked against your system's trusted certificates. To trust a private certificate
  authority, set `SSL_CERT_FILE`. The check cannot be switched off.
- **http**: only to this machine itself (`localhost`, `127.0.0.0/8`, `::1`), where the message
  never crosses a network. Anywhere else http is refused, because the bot name, the incident
  reasons and the note would cross the network unencrypted.
- **Same as the hosted service**: at most 500 characters, no user name or password in the URL, no
  redirects followed, short timeouts, every body signed.

Slack and Discord addresses must be real Slack or Discord webhook URLs, as on the hosted service.

## Short-lived programs (scripts, jobs, notebooks)

Nothing is lost silently when your program exits early:

- **Answers.** At exit, answers still in memory are written to the file (up to 2 seconds). If any
  could not be written, one line says how many were lost.
- **Waiting work.** Answers not yet checked, and incident messages not yet sent, stay in the file.
  This includes an "opened" message still in its 60-second wait.
- **The exit line.** At exit, one line on the error output says what is waiting and where.
- **The next start.** The next time this bot runs (any program that uses the same bot name), it
  sends the waiting messages first, writing the note if needed, then checks the waiting answers.
  This needs the program to keep running for a few seconds; a script that exits at once can call
  `shiftlens.flush()` first, or you can run `shiftlens local run` afterwards. A message sent more than 10 minutes after it was due starts with
  *Sent late: this was due at ...* and says why.
- **Waiting before exit.** Call `shiftlens.flush(timeout)`. It returns `True` once every answer
  is checked and every message is sent, including the 60-second note. It returns `False` at once
  if answers cannot be checked yet (the model or `shiftlens[local]` is missing).

If a destination refuses a message or cannot be reached, it is retried after 30 s, 2 min,
10 min, 30 min, then every hour while your program runs. After 8 tries and 24 hours, the message is
printed to the error output instead, with the reason, and kept in the file.

Delivery is at least once. If the process stops between sending a message and recording that it
was sent, the next start sends it again.
