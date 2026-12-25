#!/usr/bin/env python3
"""
pg_book.py — PerfectGym "The Kallang" slot snipe + booking, console mode.

Follows the canonical wizard flow documented in the klgbook repo generator
(index.html + README.md):

  1. POST Auth/Login                    -> CpAuthToken JWT
  2. POST FacilityBookings/FacilityCalendar/GetDailySchedule
                                        -> find Bookable target slot
  3. GET  FacilityBookings/<wizard>/Start?clubId&zoneTypeId&date&startDate
                                        -> wizard session id + auto ruleId
  4. POST FacilityBookings/WizardSteps/SetFacilityBookingDetailsWizardStep/Next
                                        -> returns Data.RuleId (auto)
  5. POST FacilityBookings/WizardSteps/ChooseBookingRuleStep/Next
       { ruleId, OtherCalendarEventBookedAtRequestedTime:false,
         HasUserRequiredProducts:false }
                                        -> BOOKED (Data.FacilityBooking / Redirect)

The product gate is bypassed at the API layer via HasUserRequiredProducts:false —
no browser, no captcha, no "book anyway" UI. Mode "A": fire booking and stop;
payment is completed manually in the portal within 15 min.

Config: pg_book.config.json (falls back to pg_snipe.config.json)
"""

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

BASE = "https://thekallang.perfectgym.com/clientportal2"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

SCRIPT_DIR = Path(__file__).resolve().parent
TOKEN_CACHE = SCRIPT_DIR / "pg_token_cache.json"


# ----------------------------------------------------------------- config
def load_config():
    for name in ("pg_book.config.json", "pg_snipe.config.json"):
        p = SCRIPT_DIR / name
        if p.exists():
            with open(p) as f:
                return json.load(f)
    sys.exit("No config file found (pg_book.config.json or pg_snipe.config.json)")


# ----------------------------------------------------------------- auth
def _load_cached_token():
    if TOKEN_CACHE.exists():
        try:
            d = json.loads(TOKEN_CACHE.read_text())
            tok = d.get("token")
            exp = d.get("expiry", 0)
            if tok and isinstance(exp, (int, float)) and time.time() < exp:
                return tok
        except Exception:
            pass
    return None


def _save_token(tok, ttl=86400):
    TOKEN_CACHE.write_text(json.dumps({"token": tok, "expiry": time.time() + ttl}))


def api_headers(tok):
    return {
        "User-Agent": UA,
        "Content-Type": "application/json",
        "Authorization": f"Bearer {tok}",
        "CP-LANG": "en",
        "CP-MODE": "0",
        "Origin": "https://thekallang.perfectgym.com",
        "Referer": "https://thekallang.perfectgym.com/clientportal2/",
    }


def login(cfg, retries=3):
    """POST Auth/Login. Returns (token, session)."""
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Content-Type": "application/json"})

    cached = _load_cached_token()
    if cached:
        s.headers["Authorization"] = f"Bearer {cached}"
        try:
            r = s.post(f"{BASE}/FacilityBookings/FacilityCalendar/GetDailySchedule",
                       json={"clubId": cfg["clubId"], "date": "2027-01-02",
                             "zoneTypeId": str(cfg["zoneTypeId"]), "daysInWeek": 3},
                       timeout=15)
            if r.status_code == 200:
                log("Reusing cached token.")
                return s, cached
        except Exception:
            pass
        del s.headers["Authorization"]

    for attempt in range(retries):
        r = s.post(f"{BASE}/Auth/Login", json={
            "Login": cfg["email"], "Password": cfg["password"], "RememberMe": False,
        }, timeout=30)
        if r.status_code == 200:
            break
        wait = 5 * (attempt + 1)
        log(f"Login attempt {attempt+1} failed ({r.status_code}); retrying in {wait}s")
        time.sleep(wait)
    else:
        raise SystemExit(f"Login failed after {retries} attempts: {r.text[:200]}")

    tok = None
    for c in s.cookies:
        if c.name == "CpAuthToken":
            tok = c.value
    if not tok:
        raise SystemExit("Login 200 but no CpAuthToken cookie")
    s.headers["Authorization"] = f"Bearer {tok}"
    _save_token(tok)
    return s, tok


# ----------------------------------------------------------------- schedule
def get_daily_schedule(session, cfg, date):
    payload = {"clubId": cfg["clubId"], "date": date,
               "zoneTypeId": str(cfg["zoneTypeId"]), "daysInWeek": 3}
    r = session.post(f"{BASE}/FacilityBookings/FacilityCalendar/GetDailySchedule",
                     json=payload, timeout=30)
    r.raise_for_status()
    j = r.json()
    return j.get("CalendarData", []) if isinstance(j, dict) else j


def find_open_slot(schedule, slot_time):
    for e in schedule:
        st = e.get("StartTime", "")
        if slot_time in st and e.get("Status") == "Bookable":
            return e
    return None


