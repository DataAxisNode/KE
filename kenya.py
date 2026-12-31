#!/usr/bin/env python3
"""Kenya jobs: MyJobMag + BrighterMonday + LinkedIn guest -> WordPress posts.

Env: WP_API (.../kenya/wp-json/wp/v2), WP_USERNAME, WP_APP_PASSWORD
     DRY_RUN=1 scrapes and prints without posting.
"""
import csv, hashlib, html, json, os, re, time
from datetime import date, timedelta
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

HERE = os.path.dirname(os.path.abspath(__file__))
SEEN = os.path.join(HERE, "kenya_seen.json")
FLAGGED = os.path.join(HERE, "kenya_flagged.csv")
DRY = os.environ.get("DRY_RUN") == "1"
WP = os.environ.get("WP_API", "").rstrip("/")
AUTH = (os.environ.get("WP_USERNAME", ""), os.environ.get("WP_APP_PASSWORD", ""))
MAX_PER_SOURCE = int(os.environ.get("MAX_PER_SOURCE", "25"))
MIN_DESC = 400          # shorter than this is treated as incomplete

BOARDS = {
    "myjobmag": ("https://www.myjobmag.co.ke/", r"/job/[\w-]+",
                 ".job-details, .job-description"),
    "brightermonday": ("https://www.brightermonday.co.ke/jobs", r"/listings/[\w-]+",
                       "article, .job__details"),
}
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")

http = requests.Session()
http.headers["User-Agent"] = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/130 Safari/537.36")


def get(url):
    for attempt in range(3):
        time.sleep(3 + attempt * 10)
        try:
            r = http.get(url, timeout=30)
        except requests.RequestException as e:
            print("  fetch error:", e)
            continue
        if r.status_code == 200:
            return r.text
        print(f"  HTTP {r.status_code}: {url}")
        if r.status_code != 429:
            break
    return None


def jsonld_job(soup):
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "", strict=False)
        except ValueError:
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data])
        for item in items:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                ids = {n["@id"]: n for n in items if isinstance(n, dict) and "@id" in n}

                def deref(v, depth=0):
                    if depth > 3:
                        return v
                    if isinstance(v, list):
                        return [deref(x, depth) for x in v]
                    if isinstance(v, dict):
                        v = ids.get(v.get("@id"), v)
                        return {k: deref(x, depth + 1) for k, x in v.items()}
                    return v

                return {k: deref(v) for k, v in item.items()}
    return {}


def clean_html(fragment):
    """Keep only simple formatting tags, with no attributes."""
    soup = BeautifulSoup(fragment or "", "html.parser")
    for t in soup(["script", "style", "iframe", "form", "button", "svg", "img"]):
        t.decompose()
    for t in soup.find_all(True):
        if t.name in ("p", "ul", "ol", "li", "br", "strong", "em", "h2", "h3"):
            t.attrs = {}
        else:
            t.unwrap()
    return str(soup).strip()


def text_of(soup, selector):
    el = soup.select_one(selector)
    return el.get_text(" ", strip=True) if el else ""


def external(url, own_host):
    host = urlparse(url).netloc.lower()
    bad = (own_host, "linkedin.com", "facebook.com", "twitter.com", "x.com",
           "whatsapp.com", "t.me", "wa.me", "google.com", "instagram.com")
    return url.startswith("http") and not any(host == b or host.endswith("." + b) for b in bad)


def resolve(url):
    """Follow MyJobMag's apply redirect; keep the public redirect link if it has none."""
    try:
        r = http.get(url, timeout=30, allow_redirects=False)
        target = r.headers.get("Location", "")
        if target.startswith("http") and "myjobmag" not in urlparse(target).netloc:
            return target
    except requests.RequestException:
        pass
    return url


