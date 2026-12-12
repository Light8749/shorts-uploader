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
BACKFILL = os.environ.get("EVOLVE_BACKFILL") == "1"   # one-off: judge the whole history and write a diagnosis report
REPORT = os.environ.get("EVOLVE_REPORT", "../report.txt")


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


def title_map():
    """yt_title -> episode id, so videos posted before episode ids were stored can still be joined to their scripts."""
    out = {}
    for f in os.listdir("eps"):
        if f.startswith("_") or f == "kelsey.json" or not f.endswith(".json"):
            continue
        t = (jl(f"eps/{f}", {}) or {}).get("yt_title")
        if t:
            out[t] = f[:-5]
    return out


def mature_videos(pub):
    if BACKFILL:   # everything older than 2 days, newest 120
        lo, hi = now() - datetime.timedelta(days=400), now() - datetime.timedelta(days=2)
    else:
        lo, hi = now() - datetime.timedelta(days=MATURE[1]), now() - datetime.timedelta(days=MATURE[0])
    tm, out = title_map(), []
    for p in pub:
        try:
            at = datetime.datetime.fromisoformat(p["at"])
        except Exception:
            continue
        vid = p.get("vid") or (p.get("url") or "").rstrip("/").split("/")[-1]
        ep = p.get("ep") or tm.get(p.get("title"))
        if lo <= at <= hi and ep and vid:
            out.append({"ep": ep, "vid": vid, "day": at.strftime("%Y-%m-%d"), "hour": at.hour, "title": p.get("title", "")})
    return out[-120:] if BACKFILL else out


def episodes(ids):
    rows = []
    for e in ids:
        s = jl(f"eps/{e}.json", None)
        if not s:
            continue
        if not s.get("meta"):   # episode made before the tuning system: fill in what the old pipeline always did
            w = sum(len(l.get("t", "").split()) for l in s.get("lines", []))
            s["meta"] = {"n": -1, "mode": s.get("mode", "people"), "arm": "A", "challenger": "", "style": "painted",
                         "format": "story", "voice": "Charon", "hook": "", "band": [140, 185], "words": w}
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


def rollback(ev, rows):
    """Undo the last promoted change if the videos made with it score 10% below what came before."""
    w = ev.get("watch")
    if not w:
        return
    new = [sc for _, s, sc, _ in rows if s["meta"].get("cfg_version") == w["version"] and s["meta"].get("arm") == "A"]
    if len(new) < MIN_PER_ARM:
        return
    ev["watch"] = None
    if statistics.mean(new) >= w["baseline"] * 0.9:
        return
    pr, cfg = jl("eps/_prompts.json", None), jl("eps/_config.json", {})
    for e in reversed(w["edits"]):
        pr["prompts"][e["key"]] = pr["prompts"][e["key"]].replace(e["new"], e["old"], 1)
    cfg.update(settings=w["settings"], version=w["version"] + 1)
    json.dump(pr, open("eps/_prompts.json", "w"), indent=1, ensure_ascii=False)
    json.dump(cfg, open("eps/_config.json", "w"), indent=1)
    ev["challenger"] = None
    ev["history"].append({"id": "rollback", "hypothesis": "last promoted change", "result": "rolled back"})
    print("last change rolled back")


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


DIAGNOSE = """You are a YouTube Shorts growth analyst. An automated history / true-crime channel is getting low views and the
owner wants to know why. Below are measured facts (YouTube Analytics, every video at least 2 days old), then the best and
worst scripts. Use Google Search for what YouTube currently says about Shorts distribution and about repetitive or
mass-produced content.

FACTS: {facts}

BEST PERFORMING VIDEOS (title | views | average view % | length | script if we have it):
{top}

WORST PERFORMING VIDEOS:
{bottom}

Write a plain-text report, under 450 words: (1) the single most likely reason views are low, judged from the numbers
(if average view percentage is decent but views are tiny, the problem is distribution or packaging: titles, topics,
posting pattern, template sameness; if view percentage is low, the problem is the content itself: hook, pacing, length);
(2) two or three supporting observations from the facts; (3) the five most valuable changes, most important first, each
one concrete; (4) anything that cannot be known from this data. Be honest about uncertainty."""


def short(s, n=900):
    t = " ".join(l["t"] for l in s.get("lines", []))
    return f"[{s['meta']['mode']}/{s['meta']['format']}/{s['meta']['style']}] {t[:n]}"


# ---------------------------------------------------------------- backfill: start from YouTube, not from our files
def yget(url, tok):
    return json.load(urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"}), timeout=60))


def iso_secs(d):
    import re as _re
    m = _re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d or "")
    return (int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + int(m.group(3) or 0)) if m else None


