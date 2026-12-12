# Daily self-review. Runs inside the unlocked vault (see .github/workflows/learn.yml).
# Each new video is judged once after 2 days and again after 7. What was learned goes into eps/_lessons.json,
# which write.py reads before writing the next script. Logs stay generic (public repo).
import json, statistics, sys, urllib.error, urllib.parse
import evolve, gemini, tune   # evolve also moves into studio/

STORE = "eps/_lessons.json"
STAGES = {"48h": 2, "7d": 7}
PER_RUN = 16
MAX_RULES = 8

REVIEW = """You review one YouTube Short from a history / true-crime channel. Use audience psychology (curiosity gap,
stakes, open loops, payoff, cognitive load). Judge only from the evidence; with few views, say the result is uncertain.
THIS VIDEO ({stage}): {stats}
RETENTION (share of the video watched -> share of viewers still there): {curve}
CHANNEL MEDIANS SO FAR: {medians}
TITLE: {title}
SCRIPT, line by line:
{script}
Reply JSON only: {{"verdict": "good"|"average"|"bad", "why": "two sentences, naming the line where viewers left if the
retention shows it", "lesson": "one concrete instruction for the next script"}}"""

RULES = """These are reviews of recent videos, newest last. Write at most {n} short writing rules for the next scripts.
Keep only patterns seen in more than one video. Keep a current rule unless the reviews contradict it. Never tell the
writer to invent or exaggerate facts, skip sources or checks, or add graphic violence.
CURRENT RULES: {old}
REVIEWS: {reviews}
Reply JSON only: {{"rules": ["..."]}}"""


def query(tok, v, **kw):
    q = dict(ids="channel==MINE", startDate=v["day"], endDate=evolve.now().strftime("%Y-%m-%d"),
             filters=f"video=={v['vid']}", **kw)
    try:
        d = evolve.yget("https://youtubeanalytics.googleapis.com/v2/reports?" + urllib.parse.urlencode(q), tok)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            sys.exit("analytics permission missing")
        return [], []
    return [c["name"] for c in d.get("columnHeaders", [])], d.get("rows") or []


def stats(tok, v):
    cols, rows = query(tok, v, metrics="views,averageViewPercentage,averageViewDuration,likes,shares,subscribersGained")
    if not rows or not rows[0][0]:
        return None, None          # YouTube has no data yet: try again tomorrow
    _, curve = query(tok, v, metrics="audienceWatchRatio", dimensions="elapsedVideoTimeRatio")
    return dict(zip(cols, rows[0])), {f"{r[0]:.0%}": round(r[1], 2) for r in curve[4::5]}


def due(store):
    tm, out = evolve.title_map(), []
    for p in evolve.jl("../published.json", []):
        at = evolve.datetime.datetime.fromisoformat(p["at"])
        age = (evolve.now() - at).total_seconds() / 86400
        vid = p.get("vid") or p.get("url", "").rstrip("/").split("/")[-1]
        ep = p.get("ep") or tm.get(p.get("title"))
        if not (vid and ep) or age > 21:
            continue
        for stage, days in STAGES.items():
            if age >= days and f"{vid}:{stage}" not in store["reviews"] and not (stage == "48h" and age >= 7):
                out.append({"vid": vid, "ep": ep, "stage": stage, "day": at.strftime("%Y-%m-%d"), "title": p.get("title", "")})
    return out[:PER_RUN]


def one(x):
    return x[0] if isinstance(x, list) and x else x


def safe(rule):
    return isinstance(rule, str) and 10 <= len(rule) <= 220 and not tune.WEAKEN.search(rule)


def main():
    store = evolve.jl(STORE, {"reviews": {}, "rules": []})
    todo, done, tok = due(store), 0, None
    print(f"videos due for review: {len(todo)}")
    for v in todo:
        tok = tok or evolve.access_token()
        st, curve = stats(tok, v)
        eps = evolve.episodes([v["ep"]])
        if not st or not eps:
            continue
        same = [r["stats"] for r in store["reviews"].values() if r["stage"] == v["stage"]]
        med = {k: statistics.median(s[k] for s in same) for k in st} if same else "not enough yet"
        script = "\n".join(f"{i + 1}. {l['t']}" for i, l in enumerate(eps[0][1].get("lines", [])))
        try:
            r = one(gemini.ask([{"text": REVIEW.format(stage=v["stage"], stats=json.dumps(st), curve=json.dumps(curve) or "none",
                                                       medians=json.dumps(med), title=v["title"], script=script)}],
                               json_out=True, temperature=0.2))
            review = {k: str(r[k])[:500] for k in ("verdict", "why", "lesson")}
        except Exception:
            continue
        store["reviews"][f"{v['vid']}:{v['stage']}"] = dict(review, stage=v["stage"], stats=st, date=v["day"])
        done += 1
    if done and len(store["reviews"]) >= 6:
        recent = [{k: r[k] for k in ("stage", "verdict", "why", "lesson")} for r in list(store["reviews"].values())[-40:]]
        try:
            r = one(gemini.ask([{"text": RULES.format(n=MAX_RULES, old=json.dumps(store["rules"]),
                                                      reviews=json.dumps(recent))}], json_out=True, temperature=0.2))
            rules = [x for x in r["rules"] if safe(x)][:MAX_RULES]
            ok = one(gemini.ask([{"text": evolve.REVIEW.format(prop=json.dumps(rules))}], json_out=True, temperature=0.0))
            if rules and ok.get("ok") is True:
                store["rules"] = rules
        except Exception:
            print("rules unchanged")
    json.dump(store, open(STORE, "w"), indent=1, ensure_ascii=False)
    print(f"reviewed: {done}; writing rules: {len(store['rules'])}")


if __name__ == "__main__":
    main()
