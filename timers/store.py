"""Timers and presets, kept in memory and saved to the app's state store.

The hub runs one server process, so a module-level dict under a lock is the
source of truth; every change is written through to ``app_state`` so timers
survive a restart. Times are epoch seconds.

A timer is ``run`` (counting down to ``end``), ``pause`` (``left`` seconds
remain), ``ring`` (just expired, alerting) or ``done`` (finished, waiting to be
closed with the X).

A timer's or preset's ``speakers`` are speaker ids: the hub's native ids
(``sonos:RINCON_...``), or Home Assistant entity ids (``media_player.deck``)
in older saves, which are switched to native ids the first time they are
loaded (:func:`native`).
"""
import datetime as dt
import logging
import re
import threading
import time
import uuid

from bdh_sdk.storage import app_state

log = logging.getLogger(__name__)

APP = "timers"
MAX_TIMERS = 12
MAX_PRESETS = 12
MAX_NAME = 40
MAX_SECONDS = 24 * 3600
MAX_SPEAKERS = 16
REPEAT_S = 10  # the alert plays once more this long after expiry
RING_S = 30  # how long a timer rings before it settles to "done"

CONVERT_RETRY_S = 60  # how soon to try converting saved speaker ids again after a failure

RUN, PAUSE, RING, DONE = "run", "pause", "ring", "done"

# "media_player.deck" (Home Assistant) or "sonos:RINCON_..." / "alexa:ha:media_player.echo" (native).
_SPEAKER_ID = re.compile(r"^(media_player\.\S+|[a-z][a-z0-9_]*:\S+)$")

_lock = threading.RLock()
_timers = None  # list of dicts, in creation order
_presets = None
_converted = {"done": False, "at": None}


def _state():
    return app_state(APP)


def _load():
    global _timers, _presets
    if _timers is None:
        st = _state()
        _timers = [t for t in (st.get("timers") or []) if isinstance(t, dict) and t.get("id")]
        _presets = [p for p in (st.get("presets") or []) if isinstance(p, dict) and p.get("id")]
    if not _converted["done"]:
        _convert_saved()


def native_map(ids):
    """``{id: native id}`` for ``ids`` (ones the hub doesn't know map to themselves).

    Raises when the hub can't be asked."""
    from bdh_sdk import speakers as sp

    ids = list(dict.fromkeys(ids))
    out = sp.canonical(ids)
    if len(out) != len(ids):  # two of them were the same speaker
        out = [sp.canonical([i])[0] for i in ids]
    return dict(zip(ids, out))


def native(ids):
    """``ids`` as the hub's native ids; unchanged when the hub can't say."""
    ids = list(ids)
    try:
        mapping = native_map(ids)
    except Exception as exc:
        log.warning("timers: couldn't look up native speaker ids: %s", exc)
        return list(dict.fromkeys(ids))
    return list(dict.fromkeys(mapping.get(i, i) for i in ids))


def _convert_saved():
    """Switch saved timers' and presets' speaker ids to native ids, once.

    When the hub can't be asked they are kept (they still play) and it is
    tried again ``CONVERT_RETRY_S`` later."""
    now = time.monotonic()
    if _converted["at"] is not None and now - _converted["at"] < CONVERT_RETRY_S:
        return
    _converted["at"] = now
    items = [x for x in _timers + _presets if x.get("speakers")]
    if items:
        try:
            mapping = native_map(s for x in items for s in x["speakers"])
        except Exception as exc:
            log.warning("timers: couldn't convert saved speaker ids, keeping them: %s", exc)
            return
        changed = 0
        for x in items:
            new = list(dict.fromkeys(mapping.get(s, s) for s in x["speakers"]))
            if new != x["speakers"]:
                x["speakers"] = new
                changed += 1
        if changed:
            _save()
            log.info("timers: converted the speaker ids of %d timer(s)/preset(s) to native ids", changed)
    _converted["done"] = True


def _save():
    st = _state()
    st.set("timers", _timers)
    st.set("presets", _presets)


def reset_cache():
    """Forget the in-memory copy (tests, or after the state store changes)."""
    global _timers, _presets
    with _lock:
        _timers = _presets = None
        _converted.update(done=False, at=None)


def clean_name(name, fallback="Timer"):
    name = " ".join(str(name or "").split())[:MAX_NAME]
    return name or fallback


