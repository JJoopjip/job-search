#!/usr/bin/env python3
"""Grade the not-yet-screened shortlist with a headless Claude run, then merge into data/screening.json.

Model is a fast one (GRADE_MODEL, default "sonnet"), batches of 15, no daily cap (GRADE_CAP>0 sets one). Runs on the
subscription, so there is no per-batch dollar limit; if a usage limit is hit the run stops and the rest resumes next run. Claude may only Read and Write files (acceptEdits keeps writes inside this project folder). No shell, no web.
Nothing to grade -> exits without calling Claude (no cost).
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).parent.resolve()
D = ROOT / "data"
MODEL = os.environ.get("GRADE_MODEL", "sonnet")
CAP = int(os.environ.get("GRADE_CAP", "0"))  # 0 = no cap: grade everything waiting, newest first; leftovers resume next run
BATCH = 15
REGRADE_DESC = 3500  # characters of description sent to the grader (also used by on-demand regrade in server.py)
# Grading only runs overnight so it does not eat the daytime usage allowance. GRADE_ANYTIME=1 overrides (manual runs).
WINDOW = (0, 6)  # local hours [start, end)


def overnight():
    return WINDOW[0] <= datetime.now().hour < WINDOW[1]


def in_window():
    return overnight() or os.environ.get("GRADE_ANYTIME") == "1"


# Daytime (forced) grading is capped per 5-hour session. The CLI reports cost, not plan percent, so the cap is a dollar
# budget (list-price equivalent) meant to be ~15% of one session. It is a guess: tune DAY_BUDGET_USD to your plan.
DAY_BUDGET = float(os.environ.get("DAY_BUDGET_USD", "1.50"))
SESSION_SECS = 5 * 3600
USAGE = D / "day_usage.json"


def day_spent():
    try:
        rows = json.loads(USAGE.read_text())
    except (OSError, ValueError):
        return 0.0
    now = time.time()
    return sum(r["cost"] for r in rows if now - r["t"] < SESSION_SECS)


def day_record(cost):
    try:
        rows = json.loads(USAGE.read_text())
    except (OSError, ValueError):
        rows = []
    now = time.time()
    rows = [r for r in rows if now - r["t"] < SESSION_SECS] + [{"t": now, "cost": cost}]
    USAGE.write_text(json.dumps(rows))


KEEP = ("url", "company", "title", "location", "market", "posted", "via", "source", "desc", "desc_truncated",
        "workplace", "industry", "eligibility", "seniority", "age", "title_match")

PROMPT = """You are grading job postings for one candidate. Work only with files; do not browse.
1. Read {root}/RUBRIC.md (grading rules) and, if it exists, {root}/RUBRIC.private.md (extra private rules) and {root}/master.yaml (the candidate's facts: never invent or assume facts).
2. Read {root}/data/grade_example.json (the exact output shape of one graded job).
3. Read {root}/data/grade_in.json (jobs to grade).
4. Write {root}/data/screening_new_daily_{n}.json as {{"jobs":[...]}} with exactly one graded entry per input job, same
   order. Copy url, company, title, location, market, posted and via from the input verbatim. Follow the example's fields
   (grade A-F with +/-, verdict, one_line, jd_summary, requirements_seen, coverage, gaps, eligibility, eligibility_note,
   profile, tailor_with, why{{level,skills,domain}}, pr_fit, pr_reason; follow RUBRIC.private.md for pr_fit). Verdict: apply = B- or better with no blocker, stretch = C+ to C,
   skip = below or blocked. Jobs with title_only evidence (alert cards) are graded from title/company/location and say so.
   If a job is blocked by a hard eligibility blocker, set eligibility to "blocked" with the reason.
Write valid JSON only in that file. Do not write anywhere else. Reply with one line: the number of jobs graded."""


def main():
    if not in_window():
        print(f"grade_daily: outside the {WINDOW[0]:02d}:00-{WINDOW[1]:02d}:00 grading window; skipping (set GRADE_ANYTIME=1 to force)")
        return 0
    sl = json.loads((D / "shortlist.json").read_text()).get("jobs", [])
    if CAP:
        sl = sl[:CAP]
    if not sl:
        print("grade_daily: nothing to grade")
        return 0
    if not (ROOT / "master.yaml").exists():
        print("grade_daily: master.yaml missing")
        return 1
    scr = json.loads((D / "screening.json").read_text())["jobs"]
    ex = next((j for j in scr if j.get("gaps") and j.get("coverage") and j.get("why")), scr[0])
    (D / "grade_example.json").write_text(json.dumps(ex, indent=1))
    total = 0
    for n, i in enumerate(range(0, len(sl), BATCH)):
        if not in_window():
            print("grade_daily: grading window closed; the rest resumes tonight.")
            break
        if not overnight() and day_spent() >= DAY_BUDGET:
            print(f"grade_daily: daytime budget used (${day_spent():.2f} of ${DAY_BUDGET:.2f} this session); the rest waits.")
            break
        batch = [{k: j[k] for k in KEEP if k in j} for j in sl[i:i + BATCH]]
        # long descriptions are trimmed; the grader needs requirements, not the whole posting
        for j in batch:
            j["desc"] = (j.get("desc") or "")[:REGRADE_DESC]
        (D / "grade_in.json").write_text(json.dumps({"jobs": batch}, indent=1))
        out = D / f"screening_new_daily_{n}.json"
        out.unlink(missing_ok=True)
        cmd = ["claude", "-p", PROMPT.format(root=ROOT, n=n), "--model", MODEL, "--permission-mode", "acceptEdits",
               "--allowedTools", "Read", "Write", "--disallowedTools", "Bash", "WebFetch", "WebSearch",
               "--no-session-persistence", "--output-format", "json"]
        try:
            r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=1500)
        except subprocess.TimeoutExpired:
            print(f"batch {n}: timed out; skipped (will retry next run)")
            out.unlink(missing_ok=True)
            continue
        try:
            res = json.loads(r.stdout)
            r.stdout = str(res.get("result", ""))
            if not overnight():
                day_record(float(res.get("total_cost_usd") or 0))
        except ValueError:
            pass
        print(f"batch {n}: exit {r.returncode}; {r.stdout.strip()[:120]}")
        said = (r.stdout + r.stderr).lower()
        try:
            got = json.loads(out.read_text())["jobs"]
            ok = len(got) == len(batch) and all(g.get("url") for g in got)
        except (OSError, ValueError, KeyError):
            ok = False
        if not ok:
            print(f"batch {n}: output missing or invalid; skipped (will retry next run)")
            out.unlink(missing_ok=True)
            if "limit" in said or "usage" in said or "rate" in said:
                print("grade_daily: usage limit reached; stopping. The rest resumes on the next run.")
                break
            continue
        total += len(got)
        # merge right away so progress survives a later failure or a stopped run
        subprocess.run([sys.executable, str(ROOT / "merge_screening.py")], cwd=str(ROOT), check=False)
        out.unlink(missing_ok=True)
    (D / "grade_in.json").unlink(missing_ok=True)
    print(f"grade_daily: graded {total} of {len(sl)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
