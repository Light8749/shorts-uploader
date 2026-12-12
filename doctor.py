# Keeps the scheduled jobs healthy without a person.
#   python doctor.py repair <run_id> <workflow>  - after a failed run: ignore passing hiccups, otherwise ask Gemini
#                                                 for a small code fix, check it compiles, and open a pull request.
#                                                 Nothing reaches the main branch until the owner merges it.
#   python doctor.py health                     - daily: fail (which emails the owner) if the pipeline looks stuck.
# Exits 1 only when a person is needed; GitHub then emails the account owner. Logs stay generic (public repo).
import datetime, json, os, py_compile, re, subprocess, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "studio"))
import gemini  # noqa: E402

FILES = ["studio/write.py", "studio/auto.py", "studio/paint_cf.py", "studio/gemini.py", "studio/check.py",
         "studio/audio/voices.py"]  # never cloud_upload.py or vault.py: they handle the YouTube token and the key
HICCUPS = [r"all painters failed", r"RESOURCE_EXHAUSTED", r"HTTP(?: Error)?[ :]+(?:429|500|502|503|504)\b",
           r"[\w./@-]+ (?:429|500|502|503|504):", r"\b500 Internal", r"timed out", r"\bTimeout", r"Connection reset",
           r"Temporary failure", r"Remote end closed", r"limit reached", r"rate limit",
           r"could not write a valid spec", r"no topic with a usable"]
HICCUP_RE = re.compile("|".join(f"(?:{h})" for h in HICCUPS), re.I)
# An edit may not add anything that touches secrets, the network or the environment.
RISKY_ADD = re.compile(r"os\.environ|getenv|https?://|\btok\b|token|secret|YT_|STUDIO_KEY|GEMINI_KEY|CF_|HF_|urlopen|"
                       r"subprocess|\bexec\(|\beval\(|__import__|\bprint\s*\(.*\b(key|tok|env)", re.I)


def risky(old, new):
    """True if the edit ADDS text that could expose a secret or reach outside the pipeline."""
    old_lines = {l.strip() for l in old.splitlines()}
    return any(RISKY_ADD.search(l) for l in new.splitlines() if l.strip() not in old_lines)

FIX = """You maintain a small Python pipeline that runs on GitHub Actions (Ubuntu, Python 3.12, Node 20, ffmpeg).
The job "{wf}" just failed. Find the cause in the log and fix it with the SMALLEST possible code change.
Rules: never remove or weaken quality checks, fact checking, picture checks, encryption or quiet logging; never print
secrets, titles, names or script text; keep every function's behaviour otherwise the same. If the failure is caused by
an outside service being temporarily down or out of free quota (not by our code), return no edits and kind "hiccup".
If the fix needs a person (expired token/key, changed account, missing secret), return no edits and kind "human".

FAILED LOG (last lines):
{log}

FILES YOU MAY EDIT:
{files}

Reply JSON only: {{"kind": "code"|"hiccup"|"human", "reason": "one short generic sentence",
 "edits": [{{"file": "path from the list", "old": "exact text copied from the file (must occur once)", "new": "replacement"}}]}}"""


def sh(*a):
    return subprocess.run(a, capture_output=True, text=True).stdout


def fix_waiting():
    """True if an earlier proposed fix is still waiting for the owner's review."""
    prs = json.loads(sh("gh", "pr", "list", "--state", "open", "--json", "headRefName") or "[]")
    return any(p["headRefName"].startswith("doctor-fix-") for p in prs)


def propose(run_id, files):
    """Put the fix on its own branch and open a pull request. Never touches the main branch."""
    branch = f"doctor-fix-{run_id}"
    subprocess.run(["git", "checkout", "-q", "-b", branch], check=True)
    subprocess.run(["git", "add", *files], check=True)
    subprocess.run(["git", "commit", "-qm", "proposed fix"], check=True)
    subprocess.run(["git", "push", "-q", "-u", "origin", branch], check=True)
    r = subprocess.run(["gh", "pr", "create", "--head", branch, "--title", "Proposed fix: needs your review", "--body",
                        f"A scheduled job failed (run {run_id}). Check the changed lines, then merge to accept "
                        "or close to reject. Nothing changes until you merge."], capture_output=True, text=True)
    print("fix proposed; waiting for your review" if r.returncode == 0
          else f"branch {branch} pushed but the pull request could not be opened; check the Actions settings")


