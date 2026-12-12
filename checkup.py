# One-off health check (see .github/workflows/checkup.yml). Read-only: changes nothing here or on YouTube.
# The log shows counts only (public repo). Titles and suggestions go into report.txt, which is encrypted.
import json, sys, urllib.error, urllib.parse
import evolve, gemini   # evolve also moves into studio/

API = "https://www.googleapis.com/youtube/v3/"

SUGGEST = """These public YouTube Shorts have very few views. For each, suggest one better title: specific, under 70
characters, opens a curiosity gap, promises nothing the current title and description do not support.
VIDEOS: {videos}
Reply JSON only: [{{"id": "...", "title": "..."}}]"""


def get(tok, path, **q):
    try:
        return evolve.yget(API + path + "?" + urllib.parse.urlencode(q), tok)
    except urllib.error.HTTPError as e:
        sys.exit(f"YouTube refused the request (HTTP {e.code}); the token may lack the youtube.readonly scope")


def uploads(tok):
    """Every video on the channel, including private ones."""
    playlist = get(tok, "channels", part="contentDetails", mine="true")["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
    ids, page = [], ""
    while True:
        d = get(tok, "playlistItems", part="contentDetails", playlistId=playlist, maxResults=50, pageToken=page)
        ids += [i["contentDetails"]["videoId"] for i in d["items"]]
        page = d.get("nextPageToken", "")
        if not page:
            break
    out = []
    for i in range(0, len(ids), 50):
        out += get(tok, "videos", part="snippet,status,statistics", id=",".join(ids[i:i + 50]))["items"]
    return out


def count(values):
    return {v: values.count(v) for v in sorted(set(values))}


def views(v):
    return int(v.get("statistics", {}).get("viewCount", 0))


def bucket(n):
    return "0" if n == 0 else "1-99" if n < 100 else "100-999" if n < 1000 else "1000+"


def main():
    tok = evolve.access_token()
    all_ = uploads(tok)
    pub = evolve.jl("../published.json", [])
    mine = {p.get("vid") or p.get("url", "").rstrip("/").split("/")[-1] for p in pub}
    new = [v for v in all_ if v["id"] in mine]
    lessons = evolve.jl("eps/_lessons.json", {})
    lines = [f"videos on channel: {len(all_)}"]
    for name, group in (("all videos", all_), ("made by this pipeline", new)):
        lines += [f"{name} - visibility: {count([v['status']['privacyStatus'] for v in group])}",
                  f"{name} - upload status: {count([v['status']['uploadStatus'] for v in group])}",
                  f"{name} - rejected because: {count([v['status']['rejectionReason'] for v in group if v['status'].get('rejectionReason')])}",
                  f"{name} - views: {count([bucket(views(v)) for v in group])}"]
    lines += [f"waiting to be posted: {len(evolve.jl('../queue.json', []))}",
              f"posted by pipeline: {len(pub)}; found on channel: {len(new)}",
              f"video reviews: {len(lessons.get('reviews', {}))}; writing rules: {len(lessons.get('rules', []))}"]
    print("\n".join(lines))
    weak = sorted((v for v in all_ if v["status"]["privacyStatus"] == "public" and views(v) < 100),
                  key=lambda v: v["snippet"]["publishedAt"], reverse=True)[:30]
    better = {}
    if weak:
        try:
            ask = [{"id": v["id"], "title": v["snippet"]["title"], "about": v["snippet"].get("description", "")[:300]} for v in weak]
            better = {x["id"]: x["title"] for x in gemini.ask([{"text": SUGGEST.format(videos=json.dumps(ask))}], json_out=True, temperature=0.5)}
        except Exception:
            print("title suggestions unavailable")
    with open(evolve.REPORT, "w") as f:
        f.write("\n".join(lines) + "\n\nLOW-VIEW PUBLIC VIDEOS AND SUGGESTED TITLES\n")
        for v in weak:
            f.write(f"\nhttps://youtube.com/shorts/{v['id']} ({views(v)} views)\n  now: {v['snippet']['title']}\n  try: {better.get(v['id'], '-')}\n")


if __name__ == "__main__":
    main()
