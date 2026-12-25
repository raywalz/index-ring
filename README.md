# Index ring

Dictation from a Pebble Index 01 ring, for e-reader apps that run their own bridges
(T3 KOde, KO Beeper). Hold the ring's button and talk; the words land in whichever app
is open on the e-reader.

The Pebble app allows one webhook per gesture, so this small service takes the webhook
and the apps' bridges ask it for notes. The first app to pick up a note claims it, and
only the open app polls, so a note goes to that app and no other.

Python 3.10+, standard library only.

## What it does with a note

- The words become a `text` event. Whose words is a setting, **Ring transcription** in
  T3 KOde's or KO Beeper's settings (shared: changing it in one changes it for both):
  - **OpenAI** (the default, with `OPENAI_API_KEY` set): the recording is transcribed
    with OpenAI. If OpenAI fails, the phone's transcription is used, if the note has one.
  - **iPhone**: the Pebble app's own transcription. A note without one (the app set to
    send only the recording) is transcribed with OpenAI instead.

  For the iPhone's words, set the Pebble app's **What to send** to the recording *and*
  the transcription. The log says whose words each note used, and how long it took.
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
| `RING_API_PORT` (8793) | `GET /v1/ring?app=NAME&after=N&timeout=S`, `GET`/`POST /v1/settings` | the bridges on this machine; don't publish it |

In the Pebble app, set each gesture's webhook to `https://<machine>.<tailnet>.ts.net:8448/ring`,
turn on Sign requests, and use `RING_WEBHOOK_SECRET` as the signing secret.

As a user service: `cp contrib/index-ring.service ~/.config/systemd/user/` and
`systemctl --user enable --now index-ring`.

## Notes no app takes

With `RING_FALLBACK_COMMAND` set, a note no app takes runs that command with the note's
words on its stdin, one run per note (say, a script that starts a new thread). Its
sends, clears and tests are taken too, so an app opened later doesn't act on them.

- **E-reader offline** (no app has polled in the last 8 seconds: it's off, asleep or
  off the network): the command runs at once.
- **E-reader online**: the open app has 8 seconds to take the note; if none does, the
  command runs then.

The log has each run's first line of output.

## The apps' side

`GET /v1/ring?app=beeper&after=N&timeout=0` returns `{"events": [...], "last": M}`.
Pass `M` as `after` next time. Events another app took aren't returned; an app's own
events come back until its `after` passes them, in case a reply was lost.

`GET /v1/settings` returns `{"transcriber": "openai"|"phone", "openai": true,
"phone_text_seen": false}` (`phone_text_seen`: whether the last note had the phone's
transcription; `null` before the first). `POST /v1/settings` with `{"transcriber": "phone"}`
changes it; it's kept in `state.json` (`RING_STATE`) across restarts.

## Tests

    python3 -m unittest discover -s tests -t .

## License

MIT. See [LICENSE](LICENSE).
