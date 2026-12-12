"""Check the public reading paths and preserve one technical observation per ISO week."""
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import hashlib
import json
import os
import re
from urllib.parse import urlencode, urljoin
from xml.etree import ElementTree as ET

from lxml import html
import run

CHANNELS = {"moriah": "https://moriahise.github.io/Moriah/", "shiurim": run.SHIURIM}
NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


def audit_daf_archive(fetch, editions, sitemap, observed_on):
    slugs = {row[0] for row in editions.values()}
    manifest = json.loads(fetch(run.BASE + "/learn/daf-sheets.json"))
    if not isinstance(manifest, list) or not all(isinstance(slug, str) for slug in manifest):
        raise ValueError("Invalid permanent Daf Yomi manifest")
    published = set(manifest)
    if len(published) != len(manifest) or not published <= slugs:
        raise ValueError("Permanent Daf Yomi manifest and catalogue disagree")

    today = observed_on.isoformat()
    since = (observed_on - dt.timedelta(days=7)).isoformat()
    recent = [(date, row[0]) for date, row in sorted(editions.items()) if since <= date <= today]
    sample = next((slug for _, slug in reversed(recent) if slug in published), None)
    for lang in run.LANGS:
        prefix = f"/learn/{lang}/daf-yomi/"
        archive = html.fromstring(fetch(run.BASE + prefix + "archive/"))
        paths = {prefix + slug + "/" for slug in published}
        if (set(archive.xpath("//main/ul/li/a/@href")) != paths
                or not {run.BASE + path for path in paths} <= sitemap):
            raise ValueError(f"Daf Yomi archive, manifest and sitemap disagree for {lang}")
        if sample:
            url = run.BASE + prefix + sample + "/"
            worksheet = html.fromstring(fetch(url))
            if (worksheet.get("lang") != lang or worksheet.xpath('//link[@rel="canonical"]/@href') != [url]
                    or not worksheet.xpath('//main//a[starts-with(@href,"https://www.sefaria.org")]')):
                raise ValueError(f"Invalid deployed Daf Yomi worksheet: {url}")
    return {"daf_permanent_editions": len(published), "daf_archive_missing": len(slugs - published),
            "daf_recent_archive_gaps": [{"date": date, "slug": slug} for date, slug in recent if slug not in published]}


def audit(fetch, observed_on):
    base = run.BASE
    revision = json.loads(fetch(base + "/learn/revision.json"))
    sitemap = {el.text for el in ET.fromstring(fetch(base + "/sitemap.xml")).iter(NS + "loc")}
    if not revision or not all(base + path in sitemap for path in revision):
        raise ValueError("Sitemap and current learning pages disagree")
    if f"Sitemap: {base}/sitemap.xml" not in fetch(base + "/robots.txt").decode():
        raise ValueError("robots.txt does not advertise the live sitemap")
    counts = {}
    leads = set()
    for lang in run.LANGS:
        hub = f"/learn/{lang}/"
        root = ET.fromstring(fetch(base + hub + "feed.xml"))
        items = [item.findtext("link") for item in root.findall("./channel/item")]
        if not items or any(not link or not link.startswith(base + hub) or link not in sitemap for link in items):
            raise ValueError(f"Invalid {lang} feed")
        counts[lang] = len(items)
        leads.add(items[0].removeprefix(base + hub))

    def verify(path):
        raw = fetch(base + path)
        page = html.fromstring(raw.decode("utf-8"))
        parts = path.split("/")
        lang = parts[2]
        alt = "en" if lang == "he" else "he"
        other_path = "/".join([*parts[:2], alt, *parts[3:]])
        if (hashlib.sha256(raw).hexdigest() != revision[path]
                or page.get("lang") != lang or page.get("dir") != ("rtl" if lang == "he" else "ltr")
                or page.xpath('//link[@rel="canonical"]/@href') != [base + path]
                or page.xpath('//link[@hreflang=$alt]/@href', alt=alt) != [base + other_path]
                or other_path not in revision or not page.xpath("//main/h1")):
            raise ValueError(f"Invalid published learning page: {path}")

    # Inspect both hubs and a rotating historical pair in addition to the latest sheet.
    hubs = [f"/learn/{lang}/" for lang in run.LANGS]
    slugs = sorted(p.removeprefix("/learn/en/") for p in revision if p.startswith("/learn/en/") and p != "/learn/en/")
    if not slugs:
        raise ValueError("No published study sheets")
    if len(leads) != 1:
        raise ValueError("The two language feeds lead with different studies")
    leads.add(slugs[observed_on.toordinal() % len(slugs)])
    sample = set(hubs + [h + slug for h in hubs for slug in leads])
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(verify, sorted(sample)))

    channels = {}
    for name, url in CHANNELS.items():
        doc = html.fromstring(fetch(url).decode("utf-8"))
        urls = {urljoin(url, href) for href in doc.xpath("//a/@href")}
        channels[name] = {lang: base + f"/learn/{lang}/" in urls for lang in run.LANGS}
    daf = {}
    if "/learn/en/daf-yomi/" in revision:
        editions = json.loads(fetch(base + "/learn/daf-catalogue.json"))
        matches = json.loads(fetch(base + "/learn/daf-related.json"))
        if not editions or not isinstance(matches,dict) or not matches:
            raise ValueError("Published daily chavruta data missing")
        row = editions.get(observed_on.isoformat())
        daf = {"daf_editions":len(editions), "daf_with_related_qa":len(matches),
               "observed_date_has_daf":bool(row), **audit_daf_archive(fetch, editions, sitemap, observed_on)}
    return {**daf, "observed_on": observed_on.isoformat(), "learning_pages": len(revision),
            "sitemap_urls": len(sitemap), "feed_entries": counts, "public_links": channels}


