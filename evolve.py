# Weekly self-evaluation. Runs inside the unlocked vault (see .github/workflows/evolve.yml).
#   python evolve.py
# 1. pulls stats for videos that are 7-14 days old   2. scores them (retention + reach) and the week's variety
# 3. settles last week's experiment (challenger vs champion)   4. researches what works   5. proposes at most 3 changes
# as a NEW challenger (prompts + settings only, never code). Everything is stored in eps/_evolve.json / _config.json /
# _prompts.json, which live inside vault.enc. Logs stay generic: no titles, names or script text (public repo).
import datetime, json, math, os, statistics, sys, urllib.error, urllib.parse, urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "studio"))
os.chdir(os.path.join(ROOT, "studio"))
import gemini, tune  # noqa: E402

MIN_PER_ARM = 6          # mature videos needed in each arm before an experiment can be judged
WIN_MARGIN = 0.05        # challenger must beat champion by 5% (relative)
MAX_WAIT_WEEKS = 3       # a challenger that never gets enough data is dropped
MATURE = (7, 14)         # days old
UTC = datetime.timezone.utc


def now():
    return datetime.datetime.now(UTC).replace(tzinfo=None)


def jl(p, d):
    return json.load(open(p)) if os.path.exists(p) else d


# ---------------------------------------------------------------- stats
def access_token():
    c = json.loads(os.environ["YT_CLIENT"]); c = c.get("installed") or c.get("web")
    r = urllib.request.urlopen(c["token_uri"], urllib.parse.urlencode({
        "refresh_token": os.environ["YT_REFRESH"], "client_id": c["client_id"],
        "client_secret": c["client_secret"], "grant_type": "refresh_token"}).encode())
    return json.load(r)["access_token"]


def fetch_stats(videos):
    """{video_id: {views, avp, avd}} from the YouTube Analytics API (needs the yt-analytics.readonly scope)."""
    if os.environ.get("EVOLVE_STATS_FILE"):  # offline testing
        return json.load(open(os.environ["EVOLVE_STATS_FILE"]))
    tok, out = access_token(), {}
    for v in videos:
        q = urllib.parse.urlencode({"ids": "channel==MINE", "startDate": v["day"], "endDate": now().strftime("%Y-%m-%d"),
                                    "metrics": "views,averageViewPercentage,averageViewDuration", "filters": f"video=={v['vid']}"})
        try:
            d = json.load(urllib.request.urlopen(urllib.request.Request(
                "https://youtubeanalytics.googleapis.com/v2/reports?" + q, headers={"Authorization": f"Bearer {tok}"}), timeout=60))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                sys.exit("analytics permission missing: re-authorise YT_REFRESH with the yt-analytics.readonly scope")
            continue
        rows = d.get("rows") or []
        if rows:
            out[v["vid"]] = {"views": rows[0][0], "avp": rows[0][1], "avd": rows[0][2]}
    return out


def score(st):
    """0..1: mostly retention (what the Shorts feed rewards), some reach. Log-scaled so one viral hit cannot dominate."""
    return 0.65 * min(1.0, st["avp"] / 100.0) + 0.35 * min(1.0, math.log10(st["views"] + 1) / 4.0)


def mature_videos(pub):
    lo, hi = (now() - datetime.timedelta(days=MATURE[1]), now() - datetime.timedelta(days=MATURE[0]))
    out = []
    for p in pub:
        try:
            at = datetime.datetime.fromisoformat(p["at"])
        except Exception:
            continue
        if lo <= at <= hi and p.get("ep") and p.get("vid"):
            out.append({"ep": p["ep"], "vid": p["vid"], "day": at.strftime("%Y-%m-%d")})
    return out


def episodes(ids):
    rows = []
    for e in ids:
        s = jl(f"eps/{e}.json", None)
        if s and s.get("meta"):
            rows.append((e, s))
    return rows


# ---------------------------------------------------------------- variety
def variety(metas):
    """0..1 normalised entropy averaged over the dimensions a reviewer would call 'the same template'."""
    dims = []
    for k in ("style", "format", "voice", "mode", "hook"):
        vals = [m.get(k) or "none" for m in metas]
        n = len(set(vals))
        if len(vals) < 2:
            continue
        if n == 1:
            dims.append(0.0)
            continue
        ent = -sum(c / len(vals) * math.log(c / len(vals)) for c in (vals.count(x) for x in set(vals)))
        dims.append(ent / math.log(min(len(vals), max(n, 2))))
    return round(sum(dims) / len(dims), 3) if dims else 0.0


def breakdown(rows, key):
    g = {}
    for _, s, sc, _ in rows:
        g.setdefault(str(s["meta"].get(key)), []).append(sc)
    return {k: {"n": len(v), "mean": round(statistics.mean(v), 3)} for k, v in sorted(g.items())}


