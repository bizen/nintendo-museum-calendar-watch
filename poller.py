#!/usr/bin/env python3
"""Always-on Nintendo Museum calendar poller (GitHub Actions).

Polls the public /api/calendar endpoint (no login) for Dec 2026 + Jan 2027 and
notifies a webhook when a date in the watch window newly becomes first-come
open. Never purchases, never logs secrets, never stores credentials.

Open = apply_type 3, sale_status 1, open_status 1, not is_temporary_closure.
First observation of already-open dates is seeded (no notify) so a fresh
deploy does not fire on dates that were already on sale. If a date later
closes and re-opens, it is re-armed and notified once again.
"""
from __future__ import annotations

import json
import os
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

HOST = "museum-tickets.nintendo.com"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
HDR = {
    "X-Requested-With": "XMLHttpRequest",
    "User-Agent": UA,
    "Accept": "application/json",
    "Referer": "https://museum-tickets.nintendo.com/calendar",
}
WIN_START = os.environ.get("WIN_START", "2026-12-22")
WIN_END = os.environ.get("WIN_END", "2026-12-29")
MONTHS = ((2026, 12),)   # 2026-12-10: window 12/22-12/29 is all December; the Jan request was wasted rate budget
INTERVAL = float(os.environ.get("INTERVAL", "2.5"))
RUN_SECONDS = float(os.environ.get("RUN_SECONDS", str(5 * 3600 + 45 * 60)))
STATE_DIR = os.environ.get("STATE_DIR", ".")
STATE_PATH = os.path.join(STATE_DIR, "state.json")
HEARTBEAT_PATH = os.path.join(STATE_DIR, "heartbeat.json")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip()
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
MEL = timezone(timedelta(hours=11))

# ---- Pushover emergency alert on open slots (2026-12-10, approved by Yuito 00:46 AEDT) ----
# Keys come ONLY from env (Actions secrets PUSHOVER_USER_KEY / PUSHOVER_APP_TOKEN); never logged.
# PUSHOVER_DRY_RUN=1 -> build + print the payload WITHOUT keys and do not send.
PUSHOVER_API = os.environ.get("PUSHOVER_API_URL", "https://api.pushover.net/1/messages.json")
PUSHOVER_DRY_RUN = os.environ.get("PUSHOVER_DRY_RUN", "").strip().lower() in ("1", "true", "yes")
PUSHOVER_TITLE = "🟢ニンテンドーミュージアム空き発見"
CALENDAR_URL = "https://museum-tickets.nintendo.com/calendar?lang=ja"
SLOT_REFRESH_S = float(os.environ.get("SLOT_REFRESH_S", "30"))   # timeSchedule lookup for open dates, at most every 30 s


def now_utc():
    return datetime.now(timezone.utc)


def ts():
    return now_utc().isoformat(timespec="milliseconds").replace("+00:00", "Z")


def ts_mel():
    return now_utc().astimezone(MEL).isoformat(timespec="seconds")


def log(msg):
    print(f"{ts_mel()} AEDT {msg}", flush=True)


class HTTPErr(Exception):
    def __init__(self, code, retry_after=None):
        super().__init__(f"HTTP {code}")
        self.code = code
        self.retry_after = retry_after


def _get(y, m, timeout=15):
    url = f"https://{HOST}/api/calendar?target_year={y}&target_month={m}"
    req = urllib.request.Request(url, headers=HDR)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        lat = int((time.time() - t0) * 1000)
        ra = e.headers.get("Retry-After") if e.headers else None
        try:
            e.read()
        except Exception:
            pass
        raise HTTPErr(e.code, retry_after=ra) from None
    lat = int((time.time() - t0) * 1000)
    if status != 200:
        raise HTTPErr(status)
    cal = json.loads(body)["data"]["calendar"]
    return cal, status, lat


