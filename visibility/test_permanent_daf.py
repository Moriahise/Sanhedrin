import datetime as dt
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import urlsplit

from lxml import html
from daf_sync import extract, refresh
import run
from sanhedrin.daf_sheets import write_sheets


class PermanentSheets(unittest.TestCase):
    def test_release_retry_and_source_change(self):
        slug = "cycle-15-berakhot-2"
        markup = b'''<main><div class="source-heading"><h3><i lang="en">2a</i><i lang="he">2a</i></h3><a href="https://www.sefaria.org/Berakhot_2a"></a></div>
<section class="lesson-section ben-yehoyada"><div class="paragraph-pair"><p lang="en">Essence</p><p lang="he">Essence HE</p></div><p class="provenance"><a href="https://github.com/Moriahise/Ben-Jehojada/blob/725300acffb0f17c0eaae9633565964fba2c9c64/Berakhot.txt#L8"><span lang="en">Edition</span><span lang="he">Edition HE</span></a></p></section>
<div class="guiding-question"><p lang="en">Q</p><p lang="he">H</p></div><div class="paragraph-pair"><p lang="en">A</p><p lang="he">B</p></div>
<section class="discussion"><li><i lang="en">D</i><i lang="he">E</i></li></section></main>'''
        source = b'<a href="https://www.sefaria.org/Berakhot_2a">2a</a>'
        rev = hashlib.sha256(markup+b"\0"+source).hexdigest()
        published = markup.replace(b"</main>", b'''<p class="chavruta-links"><a href="https://shekhina.org/learn/en/daf-yomi/">EN</a> / <a href="https://shekhina.org/learn/he/daf-yomi/">HE</a></p></main>''')
        entries = {"2030-01-01":[slug]}
        old = {"baseline":[], "sheets":{}}
        def get(url):
            self.assertTrue(urlsplit(url).query.startswith("chavruta="))
            return source if urlsplit(url).path.endswith("sources/") else published
        state, errors = refresh(entries,old,{slug:rev},get,dt.date(2026,11,18))
        self.assertFalse(errors)
        self.assertEqual(state["sheets"][slug]["en"]["question"],"Q")
        self.assertEqual(state["sheets"][slug]["en"]["reading"], "A")
        self.assertEqual(state["sheets"][slug]["ben_yehoyada"]["he"], "Essence HE")
        self.assertEqual(state["sheets"][slug]["ben_yehoyada"]["sources"][0]["en"], "Edition")
        self.assertIn("/Moriahise/Ben-Jehojada/blob/", state["sheets"][slug]["ben_yehoyada"]["sources"][0]["url"])
        again, errors = refresh(entries,state,{slug:rev},lambda _: self.fail("refetched unchanged source"))
        self.assertEqual(again,state)
        retained, errors = refresh(entries,state,{slug:"1"*64},get)
        self.assertTrue(errors)
        self.assertEqual(retained["sheets"],state["sheets"])
        self.assertIn(slug,retained["retried"])
        with self.assertRaises(ValueError):
            extract(markup,b"<main></main>")

    def test_pilot_has_two_static_sheets_sources_and_working_local_records(self):
        state = json.loads((run.CONFIG/"daf-sheets.json").read_text())
        pilot = {f"cycle-15-berakhot-{i}" for i in range(2,9)}
        self.assertTrue(pilot <= set(state["sheets"]))
        entries = {d:r for d,r in json.loads((run.CONFIG/"daf-catalogue.json").read_text()).items() if r[0] in pilot}
        self.assertEqual(len(entries),7)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out/"sitemap.xml").write_bytes(run.render(run.CONFIG)["sitemap.xml"])
            data = out/"release"
            mappings = {}
            for slug in pilot:
                key = slug.split("-",2)[2]
                pid = "test-"+key
                digest = hashlib.sha256(pid.encode()).hexdigest()
                file = data/"content"/digest[:2]/(digest+".json")
                file.parent.mkdir(parents=True,exist_ok=True)
                file.write_text(json.dumps({"id":pid,"kind":"qa","title":"A saved question","provider":"test","answers":[{"html":"An answer long enough to qualify as an archived responsum."}]}))
                mappings[key] = [[pid,key,"en",True,0,""]]
            write_sheets(run.ROOT,out,data,entries,mappings,str)
            self.assertEqual(set(json.loads((out/"learn/daf-sheets.json").read_text())),pilot)
            for slug in pilot:
                for lang in ("en","he"):
                    path = f"/learn/{lang}/daf-yomi/{slug}/"
                    doc = html.fromstring((out/path[1:]/"index.html").read_text())
                    self.assertEqual(doc.get("lang"),lang)
                    self.assertEqual(doc.xpath('//link[@rel="canonical"]/@href'),[run.BASE+path])
                    self.assertIn(run.BASE+path,(out/"sitemap.xml").read_text())
                    self.assertTrue(doc.xpath('//main//blockquote/text()'))
                    self.assertTrue(doc.xpath('//a[starts-with(@href,"https://www.sefaria.org")]'))
                    self.assertTrue(doc.xpath('//a[starts-with(@href,"/qa.html?id=")]'))

    def test_calendar_gaps_take_priority_over_backlog_and_are_retried(self):
        today = dt.date(2026, 12, 12)
        daily = "cycle-14-arakhin-25"
        historical = {str(today - dt.timedelta(days=45 + i)): [f"cycle-15-berakhot-{i + 2}"]
                      for i in range(80)}
        entries = {**historical, str(today): [daily]}
        revisions = {slug: "a" * 64 for slug, in entries.values()}
        previous = {"baseline": [daily], "sheets": {}, "retried": {daily: str(today - dt.timedelta(days=1))}}
        state, failures = refresh(entries, previous, revisions, lambda url: b"", today)
        attempted = {slug for slug, _ in failures}
        self.assertIn(daily, attempted)
        self.assertEqual(len(failures), 64)
        _, later = refresh(entries, state, revisions, lambda url: b"", today + dt.timedelta(days=1))
        self.assertIn(daily, {slug for slug, _ in later})
        self.assertEqual(attempted | {slug for slug, _ in later}, set(revisions))
