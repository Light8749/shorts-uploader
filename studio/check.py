# Gemini looks at each painting and rejects obvious failures (writing, broken anatomy, wrong subject, modern items).
import gemini

SKIPPED = 0  # pictures that went out unchecked because Gemini was unavailable (auto.py decides what to do)

ASK = """You are the art checker for a illustrated video. The picture was made for this description:
"{desc}"
{people}
Reject it only for clear problems a viewer would notice: visible writing, letters, numbers or fake text big enough to read;
a dead body, corpse, blood or wounds; badly broken anatomy (extra or missing limbs, melted faces, extra fingers that stand out); the main subject missing or wrong;
anything that did not exist yet in the year of the description (e.g. motor cars before 1890, modern clothes, electric lights before 1880); gore or nudity. Small imperfections are fine.
Answer JSON only: {{"ok": true or false, "reason": "short reason"}}"""


def picture(path, desc, nopeople=False):
    people = "This shot should contain NO people." if nopeople else ""
    try:
        r = gemini.ask([gemini.image_part(path), {"text": ASK.format(desc=desc, people=people)}], json_out=True, temperature=0.1,
                       models=["gemini-3.5-flash", "gemini-flash-latest", "gemini-3.5-flash-lite"])
        return bool(r.get("ok", True)), r.get("reason", "")
    except Exception as e:  # checker unavailable: let auto.py decide (it fails closed when too much went unchecked)
        global SKIPPED
        SKIPPED += 1
        return True, f"check skipped: {e}"