def open_dates(with_cals=False):
    res, err = {}, {}

    def work(y, m):
        try:
            res[(y, m)] = _get(y, m)
        except Exception as e:
            err[(y, m)] = e

    th = [threading.Thread(target=work, args=ym) for ym in MONTHS]
    for t in th:
        t.start()
    for t in th:
        t.join(20)
    if err or len(res) < len(MONTHS):
        raise next(iter(err.values())) if err else TimeoutError("calendar fetch timed out")
    out = []
    lats = {}
    for (y, m), (cal, status, lat) in res.items():
        lats[f"{y}-{m:02d}"] = lat
        for d, v in cal.items():
            if (WIN_START <= d <= WIN_END
                    and v.get("apply_type") == 3
                    and v.get("sale_status") == 1
                    and v.get("open_status") == 1
                    and not v.get("is_temporary_closure")):
                out.append(d)
    if with_cals:
        cals = {}
        for (y, m), (cal, status, lat) in res.items():
            cals.update(cal)
        return sorted(out), lats, 200, cals
    return sorted(out), lats, 200


def window_dates(cals):
    """Dates in the window that are business days (not 定休日 / temporary closure); slot lookup targets."""
    out = []
    for d, v in cals.items():
        if WIN_START <= d <= WIN_END and v.get("open_status") == 1 and not v.get("is_temporary_closure"):
            out.append(d)
    return sorted(out)


def slot_status(date, timeout=10):
    """Public timeSchedule API. Returns {slot_id: {"time": "HH:MM-HH:MM", "avail": bool}}.
    Available (○) = isPublish and not isTemporaryClosure and displayStockStatus in (1, 2) (same rule as cartd)."""
    url = f"https://{HOST}/api/ticket/purchase/timeSchedule?target_date={date}"
    req = urllib.request.Request(url, headers=HDR)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if r.status != 200:
            raise HTTPErr(r.status)
        data = json.loads(r.read())["data"]
    out = {}
    for k, sl in (data.get("timeSchedules") or {}).items():
        sid = str(sl.get("timeScheduleId", k))
        avail = bool(sl.get("isPublish")) and not sl.get("isTemporaryClosure") and sl.get("displayStockStatus") in (1, 2)
        out[sid] = {"time": f"{str(sl.get('startTime', ''))[:5]}-{str(sl.get('endTime', ''))[:5]}", "avail": avail}
    return out


def _mask(text):
    t = str(text)
    for k in (os.environ.get("PUSHOVER_USER_KEY", ""), os.environ.get("PUSHOVER_APP_TOKEN", "")):
        if k and len(k) >= 8:
            t = t.replace(k, "***")
    return t


def pushover_params(items, detected_at_aedt):
    """items: list of (date, slot_text). Payload WITHOUT secrets."""
    by_date = {}
    for d, sl in items:
        by_date.setdefault(d, []).append(sl)
    lines = []
    for d in sorted(by_date):
        slots = ", ".join(sorted(set(by_date[d])))
        lines.append(f"{d[5:].replace('-', '/')}: {slots}")
    msg = ("空き: " + " / ".join(lines) + "\n"
           f"検知 {detected_at_aedt} AEDT\n"
           "大人2枚必要（ユイトさん＋Haihua Wang）。仮押さえ→電話認証→支払いの順。")
    return {
        "title": PUSHOVER_TITLE,
        "message": msg,
        "priority": "2",
        "retry": "30",
        "expire": "1800",
        "sound": "persistent",
        "url": CALENDAR_URL,
        "url_title": "カレンダーを開く",
    }


def send_pushover(items, detected_at_aedt):
    """Never raises. Returns True if sent (or dry-run). Logs status only, never keys."""
    try:
        params = pushover_params(items, detected_at_aedt)
        if PUSHOVER_DRY_RUN:
            log("PUSHOVER DRY-RUN (not sent) payload without secrets: " + json.dumps(params, ensure_ascii=False))
            return True
        user = os.environ.get("PUSHOVER_USER_KEY", "")
        token = os.environ.get("PUSHOVER_APP_TOKEN", "")
        if not user or not token:
            log("PUSHOVER skipped: secrets not in env")
            return False
        body = urllib.parse.urlencode({"token": token, "user": user, **params}).encode()
        req = urllib.request.Request(PUSHOVER_API, data=body, method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=8) as r:
            resp = json.loads(r.read() or b"{}")
            ok = r.status == 200 and resp.get("status") == 1
            log(f"PUSHOVER sent http={r.status} status={resp.get('status')} receipt={'yes' if resp.get('receipt') else 'no'}")
            return ok
    except urllib.error.HTTPError as e:
        log(f"PUSHOVER error http={e.code}")
        return False
    except Exception as e:
        log(f"PUSHOVER error {type(e).__name__}: {_mask(e)}")
        return False


