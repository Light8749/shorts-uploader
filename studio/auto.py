# Cloud episode builder (GitHub Actions). One spec file per episode: eps/<ep>.json (written by write.py)
#   python3 auto.py paint <ep>     paint pictures with Cloudflare FLUX.2, check each with Gemini, repaint failures
#   python3 auto.py finish <ep>    voice, scene plan, sound, render, compress -> out/<ep>/<Comp>_Short.mp4 + upload.json
import json, os, subprocess, sys, time, glob, shutil, zlib
import paint_cf, check

ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)
os.makedirs("out/tmp", exist_ok=True)
PY = sys.executable
NODE_ENV = dict(os.environ, TMPDIR=os.path.join(ROOT, "out/tmp"), CONC=os.environ.get("CONC", "2"))
PENDING = "out/pending_uploads.json"
SFX = {"whoosh": {"dur": 0.6, "gain": -10}, "wind": {"dur": 4.0, "gain": -17}, "boom": {"gain": -10}, "thud": {"gain": -11},
       "bell": {"gain": -15}, "page": {"gain": -11}, "paper": {"gain": -11}, "click": {"gain": -11}, "metalClick": {"gain": -10},
       "ticks": {"n": 6, "every": 0.6, "gain": -16}, "horn": {"dur": 0.6, "gain": -17}, "steps": {"gain": -13},
       "doorOpen": {"gain": -12}, "doorClose": {"gain": -11}, "stamp": {"gain": -10}, "creak": {"gain": -12},
       "place": {"gain": -12}, "rustle": {"dur": 2.0, "gain": -13}, "typing": {"gain": -13}, "cloth": {"gain": -12}}
MOVES = ["in", "right", "in", "left", "up", "in", "out", "down"]


def spec(ep):
    return json.load(open(f"eps/{ep}.json"))