# ----------------------------------------------------------------- logging
def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# ----------------------------------------------------------------- wizard
def fetch_start(session, cfg, date, slot_time):
    """GET the wizard Start to obtain a session id and auto ruleId."""
    candidates = [
        "FacilityBookings/BuyProductBeforeBookingFacility",
        "FacilityBookings/BookFacility",
    ]
    start_url = f"{BASE}/{candidates[0]}/Start"
    params = {"clubId": cfg["clubId"], "zoneTypeId": cfg["zoneTypeId"],
              "date": date, "startDate": f"{date}T{slot_time}:00"}
    r = session.get(start_url, params=params, headers=api_headers(
        session.headers["Authorization"].split()[1]), timeout=30)
    if r.status_code != 200:
        log(f"wizard Start probe: {r.status_code} — trying next candidate")
        start_url = f"{BASE}/{candidates[1]}/Start"
        r = session.get(start_url, params=params, headers=api_headers(
            session.headers["Authorization"].split()[1]), timeout=30)
    if r.status_code != 200:
        raise SystemExit(f"wizard Start failed: {r.status_code} {r.text[:200]}")
    j = r.json()
    session_id = j.get("SessionId") or j.get("Data", {}).get("SessionId")
    rule_id = j.get("Data", {}).get("RuleId")
    return session_id, rule_id, candidates[0]


def set_details(session, cfg, session_id, rule_id, slot_time, duration=60):
    """Step: SetFacilityBookingDetailsWizardStep/Next — returns RuleId."""
    url = f"{BASE}/FacilityBookings/WizardSteps/SetFacilityBookingDetailsWizardStep/Next"
    payload = {
        "UserId": None,  # filled from login response / cfg
        "ZoneId": cfg["zoneTypeId"],
        "StartTime": slot_time,
        "RequiredNumberOfSlots": None,
        "Duration": duration,
    }
    r = session.post(url, json=payload, headers=api_headers(
        session.headers["Authorization"].split()[1]), timeout=30)
    if r.status_code != 200:
        log(f"SetDetails failed: {r.status_code} {r.text[:150]}")
        return None
    j = r.json()
    new_rule = j.get("Data", {}).get("RuleId")
    return new_rule or rule_id


def choose_rule(session, cfg, session_id, rule_id, slot_time):
    """Step: ChooseBookingRuleStep/Next — the booking itself."""
    url = f"{BASE}/FacilityBookings/WizardSteps/ChooseBookingRuleStep/Next"
    payload = {
        "ruleId": rule_id,
        "OtherCalendarEventBookedAtRequestedTime": False,
        "HasUserRequiredProducts": False,   # product-gate bypass (per repo)
    }
    r = session.post(url, json=payload, headers=api_headers(
        session.headers["Authorization"].split()[1]), timeout=30)
    log(f"ChooseRule: {r.status_code}")
    if r.status_code == 200:
        try:
            j = r.json()
            log(f"  response: {json.dumps(j)[:400]}")
            return j
        except Exception:
            log(f"  body: {r.text[:400]}")
    else:
        log(f"  body: {r.text[:400]}")
    return None


# ----------------------------------------------------------------- main
def book_live(cfg, date, slot_time, dry_run=False):
    session, tok = login(cfg)
    log(f"Auth OK. Polling for {date} {slot_time} ...")

    # Poll for the slot to become Bookable
    while True:
        schedule = get_daily_schedule(session, cfg, date)
        slot = find_open_slot(schedule, slot_time)
        if slot:
            log(f"Slot {slot_time} is OPEN. Firing booking...")
            break
        time.sleep(cfg.get("pollIntervalS", 1.0))

    if dry_run:
        log("dry-run: slot confirmed open. Exiting.")
        return

    session_id, rule_id, wizard_path = fetch_start(session, cfg, date, slot_time)
    log(f"wizard: {wizard_path} | session={session_id} | rule={rule_id}")

    rule_id = set_details(session, cfg, session_id, rule_id, slot_time) or rule_id
    log(f"ruleId resolved: {rule_id}")

    result = choose_rule(session, cfg, session_id, rule_id, slot_time)
    if result and (result.get("Redirect") or result.get("Data", {}).get("Booked")
                   or result.get("Data", {}).get("FacilityBooking")):
        log("*** BOOKED ***")
        out = SCRIPT_DIR / "pg_book_last_capture.json"
        out.write_text(json.dumps(result, indent=2))
        log(f"Saved capture to {out}")
        return result
    log("Booking not confirmed. Manual fallback needed.")
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="Target date YYYY-MM-DD (overrides config)")
    ap.add_argument("--slot", help="Target slot HH:MM (overrides config)")
    ap.add_argument("--dry-run", action="store_true", help="Report slot open, don't book")
    args = ap.parse_args()

    cfg = load_config()
    date = args.date or cfg.get("date", "2027-01-02")
    slot = args.slot or cfg.get("slot", "12:00")
    dry_run = args.dry_run or cfg.get("dryRun", False)

    log(f"Target: {date} {slot} | club={cfg['clubId']} zone={cfg['zoneTypeId']} "
        f"| dryRun={dry_run}")
    book_live(cfg, date, slot, dry_run=dry_run)


if __name__ == "__main__":
    main()