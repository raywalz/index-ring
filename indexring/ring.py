"""Notes from a Pebble Index 01 ring, through the Pebble app's webhook.

Hold the ring's button and talk: the Pebble app on your phone POSTs the note here, as a
recording, its own transcription, or both (multipart/form-data, signed with HMAC-SHA256;
the format is INDEX_WEBHOOK_API.md in github.com/coredevices/mobileapp). Whose words to
use is a setting the apps can change (settings()/set_transcriber()): "openai" transcribes
the recording with OpenAI, falling back to the phone's transcription if OpenAI fails;
"phone" uses the phone's own transcription (the Pebble app's, on the iPhone), falling back
to OpenAI when a note comes without one.

Each note becomes events: "text" for the words, "send" when the note ends with "send it",
or with "steer": true when it came from the ring's other gesture (double-click and hold:
send at once), "clear" for "scratch that", and "test" for the app's test button.

Apps poll for them (wait()). Each names itself, and the first app to be handed an event
claims it: no other app sees it after that. Only the app open on the device polls, so a
note goes to that app and to no other, even one opened a minute later.
"""

from __future__ import annotations

from pathlib import Path

import email.parser
import email.policy
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("indexring")

MAX_BODY = 16 * 1024 * 1024  # the audio part, if the app is set to send it too
SKEW = 300  # seconds a signed request's timestamp may be off
KEEP_EVENTS = 600.0  # a note waits this long for an app to pick it up
KEEP_DELIVERIES = 3600.0  # the app retries a failed delivery for about 10 minutes
SEND_TRIGGER = "double-click-hold"
TRANSCRIBERS = ("openai", "phone")
TRANSCRIBE_URL = "https://api.openai.com/v1/audio/transcriptions"
_CLEAR = re.compile(r"^\W*(scratch that|clear it|start over)\W*$", re.I)
_SEND_IT = re.compile(r"^(.*?)[\s,.;:!?-]*\bsend it\W*$", re.I | re.S)


def split_send(speech: str) -> tuple[str, bool]:
    """A note ending in "send it" means send: return (the words before it, True)."""
    m = _SEND_IT.match(speech.strip())
    if m:
        return m.group(1).strip(), True
    return speech.strip(), False


