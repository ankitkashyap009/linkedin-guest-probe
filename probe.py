"""
LinkedIn guest-endpoint probe.
Checks whether LinkedIn's public (logged-out) job endpoints respond from the
machine this runs on (e.g. a GitHub Actions runner), and how quickly they throttle.

Stdlib only - no pip install needed.
"""
import os
import re
import sys
import time
import random
import urllib.error
import urllib.parse
import urllib.request

SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
# The jobs-guest detail API 429s from cloud IPs; the public job page is more reliable.
DETAIL_URL = "https://www.linkedin.com/jobs/view/{job_id}"
RETRY_WAIT = float(os.getenv("PROBE_RETRY_WAIT", "45"))  # back-off before one retry on 429

KEYWORDS = os.getenv("PROBE_KEYWORDS", "product manager")
LOCATION = os.getenv("PROBE_LOCATION", "Bengaluru, Karnataka, India")
PAGES = int(os.getenv("PROBE_PAGES", "4"))          # ~10 jobs per page
DETAILS = int(os.getenv("PROBE_DETAILS", "5"))      # job descriptions to fetch
MIN_DELAY = float(os.getenv("PROBE_MIN_DELAY", "3"))  # polite jitter between calls
MAX_DELAY = float(os.getenv("PROBE_MAX_DELAY", "7"))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-US,en;q=0.9",
}

results = []  # (label, status, detail)


def fetch(url):
    """Return (status_code, final_url, body). Never raises."""
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.geturl(), r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return e.code, url, ""
    except Exception as e:  # network / timeout
        return -1, url, f"{type(e).__name__}: {e}"


def verdict(status, final_url, body):
    if status == -1:
        return "NETWORK ERROR", body[:120]
    if "authwall" in final_url or "authwall" in body[:3000]:
        return "BLOCKED", "redirected to login wall"
    if status == 429:
        return "THROTTLED", "HTTP 429 Too Many Requests"
    if status == 999:
        return "BLOCKED", "HTTP 999 (LinkedIn bot block)"
    if status != 200:
        return "FAILED", f"HTTP {status}"
    return "OK", ""


def pause():
    time.sleep(random.uniform(MIN_DELAY, MAX_DELAY))


def main():
    print(f"Probe: '{KEYWORDS}' in '{LOCATION}', {PAGES} pages, {DETAILS} details\n")
    job_ids = []

    # 1) Search pages
    for page in range(PAGES):
        q = urllib.parse.urlencode(
            {"keywords": KEYWORDS, "location": LOCATION, "start": page * 25}
        )
        status, final_url, body = fetch(f"{SEARCH_URL}?{q}")
        v, why = verdict(status, final_url, body)
        ids = re.findall(r"urn:li:jobPosting:(\d+)", body) if v == "OK" else []
        job_ids.extend(i for i in ids if i not in job_ids)
        note = why or f"{len(ids)} jobs, {len(body)//1024} KB"
        if v == "OK" and not ids:
            v, note = "EMPTY", "200 but no job cards (possible soft block)"
        results.append((f"search p{page+1}", v, note))
        print(f"[search p{page+1}] {v} - {note}")
        if v not in ("OK", "EMPTY"):
            break
        pause()

    # 2) Job detail pages (full JD is what scoring needs)
    for job_id in job_ids[:DETAILS]:
        status, final_url, body = fetch(DETAIL_URL.format(job_id=job_id))
        v, why = verdict(status, final_url, body)
        if v == "THROTTLED":  # one back-off retry
            time.sleep(RETRY_WAIT)
            status, final_url, body = fetch(DETAIL_URL.format(job_id=job_id))
            v, why = verdict(status, final_url, body)
            why = why or "OK after 1 retry"
        has_jd = "show-more-less-html__markup" in body or "description__text" in body
        title = re.search(r'<title>\s*(.*?)\s*(?:\||</title>)', body, re.S)
        if v == "OK" and not has_jd:
            v, why = "EMPTY", "200 but no description found"
        note = (why + " - " if why else "") + f"JD ok - {title.group(1).strip()[:60] if title else 'title n/a'}"
        results.append((f"detail {job_id}", v, note))
        print(f"[detail {job_id}] {v} - {note}")
        pause()

    # 3) Summary
    ok = sum(1 for _, v, _ in results if v == "OK")
    total = len(results)
    if total and ok == total:
        overall = "PASS - guest endpoint works from this IP. Rs 0 stack is viable."
    elif ok:
        overall = "PARTIAL - works but throttles. Keep batches small / spread runs out."
    else:
        overall = "FAIL - blocked from this IP. Use phone-triggered or droplet fallback."

    print(f"\nRESULT: {overall}  ({ok}/{total} calls OK, {len(job_ids)} unique jobs seen)")

    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a") as f:
            f.write(f"## LinkedIn guest endpoint probe\n\n**{overall}**\n\n")
            f.write(f"Query: `{KEYWORDS}` in `{LOCATION}` - {len(job_ids)} unique jobs\n\n")
            f.write("| Call | Result | Note |\n|---|---|---|\n")
            for label, v, note in results:
                f.write(f"| {label} | {v} | {note} |\n")

    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