def load_state():
    try:
        with open(STATE_PATH) as f:
            s = json.load(f)
        if isinstance(s, dict) and "notified" in s:
            return s
    except Exception:
        pass
    return {"initialized": False, "open_dates": [], "notified": {}}


def save_state(state, heartbeat):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, STATE_PATH)
    tmp = HEARTBEAT_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(heartbeat, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, HEARTBEAT_PATH)
    script = os.environ.get("PERSIST_SCRIPT", "").strip()
    if script:
        r = subprocess.run(["bash", script], capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            err = (r.stderr or r.stdout or "").strip().replace("\n", " ")[:400]
            log(f"persist_state failed rc={r.returncode} err={err}")
        elif r.stdout.strip():
            log(r.stdout.strip())


def post_webhook(payload):
    if not WEBHOOK_URL or not WEBHOOK_SECRET:
        raise RuntimeError("WEBHOOK_URL or WEBHOOK_SECRET missing; not sending")
    body = json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(
        WEBHOOK_URL,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + WEBHOOK_SECRET,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status
    except urllib.error.HTTPError as e:
        code = e.code
        try:
            e.read()
        except Exception:
            pass
        return code


def send_webhook(payload, tag):
    for attempt in (1, 2, 3):
        try:
            st = post_webhook(payload)
            log(f"webhook[{tag}] http={st} sent_at={ts()} sent_at_aedt={ts_mel()}")
            return st
        except Exception as e:
            log(f"webhook[{tag}] error #{attempt} type={type(e).__name__}: {e}")
            time.sleep(1.5)
    return None


def slot_payload(dates, detected_at):
    return {
        "event": "nintendo_museum_slot_open",
        "test": False,
        "held_by_external": True,
        "source": "github_actions_external_poller",
        "dates": dates,
        "detected_at": detected_at,
        "sent_at": ts(),
        "cart": {
            "status": "EXTERNAL_OPEN",
            "detail": ("open date(s) seen by always-on GitHub Actions poller; "
                       "box may be suspended; run hold_now.sh immediately; "
                       "do not pay, do not open QR"),
            "path": "external",
            "held_by_external": True,
        },
    }


def test_payload():
    return {
        "event": "nintendo_museum_health",
        "status": "EXTERNAL_POLLER_TEST",
        "test": True,
        "held_by_external": True,
        "source": "github_actions_external_poller",
        "dates": [],
        "detail": "TEST only — ignore. Do not hold, do not pay, do not open QR.",
        "detected_at": ts(),
        "sent_at": ts(),
        "cart": {
            "status": "TEST",
            "detail": "external poller connectivity test; do not hold, do not pay, do not open QR",
            "path": "external",
            "held_by_external": True,
        },
    }


def heartbeat_doc(open_, lats, status, extra=None):
    doc = {
        "last_poll_ok_at": ts() if status == 200 else None,
        "last_poll_ok_at_aedt": ts_mel() if status == 200 else None,
        "last_http_status": status,
        "interval_s": INTERVAL,
        "last_latency_ms": lats,
        "open_dates": open_,
        "window": [WIN_START, WIN_END],
        "run_id": os.environ.get("GITHUB_RUN_ID", ""),
        "source": "github_actions_external_poller",
        "updated_at": ts(),
        "updated_at_aedt": ts_mel(),
    }
    if extra:
        doc.update(extra)
    return doc


def maybe_test_webhook():
    flag = os.environ.get("TEST_WEBHOOK", "").strip().lower()
    if flag not in ("1", "true", "yes"):
        return
    log("sending TEST webhook (health/EXTERNAL_POLLER_TEST, dates=[], test=true)")
    st = send_webhook(test_payload(), "EXTERNAL_POLLER_TEST")
    if st != 200:
        log(f"TEST webhook did not return 200 (got {st}); continuing to poll")
        # Do not exit hard: still want the poller/API check to run.


# ---------------- Pushover slot alerting ----------------
_po = {"slot_cache": {}, "last_slot_fetch": 0.0, "date_avail": {}}

def po_tick(state, cur_list, cals):
    """Alert (Pushover emergency) once per date+slot opening in the window.
    state["po_sent"] = {key: {"at": iso, "slot": text}} persisted on watch-state -> survives run handoffs.
    A key is removed (re-armed) only when that slot/date is observed closed again."""
    sent = state.setdefault("po_sent", {})
    cur = set(cur_list)
    targets = sorted(set(window_dates(cals)) | cur)
    dirty = False

    # 1) slot-level lookup (only while something could be open? -> check all business days in window, throttled)
    now_m = time.time()
    slot_ok_dates = set()
    if targets and (now_m - _po["last_slot_fetch"] >= SLOT_REFRESH_S or (cur and not _po["slot_cache"])):
        _po["last_slot_fetch"] = now_m
        res = {}
        def work(d):
            try:
                res[d] = slot_status(d)
            except Exception as e:
                res[d] = e
        ths = [threading.Thread(target=work, args=(d,), daemon=True) for d in targets]
        [t.start() for t in ths]; [t.join(12) for t in ths]
        for d, r in res.items():
            if isinstance(r, dict):
                _po["slot_cache"][d] = r
            else:
                log(f"slot lookup failed {d}: {type(r).__name__}")
    for d in targets:
        if d in _po["slot_cache"]:
            slot_ok_dates.add(d)

    # 2) build currently-available keys
    avail = {}   # key -> (date, slot text)
    for d in targets:
        slots = _po["slot_cache"].get(d)
        if slots is not None:
            for sid, sl in slots.items():
                if sl["avail"]:
                    avail[f"{d}|{sid}"] = (d, sl["time"])
        if d in cur:
            # date-level open (calendar ○). If no slot is known available, alert at date level.
            if not any(k.startswith(d + "|") for k in avail):
                avail[f"{d}|date"] = (d, "時間帯不明（日付単位で空き）")

    # 3) re-arm keys whose slot/date is closed again (only on fresh observation)
    for key in list(sent):
        d, _, sid = key.partition("|")
        if d not in targets:
            continue
        if sid == "date":
            closed = d not in cur
        else:
            slots = _po["slot_cache"].get(d)
            closed = slots is not None and (sid not in slots or not slots[sid]["avail"])
        if closed:
            log(f"PUSHOVER re-arm (closed again): {key}")
            sent.pop(key, None); dirty = True

    # 4) new openings
    new = sorted(k for k in avail if k not in sent)
    if new:
        items = [avail[k] for k in new]
        det = ts_mel()
        log(f"PUSHOVER new open keys: {new}")
        if send_pushover(items, det):
            for k in new:
                sent[k] = {"at": det, "slot": avail[k][1], "dry_run": PUSHOVER_DRY_RUN}
            dirty = True
    return dirty


def main():
    once = os.environ.get("ONCE", "").strip().lower() in ("1", "true", "yes")
    deadline = time.time() + (30 if once else RUN_SECONDS)
    state = load_state()
    notified = dict(state.get("notified") or {})
    last_persist = 0.0
    maybe_test_webhook()

    log(f"start once={once} interval={INTERVAL}s window={WIN_START}..{WIN_END} "
        f"initialized={bool(state.get('initialized'))} "
        f"known_notified={sorted(notified)} "
        f"run_seconds={0 if once else RUN_SECONDS}")

    fails = 0
    wait = INTERVAL
    last_lats, last_status, last_open = {}, None, []

    while time.time() < deadline:
        t0 = time.time()
        try:
            cur_list, lats, status, cals = open_dates(with_cals=True)
            cur = set(cur_list)
            # 2026-12-10 speed: the box-wake webhook for NEW dates goes out FIRST, in parallel with the Pushover tick
            # (was: after the slot lookups + Pushover POST). Result is applied to `notified` below.
            early = {}
            early_new = sorted(d for d in cur if d not in notified) if state.get("initialized") else []
            wh_thread = None
            if early_new:
                early["dates"] = early_new
                early["detected_at"] = ts()
                def _wh():
                    early["status"] = send_webhook(slot_payload(early_new, early["detected_at"]), "slot_open/EXTERNAL_OPEN")
                wh_thread = threading.Thread(target=_wh, daemon=True)
                wh_thread.start()
            po_dirty = False
            try:
                po_dirty = po_tick(state, cur_list, cals)
            except Exception as e:
                log(f"PUSHOVER tick error (ignored) {type(e).__name__}: {_mask(e)}")
            if wh_thread is not None:
                wh_thread.join(50)
            fails = 0
            wait = INTERVAL
            last_lats, last_status, last_open = lats, status, cur_list
            detected_at = ts()
            log(f"poll ok status={status} latency_ms={lats} open={cur_list}")

            if not state.get("initialized"):
                for d in cur:
                    notified.setdefault(d, "seeded:" + detected_at)
                state["initialized"] = True
                state["open_dates"] = cur_list
                state["notified"] = notified
                state["seeded_at"] = detected_at
                log(f"seeded already-open dates (no notify): {cur_list}")
                save_state(state, heartbeat_doc(cur_list, lats, status, {"seeded": True}))
                last_persist = time.time()
            else:
                for d in list(notified):
                    if d not in cur:
                        log(f"date closed, re-arming: {d}")
                        notified.pop(d, None)
                new = sorted(d for d in cur if d not in notified)
                state["open_dates"] = cur_list
                if new:
                    log(f"NEW open dates: {new}")
                    if early.get("dates") == new:
                        st = early.get("status")          # already sent in parallel above
                        detected_at = early.get("detected_at", detected_at)
                    else:
                        st = send_webhook(slot_payload(new, detected_at), "slot_open/EXTERNAL_OPEN")
                    if st == 200:
                        for d in new:
                            notified[d] = detected_at
                    else:
                        log("webhook failed; will retry these dates on the next successful poll")
                state["notified"] = notified
                if new or po_dirty or (time.time() - last_persist >= 180):
                    save_state(state, heartbeat_doc(cur_list, lats, status))
                    last_persist = time.time()
        except Exception as e:
            fails += 1
            code = getattr(e, "code", None)
            ra = getattr(e, "retry_after", None)
            last_status = code or last_status
            if code in (403, 429):
                wait = 60 if fails == 1 else min(300, 60 * fails)
                try:
                    if ra:
                        wait = max(wait, int(float(ra)))
                except Exception:
                    pass
            else:
                wait = min(300, 8 * (2 ** min(fails, 5)))
            log(f"poll error #{fails} {type(e).__name__} {e} -> next in {int(wait)}s")
            # Keep last good heartbeat timestamp; record the error so health can see activity.
            if time.time() - last_persist >= 180:
                hb = heartbeat_doc(last_open, last_lats, last_status or 0,
                                   {"last_error": f"{type(e).__name__}: HTTP {code}" if code else type(e).__name__,
                                    "last_error_at": ts()})
                # last_poll_ok_at stays from previous good poll if we pass last status != 200
                # Restore last good ok timestamp from existing heartbeat if present.
                try:
                    prev = json.load(open(HEARTBEAT_PATH))
                    hb["last_poll_ok_at"] = prev.get("last_poll_ok_at")
                    hb["last_poll_ok_at_aedt"] = prev.get("last_poll_ok_at_aedt")
                except Exception:
                    pass
                hb["last_http_status"] = code or hb.get("last_http_status")
                save_state(state, hb)
                last_persist = time.time()

        if once:
            break
        leftover = deadline - time.time()
        if leftover <= 0:
            break
        time.sleep(max(0.2, min(wait - (time.time() - t0), leftover)))

    # Final persist so the next run / health check sees a fresh heartbeat.
    if last_status == 200 and state.get("initialized"):
        save_state(state, heartbeat_doc(last_open, last_lats, last_status, {"shutdown": True}))
        log("final state persisted")
    log("exit")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("interrupted")
        sys.exit(130)