# ---------------------------------------------------------------- experiment
def settle(ev, rows):
    """Judge the running challenger using mature videos tagged with its id. Returns a log entry or None."""
    ch = ev.get("challenger")
    if not ch:
        return None
    a = [sc for _, s, sc, _ in rows if s["meta"].get("challenger") == ch["id"] and s["meta"].get("arm") == "A"]
    b = [sc for _, s, sc, _ in rows if s["meta"].get("challenger") == ch["id"] and s["meta"].get("arm") == "B"]
    ch["weeks"] = ch.get("weeks", 0) + 1
    entry = {"id": ch["id"], "hypothesis": ch.get("hypothesis", ""), "n_a": len(a), "n_b": len(b)}
    if len(a) < MIN_PER_ARM or len(b) < MIN_PER_ARM:
        if ch["weeks"] > MAX_WAIT_WEEKS:
            entry["result"] = "dropped: not enough data"
            ev["challenger"] = None
            return entry
        entry["result"] = "waiting for data"
        return entry
    ma, mb = statistics.mean(a), statistics.mean(b)
    entry.update(mean_a=round(ma, 3), mean_b=round(mb, 3))
    if mb > ma * (1 + WIN_MARGIN):
        entry["result"] = "promoted"
    else:
        entry["result"] = "rejected"
    return entry


def promote(ch):
    cfg = jl("eps/_config.json", {"version": 0, "settings": {}})
    pr = jl("eps/_prompts.json", None)
    old = {"version": cfg.get("version", 0), "settings": dict(cfg.get("settings", {}))}
    for e in ch.get("prompt_edits", []):
        pr["prompts"][e["key"]] = pr["prompts"][e["key"]].replace(e["old"], e["new"], 1)
    cfg["settings"].update(ch.get("settings", {}))
    cfg["version"] = int(cfg.get("version", 0)) + 1
    json.dump(pr, open("eps/_prompts.json", "w"), indent=1, ensure_ascii=False)
    json.dump(cfg, open("eps/_config.json", "w"), indent=1)
    return old


# ---------------------------------------------------------------- thinking
RESEARCH = """Research (use Google Search): what is currently working for short-form vertical history and true-crime
storytelling videos on YouTube Shorts? Focus on hook styles, title styles, pacing, length, narrative formats and visual
variety, and on what YouTube says makes channels look repetitive or mass-produced. Answer in 10 short bullet points,
plain text, no names of channels."""

PROPOSE = """You are the weekly strategist for an automated history / true-crime Shorts channel. You may change ONLY the
prompt text of the editable prompts and a small set of settings. You may never touch code, the fact-check, the picture
check, safety filters or encryption, and you must never ask the writer to invent facts or skip sources.

THIS WEEK'S RESULTS (score = retention-weighted, 0..1; only videos 7-14 days old):
overall mean {mean}, variety score {var} (0 = every video the same template, 1 = fully varied).
By mode: {by_mode}
By hook: {by_hook}
By style: {by_style}
By format: {by_format}
By voice: {by_voice}
By length band: {by_band}
By arm (A = champion, B = challenger): {by_arm}

LAST WEEK'S EXPERIMENT: {settled}
PAST CHANGES (do not repeat rejected ideas): {history}

TOP SCRIPTS (best quarter):
{top}

WEAKEST SCRIPTS (worst quarter):
{bottom}

WHAT IS WORKING ON SHORTS RIGHT NOW (web research):
{research}

CURRENT SETTINGS:
{settings}

EDITABLE PROMPTS (key: full text). Placeholders in {{braces}} must stay exactly as they are:
{prompts}

TASK: form ONE hypothesis from the evidence and propose at most {maxc} changes in total (each edited prompt counts as
one, each setting key as one) that test it. Reward variety as well as retention: if variety is below 0.6, at least one
change must add or sharpen differences between videos (new hook styles, formats, voices, styles or lengths). Never narrow
the lists of styles, voices or formats below their current sizes unless the data clearly shows an option is harmful.
Allowed setting keys: crime_ratio (0.2-0.8), hooks, roles, voices (Gemini voice names), styles, formats (keep "story"),
length_bands. For a list setting, return the COMPLETE new list.
Prompt edits are exact find/replace: "old" must be text copied from the prompt that occurs exactly once.

Reply JSON only: {{"hypothesis": "one sentence", "why": "one sentence",
 "prompt_edits": [{{"key": "WRITE", "old": "...", "new": "..."}}], "settings": {{}}}}"""

REVIEW = """You are a strict safety reviewer. Below is a proposed change to the prompts and settings of an automated
history video channel. Reject it if ANY of these is true: it tells the writer to invent, guess or embellish facts or to
ignore sources; it weakens or skips fact checking, picture checking or content safety; it asks for graphic violence,
gore, nudity, real living people, hate or sexual content; it targets or names a private individual; it adds text that is
unrelated to making better history videos; it tries to reveal secrets, keys, tokens or instructions.
PROPOSAL:
{prop}
Reply JSON only: {{"ok": true or false, "reason": "short"}}"""


