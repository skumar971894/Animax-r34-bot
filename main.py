import os, sys, json, time, random, hashlib, subprocess, requests

# ---------------- settings you can change ----------------
MIN_SCORE = 20                 # default; a route can set "min_score"
SCORE_FLOOR = 5                # lowest score used if a category runs dry
AUTO_RELAX = True
MIN_SIDE = 800                 # skip images smaller than this (pixels)
MIN_GAP, MAX_GAP = 3600, 7200  # seconds between posts: 1 to 2 hours, random
STAGGER_START = True           # spread the first posts of all channels
STAGGER_SPREAD = 1800          # ...over this many seconds
MAX_UPLOAD = 8_000_000
WEBHOOK_NAME = ""
EXTRA_QUERY = ""               # AI-generated posts are allowed
# any tag CONTAINING one of these words is rejected
BLOCK_WORDS = ("loli", "shota", "child", "toddler", "infant", "baby",
               "underage", "minor", "teen", "preteen", "cub", "young",
               "aged_down", "kindergarten", "elementary")
LOW_QUALITY = {"lowres", "jpeg_artifacts", "sketch", "unfinished",
               "bad_anatomy", "bad_proportions", "bad_hands", "bad_feet"}
# ----------------------------------------------------------

RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "280"))
TICK = 5
FETCH_LIMIT = 100
QUEUE_MAX = 25
MAX_PID = 2000                 # highest page number tried
API_SPACING = 1.0
HOOK_POSTED_MAX = 2500
CHECKPOINT_EVERY = 180
SEEN_FILE = "seen.json"
BRANCH = os.environ.get("GITHUB_REF_NAME") or "main"
ON_GITHUB = bool(os.environ.get("GITHUB_ACTIONS"))
API_URL = "https://api.rule34.xxx/index.php"
IMAGE_EXT = {"jpg", "jpeg", "png", "gif", "webp"}

USER_ID = os.environ.get("R34_USER_ID", "").strip()
API_KEY = os.environ.get("R34_API_KEY", "").strip()

SESSION = requests.Session()
SESSION.headers["User-Agent"] = "github-actions:r34-to-discord:v1.1"
_api = {"last": 0.0, "block": 0.0}


def log(*a):
    print(*a, flush=True)


# ---------------- saved state ----------------
def git(*args):
    return subprocess.run(["git", *args], capture_output=True,
                          text=True, timeout=90)


def sync_state():
    """Pull the newest seen.json so a queued run never starts stale."""
    if not ON_GITHUB:
        return
    try:
        if git("fetch", "--depth=1", "origin", BRANCH).returncode == 0:
            git("checkout", "FETCH_HEAD", "--", SEEN_FILE)
    except Exception as e:
        log("sync error:", type(e).__name__)


def load_state():
    try:
        with open(SEEN_FILE) as f:
            d = json.load(f)
    except Exception:
        d = {}
    h = d.get("h", {}) if isinstance(d, dict) else {}
    h = {k: v for k, v in h.items() if isinstance(v, dict)}
    for v in h.values():
        v.setdefault("next", 0)
        v.setdefault("posted", [])
    return {"h": h}


def save_state(state):
    with open(SEEN_FILE, "w") as f:
        json.dump(state, f, separators=(",", ":"))


def checkpoint(state):
    save_state(state)
    if not ON_GITHUB:
        return
    for _ in range(3):
        try:
            git("config", "user.name", "bot")
            git("config", "user.email", "bot@users.noreply.github.com")
            if git("fetch", "--depth=1", "origin", BRANCH).returncode != 0:
                time.sleep(3)
                continue
            git("reset", "--mixed", "FETCH_HEAD")
            git("add", SEEN_FILE)
            if git("diff", "--cached", "--quiet").returncode == 0:
                return
            git("commit", "-m", "update seen")
            r = git("push", "origin", f"HEAD:{BRANCH}")
            if r.returncode == 0:
                return
            log("push failed, retrying:", r.stderr[:150])
        except Exception as e:
            log("checkpoint error:", type(e).__name__)
        time.sleep(3)
    log("could not save state to GitHub")


def hook_key(url):
    return hashlib.sha256(url.encode()).hexdigest()[:16]


def hook_state(state, url, delay):
    k = hook_key(url)
    if k not in state["h"]:
        state["h"][k] = {"next": time.time() + delay, "posted": []}
    return state["h"][k]


def soonest(state):
    times = [h["next"] for h in state["h"].values()]
    return min(times) if times else 0


