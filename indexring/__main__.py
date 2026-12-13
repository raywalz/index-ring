"""python -m indexring [--env FILE]: run the ring service."""

from __future__ import annotations

import argparse
import logging
import os
import shlex
import subprocess
import threading
from pathlib import Path

from .ring import Ring
from .server import serve_api, serve_webhook

REPO = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path) -> None:
    """KEY=value lines into os.environ; what's already set wins."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        os.environ.setdefault(k.strip(), v)


def run_command(argv: list[str]):
    """run(words) for the fallback: the command, with the words on its stdin."""
    def run(words: str) -> None:
        try:
            r = subprocess.run(argv, input=words, capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as e:
            logging.warning("fallback command failed: %s", e)
            return
        out = (r.stdout.strip() or r.stderr.strip())[:200]
        if r.returncode:
            logging.warning("fallback command exited %d: %s", r.returncode, out)
        else:
            logging.info("fallback command: %s", out or "done")
    return run


def main() -> None:
    ap = argparse.ArgumentParser(prog="indexring")
    ap.add_argument("--env", type=Path, default=REPO / ".env",
                    help="dotenv file to read (default: .env at the repo root)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    load_dotenv(args.env)
    env = os.environ
    secret = env.get("RING_WEBHOOK_SECRET", "").strip()
    if len(secret) < 32:
        raise SystemExit("Set RING_WEBHOOK_SECRET (32+ characters), the signing secret in the Pebble app.")
    ring = Ring(secret, openai_key=env.get("OPENAI_API_KEY", "").strip(),
                openai_model=env.get("RING_OPENAI_MODEL", "") or "gpt-transcribe",
                language=env.get("RING_LANGUAGE", "") or "en",
                state_path=Path(env.get("RING_STATE", "") or REPO / "state.json"))
    port, api_port = int(env.get("RING_PORT", "8792")), int(env.get("RING_API_PORT", "8793"))
    fallback = shlex.split(env.get("RING_FALLBACK_COMMAND", "").strip())
    if fallback:
        fallback[0] = os.path.expanduser(fallback[0])
        ring.start_fallback(run_command(fallback))
        logging.info("notes no app takes go to %s", " ".join(fallback))
    hook = serve_webhook(ring, "127.0.0.1", port)
    api = serve_api(ring, "127.0.0.1", api_port)
    threading.Thread(target=hook.serve_forever, daemon=True, name="webhook").start()
    logging.info("webhook: POST /ring on 127.0.0.1:%d; apps: GET /v1/ring on 127.0.0.1:%d; %s transcribes",
                 port, api_port, "the phone" if ring.transcriber == "phone" or not ring.transcribe else "OpenAI")
    try:
        api.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for s in (hook, api):
            s.server_close()


if __name__ == "__main__":
    main()
