"""
Scheduled job finder (runs in GitHub Actions).
1. Searches LinkedIn guest endpoint for every title x location in search_config.json
2. Drops junior titles / excluded companies / jobs already sent to the bot
3. Fetches JDs (retry on 429) for up to max_jd_fetch_per_run new jobs
4. Scores each JD against the CVs with Groq (fit 0-100, best CV, salary >= min LPA likely?)
5. POSTs the scored jobs to the Cloudflare Worker /ingest endpoint (stored in KV)

Env (GitHub secrets): GROQ_API_KEY, WORKER_URL, INGEST_SECRET, CV001, CV002, CV003
Prints NO CV text or scores to the log (public repo => public logs).
"""
import json, os, random, re, sys, time, urllib.parse, urllib.request
sys.path.insert(0, os.path.dirname(__file__))
from jobsearch import get, text, SEARCH, VIEW, fetch_jd  # noqa: E402

CFG = json.load(open(os.environ.get("CONFIG_PATH") or os.path.join(os.path.dirname(__file__), "search_config.json")))
if not os.environ.get("WORKER_URL") or not os.environ.get("INGEST_SECRET"):
    print("WORKER_URL / INGEST_SECRET not set yet - skipping run.")
    sys.exit(0)
WORKER = os.environ["WORKER_URL"].rstrip("/")
SECRET = os.environ["INGEST_SECRET"]
GROQ = os.environ.get("GROQ_API_KEY")
MODEL = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")
CVS = {k: os.environ[k] for k in ("CV001", "CV002", "CV003") if os.environ.get(k)}


def http_json(url, payload=None, headers=None, method=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method or ("POST" if data else "GET"),
                                 headers={"Content-Type": "application/json", "User-Agent": "job-bot/1.0 (+github actions)", **(headers or {})})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode() or "{}")


def search(title, location, remote):
    p = {"keywords": title, "location": location, "f_TPR": "r604800", "f_E": "4,5"}
    if remote:
        p["f_WT"] = "2"
    body, err = get(f"{SEARCH}?{urllib.parse.urlencode(p)}", retries=1, wait=20)
    if err:
        print(f"search failed ({err}): {title} / {location}")
        return []
    jobs = []
    for c in re.split(r'(?=<li)', body):
        m = re.search(r"urn:li:jobPosting:(\d+)", c)
        if not m:
            continue
        g = lambda pat: (lambda x: text(x.group(1)) if x else "")(re.search(pat, c, re.S))
        jobs.append({"job_id": m.group(1), "title": g(r'base-search-card__title[^>]*>(.*?)</h3>'),
                     "company": g(r'base-search-card__subtitle[^>]*>(.*?)</h4>'),
                     "location": g(r'job-search-card__location[^>]*>(.*?)</span>'),
                     "posted": (re.search(r'datetime="([^"]+)"', c) or [None, ""])[1],
                     "url": VIEW.format(m.group(1)), "remote": remote, "search_title": title})
    return jobs[:CFG["per_search"]]


PROMPT = """You screen jobs for one candidate. Candidate CV variants are below (each is its own truth; do not mix facts across variants).
Return ONLY JSON: {{"fit": 0-100, "best_cv": "CV00x", "salary_ok": "likely"|"unlikely"|"unknown", "why": "<=20 words", "gaps": ["<=3 short gaps"]}}
- fit = how well the best CV variant matches the JD (must-haves 40, skills 20, experience 15, domain 10, seniority 10, keywords 5).
- salary_ok = is total comp >= INR {lpa} lakh/yr likely for this role+company+seniority in India? Use the JD's stated pay if present.
Candidate summary: {profile}

{cvs}

JOB: {title} at {company} ({location})
JD:
{jd}"""


def score(job):
    if not GROQ or not CVS:
        return {"fit": None, "best_cv": "", "salary_ok": "unknown", "why": "LLM not configured", "gaps": []}
    cvs = "\n\n".join(f"=== {k} ===\n{v[:6000]}" for k, v in CVS.items())
    msg = PROMPT.format(lpa=CFG["min_salary_lpa"], profile=CFG["profile"], cvs=cvs, title=job["title"],
                        company=job["company"], location=job["location"], jd=job.get("jd_text", "")[:6000])
    for attempt in range(3):
        try:
            r = http_json("https://api.groq.com/openai/v1/chat/completions",
                          {"model": MODEL, "temperature": 0, "response_format": {"type": "json_object"},
                           "messages": [{"role": "user", "content": msg}]},
                          {"Authorization": f"Bearer {GROQ}"})
            return json.loads(r["choices"][0]["message"]["content"])
        except Exception as e:  # rate limit / transient
            print(f"groq retry {attempt+1}: {type(e).__name__}")
            time.sleep(20)
    return {"fit": None, "best_cv": "", "salary_ok": "unknown", "why": "scoring failed", "gaps": []}


START = time.time()
SEARCH_BUDGET = 15 * 60   # stop searching after 15 min
TOTAL_BUDGET = 35 * 60    # stop JD fetching after 35 min, then always ingest


def main():
    seen = set(http_json(f"{WORKER}/seen", headers={"X-Ingest-Secret": SECRET}).get("ids", []))
    bad_words = [w.lower() for w in CFG["exclude_title_words"]]
    bad_cos = {c.lower() for c in CFG["exclude_companies"]}
    found, ids = [], set()
    for t in CFG["titles"]:
        if time.time() - START > SEARCH_BUDGET:
            print("search budget reached; moving on to scoring")
            break
        for loc in CFG["locations"]:
            for j in search(t, loc["location"], loc["remote"]):
                tl = j["title"].lower()
                if (j["job_id"] in ids or j["job_id"] in seen or j["company"].lower() in bad_cos
                        or any(re.search(rf"\b{re.escape(w)}\b", tl) for w in bad_words)):
                    continue
                ids.add(j["job_id"])
                found.append(j)
            time.sleep(random.uniform(CFG["pause_seconds"], CFG["pause_seconds"] + 5))
    print(f"{len(found)} new candidate jobs; fetching up to {CFG['max_jd_fetch_per_run']} JDs")
    scored = []
    for n, j in enumerate(found[:CFG["max_jd_fetch_per_run"]], 1):
        if time.time() - START > TOTAL_BUDGET:
            print("time budget reached; sending what is scored")
            break
        fetch_jd(j)
        print(f"jd {n}: {'ok' if j.get('jd_text') else j.get('jd_error', 'no jd')}")
        if j.get("jd_text"):
            j.update(score(j))
            if j.get("salary_ok") != "unlikely":
                j.pop("jd_text", None)
                scored.append(j)
        time.sleep(random.uniform(CFG["pause_seconds"], CFG["pause_seconds"] + 5))
    res = http_json(f"{WORKER}/ingest", {"jobs": scored, "ran_at": int(time.time())},
                    {"X-Ingest-Secret": SECRET})
    print(f"sent {len(scored)} jobs to bot -> {res.get('stored', '?')} stored")


if __name__ == "__main__":
    main()