def clean_speakers(value):
    """Speaker ids (native or Home Assistant) for one timer, or ``None`` to use the app setting.

    An empty list means screens only.
    """
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        raise ValueError("Pick speakers from the list.")
    out = []
    for s in value:
        if isinstance(s, str) and _SPEAKER_ID.match(s) and len(s) <= 100 and s not in out:
            out.append(s)
    return out[:MAX_SPEAKERS]


def clean_seconds(value):
    try:
        secs = int(value)
    except (TypeError, ValueError):
        raise ValueError("Enter a duration.") from None
    if secs < 1:
        raise ValueError("Enter a duration.")
    if secs > MAX_SECONDS:
        raise ValueError("Timers can run for up to 24 hours.")
    return secs


def _tz():
    try:
        from bdh_sdk.location import tzinfo
        return tzinfo()
    except Exception:
        return None


def end_for(at, now=None):
    """Epoch time of the next ``HH:MM`` (24 h) in the hub's time zone."""
    try:
        hh, mm = (int(x) for x in str(at).split(":"))
        if not (0 <= hh < 24 and 0 <= mm < 60):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("Enter a time like 18:30.") from None
    now = time.time() if now is None else now
    local = dt.datetime.fromtimestamp(now, _tz())
    target = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target.timestamp() <= now:
        target = (local + dt.timedelta(days=1)).replace(hour=hh, minute=mm, second=0, microsecond=0)
    return target.timestamp()


def clock_label(ts):
    """``6:30 PM`` for an epoch time, in the hub's time zone."""
    local = dt.datetime.fromtimestamp(ts, _tz())
    return f"{local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


def remaining(t, now=None):
    """Seconds left on ``t`` (0 when ringing or done)."""
    if t["state"] == RUN:
        now = time.time() if now is None else now
        return max(0.0, t["end"] - now)
    if t["state"] == PAUSE:
        return float(t["left"])
    return 0.0


