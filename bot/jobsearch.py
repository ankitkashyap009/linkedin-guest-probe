"""
Working-model job fetcher.
Usage:
  python3 jobsearch.py "Senior Product Manager" "Lead Product Manager" \
      --location "Bengaluru, Karnataka, India" --remote --per-title 5 --out jobs.json

- Searches LinkedIn's public guest endpoint per title (optionally a remote/India pass).
- Fetches the full JD from the public job page, retrying once on 429.
- Writes jobs.json: [{job_id,title,company,location,url,apply_type,posted,jd_text}]
Stdlib only.
"""
import argparse, html, json, random, re, sys, time
import urllib.error, urllib.parse, urllib.request

SEARCH = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
VIEW = "https://www.linkedin.com/jobs/view/{}"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9"}


def get(url, retries=2, wait=45):
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=20) as r:
                body = r.read().decode("utf-8", "ignore")
                if "authwall" in r.geturl():
                    return None, "authwall"
                return body, None
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < retries:
                time.sleep(wait)
                continue
            return None, f"HTTP {e.code}"
        except Exception as e:
            return None, type(e).__name__
    return None, "retries exhausted"


def text(fragment):
    fragment = re.sub(r"<br\s*/?>|</(p|li|ul|div)>", "\n", fragment)
    fragment = re.sub(r"<li[^>]*>", "- ", fragment)
    fragment = re.sub(r"<[^>]+>", "", fragment)
    return re.sub(r"\n\s*\n+", "\n", html.unescape(fragment)).strip()


def search(title, location, remote, n, pause):
    params = {"keywords": title, "location": location, "start": 0, "f_TPR": "r604800"}
    if remote:
        params["f_WT"] = "2"
    body, err = get(f"{SEARCH}?{urllib.parse.urlencode(params)}")
    if err:
        print(f"  search '{title}': {err}", file=sys.stderr)
        return []
    cards = re.split(r'(?=<li)', body)
    out = []
    for c in cards:
        m = re.search(r"urn:li:jobPosting:(\d+)", c)
        if not m:
            continue
        g = lambda pat: (lambda x: text(x.group(1)) if x else "")(re.search(pat, c, re.S))
        out.append({
            "job_id": m.group(1),
            "title": g(r'base-search-card__title[^>]*>(.*?)</h3>'),
            "company": g(r'base-search-card__subtitle[^>]*>(.*?)</h4>'),
            "location": g(r'job-search-card__location[^>]*>(.*?)</span>'),
            "posted": (re.search(r'datetime="([^"]+)"', c) or [None, ""])[1],
            "url": VIEW.format(m.group(1)),
            "search_title": title,
            "remote": remote,
        })
        if len(out) >= n:
            break
    time.sleep(pause)
    return out


def fetch_jd(job):
    body, err = get(job["url"])
    if err:
        job["jd_error"] = err
        return job
    m = re.search(r'show-more-less-html__markup[^>]*>(.*?)</div>', body, re.S)
    job["jd_text"] = text(m.group(1)) if m else ""
    job["apply_type"] = "external" if re.search(r'apply-link-offsite|offsite-apply', body) else "LinkedIn"
    crit = re.findall(r'description__job-criteria-subheader[^>]*>(.*?)</h3>\s*<span[^>]*>(.*?)</span>', body, re.S)
    job["criteria"] = {text(k): text(v) for k, v in crit}
    return job


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("titles", nargs="+")
    ap.add_argument("--location", default="Bengaluru, Karnataka, India")
    ap.add_argument("--remote", action="store_true", help="also run a remote/India pass")
    ap.add_argument("--per-title", type=int, default=5)
    ap.add_argument("--pause", type=float, default=15)
    ap.add_argument("--exclude", default="Omaza", help="comma-separated companies to skip")
    ap.add_argument("--out", default="jobs.json")
    a = ap.parse_args()

    excl = {x.strip().lower() for x in a.exclude.split(",") if x.strip()}
    jobs, seen = [], set()
    passes = [(a.location, False)] + ([("India", True)] if a.remote else [])
    for t in a.titles:
        for loc, rem in passes:
            for j in search(t, loc, rem, a.per_title, a.pause):
                if j["job_id"] in seen or j["company"].lower() in excl:
                    continue
                seen.add(j["job_id"])
                jobs.append(j)
    print(f"{len(jobs)} jobs found; fetching JDs...", file=sys.stderr)
    for i, j in enumerate(jobs):
        fetch_jd(j)
        ok = "ok" if j.get("jd_text") else j.get("jd_error", "no JD")
        print(f"  [{i+1}/{len(jobs)}] {j['title']} @ {j['company']}: {ok}", file=sys.stderr)
        if i < len(jobs) - 1:
            time.sleep(random.uniform(a.pause, a.pause + 5))
    json.dump(jobs, open(a.out, "w"), indent=1, ensure_ascii=False)
    print(f"saved {a.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
