# Publishes the next queued item (runs on GitHub Actions; prints nothing that identifies the content).
import datetime, json, os, random, subprocess, sys, urllib.error, urllib.parse, urllib.request
import vault

now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
today = now.strftime("%Y-%m-%d")
rnd = random.Random("slot-" + os.environ.get("STUDIO_KEY", "")[:8] + today)  # private, different every day
while True:
    plan = sorted(rnd.sample(range(5, 21), 6))
    if all(b - a >= 2 for a, b in zip(plan, plan[1:])):
        break
pub = json.load(open("published.json")) if os.path.exists("published.json") else []
done_today = sum(1 for p in pub if p.get("at", "").startswith(today))
due = sum(1 for h in plan if h <= now.hour)
if os.environ.get("FORCE") != "1" and done_today >= due:
    print("idle"); sys.exit(0)
queue = json.load(open("queue.json")) if os.path.exists("queue.json") else []
if not queue:
    print("empty"); sys.exit(0)
item = queue[0]
asset = item["asset"]
subprocess.run(["gh", "release", "download", "data", "-p", asset, "-O", asset, "--clobber"], check=True, capture_output=True)
if asset.endswith(".bin"):
    vault.dec(asset, "v.mp4")
else:
    os.rename(asset, "v.mp4")

c = json.loads(os.environ["YT_CLIENT"]); c = c.get("installed") or c.get("web")
tok = json.load(urllib.request.urlopen(c["token_uri"], urllib.parse.urlencode({
    "refresh_token": os.environ["YT_REFRESH"], "client_id": c["client_id"],
    "client_secret": c["client_secret"], "grant_type": "refresh_token"}).encode()))["access_token"]
title = item["title"]
if "#shorts" not in title.lower():
    title = (title[:90] + " #Shorts").strip()
meta = {"snippet": {"title": title[:100], "description": item.get("desc", ""), "tags": item.get("tags", []),
                    "categoryId": "27"}, "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False}}
size = os.path.getsize("v.mp4")
try:
    loc = urllib.request.urlopen(urllib.request.Request(
        "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
        json.dumps(meta).encode(), method="POST",
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json; charset=UTF-8",
                 "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)})).headers["Location"]
    vid = json.load(urllib.request.urlopen(urllib.request.Request(
        loc, open("v.mp4", "rb").read(), method="PUT", headers={"Authorization": f"Bearer {tok}"})))["id"]
except urllib.error.HTTPError as e:
    body = e.read().decode()
    if "uploadLimitExceeded" in body or "quota" in body.lower():
        print("limit reached, retry later"); sys.exit(0)
    sys.exit(f"publish failed: HTTP {e.code}")
# Record the upload FIRST: if anything below fails, the next run must not post this video again.
queue.pop(0)
json.dump(queue, open("queue.json", "w"), indent=1)
pub.append({"title": item["title"], "url": f"https://youtube.com/shorts/{vid}", "at": now.isoformat(timespec="minutes"),
            "ep": item.get("ep", ""), "vid": vid})
json.dump(pub, open("published.json", "w"), indent=1)
print(f"published 1 ({len(queue)} left)")
try:
    os.remove("v.mp4")
    subprocess.run(["gh", "release", "delete-asset", "data", asset, "-y"], check=True, capture_output=True)
except Exception:
    print("cleanup skipped")  # a leftover release asset is harmless; a second upload is not