def find_apply(soup, description, host):
    """Return an email or external URL, or '' when there is none."""
    code = soup.select_one("code#applyUrl")            # LinkedIn offsite apply
    if code:
        raw = code.decode_contents().replace("<!--", "").replace("-->", "").strip(' "\n')
        url = html.unescape(raw)
        url = parse_qs(urlparse(url).query).get("url", [url])[0]
        if external(unquote(url), "linkedin.com"):
            return unquote(url)
    if "myjobmag" in host:
        head = soup.find(id="application-method")
        section = head.find_next_sibling("div") if head else None
        if not section:
            return ""
        mail = EMAIL.search(section.get_text(" "))
        if mail:
            return mail.group(0).rstrip(".")
        link = section.find("a", href=re.compile(r"/apply-now/\d+"))
        return resolve("https://www.myjobmag.co.ke" + urlparse(link["href"]).path) if link else ""
    if "linkedin" not in host:
        for a in soup.find_all("a", href=True):
            if "apply" in a.get_text(" ").lower() and external(a["href"], host):
                return a["href"]
    mail = EMAIL.search(BeautifulSoup(description, "html.parser").get_text(" "))
    return mail.group(0).rstrip(".") if mail else ""


def parse_job(url, page, desc_selector):
    soup = BeautifulSoup(page, "html.parser")
    ld = jsonld_job(soup)
    org = ld.get("hiringOrganization") or {}
    loc = ld.get("jobLocation") or {}
    places = loc if isinstance(loc, list) else [loc]
    addrs = [p["address"] for p in places
             if isinstance(p, dict) and isinstance(p.get("address"), dict)]
    abroad = bool(addrs) and all(str(a.get("addressCountry") or "KE").upper()
                                 not in ("KE", "KENYA") for a in addrs)
    towns = [str(a.get("addressLocality") or a.get("addressRegion") or "") for a in addrs]
    desc_el = soup.select_one(desc_selector)
    desc = ld.get("description") or (desc_el.decode_contents() if desc_el else "")
    desc = clean_html(html.unescape(desc))
    title = ld.get("title") or text_of(soup, "h1, h2.top-card-layout__title")
    company = (org.get("name") if isinstance(org, dict) else org) or \
        text_of(soup, "a.topcard__org-name-link")
    if not company and " at " in text_of(soup, "h1"):
        company = text_of(soup, "h1").rsplit(" at ", 1)[1]
    if re.search("anonymous|confidential|reputable", str(company), re.I):
        company = ""
    towns = towns or [text_of(soup, "span.topcard__flavor--bullet").split(",")[0]]
    towns = [t.strip() for t in towns if t.strip().lower() not in ("", "kenya")]
    towns = list(dict.fromkeys(towns))
    return {
        "title": html.unescape(title).strip().removesuffix(" at " + html.unescape(company or "").strip()),
        "company": html.unescape(company or "").strip(),
        "city": ", ".join(towns), "towns": towns, "abroad": abroad,
        "desc": desc,
        "posted": str(ld.get("datePosted") or "")[:10] or date.today().isoformat(),
        "expires": str(ld.get("validThrough") or "")[:10],
        "type": ld.get("employmentType") or "",
        "apply": re.sub(r"[?&]utm_source=MyJobMag", "", find_apply(soup, desc, urlparse(url).netloc.replace("www.", ""))),
        "url": url,
    }


def board_urls(start, pattern):
    page = get(start)
    if not page:
        return []
    links = (urljoin(start, a["href"]).split("?")[0]
             for a in BeautifulSoup(page, "html.parser").find_all("a", href=True))
    return list(dict.fromkeys(u for u in links if re.search(pattern, u)))


def linkedin_urls():
    ids = []
    for start in range(0, 100, 25):
        page = get("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/"
                   f"search?location=Kenya&f_TPR=r86400&start={start}")
        if not page:
            break
        found = re.findall(r"urn:li:jobPosting:(\d+)", page)
        if not found:
            break
        ids += found
    return [f"https://www.linkedin.com/jobs/view/{i}" for i in dict.fromkeys(ids)]


def schema(job):
    data = {
        "@context": "https://schema.org/", "@type": "JobPosting",
        "title": job["title"], "description": job["desc"], "datePosted": job["posted"],
        "hiringOrganization": {"@type": "Organization", "name": job["company"]},
        "jobLocation": [{"@type": "Place", "address": {
            "@type": "PostalAddress", "addressCountry": "KE",
            **({"addressLocality": t} if t else {})}} for t in job["towns"] or [""]],
        "directApply": False,
    }
    if job["expires"]:
        data["validThrough"] = job["expires"] + "T23:59:59+03:00"
    if job["type"]:
        data["employmentType"] = job["type"]
    return data


