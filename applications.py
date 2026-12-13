#!/usr/bin/env python3
"""Read application emails (confirmations, rejections) from the Gmail inbox and update the job board.

  applied   : "thank you for applying" / "your application was sent" -> the matching job is marked APPLIED.
              If the job is not on the board, a card is created for it (data/mail_jobs.json) and marked applied.
  rejected  : "unfortunately / not moving forward / other candidates" -> the matching job is marked REJECTED.
  interview : recorded as a note on the job (status stays applied).

SAFETY: read-only. Only messages from the last N days that match job-application keywords are opened. Nothing is
sent, labeled, trashed or deleted. Email bodies are not stored: only sender, subject, date and a status.
Tokens: rules in plain Python decide most emails (free). Only emails the rules cannot read go to a fast Claude model
(subject + first 1200 characters), capped at MAX_AI per run.

  python applications.py --selftest          # rule tests on fake emails, no Gmail
  python applications.py --run [--days 14] [--dry]
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).parent.resolve()
DATA = Path(os.environ.get("JOBS_DATA_DIR", ROOT / "data")).resolve()
MODEL = os.environ.get("APPS_MODEL", "haiku")
MAX_AI = int(os.environ.get("APPS_MAX_AI", "20"))

GMAIL_QUERY = ('({days}) -in:trash -in:spam ("your application" OR "thank you for applying" OR "application received" '
               'OR "application was sent" OR "application to" OR "applying to" OR "thanks for applying" OR "unfortunately" '
               'OR "not moving forward" OR "other candidates" OR "regret to inform" OR "indeed application" '
               'OR "interview" OR "application status")')
# Senders that are job-alert digests, never application mail.
ALERT_SENDERS = ("jobalerts-noreply@linkedin.com", "jobalert.indeed.com", "jobs-listings@linkedin.com",
                 "invitations@linkedin.com", "messages-noreply@linkedin.com", "news")
ALERT_SUBJECT = re.compile(r"(job alert|jobs? for you|new jobs?|recommended|jobs similar|is hiring|similar to)", re.I)

REJECT = re.compile(r"(unfortunately|not (?:be )?moving forward|will not be moving|other candidates|regret to inform|"
                    r"not (?:been )?selected|decided not to (?:move|proceed)|no longer (?:under )?consider|"
                    r"position has been filled|pursue other|not a match|will not proceed)", re.I)
INTERVIEW = re.compile(r"(schedule (?:a|an|your)? ?(?:call|interview|time)|invite you to (?:an? )?(?:interview|phone|video)|"
                       r"interview (?:invitation|invite|request)|would like to (?:speak|interview|meet)|next steps|"
                       r"assessment|availability for)", re.I)
APPLIED = re.compile(r"(thank(?:s| you) for (?:applying|your (?:application|interest))|application (?:was )?(?:sent|received|submitted)|"
                     r"we(?:'ve| have)? received your application|you(?:'ve| have)? applied|indeed application|"
                     r"successfully (?:applied|submitted)|your application (?:to|for|was))", re.I)

SUFFIX = re.compile(r"\b(inc|incorporated|ltd|limited|llc|corp|corporation|co|company|canada|canadian|thailand|group|"
                    r"the|plc|gmbh|lp|usa|us|holdings)\b")


def norm(s):
    return re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower()).strip()


def ckey(s):
    return " ".join(SUFFIX.sub(" ", norm(s)).split())


def words(s):
    return {w for w in norm(s).split() if len(w) > 2 and w not in ("the", "and", "for", "with")}


def jid(url, title):
    return hashlib.sha1((url + "\n" + title.lower().strip()).encode()).hexdigest()[:16]


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.skip += 1
        elif tag in ("br", "p", "div", "tr", "li", "h1", "h2", "h3"):
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head"):
            self.skip = max(0, self.skip - 1)

    def handle_data(self, d):
        if not self.skip:
            self.out.append(d)


def text_of(html):
    p = _Text()
    p.feed(html)
    lines = [" ".join(x.split()) for x in "".join(p.out).splitlines()]
    return "\n".join(x for x in lines if x)


# ------------------------------------------------------------------------------------------- rules
def classify(subject, sender, body):
    """(kind, company, title) from rules. kind in applied/rejected/interview/other; company/title may be ''."""
    head = f"{subject}\n{body[:3000]}"
    kind = "other"
    if REJECT.search(head) and not re.search(r"unfortunately,? (?:there|we were unable to (?:submit|process))", head, re.I):
        kind = "rejected"
    elif INTERVIEW.search(subject) or (INTERVIEW.search(head) and not APPLIED.search(subject)):
        kind = "interview"
    elif APPLIED.search(head):
        kind = "applied"
    company, title = "", ""
    s = subject.strip()
    if "linkedin.com" in sender:
        m = re.match(r"your application was sent to (.+)$", s, re.I)
        if m:
            company = m.group(1).strip()
            lines = body.splitlines()
            for i, ln in enumerate(lines):
                if re.search(r"your application was sent to", ln, re.I) and i + 1 < len(lines):
                    title = lines[i + 1].strip()
                    break
        m = re.match(r"your application to (.+?) at (.+)$", s, re.I)
        if m:
            title, company = m.group(1).strip(), m.group(2).strip()
    if "indeed" in sender:
        m = re.match(r"indeed application:\s*(.+)$", s, re.I)
        if m:
            title = m.group(1).strip()
    m = re.search(r"(?:applying|application) (?:to|for) (?:the )?(.+?) (?:at|with|position at) (.+?)(?:[!.\n]|$)", s, re.I)
    if m and not title:
        title, company = m.group(1).strip(), m.group(2).strip()
    m = re.search(r"(?i:thank(?:s| you) for applying (?:to|at|with)|application (?:to|at|with)) ([A-Z][\w&.,' -]{1,40})", s)
    if m and not company:
        company = m.group(1).strip(" -.,")
    return kind, company, title


# ------------------------------------------------------------------------------------------- Claude (leftovers)
def ask_claude(subject, sender, body):
    prompt = ("Classify one email about a job application. Reply with JSON only: "
              '{"kind":"applied|rejected|interview|other","company":"","title":""}. '
              "applied = confirmation the candidate's application was received/sent; rejected = they will not proceed; "
              "interview = invite to talk/interview/assessment; other = anything else (newsletters, job alerts, recruiting "
              "spam). Leave company/title empty if not stated.\n\n"
              f"From: {sender}\nSubject: {subject}\n\n{body[:1200]}")
    cmd = ["claude", "-p", prompt, "--model", MODEL, "--disallowedTools", "Bash", "Read", "Write", "Edit", "WebFetch",
           "WebSearch", "--no-session-persistence", "--output-format", "json"]
    try:
        r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        res = str(json.loads(r.stdout).get("result", ""))
        m = re.search(r"\{.*\}", res, re.S)
        d = json.loads(m.group(0))
        if d.get("kind") in ("applied", "rejected", "interview", "other"):
            return d["kind"], str(d.get("company", ""))[:80], str(d.get("title", ""))[:160]
    except Exception as e:  # noqa: BLE001
        print(f"  claude classify failed: {str(e)[:80]}")
    return None


# ------------------------------------------------------------------------------------------- matching
def match(jobs, company, title, blob, decisions, head=""):
    """Return (job, reason). Needs the company; a stated title must overlap, an unstated one needs a single candidate."""
    ck = ckey(company) if company else ""
    cands = []
    for j in jobs:
        jk = ckey(j.get("company", ""))
        if not jk:
            continue
        if (ck and (ck == jk or ck in jk or jk in ck)) or (not ck and len(jk) > 3 and re.search(r"\b" + re.escape(jk) + r"\b", ckey(head))):
            cands.append(j)
    if not cands:
        return None, "no company match"
    if title:
        tw = words(title)
        best = max(cands, key=lambda j: len(tw & words(j["title"])) / max(1, len(tw | words(j["title"]))))
        sim = len(tw & words(best["title"])) / max(1, len(tw | words(best["title"])))
        return (best, "ok") if sim >= 0.5 else (None, f"company matches but title differs ({sim:.2f})")
    def named_in_text(j):  # the role must be visible in the email, else it may be a different job at that company
        jw = words(j["title"])
        return bool(jw) and len(jw & words(blob)) / len(jw) >= 0.6
    cands = [j for j in cands if named_in_text(j)] or []
    if not cands:
        return None, "company matches but the email does not mention the role"
    if len(cands) == 1:
        return cands[0], "ok"
    mine = [j for j in cands if (decisions.get(jid(j["url"], j["title"])) or {}).get("status") in ("applied", "interested")]
    if len(mine) == 1:
        return mine[0], "ok"
    # the email text may still name the title
    named = [j for j in cands if norm(j["title"]) and norm(j["title"]) in norm(blob)]
    if len(named) == 1:
        return named[0], "ok"
    return None, f"{len(cands)} jobs at that company; cannot tell which"


def load(p, default):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return default


def save(p, obj):
    p = Path(p)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1))
    tmp.replace(p)


def apply_kind(kind, job, mail, decisions, when):
    """Update decisions in place per the precedence rules. Returns a short action string or ''."""
    i = jid(job["url"], job["title"])
    cur = (decisions.get(i) or {}).get("status")
    note = {"subject": mail["subject"][:120], "date": mail["date"], "from": mail["sender"]}
    if cur == "removed":
        return ""
    if kind == "applied" and cur in (None, "interested", "archived"):
        decisions[i] = {"status": "applied", "at": mail["date"] + " 00:00", "by": "mail", "mail": note}
        return "applied"
    if kind == "rejected" and cur != "rejected":
        old = decisions.get(i) or {}
        decisions[i] = {"status": "rejected", "at": mail["date"] + " 00:00", "by": "mail", "mail": note,
                        "applied_at": old.get("at") if cur == "applied" else None}
        return "rejected"
    if kind == "interview" and cur in ("applied", "interested") and not (decisions[i].get("interview") if i in decisions else None):
        decisions[i]["interview"] = note
        return "interview note"
    return ""


# ------------------------------------------------------------------------------------------- Gmail
def run(days, dry=False):
    from alerts import gmail_service, html_of
    svc = gmail_service()
    DATA.mkdir(exist_ok=True)
    state = load(DATA / "applications_state.json", {"done": []})
    done = set(state["done"])
    q = GMAIL_QUERY.format(days=f"newer_than:{days}d")
    ids, tok = [], None
    while True:
        r = svc.users().messages().list(userId="me", q=q, maxResults=100, pageToken=tok).execute()
        ids += [m["id"] for m in r.get("messages", [])]
        tok = r.get("nextPageToken")
        if not tok or len(ids) >= 500:
            break
    new = [i for i in ids if i not in done]
    scr = load(DATA / "screening.json", {"jobs": []}).get("jobs", [])
    mjobs = load(DATA / "mail_jobs.json", {"jobs": []})["jobs"]
    decisions = load(DATA / "decisions.json", {})
    before = json.loads(json.dumps(decisions))
    stats = {"seen": len(ids), "new": len(new), "applied": 0, "rejected": 0, "interview": 0, "created": 0,
             "unmatched": 0, "ai": 0}
    log = state.setdefault("log", [])
    for mid in new:
        time.sleep(0.3)
        try:
            msg = svc.users().messages().get(userId="me", id=mid, format="full").execute()
        except Exception as e:  # noqa: BLE001
            if "uota" in str(e):
                print("Gmail quota exceeded; stopping early (progress saved).")
                break
            raise
        hd = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
        subject, sender = hd.get("subject", ""), hd.get("from", "").lower()
        mail = {"subject": subject, "sender": re.sub(r".*<|>.*", "", sender)[:80],
                "date": datetime.fromtimestamp(int(msg["internalDate"]) / 1000).strftime("%Y-%m-%d")}
        done.add(mid)
        if any(s in sender for s in ALERT_SENDERS) or ALERT_SUBJECT.search(subject):
            continue
        body = text_of(html_of(msg["payload"]))
        kind, company, title = classify(subject, sender, body)
        if kind == "other" or (kind in ("applied", "rejected") and not company) or (kind == "applied" and not title):
            if stats["ai"] < MAX_AI:
                stats["ai"] += 1
                got = ask_claude(subject, sender, body)
                if got:
                    kind, company, title = got[0], company or got[1], title or got[2]
        if kind == "other":
            continue
        pool = scr + mjobs
        job, why = match(pool, company, title, f"{subject}\n{body[:1500]}", decisions, head=f"{sender}\n{subject}")
        if not job and kind == "applied" and company and title:
            job = {"url": f"https://mail.google.com/mail/u/0/#all/{mid}", "company": company, "title": title,
                   "location": "", "market": "unknown", "posted": mail["date"], "grade": "", "verdict": "",
                   "via": "mail", "source": "mail", "profile": "", "eligibility": "",
                   "one_line": "Added from an application confirmation email.", "jd_summary": "",
                   "requirements_seen": [], "coverage": [], "gaps": [], "why": {}}
            mjobs.append(job)
            stats["created"] += 1
        if not job:
            stats["unmatched"] += 1
            log.append({"mid": mid, "kind": kind, "subject": subject[:100], "result": f"unmatched: {why}"})
            print(f'  - skipped ({kind}): "{subject[:70]}" from {mail["sender"][:40]} [{why}]')
            continue
        act = apply_kind(kind, job, mail, decisions, mail["date"])
        if act:
            stats["rejected" if act == "rejected" else "interview" if act.startswith("interview") else "applied"] += 1
            log.append({"mid": mid, "kind": kind, "job": f'{job["company"]} | {job["title"]}'[:120], "result": act})
            print(f'  {act}: {job["company"]} | {job["title"]}  <- "{subject[:60]}"')
    if dry:
        print("dry run, nothing saved:", stats)
        return 0
    save(DATA / "mail_jobs.json", {"jobs": mjobs})
    fresh = load(DATA / "decisions.json", {})  # the server may have saved a mark meanwhile: merge only what changed
    fresh.update({k: v for k, v in decisions.items() if before.get(k) != v})
    save(DATA / "decisions.json", fresh)
    state["done"], state["log"] = sorted(done), log[-300:]
    save(DATA / "applications_state.json", state)
    print("applications:", stats)
    return 0


def selftest():
    cases = [
        ("Your application was sent to Acme Health", "jobs-noreply@linkedin.com",
         "Your application was sent to Acme Health\nClinical Project Manager\nToronto", "applied", "Acme Health", "Clinical Project Manager"),
        ("Indeed Application: Regulatory Affairs Associate", "indeedapply@indeed.com", "Regulatory Affairs Associate\nBeta Corp", "applied", "", "Regulatory Affairs Associate"),
        ("Your application to Study Coordinator at Medpace", "jobs-noreply@linkedin.com", "Unfortunately, we will not be moving forward", "rejected", "Medpace", "Study Coordinator"),
        ("Update on your application", "no-reply@greenhouse.io", "Thank you for your interest. We have decided to pursue other candidates.", "rejected", "", ""),
        ("Thank you for applying to Gamma Pharma", "jobs@gamma.com", "We received your application.", "applied", "Gamma Pharma", ""),
        ("Next steps: interview with Delta", "hr@delta.com", "We would like to schedule a call", "interview", "", ""),
        ("Weekly newsletter", "news@x.com", "Ten tips for your resume", "other", "", ""),
    ]
    bad = 0
    for s, f, b, k, c, t in cases:
        got = classify(s, f, b)
        ok = got == (k, c, t)
        bad += not ok
        print("ok  " if ok else "FAIL", s, "->", got)
    pool = [{"company": "Acme Health Inc.", "title": "Clinical Project Manager", "url": "u1"},
            {"company": "Acme Health Inc.", "title": "Data Analyst", "url": "u2"}]
    j, _ = match(pool, "Acme Health", "Clinical Project Manager", "", {})
    assert j and j["url"] == "u1"
    j, why = match(pool, "Acme Health", "", "", {})
    assert j is None, why
    j, _ = match(pool, "Other Co", "Clinical Project Manager", "", {})
    assert j is None
    d = {}
    job = {"url": "u1", "title": "t"}
    m = {"subject": "s", "date": "2026-12-01", "sender": "x"}
    assert apply_kind("applied", job, m, d, "") == "applied"
    assert apply_kind("rejected", job, m, d, "") == "rejected"
    assert apply_kind("applied", job, m, d, "") == ""  # a rejection is not overwritten by a late confirmation
    print("matching/precedence ok")
    return 1 if bad else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--days", type=int, default=14)
    a = ap.parse_args()
    if a.selftest:
        sys.exit(selftest())
    if a.run:
        sys.exit(run(a.days, a.dry))
    ap.print_help()
