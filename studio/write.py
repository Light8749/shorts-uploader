# Gemini writes the next episode: picks a topic tied to something trending, then writes eps/<ep>.json.
#   python3 write.py            -> prints the new episode id (also appends it to done.json)
import html, json, os, re, sys, urllib.parse, urllib.request
import gemini
import tune

ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)
DONE = json.load(open("done.json"))
SFX = ["page", "place", "steps", "doorOpen", "doorClose", "thud", "cloth", "bell"]  # soft, natural sounds only

UA = {"User-Agent": "shorts-studio/1.0 (history shorts bot)"}
FEEDS = [f"https://trends.google.com/trending/rss?geo={g}" for g in ("US", "GB", "NG")] + [
    f"https://news.google.com/rss?hl=en-{g}&gl={g}&ceid={g}:en" for g in ("US", "GB", "NG")]


def trending():
    """Titles of what is trending today in the US, UK and Nigeria (Google Trends + Google News RSS, no key)."""
    out = []
    for url in FEEDS:
        try:
            x = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30).read().decode("utf8", "ignore")
            out += [html.unescape(t) for t in re.findall(r"<title>(.*?)</title>", x)[1:21]]
        except Exception as e:
            pass
    return out


def wiki_ok(title):
    """Crime cases: reject living people and the sensitive categories."""
    q = urllib.parse.urlencode({"action": "query", "prop": "categories", "cllimit": "max", "redirects": 1,
                                "titles": title, "format": "json"})
    d = json.load(urllib.request.urlopen(urllib.request.Request(f"https://en.wikipedia.org/w/api.php?{q}", headers=UA), timeout=30))
    cats = " ".join(c["title"].lower() for p in d["query"]["pages"].values() for c in p.get("categories", []))
    return not any(b in cats for b in BAD_CATS)


def wiki(title):
    q = urllib.parse.urlencode({"action": "query", "prop": "extracts", "explaintext": 1, "redirects": 1,
                                "titles": title, "format": "json"})
    d = json.load(urllib.request.urlopen(urllib.request.Request(f"https://en.wikipedia.org/w/api.php?{q}", headers=UA), timeout=30))
    page = next(iter(d["query"]["pages"].values()))
    text = page.get("extract", "")
    return page.get("title", title), text[:14000]


PR = json.load(open("eps/_prompts.json"))
N = len(DONE)  # episode number; also decides the A/B arm
CFG, ARM, CHALLENGER, CFG_VER = tune.setup(PR["prompts"], N)  # arm B applies the challenger's prompt edits in place
TOPIC = PR["prompts"]["TOPIC"]

WRITE = PR["prompts"]["WRITE"]
STORY = PR["prompts"]["STORY"]
CRITIC = PR["prompts"]["CRITIC"]
GOLD = PR["gold"]
CRIME_TOPIC, CRIME_RULES, CRIME_CRITIC = (PR["prompts"][k] for k in ("CRIME_TOPIC", "CRIME_RULES", "CRIME_CRITIC"))
MODE = os.environ.get("MODE") or tune.mode_for(N, CFG["crime_ratio"])  # default 50/50, tunable
ROLES, HOOKS = CFG["roles"], CFG["hooks"]
# Variety is guaranteed by code, not left to the model: each option is the least-used among recent episodes.
HIST = tune.recent_meta()
STYLE_PICK = tune.pick(CFG["styles"], "style", HIST)
FORMAT_PICK = tune.pick(CFG["formats"], "format", HIST)
VOICE_PICK = tune.pick(CFG["voices"], "voice", HIST)
BAND = tune.pick(CFG["length_bands"], "band", HIST)
LEN_NOTE = (f"\n\nLENGTH OVERRIDE (replaces any earlier word-count target): the narration must total between "
            f"{BAND[0]} and {BAND[1]} words.")
BAD_CATS = ("living people", "child", "rape", "sexual", "lynch", "massacre", "terror", "mutilat")


FACTCHECK = PR["prompts"]["FACTCHECK"]


def norm(name):
    import unicodedata
    n = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    n = re.sub(r"\b(sir|lady|lord|dr|jr|sr|the|of|von|van|de)\b|[^a-z ]", " ", n).split()
    return n[-1] if n else ""


def is_done(person, title=""):
    seen = {norm(d) for d in DONE}
    return norm(person) in seen or (title and norm(title) in seen)


