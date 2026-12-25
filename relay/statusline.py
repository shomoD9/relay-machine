"""Read Claude's limits from the user's status line, for terminals without get_usage.

Claude Code gives its status line command a JSON object after each message, with
the plan's limits in it. relay.cli sends `relay statusline on|off|status` to
`command`. `on` puts relay's script in front of the user's own status line. The
script calls `relay statusline record`, which stores a reading for relay.plans,
and `print`, for users who had no status line. relay.cli sends those two to
`from_script`. relay.doctor and `status` use `reading_age`.
"""

import json
import shlex
import shutil
import stat
import sys
from pathlib import Path

from . import plans
from .common import RelayError, Workspace, atomic_text, claude_dir, instant, now, write_json


# Claude Code's names for the two windows that relay.plans keeps.
WINDOWS = {"5h": "five_hour", "week": "seven_day"}
# Store a reading that moved less than this only when the last one is older.
STALE_SECONDS = 600
# What Claude Code runs. The four names at the top are filled in by `on`.
SCRIPT = """\
#!/bin/sh
# Written by `relay statusline on`. Claude Code runs it as the status line and
# gives it JSON on stdin. It tells relay Claude's limits, then shows the status
# line that the user had before. `relay statusline off` takes it out again.
relay_home={home}
relay_claude={claude}
relay_bin={relay}
relay_old={old}

# Read stdin once. The x keeps line breaks at the end, which $() would drop.
relay_input=$(cat; printf x)
relay_input=${{relay_input%x}}

# An update puts the plugin in a new folder and removes the old one. Take the newest.
if [ ! -x "$relay_bin" ]; then
    relay_bin=
    for relay_found in "$relay_claude"/plugins/cache/*/relay-machine/*/bin/relay; do
        [ -x "$relay_found" ] || continue
        if [ -z "$relay_bin" ] || [ ! "$relay_bin" -nt "$relay_found" ]; then
            relay_bin=$relay_found
        fi
    done
fi

# In the background and with every output closed, so the status line never waits.
if [ -n "$relay_bin" ]; then
    {{ printf '%s' "$relay_input" | RELAY_HOME=$relay_home "$relay_bin" statusline record; }} >/dev/null 2>&1 &
fi

# The user's own status line shows even when relay is gone.
if [ -f "$relay_old" ]; then
    printf '%s' "$relay_input" 2>/dev/null | sh "$relay_old"
elif [ -n "$relay_bin" ]; then
    printf '%s' "$relay_input" | RELAY_HOME=$relay_home "$relay_bin" statusline print
fi
"""


# --- The user's settings. ---

def folder(space):
    return space.home / "state/statusline"


def script(space):
    return folder(space) / "run.sh"


def read_settings():
    # Follow a symlink, so that the real file changes and the link stays.
    path = (claude_dir() / "settings.json").resolve()
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return path, {}
    except ValueError:
        settings = None
    if not isinstance(settings, dict):
        raise RelayError(f"{path} is not a JSON object, so relay changed nothing.")
    return path, settings


def write_settings(path, settings):
    # Claude Code reads this file at any moment, so replace it as a whole.
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    atomic_text(path, json.dumps(settings, indent=2, ensure_ascii=False) + "\n", mode)


def command_of(value):
    # The shell command in a statusLine value, or an empty string.
    command = value.get("command") if isinstance(value, dict) else None
    return command if isinstance(command, str) else ""


def program(value):
    # The path in a status line that runs one program and nothing else.
    try:
        words = shlex.split(command_of(value))
    except ValueError:
        return None
    return Path(words[0]) if len(words) == 1 else None


def is_on(space, settings):
    return program(settings.get("statusLine")) == script(space)


# --- relay statusline on, off and status. ---