def session_reports(fetch, start, end, slugs):
    """Count checked public self-reports in the date range. Never store account details."""
    seen = set()
    returning = 0
    for page in range(1, 11):
        params = urlencode({"state": "all", "sort": "created", "direction": "desc",
                            "since": start.isoformat() + "T00:00:00Z", "per_page": 100, "page": page})
        issues = json.loads(fetch("https://api.github.com/repos/Moriahise/Sanhedrin/issues?" + params))
        if not isinstance(issues, list):
            raise ValueError("Invalid response from the public feedback channel")
        for issue in issues:
            number = issue["number"]
            if "pull_request" in issue or number in seen or not (str(start) <= issue["created_at"][:10] <= str(end)):
                continue
            title = issue["title"]
            body = issue.get("body") or ""
            slug = title.removeprefix("[Chavruta] ")
            if title == slug or slug not in slugs or f"Sheet: {slug}" not in body.splitlines():
                continue
            if not re.search(r"(?mi)^- \[x\] [^\n]*<!-- studied -->\s*$", body):
                continue
            seen.add(number)
            if re.search(r"(?mi)^- \[x\] [^\n]*<!-- returning -->\s*$", body):
                returning += 1
        if len(issues) < 100 or issues[-1]["created_at"][:10] < str(start):
            return {"session_reports": len(seen), "repeat_session_reports": returning}
    raise ValueError("Feedback volume exceeded the bounded public sample")


def main():
    today = dt.datetime.now(dt.timezone.utc).date()
    result = audit(run.request, today)
    slugs = set(run.read_json(run.CONFIG / "weekly.json", {})) | set(run.read_json(run.CONFIG / "sheets.json", {}))
    start = today - dt.timedelta(days=today.weekday())
    def read_feedback(url):
        token = os.environ.get("GH_TOKEN")
        headers = {"Authorization": "Bearer "+token} if token else {}
        return run.request(url, headers=headers)
    result["voluntary_reports_week_to_date"] = session_reports(read_feedback, start, today, slugs)
    key = today.strftime("%G-W%V")
    output = run.CONFIG / "state/observations.json"
    history = run.read_json(output, {})
    last_sunday = start - dt.timedelta(days=1)
    previous_key = last_sunday.strftime("%G-W%V")
    previous = history.get(previous_key)
    if previous and "voluntary_reports_full_week" not in previous:
        previous["voluntary_reports_full_week"] = session_reports(
            run.request, start - dt.timedelta(days=7), last_sunday, slugs)
    history[key] = result
    run.save(output, {k: history[k] for k in sorted(history)[-53:]})
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not all(ok for channel in result["public_links"].values() for ok in channel.values()):
        raise SystemExit("An inbound link is missing from a published study channel.")
    if gaps := result.get("daf_recent_archive_gaps"):
        message = "Permanent Daf Yomi worksheets missing from the deployed site: " + ", ".join(
            gap["date"] + " " + gap["slug"] for gap in gaps)
        if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(summary, "a", encoding="utf-8") as report:
                print(message, file=report)
        raise SystemExit(message)


if __name__ == "__main__":
    main()