def factcheck(s, facts):
    r = gemini.ask([{"text": FACTCHECK.format(facts=facts, lines=json.dumps([l["t"] for l in s["lines"]], indent=1))}],
                   json_out=True, temperature=0.1)
    keep = []
    for i, l in enumerate(s["lines"]):
        v = next((x for x in (r.get("lines", []) if isinstance(r, dict) else r) if isinstance(x, dict) and x.get("i") == i), None)
        if v is None:
            keep.append(l)
            continue
        if not v.get("supported", True):
            if not v.get("fixed"):
                print("fact check: dropped a line", file=sys.stderr)
                continue
            print("fact check: fixed a line", file=sys.stderr)
            l["t"] = v["fixed"]
        if v.get("say") and v["say"] != l["t"]:
            l["say"] = v["say"]
        keep.append(l)
    s["lines"] = keep
    return s


def lint(s):
    """Mechanical style problems the editor must fix."""
    L = [l["t"] for l in s["lines"]]
    out = []
    if len(L[0].split()) > 14:
        out.append(f"line 1 has {len(L[0].split())} words; max 14")
    out += [f"line {i+1} has {len(t.split())} words; max 20" for i, t in enumerate(L) if len(t.split()) > 21]
    out += [f"line {i+1} has digits; write numbers as words" for i, t in enumerate(L) if re.search(r"\d", t)]
    out += [f"line {i+1} is a cut-off sentence; make it complete (end with . ? or !)"
            for i, t in enumerate(L[:-1]) if not re.search(r"[.?!…][\"')]*$", t.strip())]
    if re.search(r"\bloop", L[-1], re.I):
        out.append("the last line mentions looping; make it an unfinished thought that line 1 completes")
    n = sum(len(t.split()) for t in L)
    if not BAND[0] - 5 <= n <= BAND[1] + 5:
        out.append(f"total is {n} words; must be {BAND[0]}-{BAND[1]}")
    return out


def critic(s, facts):
    """Editor pass: score the script and rewrite weak lines (same facts, same line count)."""
    for _ in range(3):
        probs = lint(s)
        r = gemini.ask([{"text": CRITIC.format(facts=facts, problems="\n".join("- " + p for p in probs) or "- none",
                                                lines=json.dumps([l["t"] for l in s["lines"]], indent=1))
                         + (CRIME_CRITIC if MODE == "crime" else "") + LEN_NOTE}],
                       json_out=True, temperature=0.5)
        r = r[0] if isinstance(r, list) and r else r
        sc = r.get("scores", {}) if isinstance(r, dict) else {}
        print("editor scores:", sc, file=sys.stderr)
        new = [t if isinstance(t, str) else str(t.get("t", "")) for t in (r.get("lines", []) if isinstance(r, dict) else [])]
        if len(new) == len(s["lines"]):
            keep = []
            for l, t in zip(s["lines"], new):
                if t and t.strip():
                    l["t"] = t.strip()
                    l.pop("say", None)
                    keep.append(l)
            s["lines"] = keep
        if sc:
            s["_score"] = min(v for v in sc.values() if isinstance(v, (int, float))) - len(lint(s))
        if sc and min(sc.values()) >= 9 and not lint(s):
            break
    return s


def slug(name):
    s = re.sub(r"[^a-z]", "", name.lower().split()[-1])
    return s or "ep"


def validate(s):
    ids = [p["id"] for p in s["paintings"]]
    assert len(ids) == len(set(ids)) and 4 <= len(ids) <= 14, "paintings"
    used = set()
    for l in s["lines"]:
        imgs = l["img"] if isinstance(l["img"], list) else [l["img"]]
        for i in imgs:
            assert i in ids, f"unknown img {i}"
            used.add(i)
        l["sfx"] = [x for x in l.get("sfx", []) if (x if isinstance(x, str) else x[0]) in SFX]
        if l.get("g") not in ("dusk", "lamp", "night"):
            l["g"] = "dusk"
        if l.get("mood") and l["mood"] not in ("tension", "calm", "resolve"):
            l.pop("mood")
    s["paintings"] = [p for p in s["paintings"] if p["id"] in used]
    a, b = set(s["lines"][0]["t"].lower().split()), set(s["lines"][-1]["t"].lower().split())
    if len(s["lines"]) > 3 and len(a & b) >= 0.6 * max(1, len(b)):
        s["lines"].pop()  # last line just repeats the hook: the line before already leads back into it
    words = sum(len(l["t"].split()) for l in s["lines"])
    assert 80 <= words <= 240, f"{words} words"
    for k in ("comp", "char", "yt_title", "yt_desc", "yt_tags"):
        assert s.get(k), k
    s["comp"] = re.sub(r"[^A-Za-z]", "", s["comp"]) or "Ep"
    s["comp"] = s["comp"][0].upper() + s["comp"][1:]
    if "#shorts" not in s["yt_title"].lower():
        s["yt_title"] = s["yt_title"][:88] + " #Shorts"
    return s