class Ring:
    def __init__(self, secret: str, clock=time.time, openai_key: str = "",
                 openai_model: str = "gpt-transcribe", language: str = "en", transcribe=None,
                 state_path: Path | None = None):
        self.key = secret.strip().encode()
        self.clock = clock
        self.openai_key = openai_key
        self.openai_model = openai_model
        self.language = language
        # transcribe(audio bytes, filename) -> text; for tests. Default: OpenAI, with a key.
        self.transcribe = transcribe or (self._openai if openai_key else None)
        self.cond = threading.Condition()
        self.events: list[dict] = []  # each with "app": the app that claimed it, or None
        self.deliveries: dict[str, float] = {}
        self.last_n = 0
        # The apps' settings, kept across restarts in state_path (if given).
        self.state_path = state_path
        self.transcriber = "openai"
        self.phone_text_seen: bool | None = None  # did the last note have the phone's words?
        if state_path and state_path.is_file():
            try:
                saved = json.loads(state_path.read_text())
                if saved.get("transcriber") in TRANSCRIBERS:
                    self.transcriber = saved["transcriber"]
            except (OSError, ValueError) as e:
                log.warning("couldn't read %s: %s", state_path, e)

    # ---- settings ---------------------------------------------------------------

    def settings(self) -> dict:
        """What the apps show: whose words are used, and whether the last note had the
        phone's (false: the Pebble app is set to send only the recording)."""
        return {"transcriber": self.transcriber, "openai": self.transcribe is not None,
                "phone_text_seen": self.phone_text_seen}

    def set_transcriber(self, name: str) -> dict:
        if name not in TRANSCRIBERS:
            raise ValueError(f"transcriber is one of {', '.join(TRANSCRIBERS)}")
        with self.cond:
            self.transcriber = name
            if self.state_path:
                tmp = self.state_path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"transcriber": name}) + "\n")
                os.replace(tmp, self.state_path)
        log.info("transcription: %s", "the phone's" if name == "phone" else "OpenAI")
        return self.settings()

    # ---- the Pebble app's side --------------------------------------------------

    def receive(self, headers, body: bytes) -> tuple[int, str]:
        """One webhook request. `headers`: case-insensitive (an http.client message).
        Returns (HTTP status, a short message for the app's Recent runs)."""
        version = headers.get("X-Index-Webhook-Version", "")
        if version != "1":
            return 400, "unsupported webhook version"
        try:
            stamp = int(headers.get("X-Index-Timestamp", ""))
        except ValueError:
            return 401, "requests must be signed (turn on Sign requests)"
        now = self.clock()
        if abs(now - stamp) > SKEW:
            return 401, "expired request (is the phone's clock right?)"
        delivery = headers.get("X-Index-Delivery", "")
        trigger = headers.get("X-Index-Trigger", "")
        test = headers.get("X-Index-Test", "") == "true"
        signed = f"v{version}\n{stamp}\n{delivery}\n{trigger}\n{1 if test else 0}\n".encode() + body
        expected = hmac.new(self.key, signed, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, headers.get("X-Index-Signature", "").lower()):
            return 401, "bad signature (check the signing secret)"
        with self.cond:
            for old in [d for d, t in self.deliveries.items() if now - t > KEEP_DELIVERIES]:
                del self.deliveries[old]
            if delivery and delivery in self.deliveries:
                return 200, "already received"
        fields, files = parse_form(headers.get("Content-Type", ""), body)
        if test or fields.get("test") == "true":
            with self.cond:
                self.deliveries[delivery] = now
                self._add(now, "test")
            log.info("test event received")
            return 200, "ok: the ring service got the test event"
        text = (fields.get("transcription") or "").strip()
        self.phone_text_seen = "transcription" in fields
        audio = files.get("audio")
        source, took = "phone", 0.0
        if audio and self.transcribe and not (self.transcriber == "phone" and text):
            started = time.monotonic()
            try:
                text = self.transcribe(audio[1], audio[0]).strip() or text
                source = "OpenAI"
            except Exception as e:
                log.warning("OpenAI couldn't transcribe a note: %s", e)
                if not text:
                    return 502, f"couldn't transcribe it: {e}"  # 5xx: the app tries again
            took = time.monotonic() - started
        if not text:
            if audio:
                return 200, "nothing heard"
            # 4xx: the app won't retry.
            return 422, "no recording or transcription to use (What to send)"
        with self.cond:
            self.deliveries[delivery] = now
            if _CLEAR.match(text):
                self._add(now, "clear")
            else:
                words, send = split_send(text)
                if words:
                    self._add(now, "text", words)
                if trigger == SEND_TRIGGER:  # at once
                    self._add(now, "send", steer=True)
                elif send:
                    self._add(now, "send")
        log.info("a note (%d words%s), words from %s%s, %.1fs after the phone sent it",
                 len(text.split()), ", send" if trigger == SEND_TRIGGER else "", source,
                 f" ({took:.1f}s)" if source == "OpenAI" else "", max(0.0, now - stamp + took))
        return 200, "ok"

    def _add(self, now: float, kind: str, text: str | None = None, steer: bool = False) -> None:
        """With self.cond held. Events are numbered by the time in milliseconds, so an
        app's `after` still means the same after a restart."""
        n = max(int(now * 1000), self.last_n + 1)
        self.last_n = n
        self.events.append({"n": n, "kind": kind, **({"text": text} if text else {}),
                            **({"steer": True} if steer else {}), "app": None})
        self.events = [e for e in self.events if now * 1000 - e["n"] <= KEEP_EVENTS * 1000][-100:]
        self.cond.notify_all()

    # ---- the apps' side ---------------------------------------------------------

    def wait(self, after: int, timeout: float, app: str = "") -> dict:
        """Events numbered above `after` (from the last ten minutes) that no other app has
        claimed, once there are any or after `timeout` seconds; `app` claims them. An app
        gets its own events again until its `after` passes them, in case a reply was lost.
        `last`: what to pass as `after` next time."""
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                now_ms = self.clock() * 1000
                events = [e for e in self.events if e["n"] > after and now_ms - e["n"] <= KEEP_EVENTS * 1000
                          and e["app"] in (None, app)]
                left = deadline - time.monotonic()
                if events or left <= 0:
                    break
                self.cond.wait(left)
            for e in events:
                e["app"] = app
            return {"events": [{k: v for k, v in e.items() if k != "app"} for e in events],
                    "last": max([after, *(e["n"] for e in events)])}

    def _openai(self, audio: bytes, filename: str) -> str:
        """One recording through OpenAI's transcription endpoint."""
        boundary = secrets.token_hex(16)
        parts = [(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n').encode()
                 for k, v in (("model", self.openai_model), ("language", self.language),
                              ("response_format", "json"))]
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"'
                      f"\r\nContent-Type: audio/mp4\r\n\r\n").encode() + audio + b"\r\n")
        req = urllib.request.Request(TRANSCRIBE_URL, data=b"".join(parts) + f"--{boundary}--\r\n".encode(),
                                     method="POST")
        req.add_header("Authorization", f"Bearer {self.openai_key}")
        req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read()).get("text") or ""
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"OpenAI HTTP {e.code}: {e.read().decode(errors='replace')[:200]}") from None


def parse_form(content_type: str, body: bytes) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
    """A multipart/form-data body: its text fields, and its files as (filename, bytes)."""
    if not content_type.lower().startswith("multipart/form-data"):
        return {}, {}
    msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
        b"Content-Type: " + content_type.encode("latin-1", "replace") + b"\r\n\r\n" + body)
    fields, files = {}, {}
    for part in msg.iter_parts() if msg.is_multipart() else ():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        payload = part.get_payload(decode=True) or b""
        if part.get_filename():
            files[name] = (part.get_filename(), payload)
        else:
            fields[name] = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    return fields, files