def channel_rows(tok):
    """Every video YouTube has stats for (top 200 by views): {video_id: {views, minutes, avd, avp}}."""
    if os.environ.get("EVOLVE_CHANNEL_FILE"):  # offline testing
        return json.load(open(os.environ["EVOLVE_CHANNEL_FILE"]))
    base = {"ids": "channel==MINE", "startDate": "2020-01-01", "endDate": now().strftime("%Y-%m-%d"),
            "dimensions": "video", "sort": "-views", "maxResults": 200}
    for metrics in ("views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage",
                    "views,estimatedMinutesWatched,averageViewDuration"):
        try:
            d = yget("https://youtubeanalytics.googleapis.com/v2/reports?" + urllib.parse.urlencode(dict(base, metrics=metrics)), tok)
            break
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                sys.exit("analytics permission missing: re-authorise YT_REFRESH with the yt-analytics.readonly scope")
            if e.code != 400:
                raise
    else:
        sys.exit("analytics query rejected")
    cols, out = [c["name"] for c in d["columnHeaders"]], {}
    for r in d.get("rows") or []:
        x = dict(zip(cols, r))
        out[x["video"]] = {"views": x.get("views", 0), "minutes": x.get("estimatedMinutesWatched", 0),
                           "avd": x.get("averageViewDuration", 0), "avp": x.get("averageViewPercentage")}
    return out


def video_details(tok, ids):
    """title / publish time / length from the Data API (needs the youtube.readonly scope; optional)."""
    out = {}
    for i in range(0, len(ids), 50):
        try:
            d = yget("https://www.googleapis.com/youtube/v3/videos?" + urllib.parse.urlencode(
                {"part": "snippet,contentDetails", "id": ",".join(ids[i:i + 50])}), tok)
        except urllib.error.HTTPError as e:
            print(f"titles unavailable (HTTP {e.code}); add the youtube.readonly scope to see them")
            return out
        for it in d.get("items", []):
            out[it["id"]] = {"title": it["snippet"].get("title", ""), "published": it["snippet"].get("publishedAt", ""),
                             "dur": iso_secs(it["contentDetails"].get("duration"))}
    return out


