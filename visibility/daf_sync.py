"""Extract bilingual study sheets only from the public Daf Yomi publication."""
import datetime as dt
import hashlib
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from lxml import etree, html

DAF = "https://moriahise.github.io/Daf-Yomi/"
LOOKAHEAD = 14
RECENT_DAYS = 30
BATCH_SIZE = 64
EXTRACT_VERSION = 3
ESSENCE = 'contains(concat(" ",normalize-space(@class)," "), " ben-yehoyada ")'
WORKSHEET_LINKS = re.compile(rb'<p class="chavruta-links">[^<]*(?:<a [^>]*>[^<]*</a>[^<]*){2}</p>(?=</main>)')


def sefaria_url(href):
    url = urlsplit(href)
    return url.scheme == "https" and url.netloc in {"www.sefaria.org", "www.sefaria.org.il"} and url.path.strip("/")


def ben_yehoyada_url(href):
    url = urlsplit(href)
    return sefaria_url(href) or (url.scheme == "https" and url.netloc == "github.com"
                                and url.path.lower().startswith("/moriahise/ben-jehojada/blob/"))


def extract(markup, sources_markup):
    doc = html.fromstring(markup.decode("utf-8"))
    source_doc = html.fromstring(sources_markup.decode("utf-8"))
    source_urls = set(source_doc.xpath('//a/@href'))
    def lines(node, xpath):
        return [" ".join(el.text_content().split()) for el in node.xpath(xpath) if el.text_content().strip()]
    row = {"sources": []}
    for heading in doc.xpath('//div[@class="source-heading"]'):
        hrefs = heading.xpath('./a/@href')
        if not hrefs or hrefs[0] not in source_urls:
            continue
        if not sefaria_url(hrefs[0]):
            continue
        row["sources"].append({"url": hrefs[0], **{lang:lines(heading, f'h3//*[@lang="{lang}"]')[0] for lang in ("en", "he")}})
    if not row["sources"]:
        raise ValueError("No primary source shared by the edition and its source sheet")
    for lang in ("en", "he"):
        def first(selector):
            return lines(doc, selector + f'[@lang="{lang}"]')[0]
        row[lang] = {"question":first('//div[@class="guiding-question"]/p'),
                     "reading":first(f'//div[@class="paragraph-pair"]/p[not(ancestor::section[{ESSENCE}])]'),
                     "discuss":first('//section[@class="discussion"]//li/*')}
    essence = doc.xpath(f'//section[{ESSENCE}]')
    if essence:
        row["ben_yehoyada"] = {
            lang: lines(essence[0], f'.//div[@class="paragraph-pair"]/p[@lang="{lang}"]')[0]
            for lang in ("en", "he")
        }
        citations = []
        for paragraph in essence[0].xpath('./p[@class="provenance"]'):
            for citation in paragraph.xpath('./a[@href]') or [paragraph]:
                href = citation.get("href", "")
                labels = {lang: " ".join(lines(citation, f'.//*[@lang="{lang}"]')) for lang in ("en", "he")}
                if all(labels.values()):
                    citations.append({**labels, "url": href if ben_yehoyada_url(href) else ""})
        row["ben_yehoyada"]["sources"] = citations
    return row


def refresh(entries, previous, revisions, get, today=None):
    """Prioritize today's daf and new approvals. Retain verified copies on partial failure."""
    today = today or dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    by_slug = {row[0]: day for day, row in entries.items()}
    if (len(by_slug) != len(entries) or set(by_slug) != set(revisions)
            or not all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v) for v in revisions.values())):
        raise ValueError("Daf catalogue and revision list are from different releases")
    sheets = {s:v for s,v in previous["sheets"].items() if s in by_slug}
    def needs_refresh(slug):
        row = sheets.get(slug, {})
        return row.get("revision") != revisions[slug] or row.get("extract_version") != EXTRACT_VERSION

    due = [slug for slug in by_slug if needs_refresh(slug)]
    retries = {s: day for s,day in previous.get("retried", {}).items() if s in due}
    def priority(slug):
        offset = (dt.date.fromisoformat(by_slug[slug]) - today).days
        recent = -RECENT_DAYS <= offset <= LOOKAHEAD
        # The near-term calendar fits inside a batch. For the other slots, advance
        # across the catalogue before circling back to any persistent failures.
        return (not recent, "" if recent else retries.get(slug, ""), slug in sheets, abs(offset), slug)
    due.sort(key=priority)

    def fetch(slug):
        base = DAF + "shiur/" + slug + "/"
        revision = revisions[slug]
        version = revision + ("-" + today.isoformat() if slug in retries else "")
        query = "?chavruta=" + version
        try:
            lesson = get(base + query)
            sources = get(base + "sources/" + query)
            original = WORKSHEET_LINKS.sub(b"", lesson)
            if hashlib.sha256(original + b"\0" + sources).hexdigest() != revision:
                raise ValueError("Published lesson and source-sheet digest does not match the manifest")
            row = extract(lesson, sources)
            return slug, dict(row, revision=revision, extract_version=EXTRACT_VERSION), None
        except (OSError, ValueError, IndexError, etree.ParserError) as error:
            return slug, None, str(error)
    failures = []
    with ThreadPoolExecutor(max_workers=5) as pool:
        for slug, row, error in pool.map(fetch, due[:BATCH_SIZE]):
            if row is None:
                failures.append((slug,error))
                retries[slug] = today.isoformat()
            else:
                sheets[slug] = row
                retries.pop(slug, None)
    state = {"sheets": sheets}
    if retries:
        state["retried"] = retries
    return state, failures
