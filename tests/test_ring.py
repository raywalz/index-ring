import hashlib
import hmac
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path

from indexring.ring import Ring
from indexring.server import serve_api, serve_webhook

SECRET = "k" * 40


def signed_note(now, transcription=None, trigger="single-click-hold", test=False, delivery="d",
                secret=SECRET, stamp=None, audio=False, version="1"):
    """(headers dict, body) as the Pebble app sends a note."""
    boundary = "b0undary"
    parts = []
    if audio:
        parts.append((f'Content-Disposition: form-data; name="audio"; filename="r.m4a"\r\n'
                      f"Content-Type: audio/mp4\r\n\r\n").encode() + b"\x00\x01binary")
    if transcription is not None:
        parts.append(('Content-Disposition: form-data; name="transcription"\r\n'
                      "Content-Type: text/plain; charset=utf-8\r\n\r\n").encode() + transcription.encode())
    if test:
        parts.append(b'Content-Disposition: form-data; name="test"\r\n\r\ntrue')
    parts.append(b'Content-Disposition: form-data; name="client"\r\n\r\nring')
    body = b"".join(b"--" + boundary.encode() + b"\r\n" + p + b"\r\n" for p in parts) \
        + b"--" + boundary.encode() + b"--\r\n"
    stamp = int(now) if stamp is None else stamp
    trig = "test-event" if test else trigger
    signed = f"v1\n{stamp}\n{delivery}\n{trig}\n{1 if test else 0}\n".encode() + body
    sig = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return {"Content-Type": f"multipart/form-data; boundary={boundary}",
            "X-Index-Webhook-Version": version, "X-Index-Trigger": trig,
            "X-Index-Delivery": delivery, "X-Index-Signature": sig,
            "X-Index-Timestamp": str(stamp), **({"X-Index-Test": "true"} if test else {})}, body


class RingTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.ring = Ring(SECRET + "  ", clock=lambda: self.now)  # the app trims the key too
        self.n = 0

    def post(self, transcription=None, delivery=None, **kw):
        self.n += 1
        headers, body = signed_note(self.now, transcription, delivery=delivery or f"d{self.n}", **kw)
        h = Message()
        for k, v in headers.items():
            h[k] = v
        return self.ring.receive(h, body)

    def events(self, after=0, app="t3"):
        return [(e["kind"], e.get("text")) for e in self.ring.wait(after, 0, app)["events"]]

    def test_a_note_becomes_text(self):
        self.assertEqual(self.post("Try the other branch first", audio=True)[0], 200)
        self.assertEqual(self.events(), [("text", "Try the other branch first")])

    def test_send_it_and_the_double_click_gesture_send(self):
        self.post("Looks good. Send it.")
        self.post("Ship it", trigger="double-click-hold")
        self.post("send it")
        self.post("Scratch that.")
        self.assertEqual(self.events(), [("text", "Looks good"), ("send", None), ("text", "Ship it"),
                                         ("send", None), ("send", None), ("clear", None)])
        sends = [e for e in self.ring.wait(0, 0, "t3")["events"] if e["kind"] == "send"]
        self.assertEqual([e.get("steer", False) for e in sends], [False, True, False])

    def test_after_skips_what_the_app_has(self):
        self.post("one")
        last = self.ring.wait(0, 0, "t3")["last"]
        self.post("two")
        got = self.ring.wait(last, 0, "t3")
        self.assertEqual([e["text"] for e in got["events"]], ["two"])
        self.assertGreater(got["last"], last)
        self.assertEqual(self.ring.wait(got["last"], 0, "t3"), {"events": [], "last": got["last"]})

    def test_a_note_goes_only_to_the_app_that_took_it(self):
        self.post("for beeper")
        self.assertEqual(self.events(app="beeper"), [("text", "for beeper")])
        self.assertEqual(self.events(app="t3"), [])  # opened next, from an old `after`
        self.post("for t3")
        self.assertEqual(self.events(app="t3"), [("text", "for t3")])
        # Beeper asks again from where it was: its own note again (a lost reply), not T3's.
        self.assertEqual(self.events(app="beeper"), [("text", "for beeper")])

    def test_old_notes_are_dropped(self):
        self.post("stale")
        self.now += 601
        self.assertEqual(self.events(), [])

    def test_a_retried_delivery_counts_once(self):
        self.assertEqual(self.post("hello", delivery="same")[0], 200)
        self.assertEqual(self.post("hello", delivery="same"), (200, "already received"))
        self.assertEqual(self.events(), [("text", "hello")])

    def test_refuses_unsigned_forged_and_stale_requests(self):
        self.assertEqual(self.post("x", secret="wrong" * 8)[0], 401)
        self.assertEqual(self.post("x", stamp=int(self.now) - 400)[0], 401)
        self.assertEqual(self.post("x", version="2")[0], 400)
        self.assertEqual(self.post(None)[0], 422)  # nothing to type
        self.assertEqual(self.events(), [])

    def test_a_recording_is_transcribed_with_openai(self):
        heard = []
        self.ring.transcribe = lambda audio, name: heard.append((audio, name)) or "From OpenAI. Send it."
        self.post("From the app", audio=True)
        self.assertEqual(heard, [(b"\x00\x01binary", "r.m4a")])
        self.assertEqual(self.events(), [("text", "From OpenAI"), ("send", None)])

    def test_openai_failing_falls_back_to_the_app_or_asks_for_a_retry(self):
        def fail(audio, name):
            raise RuntimeError("down")
        self.ring.transcribe = fail
        self.assertEqual(self.post("From the app", audio=True)[0], 200)
        self.assertEqual(self.events(), [("text", "From the app")])
        self.assertEqual(self.post(None, audio=True, delivery="retry-me")[0], 502)
        self.ring.transcribe = lambda audio, name: "Second try"
        self.assertEqual(self.post(None, audio=True, delivery="retry-me")[0], 200)
        self.assertEqual(self.events()[-1], ("text", "Second try"))

    def test_the_phone_setting_uses_the_phones_words_and_openai_only_without_them(self):
        heard = []
        self.ring.transcribe = lambda audio, name: heard.append(name) or "From OpenAI"
        self.assertEqual(self.ring.settings()["phone_text_seen"], None)
        self.ring.set_transcriber("phone")
        self.post("From the phone", audio=True)
        self.assertEqual(heard, [])
        self.assertEqual(self.ring.settings()["phone_text_seen"], True)
        self.post(None, audio=True)  # the Pebble app set to send only the recording
        self.assertEqual(heard, ["r.m4a"])
        self.assertEqual(self.ring.settings()["phone_text_seen"], False)
        self.assertEqual(self.events(), [("text", "From the phone"), ("text", "From OpenAI")])

    def test_the_setting_is_kept_across_restarts(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "state.json"
            ring = Ring(SECRET, state_path=path)
            self.assertEqual(ring.settings()["transcriber"], "openai")
            ring.set_transcriber("phone")
            self.assertEqual(Ring(SECRET, state_path=path).settings()["transcriber"], "phone")
            with self.assertRaises(ValueError):
                ring.set_transcriber("siri")

    def test_offline_a_note_goes_to_the_fallback_at_once(self):
        self.post("Plan the trip. Send it.")  # no app has polled: the e-reader is offline
        self.assertFalse(self.ring.online())
        self.assertEqual(self.ring.take_unclaimed(), ["Plan the trip"])
        self.assertEqual(self.ring.take_unclaimed(), [])  # once
        self.assertEqual(self.events(), [])  # an app opened later gets neither the words nor the send

    def test_online_an_app_has_the_wait_to_take_it(self):
        self.events()  # T3 KOde polls: the e-reader is online
        self.now += 1
        self.post("Check the build")
        self.now += 6
        self.assertTrue(self.ring.online())
        self.assertEqual(self.ring.take_unclaimed(), [])  # still waiting for the app
        self.assertEqual(self.events(app="beeper"), [("text", "Check the build")])
        self.now += 5
        self.assertEqual(self.ring.take_unclaimed(), [])  # the app took it

    def test_online_but_no_app_takes_it_after_the_wait(self):
        self.events(app="beeper")
        self.post("Book a table")
        self.now += 7
        self.assertEqual(self.ring.take_unclaimed(), [])
        self.now += 1
        self.assertEqual(self.ring.take_unclaimed(), ["Book a table"])

    def test_the_e_reader_goes_offline_after_eight_seconds_without_a_poll(self):
        self.events()
        self.now += 9
        self.post("Call the dentist")
        self.assertEqual(self.ring.take_unclaimed(), ["Call the dentist"])

    def test_the_fallback_thread_runs_each_note(self):
        got, done = [], threading.Event()

        def run(words):
            got.append(words)
            done.set()
        self.ring.start_fallback(run, every=0.05)
        self.post("Start a thread about the ring")
        self.assertTrue(done.wait(5))
        self.assertEqual(got, ["Start a thread about the ring"])

    def test_test_event(self):
        self.assertEqual(self.post("Test transcription", test=True)[0], 200)
        self.assertEqual(self.events(), [("test", None)])

    def test_wait_wakes_on_a_note(self):
        threading.Timer(0.1, lambda: self.post("late")).start()
        got = self.ring.wait(0, 5, "t3")
        self.assertEqual([e["text"] for e in got["events"]], ["late"])

    def test_the_listeners(self):
        hook = serve_webhook(self.ring, "127.0.0.1", 0)
        api = serve_api(self.ring, "127.0.0.1", 0)
        for s in (hook, api):
            threading.Thread(target=s.serve_forever, daemon=True).start()
        try:
            headers, body = signed_note(self.now, "hi there")
            r = urllib.request.Request(f"http://127.0.0.1:{hook.server_address[1]}/ring", data=body,
                                       method="POST", headers=headers)
            with urllib.request.urlopen(r, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            base = f"http://127.0.0.1:{api.server_address[1]}"
            with urllib.request.urlopen(f"{base}/v1/ring?app=beeper&after=0", timeout=5) as resp:
                self.assertEqual([e["text"] for e in json.loads(resp.read())["events"]], ["hi there"])
            r = urllib.request.Request(f"{base}/v1/settings", data=b'{"transcriber": "phone"}', method="POST")
            with urllib.request.urlopen(r, timeout=5) as resp:
                self.assertEqual(json.loads(resp.read())["transcriber"], "phone")
            with urllib.request.urlopen(f"{base}/v1/settings", timeout=5) as resp:
                self.assertEqual(json.loads(resp.read())["transcriber"], "phone")
            bad = urllib.request.Request(f"{base}/v1/settings", data=b'{"transcriber": "x"}', method="POST")
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(bad, timeout=5)
            self.assertEqual(e.exception.code, 400)
            with self.assertRaises(urllib.error.HTTPError) as e:  # not on the published port
                urllib.request.urlopen(f"http://127.0.0.1:{hook.server_address[1]}/v1/ring", timeout=5)
            self.assertEqual(e.exception.code, 404)
        finally:
            for s in (hook, api):
                s.shutdown()
                s.server_close()


if __name__ == "__main__":
    unittest.main()