def apply(cur, old, new):
    """Replace old with new once; if only the indentation differs, match line by line and re-indent."""
    if cur.count(old) == 1:
        return cur.replace(old, new)
    src, want = cur.split("\n"), [l.strip() for l in old.strip("\n").split("\n")]
    hits = [i for i in range(len(src) - len(want) + 1) if [l.strip() for l in src[i:i + len(want)]] == want]
    if len(hits) != 1 or not want[0]:
        return None
    i = hits[0]
    first = old.strip("\n").split("\n")[0]
    pad = len(src[i]) - len(src[i].lstrip()) - (len(first) - len(first.lstrip()))
    lines = [(" " * pad + l) if pad >= 0 else l[min(-pad, len(l) - len(l.lstrip())):] for l in new.strip("\n").split("\n")]
    return "\n".join(src[:i] + lines + src[i + len(want):])


def repair(run_id, wf):
    log = sh("gh", "run", "view", run_id, "--log-failed")
    log = "\n".join(re.sub(r"^.*?Z ", "", l) for l in log.splitlines() if "##[group]" not in l)[-6000:]
    if HICCUP_RE.search(log):
        print("passing hiccup; the next scheduled run will retry")
        return 0
    if fix_waiting():
        print("a proposed fix is already waiting for your review")
        return 1
    files = "\n\n".join(f"=== {f} ===\n{open(f).read()}" for f in FILES)
    try:
        r = gemini.ask([{"text": FIX.format(wf=wf, log=log, files=files)}], json_out=True, temperature=0.2)
    except Exception:
        print("repair model unavailable; a person should look")
        return 1
    r = r[0] if isinstance(r, list) and r else r
    kind = r.get("kind")
    print("diagnosis:", kind)
    if kind == "hiccup":
        return 0
    if kind != "code":
        return 1
    backup, done = {}, 0
    for e in r.get("edits", []):
        f, old, new = e.get("file"), e.get("old", ""), e.get("new", "")
        if f not in FILES or not old or old == new or risky(old, new):
            continue
        txt = backup.get(f) or open(f).read()
        backup.setdefault(f, txt)
        out = apply(open(f).read(), old, new)
        if out is None:
            continue
        open(f, "w").write(out)
        done += 1
    ok = done > 0
    for f in backup:
        try:
            py_compile.compile(f, doraise=True)
        except py_compile.PyCompileError:
            ok = False
    if not ok:
        for f, txt in backup.items():
            open(f, "w").write(txt)
        print("no safe fix found; a person should look")
        return 1
    propose(run_id, list(backup))
    return 1  # a failed doctor run makes GitHub email the owner


def health():
    import vault
    vault.unlock()
    problems = []
    q = json.load(open("queue.json")) if os.path.exists("queue.json") else []
    pub = json.load(open("published.json")) if os.path.exists("published.json") else []
    today = datetime.datetime.now(datetime.UTC).replace(tzinfo=None).strftime("%Y-%m-%d")
    if not q:
        problems.append("nothing is waiting to be published")
    if sum(1 for p in pub if p.get("at", "").startswith(today)) < 3:
        problems.append("fewer than 3 posts today")
    runs = json.loads(sh("gh", "run", "list", "-w", "build.yml", "-L", "8", "--json", "conclusion,createdAt") or "[]")
    good = [x["createdAt"] for x in runs if x.get("conclusion") == "success"]
    cutoff = (datetime.datetime.now(datetime.UTC).replace(tzinfo=None) - datetime.timedelta(hours=13)).strftime("%Y-%m-%dT%H:%M")
    if not good or max(good) < cutoff:
        problems.append("no successful build in 13 hours")
    for p in problems:
        print("health:", p)
    print("health ok" if not problems else "health: needs a look")
    return 1 if problems else 0


if __name__ == "__main__":
    if sys.argv[1] == "repair":
        sys.exit(repair(sys.argv[2], sys.argv[3]))
    sys.exit(health())