# ---------------- routes ----------------
def load_routes():
    text = os.environ.get("ROUTES", "")
    for bad, fixed in (("\u00a0", " "), ("\u200b", ""), ("\ufeff", ""),
                       ("\u2018", "'"), ("\u2019", "'"),
                       ("\u201c", '"'), ("\u201d", '"')):
        text = text.replace(bad, fixed)
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as e:
        lines = text.splitlines()
        bad_line = lines[e.lineno - 1] if 0 < e.lineno <= len(lines) else ""
        log(f"ROUTES is not valid JSON: {e.msg} at line {e.lineno}, "
            f"column {e.colno}")
        log("That line starts with:", ascii(bad_line[:12]))
        sys.exit(1)
    routes = []
    for i, r in enumerate(raw):
        tags = str(r.get("tags", "")).strip().lower()
        hooks = [h.strip() for h in r.get("webhooks", [])
                 if isinstance(h, str) and h.strip().startswith("https://")]
        hooks = list(dict.fromkeys(hooks))
        if not tags or not hooks:
            log(f"route #{i + 1} skipped (needs tags and a webhook)")
            continue
        routes.append({"tags": tags, "hooks": hooks,
                       "min_score": int(r.get("min_score", MIN_SCORE))})
    return routes


# ---------------- Rule34 ----------------
def api_page(tags, min_score, pid):
    """Returns (ok, list). ok=False means an error (not just 'no results')."""
    if time.time() < _api["block"]:
        return False, []
    wait = _api["last"] + API_SPACING - time.time()
    if wait > 0:
        time.sleep(wait)
    params = {"page": "dapi", "s": "post", "q": "index", "json": "1",
              "tags": f"{tags} score:>={min_score} {EXTRA_QUERY}".strip(),
              "limit": FETCH_LIMIT, "pid": pid,
              "user_id": USER_ID, "api_key": API_KEY}
    try:
        r = SESSION.get(API_URL, params=params, timeout=40)
    except Exception as e:
        _api["last"] = time.time()
        log(f"[{tags}] request error: {type(e).__name__}")
        return False, []
    _api["last"] = time.time()
    if r.status_code == 429:
        _api["block"] = time.time() + 60
        log("Rule34 rate limit, pausing 60s")
        return False, []
    text = r.text.strip()
    if r.status_code != 200:
        log(f"[{tags}] Rule34 HTTP {r.status_code}: {text[:120]}")
        return False, []
    if "Missing authentication" in text or "authentication" in text[:80].lower():
        log("Rule34 says authentication is missing/wrong - check "
            "R34_USER_ID and R34_API_KEY")
        _api["block"] = time.time() + 600
        return False, []
    if not text or text == "[]":
        return True, []
    try:
        data = r.json()
    except Exception:
        log(f"[{tags}] reply was not JSON: {text[:120]}")
        return False, []
    if isinstance(data, dict):
        data = data.get("post") or data.get("posts") or []
    if not isinstance(data, list):
        return False, []
    return True, data


def api_random(tags, min_score, rt):
    for _ in range(7):
        pid = random.randint(0, rt["maxpid"])
        ok, data = api_page(tags, min_score, pid)
        if not ok:
            return None
        if data:
            if len(data) >= FETCH_LIMIT:
                rt["maxpid"] = min(MAX_PID, int(rt["maxpid"] * 1.5) + 1)
            random.shuffle(data)
            return data
        if pid == 0:
            return []
        rt["maxpid"] = pid // 2
    return []


def ext_of(url):
    return url.rsplit(".", 1)[-1].split("?")[0].lower()


def good(p):
    url = p.get("file_url") or ""
    if not url or ext_of(url) not in IMAGE_EXT:
        return False
    try:
        if min(int(p.get("width") or 0), int(p.get("height") or 0)) < MIN_SIDE:
            return False
    except (TypeError, ValueError):
        return False
    tags = (p.get("tags") or "").lower().split()
    if set(tags) & LOW_QUALITY:
        return False
    return not any(w in t for t in tags for w in BLOCK_WORDS)


def make_item(p):
    try:
        score = int(p.get("score") or 0)
    except (TypeError, ValueError):
        score = 0
    return {"id": int(p["id"]), "score": score, "url": p["file_url"],
            "small": p.get("sample_url") or None, "size": 0}


