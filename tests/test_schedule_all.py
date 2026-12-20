"""Scheduling every finished clip of a video to go out spaced apart: the whole-video queueing behind the clock
button on a video tile. Runs against the code directly, with its own empty data folder: nothing outside it is
touched."""
import os
import shutil
import sys
import tempfile
import time

os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-sched-")
os.environ.update(DATABASE_URL="", PEAKCUT_ACCOUNTS="0", PEAKCUT_PUBLIC_URL="http://127.0.0.1:8765")
sys.path.insert(0, ".")
from fastapi import HTTPException
from fastapi.testclient import TestClient

from studio import accounts, auth, ctx, db, jobs, posting, server

db.init()
fails = []


def check(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + (f"  {x}" if x else ""))
    ok or fails.append(n)


def fails_with(call, status, word=""):
    try:
        call()
    except HTTPException as e:
        return e.status_code == status and (not word or word.lower() in str(e.detail).lower())
    return False


BASE = "http://127.0.0.1:8765"
ORIGIN = {"Origin": BASE}
c = TestClient(server.app, base_url=BASE, follow_redirects=False)

user = auth.local_user().id


def video(n=3, done=2):
    j = jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {}, enqueue=False)
    for i in range(n):
        cid = f"clip{i + 1:02d}"
        j["clips"].append({"id": cid, "status": "done" if i < done else "working", "file": f"{cid}.mp4",
                           "title": f"Clip {i + 1}"})
    jobs.save(j)
    return jobs.get(j["id"])


with ctx.as_user(user):
    accounts._put({"id": "acc1", "platform": "tiktok", "name": "@first", "added": time.time()})
    accounts._put({"id": "acc2", "platform": "youtube", "name": "Second", "added": time.time()})
    # ---- the whole-video queueing itself
    j = video(n=3)  # two clips done, one still working
    t0 = time.time()
    made = posting.enqueue_video(jobs.get(j["id"]), ["acc1"], 10)
    dues = sorted(p["due_at"] for p in made)
    check("only the finished clips are queued", len(made) == 2, str(len(made)))
    check("the first post is due right away, the rest ten minutes apart",
          -2 <= dues[0] - t0 <= 5 and abs((dues[1] - dues[0]) - 600) <= 2, str(dues))
    check("the whole video goes to the waiting queue, not out at once", all(p["status"] == "scheduled" for p in made))
    check("a clip already in the queue is not queued twice", not posting.enqueue_video(jobs.get(j["id"]), ["acc1"], 10))
    check("...but a different account still gets them", len(posting.enqueue_video(jobs.get(j["id"]), ["acc2"], 10)) == 2)
    check("an account that does not exist is skipped, not guessed",
          not posting.enqueue_video(video(n=1, done=1), ["nope"], 10))

    # ---- the preview answers what queueing would do, without changing anything
    j2 = video(n=3)  # two clips done, one still working
    posting.enqueue_video(jobs.get(j2["id"]), ["acc1"], 10)   # both done clips now queued for acc1
    before = len(posting._posts)
    pv = posting.preview_video(jobs.get(j2["id"]), ["acc1", "acc2"], 10)
    check("the preview skips clips that already went to the account",
          len(pv["acc1"]) == 2 and all(r["skipped"] for r in pv["acc1"]), str(pv["acc1"]))
    check("...and still shows the times for an account they have not gone to",
          all("due_at" in r for r in pv["acc2"]), str(pv["acc2"]))
    check("preview slots respect the gap too", pv["acc2"][1]["due_at"] - pv["acc2"][0]["due_at"] >= 600)
    check("the preview changes nothing", len(posting._posts) == before)

    # ---- the route behind the button
    jid = video(n=2)["id"]
    check("an unknown video is refused", c.post("/api/jobs/nope/schedule-all",
                                                json={"accounts": ["acc1"], "gap_min": 10}, headers=ORIGIN).status_code == 404)
    for bad in (0, -5, "abc", None, "30 minutes"):
        check(f"a gap of {bad!r} is refused",
              c.post(f"/api/jobs/{jid}/schedule-all", json={"accounts": ["acc1"], "gap_min": bad},
                     headers=ORIGIN).status_code == 400)
    check("no account is refused",
          c.post(f"/api/jobs/{jid}/schedule-all", json={"accounts": [], "gap_min": 10}, headers=ORIGIN).status_code == 400)
    check("only accounts that do not exist queue nothing",
          c.post(f"/api/jobs/{jid}/schedule-all", json={"accounts": ["nope"], "gap_min": 10},
                 headers=ORIGIN).status_code == 400)
    r = c.post(f"/api/jobs/{jid}/schedule-preview", json={"accounts": ["acc1", "acc2"], "gap_min": 30}, headers=ORIGIN)
    check("the preview route answers per account", r.status_code == 200 and len(r.json()["acc1"]) == 2
          and len(r.json()["acc2"]) == 2, str(r.json()))
    check("the preview route refuses a bad gap",
          c.post(f"/api/jobs/{jid}/schedule-preview", json={"accounts": ["acc1"], "gap_min": 0}, headers=ORIGIN).status_code == 400)
    r = c.post(f"/api/jobs/{jid}/schedule-all", json={"accounts": ["acc1", "acc2"], "gap_min": 30}, headers=ORIGIN)
    check("the route queues every finished clip to every picked account",
          (r.status_code, r.json()["queued"]) == (200, 4), str(r.json()))
    mine = sorted(p["due_at"] for p in posting._posts if p["job"] == jid and p["account"] == "acc1")
    check("...thirty minutes apart for that account", abs((mine[1] - mine[0]) - 1800) <= 2, str(mine))
    stopped = video(n=1, done=1)
    stopped["stop"] = True
    jobs.save(stopped)
    check("a stopped video is refused",
          c.post(f"/api/jobs/{stopped['id']}/schedule-all", json={"accounts": ["acc1"], "gap_min": 10},
                 headers=ORIGIN).status_code == 409)

print("ALL PASSED" if not fails else f"{len(fails)} failed")
db.engine.dispose()
shutil.rmtree(os.environ["PEAKCUT_DATA"], ignore_errors=True)
sys.exit(1 if fails else 0)