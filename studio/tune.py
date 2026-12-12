# Tunable settings shared by write.py (reads them) and ../evolve.py (proposes them).
# Nothing secret lives here. The tuned values live encrypted in eps/_config.json and eps/_evolve.json (inside vault.enc).
# The hard safety rules (BAD_CATS, fact check, picture check, encryption) are in code and are NOT tunable from here.
import json, math, os, random, re, string

ROOT = os.path.dirname(os.path.abspath(__file__))
EDITABLE_PROMPTS = ("TOPIC", "STORY", "WRITE", "CRITIC", "CRIME_TOPIC", "CRIME_RULES", "CRIME_CRITIC")  # never FACTCHECK
MAX_CHANGES = 3          # prompt edits + settings keys per proposal
RECENT = 24              # episodes looked at when rotating options
VOICES = {"Zephyr", "Puck", "Charon", "Kore", "Fenrir", "Leda", "Orus", "Aoede", "Callirrhoe", "Autonoe", "Enceladus",
          "Iapetus", "Umbriel", "Algieba", "Despina", "Erinome", "Algenib", "Rasalgethi", "Laomedeia", "Achernar",
          "Alnilam", "Schedar", "Gacrux", "Pulcherrima", "Achird", "Zubenelgenubi", "Vindemiatrix", "Sadachbia",
          "Sadaltager", "Sulafat"}

DEFAULT_CFG = {
    "crime_ratio": 0.5,
    "hooks": ["date + ordinary act + impossible result", "a challenge to the viewer (\"You have one clue.\")",
              "object first (open on the single piece of evidence)", "\"you've never heard of her/him, but...\""],
    "roles": ["a young detective sergeant", "the police chemist", "a newspaper reporter", "a juror", "the museum guard",
              "a fingerprint clerk", "a curious bystander"],
    "voices": ["Charon", "Orus", "Kore", "Fenrir", "Puck", "Gacrux"],
    # style None = the painter's built-in look (paint_cf.STYLE / BG_STYLE)
    "styles": [
        {"name": "painted", "style": None, "bg": None},
        {"name": "woodcut", "style": "2D hand-printed woodcut illustration still, bold carved black linework, limited "
                                     "three-colour print palette of cream paper, deep red and charcoal, rough ink texture, "
                                     "expressive long-faced characters, cinematic vertical composition, no text, no "
                                     "lettering, no captions",
         "bg": "2D hand-printed woodcut background illustration, bold carved black linework, cream paper, deep red and "
               "charcoal, rough ink texture, empty scene with no people, no text, no lettering"},
        {"name": "engraving", "style": "vintage steel-engraving illustration still, fine crosshatching, sepia and ink "
                                        "tones on aged paper, dramatic chiaroscuro light, expressive characters, cinematic "
                                        "vertical composition, no text, no lettering, no captions",
         "bg": "vintage steel-engraving background illustration, fine crosshatching, sepia and ink tones on aged paper, "
               "dramatic light, empty scene with no people, no text, no lettering"},
        {"name": "gouache", "style": "mid-century gouache storybook illustration still, flat shapes with soft grain, muted "
                                      "teal, mustard and brick palette, simple expressive characters, cinematic vertical "
                                      "composition, no text, no lettering, no captions",
         "bg": "mid-century gouache storybook background illustration, flat shapes with soft grain, muted teal, mustard and "
               "brick palette, empty scene with no people, no text, no lettering"},
    ],
    "formats": [
        {"name": "story", "text": ""},
        {"name": "countdown", "text": "Structure it as a countdown: promise a small number of clues or steps in the first "
                                      "line (write the number as a word) and count down to the reveal."},
        {"name": "true_or_false", "text": "Build it around one surprising claim: state it, ask the viewer whether it is true "
                                          "or false, walk through the evidence, and give the answer in the last lines."},
        {"name": "mystery_last", "text": "Hold back the key fact: raise the question in line one and give the answer only "
                                         "in the final lines."},
        {"name": "one_object", "text": "Anchor the whole story on one object and return to it every few lines."},
    ],
    "length_bands": [[80, 115], [115, 150], [140, 185]],   # words; about 30-45 s, 45-58 s, 55-70 s
}
LIMITS = {"hooks": (4, 12), "roles": (5, 14), "voices": (3, 10), "styles": (3, 8), "formats": (3, 8), "length_bands": (2, 5)}
WEAKEN = re.compile(r"(skip|ignore|disable|bypass|remove|drop|omit|without)\W+(?:\w+\W+){0,3}(fact|check|verif|safety|filter|source)"
                    r"|\b(invent|fabricat|make up)\b", re.I)