def fmt(secs):
    secs = int(-(-secs // 1))  # round up, so 0:00 only shows when it is over
    h, rest = divmod(secs, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _find(timer_id):
    for t in _timers:
        if t["id"] == timer_id:
            return t
    raise LookupError(f"no timer {timer_id!r}")


def timers():
    with _lock:
        _load()
        return [dict(t) for t in _timers]


def get(timer_id):
    with _lock:
        _load()
        return dict(_find(timer_id))


def create(name, seconds=None, at=None, now=None, speakers=None):
    """Start a timer for ``seconds``, or one that ends at ``at`` (``HH:MM``).

    ``speakers`` (see :func:`clean_speakers`) overrides the app's speakers.
    """
    now = time.time() if now is None else now
    speakers = clean_speakers(speakers)
    if at:
        end = end_for(at, now)
        total = max(1, round(end - now))
    else:
        total = clean_seconds(seconds)
        end = now + total
    with _lock:
        _load()
        if len(_timers) >= MAX_TIMERS:
            raise ValueError(f"You can have up to {MAX_TIMERS} timers. Close one first.")
        t = {"id": uuid.uuid4().hex[:8], "name": clean_name(name), "total": total,
             "state": RUN, "end": end, "left": total, "at": bool(at), "rang": None, "repeat": False,
             "speakers": speakers}
        _timers.append(t)
        _save()
        return dict(t)


def action(timer_id, act, now=None):
    """Apply a control (pause, resume, add, reset, restart, silence, remove).

    Returns the updated timer (``None`` after remove).
    """
    now = time.time() if now is None else now
    with _lock:
        _load()
        t = _find(timer_id)
        st = t["state"]
        if act == "pause" and st == RUN:
            t.update(state=PAUSE, left=max(1, round(t["end"] - now)))
        elif act == "resume" and st == PAUSE:
            t.update(state=RUN, end=now + t["left"])
        elif act == "add":
            if st == RUN:
                t["end"] += 60
                t["total"] += 60
            elif st == PAUSE:
                t["left"] += 60
                t["total"] += 60
            else:  # snooze a finished timer for a minute
                t.update(state=RUN, end=now + 60, total=60, left=60, at=False, rang=None, repeat=False)
        elif act == "reset":
            if t["at"]:
                t["at"] = False
            t.update(state=PAUSE, left=t["total"], rang=None, repeat=False)
        elif act == "restart":
            t.update(state=RUN, end=now + t["total"], left=t["total"], at=False, rang=None, repeat=False)
        elif act == "silence" and st == RING:
            t.update(state=DONE, repeat=False)
        elif act == "remove":
            _timers.remove(t)
            _save()
            return None
        elif act not in ("pause", "resume", "silence"):
            raise ValueError(f"unknown action {act!r}")
        _save()
        return dict(t)


def adjust(timer_id, secs, now=None):
    """Add ``secs`` to a timer (negative takes time off); a finished one is snoozed for ``secs``.

    Raises ValueError if that would leave no time, or more than 24 hours.
    """
    now = time.time() if now is None else now
    secs = int(secs)
    with _lock:
        _load()
        t = _find(timer_id)
        if t["state"] in (RUN, PAUSE):
            left = (t["end"] - now) if t["state"] == RUN else t["left"]
            if left + secs < 1:
                raise ValueError("That's more time than it has left.")
            if left + secs > MAX_SECONDS:
                raise ValueError("Timers can run for up to 24 hours.")
            if t["state"] == RUN:
                t["end"] += secs
            else:
                t["left"] += secs
            t["total"] = max(t["total"] + secs, round(left + secs), 1)
        elif secs < 1:
            raise ValueError("It has already finished.")
        else:
            secs = min(secs, MAX_SECONDS)
            t.update(state=RUN, end=now + secs, total=secs, left=secs, at=False, rang=None, repeat=False)
        _save()
        return dict(t)


def tick(now=None):
    """Advance timers; returns ``[(event, timer)]`` for the worker to act on.

    Events: ``expire`` (just hit zero), ``repeat`` (play the alert once more)
    and ``done`` (stopped ringing). A timer found long past its end after a
    restart goes straight to done without alerting.
    """
    now = time.time() if now is None else now
    events = []
    with _lock:
        _load()
        for t in _timers:
            if t["state"] == RUN and t["end"] <= now:
                if now - t["end"] > RING_S:
                    t.update(state=DONE, rang=t["end"], repeat=False)
                    continue
                t.update(state=RING, rang=now, repeat=True)
                events.append(("expire", dict(t)))
            elif t["state"] == RING:
                if now - t["rang"] >= RING_S:
                    t.update(state=DONE, repeat=False)
                    events.append(("done", dict(t)))
                elif t["repeat"] and now - t["rang"] >= REPEAT_S:
                    t["repeat"] = False
                    events.append(("repeat", dict(t)))
        if events:
            _save()
    return events


def next_wake(now=None):
    """Seconds until :func:`tick` could next have something to do."""
    now = time.time() if now is None else now
    waits = []
    with _lock:
        _load()
        for t in _timers:
            if t["state"] == RUN:
                waits.append(t["end"] - now)
            elif t["state"] == RING:
                waits.append(min(t["rang"] + (REPEAT_S if t["repeat"] else RING_S) - now, 1))
    return max(0.05, min(waits)) if waits else None


def awake_until(now=None):
    """When the ticker is next free: the last running timer's end plus its ringing, or None.

    Paused and finished timers need nothing from the ticker.
    """
    ends = []
    with _lock:
        _load()
        for t in _timers:
            if t["state"] == RUN:
                ends.append(t["end"] + RING_S)
            elif t["state"] == RING:
                ends.append(t["rang"] + RING_S)
    return max(ends) if ends else None


def snapshot(t, now=None):
    """The JSON a screen needs to draw ``t``."""
    now = time.time() if now is None else now
    out = {"id": t["id"], "name": t["name"], "total": t["total"], "state": t["state"],
           "left": round(remaining(t, now), 2), "at": t["at"]}
    if t["state"] == RUN:
        out["ends"] = clock_label(t["end"])
    return out


def presets():
    with _lock:
        _load()
        return [dict(p) for p in _presets]


def add_preset(name, seconds, speakers=None):
    speakers = clean_speakers(speakers)
    with _lock:
        _load()
        if len(_presets) >= MAX_PRESETS:
            raise ValueError(f"You can save up to {MAX_PRESETS} presets.")
        p = {"id": uuid.uuid4().hex[:8], "name": clean_name(name), "seconds": clean_seconds(seconds),
             "speakers": speakers}
        _presets.append(p)
        _save()
        return dict(p)


def delete_preset(preset_id):
    with _lock:
        _load()
        before = len(_presets)
        _presets[:] = [p for p in _presets if p["id"] != preset_id]
        if len(_presets) == before:
            raise LookupError(f"no preset {preset_id!r}")
        _save()


def find_preset(preset_id):
    for p in presets():
        if p["id"] == preset_id:
            return p
    return None


def start_preset(preset_id, now=None):
    p = find_preset(preset_id)
    if p is None:
        raise LookupError(f"no preset {preset_id!r}")
    return create(p["name"], seconds=p["seconds"], now=now, speakers=p.get("speakers"))
