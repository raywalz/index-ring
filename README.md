# Index ring

Dictation from a Pebble Index 01 ring, for e-reader apps that run their own bridges
(T3 KOde, KO Beeper). Hold the ring's button and talk; the words land in whichever app
is open on the e-reader.

The Pebble app allows one webhook per gesture, so this small service takes the webhook
and the apps' bridges ask it for notes. The first app to pick up a note claims it, and
only the open app polls, so a note goes to that app and no other.

Python 3.10+, standard library only.

## What it does with a note

- The words become a `text` event. With `OPENAI_API_KEY` set, the recording is
  transcribed with OpenAI; otherwise the Pebble app's transcription is used.
- A note ending in "send it" adds a `send`. Double-click and hold (the
  `double-click-hold` trigger) always adds a `send` with `steer: true`: send now.
- "Scratch that" (or "clear it", "start over") is a `clear`.
- The Pebble app's test button is a `test`.

Events are numbered by arrival time in milliseconds and kept for ten minutes.

## Running it

    cp .env.example .env    # set RING_WEBHOOK_SECRET (and OPENAI_API_KEY)
    python3 -m indexring

Two loopback listeners:

| Port | What | Who reaches it |
|------|------|----------------|
| `RING_PORT` (8792) | `POST /ring`, the signed webhook | the phone, through `tailscale serve --bg --https=8448 http://127.0.0.1:8792` |
| `RING_API_PORT` (8793) | `GET /v1/ring?app=NAME&after=N&timeout=S` | the bridges on this machine; don't publish it |

In the Pebble app, set each gesture's webhook to `https://<machine>.<tailnet>.ts.net:8448/ring`,
turn on Sign requests, and use `RING_WEBHOOK_SECRET` as the signing secret.

As a user service: `cp contrib/index-ring.service ~/.config/systemd/user/` and
`systemctl --user enable --now index-ring`.

## The apps' side

`GET /v1/ring?app=beeper&after=N&timeout=0` returns `{"events": [...], "last": M}`.
Pass `M` as `after` next time. Events another app took aren't returned; an app's own
events come back until its `after` passes them, in case a reply was lost.

## Tests

    python3 -m unittest discover -s tests -t .