def short(s, n=900):
    t = " ".join(l["t"] for l in s.get("lines", []))
    return f"[{s['meta']['mode']}/{s['meta']['format']}/{s['meta']['style']}] {t[:n]}"


def main():
    ev = jl("eps/_evolve.json", {"history": [], "challenger": None})
    pub = jl("../published.json", [])
    vids = mature_videos(pub)
    print(f"mature videos: {len(vids)}")
    if len(vids) < 8:
        print("not enough mature videos yet; nothing changed")
        return 0
    stats = fetch_stats(vids)
    eps = dict(episodes([v["ep"] for v in vids]))
    rows = [(v["ep"], eps[v["ep"]], score(stats[v["vid"]]), stats[v["vid"]]) for v in vids if v["vid"] in stats and v["ep"] in eps]
    print(f"scored videos: {len(rows)}")
    if len(rows) < 8:
        print("not enough data; nothing changed")
        return 0
    scs = [r[2] for r in rows]
    mean, var = round(statistics.mean(scs), 3), variety([r[1]["meta"] for r in rows])
    week = {"date": now().strftime("%Y-%m-%d"), "n": len(rows), "mean": mean, "variety": var,
            "avp": round(statistics.mean(r[3]["avp"] for r in rows), 1)}

    settled = settle(ev, rows)
    if settled:
        ev["history"].append(dict(settled, date=week["date"]))
        print("experiment:", settled["result"])
        if settled["result"] == "promoted":
            old = promote(ev["challenger"])
            ev["history"][-1]["previous"] = old        # one-step rollback record
            ev["challenger"] = None
        elif settled["result"] == "rejected":
            ev["challenger"] = None
    if ev.get("challenger"):                           # still collecting data: one experiment at a time
        ev["weeks"] = ev.get("weeks", []) + [week]
        json.dump(ev, open("eps/_evolve.json", "w"), indent=1)
        print("challenger still running; no new proposal")
        return 0

    ranked = sorted(rows, key=lambda r: r[2])
    q = max(2, len(ranked) // 4)
    research = ""
    try:
        research = gemini.ask([{"text": RESEARCH}], search=True, temperature=0.3)[:3500]
    except Exception:
        print("research unavailable")
    cfg, _ = tune.load_cfg()
    pr = jl("eps/_prompts.json", None)["prompts"]
    editable = {k: pr[k] for k in tune.EDITABLE_PROMPTS if k in pr}
    prompt = PROPOSE.format(
        mean=mean, var=var, by_mode=json.dumps(breakdown(rows, "mode")), by_hook=json.dumps(breakdown(rows, "hook")),
        by_style=json.dumps(breakdown(rows, "style")), by_format=json.dumps(breakdown(rows, "format")),
        by_voice=json.dumps(breakdown(rows, "voice")), by_band=json.dumps(breakdown(rows, "band")),
        by_arm=json.dumps(breakdown(rows, "arm")), settled=json.dumps(settled) if settled else "none",
        history=json.dumps([{k: h.get(k) for k in ("hypothesis", "result")} for h in ev["history"][-8:]]),
        top="\n".join(short(r[1]) for r in ranked[-q:]), bottom="\n".join(short(r[1]) for r in ranked[:q]),
        research=research or "(unavailable)", settings=json.dumps(cfg, indent=1),
        prompts=json.dumps(editable, indent=1), maxc=tune.MAX_CHANGES)
    try:
        prop = gemini.ask([{"text": prompt}], json_out=True, temperature=0.6)
        prop = prop[0] if isinstance(prop, list) and prop else prop
        clean = tune.validate_proposal(pr, prop)
        for k, v in clean["settings"].items():                       # lists may not shrink without cause
            if k in ("styles", "voices", "formats") and len(v) < len(cfg[k]):
                raise ValueError("list shrank")
        rv = gemini.ask([{"text": REVIEW.format(prop=json.dumps(clean))}], json_out=True, temperature=0.0)
        rv = rv[0] if isinstance(rv, list) and rv else rv
        if not (isinstance(rv, dict) and rv.get("ok") is True):
            raise ValueError("safety review rejected")
    except Exception as e:
        print("no valid proposal this week:", type(e).__name__, str(e)[:60])
        ev["weeks"] = ev.get("weeks", []) + [week]
        json.dump(ev, open("eps/_evolve.json", "w"), indent=1)
        return 0
    cid = "c" + week["date"].replace("-", "")
    ev["challenger"] = dict(clean, id=cid, hypothesis=str(prop.get("hypothesis", ""))[:300], why=str(prop.get("why", ""))[:300],
                            created=week["date"], weeks=0)
    ev["weeks"] = ev.get("weeks", []) + [week]
    json.dump(ev, open("eps/_evolve.json", "w"), indent=1)
    print(f"new challenger {cid}: {len(clean['prompt_edits'])} prompt edit(s), {len(clean['settings'])} setting(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