def med(v):
    v = sorted(v)
    return v[len(v) // 2] if v else None


def backfill_report(pub):
    offline = bool(os.environ.get("EVOLVE_CHANNEL_FILE"))
    tok = None if offline else access_token()
    rows = channel_rows(tok)
    print(f"videos with stats on YouTube: {len(rows)}")
    if not rows:
        return
    det = {k: v for k, v in (video_details(tok, list(rows)) if not offline else {k: x for k, x in rows.items() if "title" in x}).items()}
    known = {(p.get("vid") or (p.get("url") or "").rstrip("/").split("/")[-1]): p for p in pub}
    tm, recs = title_map(), []
    for vid, x in rows.items():
        d, p = det.get(vid, {}), known.get(vid, {})
        pubd = d.get("published") or p.get("at") or ""
        try:
            pd = datetime.datetime.fromisoformat(pubd.replace("Z", "")).replace(tzinfo=None)
        except Exception:
            pd = None
        if pd and now() - pd < datetime.timedelta(days=2):
            continue
        title = d.get("title") or p.get("title") or ""
        dur = d.get("dur") or x.get("dur")
        avp = x.get("avp")
        if avp is None and dur:
            avp = min(100.0, 100.0 * x["avd"] / dur)
        ep = p.get("ep") or tm.get(title)
        recs.append({"vid": vid, "views": x["views"], "avd": x["avd"], "avp": avp, "dur": dur, "title": title, "pd": pd,
                     "ep": ep, "spec": (episodes([ep]) or [(0, None)])[0][1] if ep else None})
    if not recs:
        return
    views = [r["views"] for r in recs]
    f = {"videos": len(recs), "total_views": sum(views), "median_views": med(views), "mean_views": round(sum(views) / len(views)),
         "max_views": max(views), "pct_under_100_views": round(100 * sum(v < 100 for v in views) / len(views)),
         "titles_known": sum(bool(r["title"]) for r in recs), "matched_to_our_scripts": sum(bool(r["spec"]) for r in recs)}
    avps = [r["avp"] for r in recs if r["avp"] is not None]
    if avps:
        f["mean_view_percentage"] = round(statistics.mean(avps), 1)
    f["mean_view_seconds"] = round(statistics.mean(r["avd"] for r in recs), 1)
    durs = [r["dur"] for r in recs if r["dur"]]
    if durs:
        f["median_video_seconds"] = med(durs)
        b = {}
        for r in recs:
            if r["dur"]:
                b.setdefault("<30s" if r["dur"] < 30 else "30-45s" if r["dur"] < 45 else "45-60s" if r["dur"] < 60 else "60s+", []).append(r)
        f["by_length"] = {k: {"n": len(v), "median_views": med([r["views"] for r in v])} for k, v in sorted(b.items())}
    dated = sorted((r for r in recs if r["pd"] and now() - r["pd"] > datetime.timedelta(days=7)), key=lambda r: r["pd"])
    if len(dated) >= 9:
        t = len(dated) // 3
        f["median_views_oldest_third"], f["median_views_middle_third"], f["median_views_newest_third"] = (
            med([r["views"] for r in dated[:t]]), med([r["views"] for r in dated[t:2 * t]]), med([r["views"] for r in dated[2 * t:]]))
        f["first_post"], f["last_post"] = dated[0]["pd"].strftime("%Y-%m-%d"), dated[-1]["pd"].strftime("%Y-%m-%d")
    hrs = {}
    for r in recs:
        if r["pd"]:
            hrs.setdefault(r["pd"].hour, []).append(r["views"])
    f["median_views_by_utc_hour"] = {str(k): med(v) for k, v in sorted(hrs.items()) if len(v) >= 2}
    tt = [r["title"] for r in recs if r["title"]]
    if tt:
        f["title_chars_mean"] = round(statistics.mean(len(t) for t in tt), 1)
        f["questions_in_titles_pct"] = round(100 * sum("?" in t for t in tt) / len(tt))
        f["digits_in_titles_pct"] = round(100 * sum(any(c.isdigit() for c in t) for t in tt) / len(tt))
    joined = [r["spec"]["meta"] for r in recs if r["spec"]]
    if len(joined) >= 2:
        f["variety_score_matched"] = variety(joined)
        f["by_mode_median_views"] = {m: med([r["views"] for r in recs if r["spec"] and r["spec"]["meta"].get("mode") == m])
                                     for m in {x.get("mode") for x in joined}}
    rk = sorted(recs, key=lambda r: r["views"])
    q = max(2, len(rk) // 4)
    if avps:
        f["mean_view_pct_top_quarter"] = round(statistics.mean(r["avp"] for r in rk[-q:] if r["avp"] is not None), 1)
        f["mean_view_pct_bottom_quarter"] = round(statistics.mean(r["avp"] for r in rk[:q] if r["avp"] is not None), 1)
    line = lambda r: (f'"{r["title"] or "(title unavailable)"}" | views {r["views"]} | view% {round(r["avp"]) if r["avp"] is not None else "?"}'
                      f' | {r["dur"] or "?"}s' + (" | script: " + short(r["spec"], 400) if r["spec"] else ""))
    print("backfill facts:", json.dumps({k: f[k] for k in ("videos", "median_views", "total_views") if k in f}))
    print("all facts:", json.dumps(f))
    try:
        text = gemini.ask([{"text": DIAGNOSE.format(facts=json.dumps(f, indent=1), top="\n".join(line(r) for r in rk[-q:]),
                                                     bottom="\n".join(line(r) for r in rk[:q]))}], search=True, temperature=0.3)
    except Exception:
        text = "(diagnosis model unavailable)"
    open(REPORT, "w").write("FACTS\n" + json.dumps(f, indent=1) + "\n\nDIAGNOSIS\n" + text + "\n")
    print("report written (encrypted artifact)")


def main():
    ev = jl("eps/_evolve.json", {"history": [], "challenger": None})
    pub = jl("../published.json", [])
    if BACKFILL:
        backfill_report(pub)
    vids = mature_videos(pub)
    tm = title_map()
    print(f"mode: {'backfill' if BACKFILL else 'weekly'}; published entries: {len(pub)}; "
          f"with a video link: {sum(1 for p in pub if p.get('vid') or p.get('url'))}; scripts on file: {len(tm)}; "
          f"entries matching a script: {sum(1 for p in pub if p.get('ep') or p.get('title') in tm)}")
    print(f"mature videos: {len(vids)}")
    if len(vids) < 8:
        print("not enough mature videos yet; nothing changed")
        return 0
    stats = fetch_stats(vids)
    eps = dict(episodes([v["ep"] for v in vids]))
    rows = [(v["ep"], eps[v["ep"]], score(stats[v["vid"]]), dict(stats[v["vid"]], vid=v["vid"])) for v in vids
            if v["vid"] in stats and v["ep"] in eps]
    print(f"scored videos: {len(rows)}")
    if len(rows) < 8:
        print("not enough data; nothing changed")
        return 0
    scs = [r[2] for r in rows]
    mean, var = round(statistics.mean(scs), 3), variety([r[1]["meta"] for r in rows])
    week = {"date": now().strftime("%Y-%m-%d"), "n": len(rows), "mean": mean, "variety": var,
            "avp": round(statistics.mean(r[3]["avp"] for r in rows), 1)}

    rollback(ev, rows)
    settled = settle(ev, rows)
    if settled:
        ev["history"].append(dict(settled, date=week["date"]))
        print("experiment:", settled["result"])
        if settled["result"] == "promoted":
            old = promote(ev["challenger"])
            ev["history"][-1]["previous"] = old        # one-step rollback record
            ev["watch"] = {"version": old["version"] + 1, "baseline": settled["mean_a"], "settings": old["settings"],
                           "edits": ev["challenger"].get("prompt_edits", [])}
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