def tag_ids(towns):
    ids = []
    for town in towns:
        r = requests.post(f"{WP}/tags", auth=AUTH, timeout=30, json={"name": town})
        data = r.json()
        tag = data.get("id") or (data.get("data") or {}).get("term_id")
        if tag:
            ids.append(tag)
    return ids


def post(job, key):
    slug = re.sub(r"[^a-z0-9]+", "-", job["title"].lower()).strip("-")[:60] + "-" + key[:8]
    if DRY:
        print("  DRY:", job["title"], "|", job["company"], "|", job["apply"])
        return True
    r = requests.get(f"{WP}/posts", params={"slug": slug, "status": "publish"},
                     auth=AUTH, timeout=30)
    r.raise_for_status()
    if r.json():
        return True
    a = job["apply"]
    href = a if a.startswith("http") else "mailto:" + a
    where = ", ".join(x for x in (job["company"], job["city"], "Kenya") if x)
    body = (f"<p><strong>{html.escape(where)}</strong></p>{job['desc']}"
            f'<h2>How to apply</h2><p><a href="{html.escape(href)}" rel="nofollow noopener">'
            f"{html.escape(a)}</a></p>")
    r = requests.post(f"{WP}/posts", auth=AUTH, timeout=60, json={
        "title": job["title"], "slug": slug, "tags": tag_ids(job["towns"]), "categories": [1408], "content": body, "status": "publish",
        "meta": {"_jk_jobposting": json.dumps(schema(job))}})
    r.raise_for_status()
    if not r.json().get("meta", {}).get("_jk_jobposting"):
        raise SystemExit("Post saved without job markup: install mu-plugins/kenya-jobposting.php")
    print("  posted:", r.json()["link"])
    return True


def flag(job, reason):
    new = not os.path.exists(FLAGGED)
    with open(FLAGGED, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["date", "reason", "title", "company", "url"])
        w.writerow([date.today(), reason, job["title"], job["company"], job["url"]])


def main():
    if not DRY and not (WP and all(AUTH)):
        raise SystemExit("Set WP_API, WP_USERNAME and WP_APP_PASSWORD")
    try:
        with open(SEEN) as f:
            seen = json.load(f)
    except FileNotFoundError:
        seen = {}
    sources = [(n, board_urls(s, p), sel) for n, (s, p, sel) in BOARDS.items()]
    sources.append(("linkedin", linkedin_urls(),
                    "div.show-more-less-html__markup, div.description__text"))
    for name, urls, selector in sources:
        fresh = [u for u in urls if hashlib.sha1(u.encode()).hexdigest() not in seen]
        print(f"{name}: {len(urls)} found, {len(fresh)} new")
        for url in fresh[:MAX_PER_SOURCE]:
            key = hashlib.sha1(url.encode()).hexdigest()
            page = get(url)
            if not page:
                continue
            try:
                job = parse_job(url, page, selector)
                reason = ("outside Kenya" if job["abroad"] else
                          "no title or company" if not (job["title"] and job["company"]) else
                          "incomplete description" if len(job["desc"]) < MIN_DESC else
                          "no public apply method" if not job["apply"] else
                          "expired" if job["expires"] and job["expires"] < date.today().isoformat()
                          else "")
                same = f"{job['title']}|{job['company']}|{job['city']}".lower()
                if reason:
                    flag(job, reason)
                elif same in seen.values():
                    pass                           # same job on another site
                else:
                    post(job, key)
                if not DRY:
                    seen[key] = same if not reason else ""
                    with open(SEEN, "w") as f:
                        json.dump(seen, f, indent=0)
            except (requests.RequestException, ValueError, KeyError, AttributeError) as e:
                print(f"  failed {url}: {e}")


if __name__ == "__main__":
    main()