def turn_on(space):
    path, settings = read_settings()
    old, new = settings.get("statusLine"), None
    if not is_on(space, settings):
        # Two scripts that call each other would never end. That needs two relay
        # homes, or a user's command around this script.
        other = program(old)
        if str(script(space)) in command_of(old) or (
                other and other.parts[-3:] == script(space).parts[-3:] and other.is_file()):
            raise RelayError("Your status line already runs a relay script, so relay changed nothing. "
                             f"Its command is: {command_of(old)}")
        new = {**(old if isinstance(old, dict) else {}), "type": "command", "command": shlex.quote(str(script(space)))}
        # Save the old value first. From here on, `off` can always bring it back.
        write_json(folder(space) / "previous.json", old)
        kept = folder(space) / "command.sh"
        if command_of(old).strip():
            # sh reads the command from a file, so its quotes, $ and ~ keep their meaning.
            atomic_text(kept, command_of(old) + "\n")
        else:
            kept.unlink(missing_ok=True)
    # Write the script again on every run: this may be a newer relay than last time.
    values = dict(home=space.home, claude=claude_dir().absolute(), relay=space.root / "bin/relay",
                  old=folder(space) / "command.sh")
    atomic_text(script(space), SCRIPT.format(**{key: shlex.quote(str(value)) for key, value in values.items()}), 0o755)
    if new:
        write_settings(path, {**settings, "statusLine": new})
    print("Relay now reads Claude's limits from your status line. It takes effect in your next message. "
          "Undo with: relay statusline off")


def turn_off(space):
    path, settings = read_settings()
    if not is_on(space, settings):
        # Keep the folder. Another settings file may still run the script in it.
        print("Your status line is no longer relay's, so the settings are unchanged.")
        return
    saved = folder(space) / "previous.json"
    try:
        old = json.loads(saved.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise RelayError(f"{saved} is missing or damaged, so the settings are unchanged. "
                         f"Edit statusLine in {path} by hand.") from None
    if old is None:
        del settings["statusLine"]
    else:
        settings["statusLine"] = old
    write_settings(path, settings)
    shutil.rmtree(folder(space), ignore_errors=True)
    print("Your status line is back as it was.")


def reading_age(home):
    # Minutes since Claude's last reading, or None. relay.doctor prints it too.
    reading = plans.stored(home, "claude").get("reading")
    if not reading:
        return None
    return max(0, int((now() - instant(reading["read_at"])).total_seconds() // 60))


def command(space, args):
    if args.action == "on":
        turn_on(space)
    elif args.action == "off":
        turn_off(space)
    else:
        age = reading_age(space.home)
        print("on" if is_on(space, read_settings()[1]) else "off")
        print("Claude's last reading: " + ("none" if age is None else f"{age} min ago"))
    return 0


# --- What the script calls after each message. ---

def limits_in(payload):
    # The windows in Claude Code's JSON. It leaves them out before a session's
    # first answer and for accounts without a plan, and either can be missing.
    rates = payload.get("rate_limits") if isinstance(payload, dict) else None
    found = {}
    for name, key in WINDOWS.items():
        window = rates.get(key) if isinstance(rates, dict) else None
        if isinstance(window, dict):
            window = dict(used=window.get("used_percentage"), resets_at=window.get("resets_at"))
            if plans.is_window(window):
                found[name] = window
    return found


def is_news(last, windows, t):
    # Most messages change little. Skip those, so that the files stay small.
    if not last or not 0 <= t - instant(last["read_at"]).timestamp() <= STALE_SECONDS:
        return True
    return any(abs(window["used"] - last["windows"][name]["used"]) >= 1 or plans.moved(last["windows"][name], window)
               for name, window in windows.items())


def record(root, windows):
    t = now().timestamp()
    if len(windows) < len(WINDOWS) or any(window["resets_at"] <= t for window in windows.values()):
        return
    space = Workspace(root)
    # Another session is storing its reading, or relay is choosing a plan. The
    # next message brings a new reading, so give up at once.
    with plans.route_lock(space, wait=False):
        if is_news(plans.load(space, "claude").get("reading"), windows, t):
            plans.store_reading(space, windows, t)


def from_script(root, action):
    # The status line must survive anything that goes wrong here, so say nothing and exit 0.
    try:
        windows = limits_in(json.load(sys.stdin))
        if action == "record":
            record(root, windows)
        elif windows:
            print("Claude " + " · ".join(f"{name} {window['used']:.0f}%" for name, window in windows.items()))
    except Exception:
        pass
    return 0