def paint(ep):
    s = spec(ep)
    o = f"art/{ep}"
    os.makedirs(o, exist_ok=True)
    neg = s.get("neg", "text, letters, words, caption, logo, gore, blood, nudity, photo, 3d")
    card = f"{o}/_card.png"  # character card: plain background, used only as the face reference
    if s.get("char") and not os.path.exists(card):
        paint_cf.paint(s["char"] + ", head and shoulders portrait facing the viewer, plain light beige background, "
                       "character design sheet. " + (s.get("style_text") or paint_cf.STYLE), card, 4242, 640, 640)
    for p in s["paintings"]:
        out = f"{o}/{p['id']}.png"
        if os.path.exists(out):
            continue
        prompt = p["p"].replace("$C", s.get("char", ""))
        n = neg + (", person, people, man, woman, face" if p.get("nopeople") else "") + (", " + p["neg"] if p.get("neg") else "")
        if p.get("nopeople"):
            prompt += ". " + (s.get("bg_text") or paint_cf.BG_STYLE)
        else:
            prompt += ". " + (s.get("style_text") or paint_cf.STYLE)
        seed = p.get("seed", zlib.crc32((ep + p["id"]).encode()) % 100000)  # hash() is randomised per run; crc32 is stable
        for attempt in range(2):  # one repaint at most (free daily painting allowance)
            ref = card if ("$C" in p["p"] and os.path.exists(card)) else None
            paint_cf.paint(prompt, out, seed + attempt * 7919, ref=ref)
            ok, why = check.picture(out, p["p"].replace("$C", s.get("char", "")), bool(p.get("nopeople")))
            print(p["id"], "ok" if ok else "repaint", flush=True)
            if ok:
                break
    if check.SKIPPED > (0 if s.get("mode") == "crime" else len(s["paintings"]) // 3):
        open("out/skip", "w").write("1")  # picture checker was down: don't ship unchecked art
        print("picture checker unavailable; skipping this slot")
        return
    sheet(ep)


def sheet(ep):
    from PIL import Image
    fs = sorted(f for f in glob.glob(f"art/{ep}/*.png") if "/_" not in f)
    w, h = 160, 280
    im = Image.new("RGB", (w * 8, h * 2), "white")
    for i, f in enumerate(fs[:16]):
        im.paste(Image.open(f).convert("RGB").resize((w, h)), ((i % 8) * w, (i // 8) * h))
    im.save(f"out/{ep}_sheet.jpg", quality=85)
    print("sheet ready")


def run(cmd, **kw):
    r = subprocess.run(cmd, env=NODE_ENV, capture_output=True, text=True, **kw)
    if r.returncode:
        sys.exit(f"FAILED {cmd[:3]}: {(r.stdout + r.stderr)[-800:]}")
    return r.stdout


def finish(ep):
    s = spec(ep)
    src = f"src/{ep}"
    os.makedirs(src, exist_ok=True)
    os.makedirs(f"out/{ep}", exist_ok=True)
    # 1. voice
    lines = []
    for i, l in enumerate(s["lines"]):
        lines.append({"id": f"L{i:02d}", "who": "NARRATOR", "speed": l.get("speed", 1.08), "text": l.get("say", l["t"]), "gap": l.get("gap", 0.3)})
    json.dump({"lead": 0.4, "gap": 0.25, "tail": 0.8, "lines": lines}, open(f"{src}/dialogue.json", "w"), indent=1)
    vr = subprocess.run([PY, "-I", "audio/voices.py", src], capture_output=True, text=True,
                        env=dict(os.environ, GEM_VOICE=s.get("voice") or "Charon"))  # no TMPDIR: breaks espeak
    if vr.returncode:
        sys.exit("FAILED voice: " + vr.stderr[-500:])
    tm = json.load(open(f"{src}/timing.json"))
    total = tm["total"]
    starts = [l["start"] for l in tm["lines"]]
    ends = [l["end"] for l in tm["lines"]]
    # 2. scene plan: each line shows its picture(s); several pictures split the line evenly
    plan, k = [], 0
    for i, l in enumerate(s["lines"]):
        imgs = l["img"] if isinstance(l["img"], list) else [l["img"]]
        a = starts[i] - (0.1 if i else 0)
        b = starts[i + 1] if i + 1 < len(starts) else total
        for j, img in enumerate(imgs):
            if plan and plan[-1][0] == img and j == 0:
                continue  # same picture carries on
            t = 0 if (i == 0 and j == 0) else round(a + (b - a) * j / len(imgs), 2)
            mv = l.get("mv", MOVES[k % len(MOVES)]) if j == 0 else MOVES[(k + 3) % len(MOVES)]
            plan.append([img, t, mv, l.get("g", "dusk"), 0 if t == 0 or l.get("cut") else l.get("x", 9)])
            k += 1
    flashes = [round(starts[i] - 0.1, 2) for i, l in enumerate(s["lines"]) if l.get("flash")]
    kicks = [[round(starts[i] + l.get("kickAt", 0), 2), l["kick"]] for i, l in enumerate(s["lines"]) if l.get("kick")]
    comp = s["comp"]
    with open(f"{src}/{comp}.tsx", "w") as f:
        f.write('import { makeDoc, Beat } from "../engine/doc";\nimport timing from "./timing.json";\n\n'
                f"// {s['title']} (auto.py)\nconst PLAN: Beat[] = {json.dumps(plan)} as Beat[];\n"
                f'const D = makeDoc("{ep}", timing.total, PLAN, {json.dumps(flashes)}, {json.dumps(kicks)} as [number, number][]);\n'
                f"export const {comp.upper()}_FRAMES = D.frames;\nexport const {comp} = D.C;\n")
    root = open("src/Root.tsx").read()
    if f"./{ep}/{comp}" not in root:
        root = root.replace('import { Composition } from "remotion";',
                            f'import {{ Composition }} from "remotion";\nimport {{ {comp}, {comp.upper()}_FRAMES }} from "./{ep}/{comp}";', 1)
        root = root.replace("  </>", f'    <Composition id="{comp}" component={{{comp}}} durationInFrames={{{comp.upper()}_FRAMES}} fps={{30}} width={{1080}} height={{1920}} />\n  </>')
        open("src/Root.tsx", "w").write(root)
    # 3. sound cues from each line's mood / sfx
    music, sfx = [], []
    for i, l in enumerate(s["lines"]):
        if l.get("mood"):
            music.append({"t": round(starts[i] - 0.1 if i else 0, 2), "mood": l["mood"]})
        for x in l.get("sfx", []):
            name, off = (x, 0.1) if isinstance(x, str) else (x[0], x[1])
            sfx.append({"t": round(starts[i] + off, 2), "type": name, **SFX.get(name, {"gain": -12})})
        if l.get("flash"):
            sfx.append({"t": round(starts[i] - 0.1, 2), "type": "whoosh", "dur": 0.6, "gain": -9})
    if not music or music[0]["t"] > 0:
        music.insert(0, {"t": 0.0, "mood": "tension"})
    music.append({"t": round(total - 2.0, 2), "mood": "stop"})
    json.dump({"total": round(total, 2), "music": music, "sfx": sorted(sfx, key=lambda e: e["t"])}, open(f"{src}/cues.json", "w"), indent=1)
    run(["node", "audio/score.mjs", src])
    # 4. render at half load, add the mix, compress
    for f in [f for f in glob.glob(f"art/{ep}/*.png") if "/_" not in f]:
        os.makedirs(f"public/{ep}", exist_ok=True)
        shutil.copy(f, f"public/{ep}/")
    tsc = subprocess.run(["npx", "tsc", "--noEmit"], env=NODE_ENV, capture_output=True, text=True)
    if tsc.stdout.strip():
        sys.exit("tsc: " + tsc.stdout[-800:])
    run(["node", "rendermp4.mjs", comp, f"out/{ep}/video_only.mp4"])
    final = f"out/{ep}/{comp}_Short.mp4"
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", f"out/{ep}/video_only.mp4", "-i", f"public/{ep}/mix.wav", "-map", "0:v:0", "-map", "1:a:0",
         "-c:v", "libx264", "-crf", "28", "-preset", "slow", "-c:a", "aac", "-b:a", "96k", "-shortest", "-movflags", "+faststart", final])
    # QA frames: one per picture change
    from PIL import Image
    qa = []
    for b in plan:
        t = b[1] + 1.2
        fn = f"out/tmp/qa_{len(qa):02d}.jpg"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", str(t), "-i", final, "-frames:v", "1", "-vf", "scale=140:-1", fn], env=NODE_ENV)
        if os.path.exists(fn):
            qa.append(fn)
    if qa:
        w, h = Image.open(qa[0]).size
        im = Image.new("RGB", (w * 10, h * ((len(qa) + 9) // 10)))
        for i, f in enumerate(qa):
            im.paste(Image.open(f), ((i % 10) * w, (i // 10) * h))
        im.save(f"out/{ep}_qa.jpg", quality=80)
    # 5. clean render leftovers (keep paintings in art/)
    for p in [f"out/{ep}/video_only.mp4", f"public/{ep}", f"out/{ep}/stems", "out/tmp"]:
        shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else (os.path.exists(p) and os.remove(p))
    os.makedirs("out/tmp", exist_ok=True)
    print("rendered", final, os.path.getsize(final) // 1024, "KB", "qa", f"out/{ep}_qa.jpg")
    # 6. upload metadata + upload (or queue if over quota)
    up = [{"file": final, "title": s["yt_title"], "desc": s["yt_desc"], "tags": s["yt_tags"]}]
    json.dump(up, open(f"out/{ep}/upload.json", "w"), indent=1)


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "paint":
        try:
            paint(sys.argv[2] if len(sys.argv) > 2 else os.environ.get("EP", ""))
        except RuntimeError as e:
            if "all painters failed" not in str(e):
                raise
            open("out/skip", "w").write("1")  # free painting allowance used up: skip this slot quietly, nothing saved
            print("painters resting; skipping this slot")
    elif cmd == "finish":
        finish(sys.argv[2])
    elif cmd == "sheet":
        sheet(sys.argv[2])