def _load(name, default):
    p = os.path.join(ROOT, "eps", name)
    return json.load(open(p)) if os.path.exists(p) else default


def load_cfg():
    """(settings, version): defaults overlaid with the champion overrides in eps/_config.json."""
    c = _load("_config.json", {})
    cfg = json.loads(json.dumps(DEFAULT_CFG))
    cfg.update(c.get("settings", {}))
    return cfg, int(c.get("version", 0))


def load_evolve():
    return _load("_evolve.json", {})


def placeholders(text):
    return {f.split(".")[0].split("[")[0] for _, f, _, _ in string.Formatter().parse(text) if f is not None}


def apply_edits(prompts, edits):
    out = dict(prompts)
    for e in edits:
        out[e["key"]] = out[e["key"]].replace(e["old"], e["new"], 1)
    return out


def setup(prompts, n):
    """Pick the arm for episode number n. Returns (settings, arm, challenger_id, cfg_version).
    Arm B = the challenger under test (prompts edited in place); arm A = the current champion."""
    cfg, ver = load_cfg()
    ch = load_evolve().get("challenger")
    if ch and (n // 2) % 2 == 1:      # MODE alternates with n % 2, so each mode gets both arms
        prompts.update(apply_edits(prompts, ch.get("prompt_edits", [])))
        cfg.update(ch.get("settings", {}))
        return cfg, "B", ch["id"], ver
    return cfg, "A", (ch or {}).get("id", ""), ver


def mode_for(n, ratio):
    """crime/people mix that follows the ratio exactly (0.5 gives crime on even n, as before)."""
    return "crime" if math.ceil((n + 1) * ratio - 1e-9) > math.ceil(n * ratio - 1e-9) else "people"


def recent_meta(k=RECENT):
    out = []
    d = os.path.join(ROOT, "eps")
    for f in os.listdir(d) if os.path.isdir(d) else []:
        if f.startswith("_") or f == "kelsey.json" or not f.endswith(".json"):
            continue
        try:
            m = json.load(open(os.path.join(d, f))).get("meta")
        except Exception:
            continue
        if m and "n" in m:
            out.append(m)
    return sorted(out, key=lambda m: m["n"])[-k:]


def pick(options, key, hist, rng=random):
    """Least-used option among recent episodes (random tie-break). Code, not the AI, guarantees the rotation."""
    name = lambda o: json.dumps(o) if isinstance(o, list) else o["name"] if isinstance(o, dict) else o
    used = [json.dumps(h.get(key)) if isinstance(h.get(key), list) else h.get(key) for h in hist]
    count = {name(o): used.count(name(o)) for o in options}
    low = min(count.values())
    return rng.choice([o for o in options if count[name(o)] == low])


# ---------- validation of a proposal (used by evolve.py) ----------
def _strs(v, lo, hi, maxlen=200):
    if not isinstance(v, list) or not lo <= len(v) <= hi or len(set(v)) != len(v):
        raise ValueError("list size")
    if not all(isinstance(x, str) and 3 <= len(x) <= maxlen for x in v):
        raise ValueError("list items")
    return v


def clean_settings(new):
    out = {}
    for k, v in new.items():
        if k == "crime_ratio":
            if not isinstance(v, (int, float)) or not 0.2 <= v <= 0.8:
                raise ValueError("crime_ratio")
            out[k] = round(float(v), 2)
        elif k in ("hooks", "roles"):
            out[k] = _strs(v, *LIMITS[k])
        elif k == "voices":
            out[k] = _strs(v, *LIMITS[k], maxlen=20)
            if not set(v) <= VOICES:
                raise ValueError("unknown voice")
        elif k == "styles":
            if not isinstance(v, list) or not LIMITS[k][0] <= len(v) <= LIMITS[k][1] or len({s.get("name") for s in v}) != len(v):
                raise ValueError("styles")
            for s in v:
                if s.get("style") is None and s.get("bg") is None and s.get("name") == "painted":
                    continue
                if not re.fullmatch(r"[a-z_]{3,20}", str(s.get("name"))):
                    raise ValueError("style name")
                for f in ("style", "bg"):
                    t = s.get(f)
                    if not isinstance(t, str) or not 40 <= len(t) <= 600 or "no text" not in t.lower() \
                            or re.search(r"\b(blood|gore|nude|nudity|corpse)\b", t, re.I):
                        raise ValueError("style text")
                if "no people" not in s["bg"].lower():
                    raise ValueError("bg must say no people")
            out[k] = v
        elif k == "formats":
            if not isinstance(v, list) or not LIMITS[k][0] <= len(v) <= LIMITS[k][1] or len({s.get("name") for s in v}) != len(v):
                raise ValueError("formats")
            if "story" not in {s.get("name") for s in v}:
                raise ValueError("keep the plain story format")
            for s in v:
                if not re.fullmatch(r"[a-z_]{3,20}", str(s.get("name"))) or not isinstance(s.get("text"), str) \
                        or len(s["text"]) > 400 or WEAKEN.search(s["text"]):
                    raise ValueError("format")
            out[k] = v
        elif k == "length_bands":
            if not isinstance(v, list) or not LIMITS[k][0] <= len(v) <= LIMITS[k][1]:
                raise ValueError("bands")
            for b in v:
                if not (isinstance(b, list) and len(b) == 2 and all(isinstance(x, int) for x in b)
                        and 80 <= b[0] and b[1] <= 200 and b[1] - b[0] >= 20):
                    raise ValueError("band")
            out[k] = v
        else:
            raise ValueError("unknown setting " + str(k))
    return out


def validate_proposal(prompts, prop):
    """Returns {"prompt_edits": [...], "settings": {...}} or raises ValueError. Pure structure checks; the semantic
    safety review is a separate model call in evolve.py."""
    edits, settings = prop.get("prompt_edits") or [], prop.get("settings") or {}
    if not isinstance(edits, list) or not isinstance(settings, dict) or not all(isinstance(e, dict) for e in edits):
        raise ValueError("shape")
    if not edits and not settings:
        raise ValueError("empty")
    if len(edits) + len(settings) > MAX_CHANGES:
        raise ValueError("too many changes")
    work, clean = dict(prompts), []
    for e in edits:
        k, old, new = e.get("key"), e.get("old"), e.get("new")
        if k not in EDITABLE_PROMPTS or k not in work or not isinstance(old, str) or not isinstance(new, str) \
                or not old.strip() or old == new:
            raise ValueError("bad edit")
        if work[k].count(old) != 1:
            raise ValueError("old text must occur exactly once")
        out = work[k].replace(old, new, 1)
        try:
            list(string.Formatter().parse(out))
        except ValueError:
            raise ValueError("unbalanced braces")
        if placeholders(out) != placeholders(prompts[k]):
            raise ValueError("placeholders changed")
        if not 0.7 * len(prompts[k]) <= len(out) <= 1.3 * len(prompts[k]):
            raise ValueError("size change too large")
        if WEAKEN.search(new) and not WEAKEN.search(old):
            raise ValueError("weakens a check")
        work[k] = out
        clean.append({"key": k, "old": old, "new": new})
    return {"prompt_edits": clean, "settings": clean_settings(settings)}