def main():
    trends = trending()
    cands = []
    for _ in range(3):
        try:
            tp = CRIME_TOPIC if MODE == "crime" else TOPIC
            r = gemini.ask([{"text": tp.format(trends="\n".join("- " + t for t in trends[:120]) or "(none)", done=", ".join(DONE))}],
                           json_out=True)
            if isinstance(r, dict):
                r = r.get("candidates") or next((v for v in r.values() if isinstance(v, list)), [])
            cands = [c for c in r if isinstance(c, dict) and c.get("person") and c.get("wikipedia")]
            if cands:
                break
        except Exception as e:
            print("topic retry:", type(e).__name__, file=sys.stderr)
    topic, facts = None, ""
    for c in cands:
        if is_done(c["person"], c.get("wikipedia", "")):
            continue
        try:
            title, facts = wiki(c["wikipedia"])
        except Exception:
            continue
        if is_done(title):
            continue
        if MODE == "crime":
            try:
                if int(c.get("year") or 9999) > 1925 or not wiki_ok(title):
                    continue
            except Exception:
                continue
        if len(facts) > 3000:
            topic = dict(c, source=f"https://en.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}")
            break
    if not topic:
        sys.exit("no topic with a usable Wikipedia article")
    examples = open("eps/kelsey.json").read()
    plan = gemini.ask([{"text": STORY.format(person=topic["person"], trend=topic.get("trend", ""), facts=facts)}],
                      json_out=True, temperature=0.7)
    if isinstance(plan, list) and plan:
        plan = plan[0]
    import random
    ROLE, HOOK = tune.pick(ROLES, "role", HIST, random), tune.pick(HOOKS, "hook", HIST, random)
    extra = CRIME_RULES.format(role=ROLE, hook=HOOK) if MODE == "crime" else ""
    extra += ("\n\nFORMAT FOR THIS EPISODE: " + FORMAT_PICK["text"]) if FORMAT_PICK["text"] else ""
    extra += LEN_NOTE
    if os.path.exists("eps/_lessons.json"):
        rules = json.load(open("eps/_lessons.json")).get("rules", [])
        if rules:
            extra += "\n\nLESSONS FROM PAST VIDEOS (never at the cost of accuracy):\n" + "\n".join("- " + r for r in rules)
    drafts = []
    for attempt in range(4):
        if len(drafts) >= 2:
            break
        try:
            s = gemini.ask([{"text": WRITE.format(plan=json.dumps(plan, indent=1), notes=json.dumps(topic, indent=1),
                                                  facts=facts, sfx=SFX, examples=examples, gold=GOLD) + extra}],
                           json_out=True, temperature=0.8)
            if isinstance(s, list) and s:
                s = s[0]
            s = validate(s)
            s = validate(factcheck(s, facts))
            s = validate(critic(s, facts))
            s = validate(factcheck(s, facts))
            drafts.append(s)
        except Exception as e:
            print("rewrite needed:", type(e).__name__, str(e)[:60], file=sys.stderr)
            s = None
    if not drafts:
        sys.exit("could not write a valid spec")
    s = max(drafts, key=lambda d: d.get("_score", 0))
    print("best draft score:", s.pop("_score", None), file=sys.stderr)
    for d in drafts:
        d.pop("_score", None)
    import secrets
    ep = "e" + secrets.token_hex(4)
    s["comp"] = "Ep" + secrets.token_hex(4).upper()
    s["trend"] = topic.get("trend", "")
    s["mode"] = MODE
    s["voice"] = VOICE_PICK
    s["style_name"] = STYLE_PICK["name"]
    s["style_text"], s["bg_text"] = STYLE_PICK.get("style"), STYLE_PICK.get("bg")
    s["meta"] = {"n": N, "mode": MODE, "arm": ARM, "challenger": CHALLENGER, "cfg_version": CFG_VER, "style": STYLE_PICK["name"],
                 "format": FORMAT_PICK["name"], "voice": VOICE_PICK, "band": BAND, "person": topic["person"],
                 "role": ROLE if MODE == "crime" else "", "hook": HOOK if MODE == "crime" else "",
                 "words": sum(len(l["t"].split()) for l in s["lines"]), "lines": len(s["lines"])}
    if MODE == "crime":
        s["neg"] = s.get("neg", "") + ", corpse, dead body, blood, wound, gore, injury, weapon pointed, violence, noose"
        note = "Illustrated reconstruction from historical records; narration by AI voice."
        if note not in s.get("yt_desc", ""):
            s["yt_desc"] = s.get("yt_desc", "") + "\n\n" + note
    json.dump(s, open(f"eps/{ep}.json", "w"), indent=1, ensure_ascii=False)
    DONE.append(topic["person"])
    json.dump(DONE, open("done.json", "w"), indent=1)
    print(ep)


if __name__ == "__main__":
    main()