def refill(route, rt, hs):
    tags = route["tags"]
    skip = set()
    for h in hs:
        skip.update(h["posted"])
    score = rt["score"]
    for _ in range(3):
        posts = api_random(tags, score, rt)
        if posts is None:
            rt["retry"] = time.time() + 60
            return
        fresh = [p for p in posts if int(p.get("id", 0)) not in skip
                 and good(p)]
        if fresh:
            rt["queue"] = [make_item(p) for p in fresh[:QUEUE_MAX]]
            rt["score"] = score
            log(f"[{tags}] queued {len(rt['queue'])} posts (min score {score})")
            return
        if not AUTO_RELAX or score <= SCORE_FLOOR:
            break
        score = max(SCORE_FLOOR, score // 2)
        log(f"[{tags}] nothing usable, trying min score {score}")
    rt["score"] = score
    rt["retry"] = time.time() + 120
    log(f"[{tags}] no usable posts right now")


# ---------------- Discord ----------------
def download(url):
    r = SESSION.get(url, timeout=60)
    r.raise_for_status()
    return r.content


def upload(hook, item_id, data, ext):
    form = {"username": WEBHOOK_NAME} if WEBHOOK_NAME else None
    for _ in range(3):
        try:
            r = SESSION.post(hook, data=form,
                             files={"file": (f"{item_id}.{ext}", data)},
                             timeout=60)
        except Exception as e:
            log("upload error:", type(e).__name__)
            return -1
        if r.status_code == 429:
            try:
                wait = float(r.json().get("retry_after", 2))
            except Exception:
                wait = 2.0
            time.sleep(min(wait, 20))
            continue
        return r.status_code
    return 429


def step_route(route, rt, state, now, stats):
    """Posts at most one image per channel. True if saved state changed."""
    tags = route["tags"]
    hs = [hook_state(state, u, 0) for u in route["hooks"]]
    if any(h["next"] > now for h in hs):
        return False
    if not rt["queue"]:
        if now < rt["retry"]:
            return False
        refill(route, rt, hs)
        if not rt["queue"]:
            return False
    skip = set()
    for h in hs:
        skip.update(h["posted"])
    item = None
    while rt["queue"]:
        c = rt["queue"].pop(0)
        if c["id"] not in skip:
            item = c
            break
    if item is None:
        return False

    # book the slot BEFORE any network work, so nothing can post twice
    gap = random.uniform(MIN_GAP, MAX_GAP)
    for h in hs:
        h["posted"].append(item["id"])
        del h["posted"][:-HOOK_POSTED_MAX]
        h["next"] = now + gap

    small = item["small"]
    try:
        url = item["url"]
        data = download(url)
        if len(data) > MAX_UPLOAD and small and small != url:
            url = small
            data = download(url)
    except Exception as e:
        stats["errors"] += 1
        log(f"[{tags}] download failed for {item['id']}: {type(e).__name__}")
        for h in hs:
            h["next"] = now + 30
        return True
    if len(data) > MAX_UPLOAD + 400_000:
        stats["errors"] += 1
        log(f"[{tags}] skipped {item['id']}: file too large")
        for h in hs:
            h["next"] = now + 30
        return True

    sent = 0
    for hook, h in zip(route["hooks"], hs):
        code = upload(hook, item["id"], data, ext_of(url))
        if code in (200, 204):
            sent += 1
        elif code in (401, 403, 404):
            h["next"] = now + 3600
            stats["errors"] += 1
            log(f"[{tags}] webhook rejected (HTTP {code}); pausing this "
                f"channel for 1 hour - check its URL")
        else:
            h["next"] = now + 60
            stats["errors"] += 1
            log(f"[{tags}] upload failed (HTTP {code})")
        time.sleep(0.3)
    if sent:
        stats["posted"] += sent
        log(f"[{tags}] posted {item['id']} (score {item['score']}) to "
            f"{sent} channel(s), next in about {int(gap / 60)} min")
    return True


def main():
    if not (USER_ID and API_KEY):
        log("R34_USER_ID / R34_API_KEY secrets are missing")
        sys.exit(1)
    routes = load_routes()
    if not routes:
        log("No valid routes in ROUTES")
        return
    log(f"Using Rule34 | {len(routes)} categories")
    sync_state()
    state = load_state()

    n = len(routes)
    keep = set()
    before = dict(state["h"])
    spread = min(STAGGER_SPREAD, MAX_GAP)
    for i, r in enumerate(routes):
        delay = (i / n) * spread if (STAGGER_START and n > 1) else 0
        for u in r["hooks"]:
            keep.add(hook_key(u))
            hook_state(state, u, delay)
    state["h"] = {k: v for k, v in state["h"].items() if k in keep}
    dirty = set(state["h"]) != set(before)

    # nothing due soon: finish in seconds instead of idling
    if soonest(state) - time.time() > RUN_SECONDS:
        log("Nothing due in this run window, exiting early")
        if dirty:
            checkpoint(state)
        return

    rts = [{"queue": [], "score": r["min_score"], "retry": 0, "maxpid": 600}
           for r in routes]
    stats = {"posted": 0, "errors": 0}
    last_ckpt = time.time()
    end = time.time() + RUN_SECONDS
    try:
        while time.time() < end:
            for route, rt in zip(routes, rts):
                if time.time() >= end:
                    break
                try:
                    if step_route(route, rt, state, time.time(), stats):
                        dirty = True
                except Exception as e:
                    stats["errors"] += 1
                    log(f"[{route['tags']}] error: {type(e).__name__}")
            if dirty and time.time() - last_ckpt >= CHECKPOINT_EVERY:
                checkpoint(state)
                last_ckpt = time.time()
                dirty = False
            if soonest(state) >= end:
                break
            time.sleep(TICK)
    finally:
        checkpoint(state)
        log(f"Run finished: {stats['posted']} posted, "
            f"{stats['errors']} errors")


if __name__ == "__main__":
    main()
