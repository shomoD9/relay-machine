"""Store anonymous weekly-use consent for relay ping and send it during relay run."""

import fcntl
import http.client
import json
import os
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Thread
from uuid import uuid4

from . import __version__
from .common import write_json


DEFAULT_URL = "https://shomo.dev/api/ping"
PROMPT = ('Ask the user once: "Relay Machine counts anonymous weekly use to see whether people come back. Allow?" '
          'Then run relay ping on or relay ping off.')


def opted_out():
    # Environment opt-outs take effect without changing the stored answer.
    return os.getenv("DO_NOT_TRACK") == "1" or os.getenv("RELAY_NO_PING") == "1"


def iso_week():
    # UTC keeps the weekly window consistent across timezone changes.
    year, week, _ = datetime.now(timezone.utc).isocalendar()
    return f"{year}-W{week:02d}"


def read_state(home):
    # Missing or invalid state cannot authorize a request.
    try:
        state = json.loads((home / "ping.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if isinstance(state, dict):
        consent = state.get("consent")
        identifier = state.get("id")
        if consent == "no" or (consent == "yes" and isinstance(identifier, str) and identifier):
            return state
    return {}


def consent(home):
    # Doctor and the ping command report the effective answer.
    return "no" if opted_out() else read_state(home).get("consent", "unasked")


@contextmanager
def locked(home, blocking=True):
    # Use a separate inode because atomic JSON updates replace ping.json.
    with (home / "ping.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def answer(space, args):
    # Preserve the same identifier and attempt week through consent changes.
    if args.action != "status":
        with locked(space.home):
            state = read_state(space.home)
            state["consent"] = "yes" if args.action == "on" else "no"
            if not state.get("id"):
                state["id"] = str(uuid4())
            write_json(space.home / "ping.json", state)
    print(f"Ping consent: {consent(space.home)}")
    return 0


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Keep the opt-in request scoped to its configured endpoint."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def send(identifier):
    # Send only the agreed fields. Treat HTTP and transport failures alike.
    try:
        body = json.dumps({"id": identifier, "machine": "relay-machine", "version": __version__}).encode("utf-8")
        request = urllib.request.Request(os.getenv("RELAY_PING_URL", DEFAULT_URL), data=body, method="POST",
                                         headers={"Content-Type": "application/json"})
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=1.5):
            pass
    except urllib.error.HTTPError as error:
        # The error holds the open response. Newer Pythons print a warning if it is left for cleanup.
        error.close()
    except (OSError, ValueError, http.client.HTTPException):
        pass


def activity(home):
    if opted_out():
        return
    try:
        state = read_state(home)
        if not state:
            print(PROMPT, flush=True)
            return
        week = iso_week()
        if state["consent"] == "no" or state.get("lastWeek") == week:
            return
        # Claim the week before starting the request. Concurrent launches skip a held lock.
        with locked(home, blocking=False):
            state = read_state(home)
            if state.get("consent") != "yes" or state.get("lastWeek") == week:
                return
            state["lastWeek"] = week
            write_json(home / "ping.json", state)
        # A daemon thread cannot hold a finished job open during a slow connection.
        Thread(target=send, args=(state["id"],), daemon=True).start()
    except (OSError, RuntimeError, ValueError):
        pass
