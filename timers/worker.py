"""Background ticker: rings timers when they run out.

On expiry it pushes a hub alert (chime + "The <name> timer has expired" on every
screen), plays it once more ``REPEAT_S`` later, and optionally announces it on
house speakers. ``RING_S`` after expiry the timer settles to "done".

The app is ``on_demand``: while any timer runs or rings, the ticker holds the
app awake (one ``lifecycle`` hold until the last one is done ringing) so the
hub doesn't stop it mid-countdown. With nothing running it sleeps as usual.
"""
import datetime as dt
import logging
import os
import sys
import threading
import time

from bdh_sdk import alerts, lifecycle
from bdh_sdk.settings import app_setting

from . import store

log = logging.getLogger(__name__)

_wake = threading.Event()
_started = False
_start_lock = threading.Lock()


def _is_runtime(path):
    """``python -m bdh_sdk.runtime`` (the app's container) runs ``bdh_sdk/runtime/__main__.py``."""
    parts = path.replace("\\", "/").split("/")
    return parts[-3:] == ["bdh_sdk", "runtime", "__main__.py"]


def should_start(argv=None):
    """Start only in the server process (the app's container, Daphne, or runserver's reloaded child)."""
    if os.environ.get("BDH_TIMERS_WORKER", "").lower() in ("0", "false", "off", "no"):
        return False
    argv = sys.argv if argv is None else argv
    if argv and _is_runtime(argv[0]):
        return True
    prog = os.path.basename(argv[0]) if argv else ""
    if "daphne" in prog:
        return True
    if len(argv) > 1 and prog in ("manage.py", "django-admin", "__main__.py"):
        if argv[1] == "runserver":
            return os.environ.get("RUN_MAIN") == "true" or "--noreload" in argv
        return False
    return False


def chime():
    value = app_setting(store.APP, "chime", "soft-bell")
    return value if value in alerts.CHIMES or value == alerts.SILENT else "soft-bell"


def speakers():
    """The app setting's speakers, as native ids when the hub can say."""
    from bdh_sdk.plugins import as_list
    raw = app_setting(store.APP, "speakers", None)
    return store.native(as_list(raw)) if raw else []


def targets_for(t):
    """The timer's own speakers, or the app's when it has none set."""
    own = t.get("speakers")
    return list(own) if own is not None else speakers()


def volume():
    return app_setting(store.APP, "volume", 50, cast=int)


def message(t):
    """"The Pasta timer has expired"; no doubled "timer"/"The" ("Egg timer", "The roast")."""
    name = t["name"]
    if not name.lower().endswith("timer"):
        name += " timer"
    if not name.lower().startswith("the "):
        name = "The " + name
    return f"{name} has expired"


def alert_key(timer_id):
    return f"timer:{timer_id}"


def ring(t, repeat=False, now=None):
    now = time.time() if now is None else now
    # The popup's countdown ends when the ringing does (the "done" dismiss closes it).
    left = store.RING_S - (now - t.get("rang", now))
    alerts.push(alerts.Alert(
        app=store.APP, key=alert_key(t["id"]), title=t["name"], body="Time's up",
        embed_url=f"/timers/popup/{t['id']}/", ttl=min(store.RING_S, max(1, round(left))), sound=chime(),
        speak=message(t)[:alerts.MAX_SPEAK], resound=repeat))
    targets = targets_for(t)
    if targets:
        threading.Thread(target=_announce, args=(message(t), targets), daemon=True,
                         name="timers-announce").start()


def _announce(text, targets):
    from bdh_sdk import speakers as sp
    try:
        snd = chime()
        # No voice: the hub's house voice (Settings > Speech) speaks.
        sp.announce(text, targets, volume=volume(), chime=None if snd == alerts.SILENT else snd,
                    voice=None)
    except Exception:
        log.exception("timers: speaker announcement failed")


def silence(timer_id):
    alerts.dismiss(store.APP, alert_key(timer_id))


def handle(events, now=None):
    for event, t in events:
        try:
            if event == "expire":
                ring(t, now=now)
            elif event == "repeat":
                ring(t, repeat=True, now=now)
            elif event == "done":
                silence(t["id"])
        except Exception:
            log.exception("timers: %s for %s failed", event, t.get("id"))


HOLD_KEY = "timers"
HOLD_MARGIN_S = 60  # stay up a little past the last ring
HOLD_MAX_S = 23 * 3600  # the hub takes holds up to 24 h ahead; longer ones are renewed
HOLD_RENEW_S = 3600

_UNKNOWN = object()
_held = {"target": _UNKNOWN, "until": None}  # what the hub was last told


def sync_hold(now=None):
    """Tell the hub how long to keep the app up; only calls it when that changes."""
    now = time.time() if now is None else now
    need = store.awake_until(now)
    target = None if need is None else need + HOLD_MARGIN_S
    if target == _held["target"] and (target is None or _held["until"] >= target
                                      or _held["until"] - now > HOLD_RENEW_S):
        return
    try:
        if target is None:
            lifecycle.release(HOLD_KEY)
            until = None
        else:
            until = min(target, now + HOLD_MAX_S)
            running = sum(1 for t in store.timers() if t["state"] in (store.RUN, store.RING))
            lifecycle.hold(HOLD_KEY, dt.datetime.fromtimestamp(until, dt.timezone.utc),
                           f"{running} timer{'s' if running != 1 else ''} running")
    except Exception:
        log.warning("timers: couldn't update the keep-awake hold", exc_info=True)
        return
    _held.update(target=target, until=until)


def reset_hold():
    _held.update(target=_UNKNOWN, until=None)


def poke():
    """Wake the ticker after a change so a new deadline is picked up."""
    _wake.set()


def _run():
    while True:
        try:
            handle(store.tick())
            sync_hold()
            wait = store.next_wake()
        except Exception:
            log.exception("timers: tick failed")
            wait = 1
        _wake.wait(min(wait, 1.0) if wait is not None else 30)
        _wake.clear()


def start():
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_run, daemon=True, name="timers-worker").start()
