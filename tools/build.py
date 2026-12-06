"""Render the static site from the content model.

Inputs are ``content/site.json`` (structure, navigation, curated captions), ``content/text.json``
(prose, gallery ordering and collage coordinates extracted from the source pages) and
``content/media_index.json`` (media hash -> downloaded file). Output is plain HTML with no
framework dependency; layout comes from ``assets/css/site.css``.
"""

from __future__ import annotations

import hashlib
import html
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cms_content  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CONTENT = ROOT / "content"


class Media:
    """Local image library keyed by the source site's media hash."""

    def __init__(self, index: dict, captions: dict):
        self.index = index
        self.captions = captions

    def __contains__(self, media_hash: str) -> bool:
        return media_hash in self.index

    def full(self, media_hash: str) -> str:
        return "assets/img/full/" + self.index[media_hash]["file"]

    def thumb(self, media_hash: str) -> str:
        return "assets/img/thumb/" + self.index[media_hash]["file"]

    def ratio(self, media_hash: str) -> float:
        rec = self.index[media_hash]
        return rec["w"] / rec["h"] if rec["h"] else 1.0

    def size(self, media_hash: str) -> tuple[int, int]:
        rec = self.index[media_hash]
        return rec["w"], rec["h"]

    def caption(self, media_hash: str) -> str:
        return self.captions.get(media_hash, "Untitled")


class Collage:
    """A freeform arrangement, packed onto a canvas 100 units wide.

    Every coordinate is a percentage of the gallery's width, the unit the source site also uses,
    so the whole arrangement scales with its column. Placement is a skyline pack: each image goes
    into whichever lane currently reaches least far down, which keeps the lanes level and leaves no
    holes, while per-image width, indent and rotation vary so the result still reads as hand-placed.
    The source's own ``freeform-scale`` is carried over as a size hint, so images the lab showed
    large stay large.
    """

    #: Widths, as a fraction of a lane, cycled through to give the collage rhythm.
    WIDTHS = (1.0, 0.78, 0.92, 0.7, 1.0, 0.84)
    #: Fraction of the leftover lane space used as an indent, cycled likewise.
    INDENTS = (0.0, 0.62, 0.28, 1.0, 0.15, 0.75)
    #: Vertical breathing room between stacked images, and below the lowest one.
    GUTTER = 4.0
    TAIL = 2.0

    def __init__(self, media: Media, hashes: list[str], hints: dict | None = None, lanes: int = 3):
        self.media = media
        self.hashes = [h for h in hashes if h in media]
        self.hints = hints or {}
        self.lanes = max(1, min(lanes, len(self.hashes) or 1))
        self.items = self._pack()

    def __bool__(self) -> bool:
        return bool(self.items)

    def _weight(self, media_hash: str) -> float:
        """How large this image should read relative to a full lane, from the source's own scale."""
        hint = self.hints.get(media_hash)
        if not hint:
            return 1.0
        #: Source scales run roughly 13-60 units wide; map that onto a 0.78-1.0 lane fraction.
        return min(1.0, max(0.78, 0.78 + (hint - 13.0) / 47.0 * 0.22))

    def _order(self) -> list[str]:
        """Tallest first. A skyline pack levels out only if the bulky images are placed early."""
        return sorted(self.hashes, key=lambda h: self.media.ratio(h))

    def _pack(self) -> list[dict]:
        lane_w = (100.0 - self.GUTTER * (self.lanes - 1)) / self.lanes
        skyline = [0.0] * self.lanes
        items = []

        for i, media_hash in enumerate(self._order()):
            #: Every fifth image runs across two lanes, so the collage has a few large moments.
            #: Held back until every lane has been seeded, or the wide image strands a lane empty.
            wide = self.lanes >= 3 and i >= self.lanes and i % 5 == 2
            if wide:
                #: Pair the two lanes that are both low and level, so no dead space opens above.
                lane = min(
                    range(self.lanes - 1),
                    key=lambda n: (
                        max(skyline[n], skyline[n + 1]) + abs(skyline[n] - skyline[n + 1]),
                        n,
                    ),
                )
                room = lane_w * 2 + self.GUTTER
                y = max(skyline[lane], skyline[lane + 1])
            else:
                lane = min(range(self.lanes), key=lambda n: (skyline[n], n))
                room = lane_w
                y = skyline[lane]

            width = room * self.WIDTHS[i % len(self.WIDTHS)] * self._weight(media_hash)
            x = lane * (lane_w + self.GUTTER) + (room - width) * self.INDENTS[i % len(self.INDENTS)]
            bottom = y + width / self.media.ratio(media_hash) + self.GUTTER

            items.append(
                {
                    "hash": media_hash,
                    "x": round(x, 3),
                    "y": round(y, 3),
                    "w": round(width, 3),
                    "z": i + 1,
                    "tilt": round(((i * 5) % 7 - 3) * 0.55, 2),
                }
            )
            skyline[lane] = bottom
            if wide:
                skyline[lane + 1] = bottom

        return items

    @property
    def height(self) -> float:
        """Container height as a percentage of its width."""
        return max(
            (i["y"] + i["w"] / self.media.ratio(i["hash"]) for i in self.items), default=100.0
        ) + self.TAIL


class Page:
    """One output HTML file, aware of its own depth below the site root."""

    def __init__(self, builder: "SiteBuilder", path: str, title: str, description: str,
                 accent: str = "green"):
        self.builder = builder
        self.path = path
        self.title = title
        self.description = description
        self.accent = accent
        self.depth = path.count("/")

    def url(self, target: str) -> str:
        """Rewrite a root-relative site path for this page's directory depth."""
        if target.startswith(("http://", "https://", "#", "mailto:")):
            return target
        return "../" * self.depth + target

    def asset(self, target: str) -> str:
        """As :meth:`url`, with a content fingerprint so a rebuilt asset is never served stale."""
        digest = hashlib.md5((ROOT / target).read_bytes()).hexdigest()[:8]
        return f"{self.url(target)}?v={digest}"

    def render(self, body: str) -> str:
        meta = self.builder.site["meta"]
        if self.path != "index.html" and 'class="pager"' not in body and "</main>" in body:
            nav = self.builder.pager(self, "top", self.path)
            body = body.replace("</main>", f'<section class="shell band">{nav}</section>\n</main>')
        full_title = self.title if self.title == meta["title"] else f"{self.title} — {meta['title']}"
        return TEMPLATE.format(
            body_class=f"a-{self.accent}",
            title=esc(full_title),
            description=esc(self.description),
            favicon=self.url("assets/img/meta/favicon.svg"),
            thumbnail=self.url("assets/img/meta/thumbnail.png"),
            css=self.asset("assets/css/site.css"),
            js=self.asset("assets/js/site.js"),
            header=self.builder.header(self),
            body=body,
            footer=self.builder.footer(self),
        )

    def write(self, body: str) -> None:
        out = ROOT / self.path
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(self.render(body), encoding="utf-8")


class SiteBuilder:
    """Assemble every page of the site."""

    def __init__(self):
        self.site = json.loads((CONTENT / "site.json").read_text(encoding="utf-8"))
        self.text = json.loads((CONTENT / "text.json").read_text(encoding="utf-8"))
        media_index = json.loads((CONTENT / "media_index.json").read_text(encoding="utf-8"))
        # Works, events, student names and the pop-up that are edited through the web CMS.
        self.cms_images = cms_content.merge(self.site, self.text, media_index)
        self.media = Media(media_index, self.site["captions"])
        self.library = json.loads((CONTENT / "source" / "media.json").read_text(encoding="utf-8"))

    # ------------------------------------------------------------ chrome

    def header(self, page: Page) -> str:
        """The left rail: wordmark, grouped navigation and the page controls."""
        groups = []
        for entry in self.site["nav"]:
            children = entry.get("children") or []
            label = esc(entry["label"])
            if entry.get("href"):
                head = (
                    f'<a class="group-head" href="{page.url(entry["href"])}">'
                    f'<span data-scramble>{label}</span></a>'
                )
            else:
                head = f'<span class="group-head"><span data-scramble>{label}</span></span>'
            link_items = []
            for c in children:
                current = ' aria-current="page"' if c["href"] == page.path else ""
                link_items.append(
                    f'<li><a class="link-sweep" href="{page.url(c["href"])}"{current}>{esc(c["label"])}</a></li>'
                )
            links = "".join(link_items)
            sub = f'<ul class="group-list">{links}</ul>' if links else ""
            groups.append(f'<li class="nav-group">{head}{sub}</li>')

        meta = self.site["meta"]
        inst = meta["institution"]
        words = meta["title"].split()
        stack = "".join(f"<span>{esc(w)}</span>" for w in words)

        return f"""<button class="rail-toggle" type="button" aria-expanded="true" aria-controls="rail" aria-label="Toggle navigation">
  <span class="toggle-label toggle-label-close">Close</span><span class="toggle-label toggle-label-menu">Menu</span>
</button>
<aside class="rail" id="rail">
  <a class="wordmark" href="{page.url('index.html')}">{stack}</a>
  <nav class="rail-nav"><ul>{''.join(groups)}</ul></nav>
  <div class="rail-foot">
    <a class="link-sweep" href="{esc(inst['url'])}" target="_blank" rel="noopener">{esc(inst['label'])}</a>
    <button class="sigil" type="button" aria-label="Unsettle the page" title="Unsettle">&#9670;</button>
  </div>
  <div class="rail-progress"><span></span></div>
</aside>
<div class="rail-scrim" hidden></div>"""

    def footer(self, page: Page) -> str:
        meta = self.site["meta"]
        cols = []
        for entry in self.site["nav"]:
            children = entry.get("children") or []
            if not children:
                # A top-level link with nothing beneath it (Events, Image archive): the heading is the link.
                if entry.get("href"):
                    cols.append(
                        f'<div><h3><a class="link-sweep" href="{page.url(entry["href"])}">{esc(entry["label"])}</a></h3></div>'
                    )
                continue
            links = "".join(
                f'<li><a class="link-sweep" href="{page.url(c["href"])}">{esc(c["label"])}</a></li>'
                for c in children
            )
            cols.append(f'<div><h3>{esc(entry["label"])}</h3><ul>{links}</ul></div>')

        return f"""<footer class="site-foot">
  <div class="shell">
    <div class="foot-cols reveal">
      {''.join(cols)}
    </div>
    <div class="colophon">
      <span>{esc(meta['title'])} &mdash; {esc(meta['tagline'])}</span>
      <span><a class="link-sweep" href="{page.url('impressum.html')}">Impressum</a> &middot;
      <a class="link-sweep" href="{page.url('datenschutz.html')}">Datenschutz</a></span>
    </div>
  </div>
  <button class="to-top" type="button" aria-label="Back to top" data-magnet>&#8593;</button>
</footer>"""

    # ----------------------------------------------------------- helpers

    def prose(self, source: str, skip: int = 0) -> str:
        blocks = self.text.get(source, {}).get("blocks", [])[skip:]
        out = []
        for block in blocks:
            body = "<br>".join(esc(line) for line in block["lines"])
            if block["kind"] == "aside":
                out.append(f'<div class="aside reveal">{body}</div>')
            else:
                out.append(f'<p class="reveal">{body}</p>')
        return "\n".join(out)

    def tile(self, page: Page, media_hash: str, gallery: str, caption=None, style="", extra="",
             reveal: bool = True, href: str | None = None) -> str:
        cap = caption or self.media.caption(media_hash)
        width, height = self.media.size(media_hash)
        classes = "tile reveal" if reveal else "tile"
        # Images are display-only: they never open at full size. At most they lead to a page.
        img = (f'<img src="{page.url(self.media.thumb(media_hash))}" alt="{esc(cap)}" loading="lazy" '
               f'width="{width}" height="{height}" draggable="false">')
        if href:
            img = f'<a class="tile-link" href="{page.url(href)}" draggable="false">{img}</a>'
        return f"""<figure class="{classes}"{style}{extra}>
  {img}
  <figcaption class="tile-cap">{esc(cap)}</figcaption>
</figure>"""

    def gallery(self, page: Page, hashes: list[str], gallery: str, layout: str = "gallery", captions=None) -> str:
        captions = captions or {}
        tiles = "\n".join(
            self.tile(page, h, gallery, captions.get(h)) for h in hashes if h in self.media
        )
        return f'<div class="{layout}">\n{tiles}\n</div>'

    def collage(self, page: Page, source: str, gallery: str, lanes: int = 3,
                draggable: bool = False) -> str:
        """Lay a page's images out as a packed freeform collage.

        ``draggable`` marks only the home page's Selected Works canvas: a distinct class hooks
        the plain-rectangle styling and the drag interaction in site.js, without touching the
        tilted, non-interactive collage every project page also renders through this method.
        """
        record = self.text.get(source, {})
        hashes = [h for h in record.get("images", []) if h in self.media]
        if len(hashes) < 3:
            return ""

        hints = {f["hash"]: f["scale"] for f in record.get("freeform", [])}
        placement = Collage(self.media, hashes, hints, lanes)
        captions = record.get("captions", {})

        links = self.site.get("home_links", {}) if draggable else {}
        tiles = []
        for item in placement.items:
            slug = links.get(item["hash"])
            if draggable and not slug:
                # Reminder for the site owner: this image does not lead anywhere yet.
                print(f"TODO: landing-page image not linked yet: {captions.get(item['hash']) or self.media.caption(item['hash'])} "
                      f"(set it in content/site.json -> home_links)")
            style = (
                f' style="--x:{item["x"]};--y:{item["y"]};'
                f'--w:{item["w"]};--z:{item["z"]};--tilt:{item["tilt"]}deg"'
            )
            tiles.append(
                self.tile(page, item["hash"], gallery, captions.get(item["hash"]), style,
                          reveal=not draggable,
                          href=f"works/{slug}.html" if slug else None)
            )
        classes = "collage collage-freeform" if draggable else "collage"
        return (
            f'<div class="{classes}" style="--ff-h:{placement.height:.2f}" data-collage>\n'
            + "\n".join(tiles)
            + "\n</div>"
        )

    def library_for(self, source: str) -> list[str]:
        """Every media hash the source site holds for a page, in upload order."""
        for record in self.library:
            if record["purl"] == source:
                return [m["hash"] for m in record["media"]]
        return []

    def placeholder(self) -> str:
        return f'<p class="note reveal">{esc(self.site["placeholder"])}</p>'

    def label(self, left: str, right: str = "") -> str:
        return f'<div class="section-label reveal"><span>{left}</span><span>{right}</span></div>'

    # ------------------------------------------------------------- pages

    def build(self) -> None:
        self.build_home()
        self.build_gallery()
        self.build_projects_index()
        for project in self.site["projects"]:
            self.build_project(project)
        for work in self.site["works"]:
            self.build_work(work)
        for section in self.site["sections"]:
            self.build_section(section)
        self.build_events_index()
        self.build_about()
        self.build_stub("info.html", "Info", "Info", "Information about the lab.", "green")
        self.build_stub("research/index.html", "Forms of Research", "Research",
                        "Forms of research at the lab.", "blue")
        self.build_legal()

    def build_home(self) -> None:
        meta = self.site["meta"]
        page = Page(self, "index.html", meta["title"], meta["intro"])

        faces = meta.get("headline_faces", {})
        headline = " ".join(
            f'<span class="word {faces.get(w, "")}">{esc(w)}</span>' for w in meta["title"].split()
        )
        cards = "\n".join(
            f"""<a class="card-work reveal" href="{page.url('works/' + w['slug'] + '.html')}" data-tilt>
  <span class="frame"><img src="{page.url(self.media.thumb(w['cover']))}" alt="{esc(w['title'])}" loading="lazy"></span>
  <span class="meta">
    <span class="by">{esc(w['author'])}</span>
    <span class="name" data-scramble>{esc(w['title'])}</span>
  </span>
</a>"""
            for w in self.site["works"]
        )

        inst = meta["institution"]
        line = "&#8734;&#8226;&#8734; worldbuilding &#8734;&#8226;&#8734; queer computing &#8734;&#8226;&#8734; ecologix &#8734;&#8226;&#8734; solidarity infrastructures &#8734;&#8226;&#8734;"
        # Two identical groups of copies: the track slides left by exactly one group, then loops seamlessly.
        group = "".join(f'<span class="ticker-item">{line}</span>' for _ in range(4))
        ticker = f'<div class="ticker-track" aria-hidden="true"><div class="ticker-group">{group}</div><div class="ticker-group">{group}</div></div>'
        body = f"""<main>
  <section class="hero shell">
    <p class="kicker mark reveal">{esc(meta['tagline'])} &#183; <a class="link-inline" href="{esc(inst['url'])}" target="_blank" rel="noopener">{esc(inst['label'])}</a></p>
    <h1 data-parallax="0.12">{headline}</h1>
    <div class="hero-ticker" role="text" aria-label="worldbuilding, queer computing, ecologix, solidarity infrastructures">{ticker}</div>
    <p class="lede reveal">{esc(meta['intro'])}</p>
    <p class="scroll-hint reveal"><span>Scroll</span></p>
  </section>

  <section class="shell band">
    {self.collage(page, 'home-page', 'home', lanes=2, draggable=True)}
    <p class="more reveal"><a class="link-inline" href="{page.url('gallery.html')}">Enter the full image archive &#8594;</a></p>
  </section>

  <section class="shell band home-contributions">
    {self.label('Contributions', 'The Floor is Lava')}
    <div class="cards">{cards}</div>
  </section>

  <section class="shell band">
    <div class="section-label section-label-bare reveal"><a class="link-inline" href="{page.url('projects/index.html')}">explore all the projects</a></div>
  </section>
{self.promo(page)}
</main>"""
        page.write(body)

    def promo(self, page: Page) -> str:
        """The landing-page pop-up that promotes current and upcoming events (see ``announcement``).

        When an event in ``upcoming`` has an image, the pop-up shows that event directly (picture,
        title, date/place) instead of the generic announcement text, and always links to the
        Events page's Current & upcoming section.
        """
        note = self.site.get("announcement")
        if not note or not note.get("enabled"):
            return ""
        featured = next((e for e in self.site.get("upcoming") or [] if e.get("image")), None)
        promo_id = esc(note["id"])
        href = page.url(note["href"])
        if featured and featured["image"] in self.media:
            meta = " &#183; ".join(esc(x) for x in (featured.get("date"), featured.get("place")) if x)
            picture = (f'<img class="promo-img" src="{page.url(self.media.thumb(featured["image"]))}" '
                       f'alt="" loading="lazy">')
            body = f"""<span class="promo-kicker">Event</span>
    <span class="promo-title">{esc(featured['title'])}</span>
    <span class="promo-meta">{meta}</span>"""
        else:
            picture = ""
            body = f"""<span class="promo-kicker">{esc(note['kicker'])}</span>
    <span class="promo-text">{esc(note['text'])}</span>"""
        return f"""<aside class="promo" data-promo-id="{promo_id}" aria-label="Announcement" hidden>
  <a class="promo-link" href="{href}">
    {picture}
    <span class="promo-body">{body}
      <span class="promo-go" aria-hidden="true">&#8594;</span>
    </span>
  </a>
  <button class="promo-close" type="button" aria-label="Dismiss announcement">&#215;</button>
</aside>"""

    def project_index(self, page: Page) -> str:
        rows = []
        for i, project in enumerate(self.site["projects"], start=1):
            blocks = self.text.get(project["source"], {}).get("blocks", [])
            raw = blocks[1]["lines"][0] if len(blocks) > 1 else ""
            blurb = esc(raw[:150].rsplit(" ", 1)[0]) + "&#8230;" if len(raw) > 150 else esc(raw)
            subtitle = f'<em>{esc(project["subtitle"])}</em>' if project.get("subtitle") else ""
            rows.append(
                f"""<a class="index-row reveal" href="{page.url('projects/' + project['slug'] + '.html')}">
  <span class="num">{i:02d}</span>
  <span class="name"><span data-scramble>{esc(project['title'])}</span>{subtitle}</span>
  <span class="blurb">{blurb}</span>
  <span class="go">&#8594;</span>
</a>"""
            )
        return f'<div class="index-list">{"".join(rows)}</div>'

    def build_projects_index(self) -> None:
        page = Page(self, "projects/index.html", "Projects",
                    "Seminars, collaborations and field work of the lab.", "green")
        body = f"""<main>
  <section class="page-head shell">
    <p class="kicker mark reveal">Index</p>
    <h1 class="reveal">Projects</h1>
    <p class="lede reveal">Seminars and collaborations developed with museums, archives and cultural institutions, each ending in an exhibition, a publication or a field trip.</p>
  </section>
  <section class="shell band">{self.project_index(page)}</section>
</main>"""
        page.write(body)

    #: Section hues, cycled so neighbouring projects never share one.
    ACCENTS = ("green", "blue", "violet", "pink", "amber")

    def accent_for(self, slug: str) -> str:
        order = [p["slug"] for p in self.site["projects"]]
        return self.ACCENTS[order.index(slug) % len(self.ACCENTS)] if slug in order else "green"

    def build_project(self, project: dict) -> None:
        source = project["source"]
        record = self.text.get(source, {})
        slug = project["slug"]
        blocks = record.get("blocks", [])
        summary = blocks[1]["lines"][0][:160] if len(blocks) > 1 else project["title"]
        page = Page(self, f"projects/{slug}.html", project["title"], summary, self.accent_for(slug))

        images = [h for h in record.get("images", []) if h in self.media]
        subtitle = f'<em>{esc(project["subtitle"])}</em>' if project.get("subtitle") else ""

        collage = self.collage(page, source, slug, lanes=2)
        if collage:
            visual = collage
        elif images:
            visual = self.gallery(
                page, images, slug, captions=record.get("captions", {})
            )
        else:
            visual = self.placeholder()

        works = ""
        project_works = [w for w in self.site["works"] if w.get("project") == slug]
        cards = [
            f"""<a class="card-work reveal" href="{page.url('works/' + w['slug'] + '.html')}" data-tilt>
  <span class="frame"><img src="{page.url(self.media.thumb(w['cover']))}" alt="{esc(w['title'])}" loading="lazy"></span>
  <span class="meta"><span class="by">{esc(w['author'])}</span><span class="name" data-scramble>{esc(w['title'])}</span></span>
</a>"""
            for w in project_works if w["cover"] in self.media
        ]
        if cards:
            intro = project.get("works_intro", "Contributions from students in the seminar.")
            works = f"""<section class="shell band">
  {self.label('Contributions', str(len(cards)))}
  <p class="lede reveal">{esc(intro)}</p>
  <div class="cards">{''.join(cards)}</div>
</section>"""

        body = f"""<main>
  <section class="page-head shell">
    <p class="kicker mark reveal">{esc(project.get('kicker', 'Project'))}</p>
    <h1 class="reveal">{esc(project['title'])}{subtitle}</h1>
  </section>
  <section class="shell">
    <div class="cols">
      <div class="c-5"><div class="sticky-col prose">{self.prose(source, skip=1) or self.placeholder()}</div></div>
      <div class="c-7">{visual}</div>
    </div>
  </section>
  {works}
  <section class="shell band">{self.pager(page, 'projects', slug)}</section>
</main>"""
        page.write(body)

    def build_work(self, work: dict) -> None:
        source = work["source"]
        record = self.text.get(source, {})
        page = Page(self, f"works/{work['slug']}.html", f"{work['title']} — {work['author']}",
                    work["title"], self.accent_for(work["project"]))
        images = [h for h in record.get("images", []) if h in self.media]
        parent = next(p for p in self.site["projects"] if p["slug"] == work["project"])

        subtitle = f'<em>{esc(work["subtitle"])}</em>' if work.get("subtitle") else ""
        note = f'<span>{esc(work["note"])}</span>' if work.get("note") else ""

        if images:
            text_class, aside = "c-7", f"""<div class="c-5">
        <div class="sticky-col">{self.gallery(page, images, work['slug'], layout='gallery gallery-tight')}</div>
      </div>"""
        else:
            text_class, aside = "c-8 c-centre", ""

        link_line = ""
        if work.get("link"):
            label = esc(work.get("link_label") or "View the contribution")
            link_line = (
                f'<p class="more reveal"><a class="link-inline" href="{esc(work["link"])}" '
                f'target="_blank" rel="noopener">{label} &#8594;</a></p>'
            )

        body = f"""<main>
  <section class="page-head shell">
    <p class="kicker reveal"><a class="link-inline" href="{page.url('projects/' + parent['slug'] + '.html')}">{esc(parent['title'])}</a></p>
    <h1 class="reveal">{esc(work['title'])}{subtitle}</h1>
    <p class="hero-meta reveal"><span>{esc(work['author'])}</span>{note}</p>
  </section>
  <section class="shell">
    <div class="cols">
      <div class="{text_class}"><div class="prose">{self.prose(source, skip=work.get('skip', 2))}</div>{link_line}</div>
      {aside}
    </div>
  </section>
  <section class="shell band">{self.pager(page, 'works', work['slug'])}</section>
</main>"""
        page.write(body)

    def build_section(self, section: dict) -> None:
        source = section["source"]
        record = self.text.get(source, {})
        hues = {"People": "violet", "Events": "pink"}
        page = Page(self, f"{section['slug']}.html", section["title"],
                    f"{section['title']} — {section['group']}", hues.get(section["group"], "green"))
        images = [h for h in record.get("images", []) if h in self.media] or [
            h for h in self.library_for(source) if h in self.media
        ]
        prose = self.prose(source) or self.placeholder()
        if images:
            text_class = "c-6"
            aside = f'<div class="c-6">{self.gallery(page, images, section["slug"])}</div>'
        else:
            text_class, aside = "c-8", ""

        if section.get("names"):
            # No scroll-fade here: the names should always be visible, even if the observer never fires.
            items = "".join(f"<li>{esc(n)}</li>" for n in section["names"])
            content = f'<ul class="name-list">{items}</ul>'
        else:
            content = f"""<div class="cols">
      <div class="{text_class}"><div class="prose">{prose}</div></div>
      {aside}
    </div>"""

        body = f"""<main>
  <section class="page-head shell">
    <p class="kicker mark reveal">{esc(section['group'])}</p>
    <h1 class="reveal">{esc(section['title'])}</h1>
  </section>
  <section class="shell">
    {content}
  </section>
  <section class="shell band">{self.pager(page, 'sections', section['slug'])}</section>
</main>"""
        page.write(body)

    def upcoming_list(self, page: Page) -> str:
        items = self.site.get("upcoming") or []
        if not items:
            return '<p class="lede reveal">Nothing is scheduled right now. Check back soon.</p>'
        out = []
        for e in items:
            meta = " &#183; ".join(esc(x) for x in (e.get("date"), e.get("place")) if x)
            link = ""
            if e.get("link"):
                label = esc(e.get("link_label") or "More information")
                link = (f'<p class="event-link"><a class="link-inline" href="{esc(e["link"])}" '
                        f'target="_blank" rel="noopener">{label} &#8594;</a></p>')
            blurb = f'<p class="event-blurb">{esc(e["blurb"])}</p>' if e.get("blurb") else ""
            image = ""
            if e.get("image") and e["image"] in self.media:
                image = (f'<img class="event-img" src="{page.url(self.media.thumb(e["image"]))}" '
                         f'alt="" loading="lazy">')
            text = f'<div class="event-text"><p class="event-meta">{meta}</p>' \
                   f'<h2 class="event-title">{esc(e["title"])}</h2>{blurb}{link}</div>'
            cls = "event event-with-image reveal" if image else "event reveal"
            out.append(f'<article class="{cls}">{image}{text}</article>')
        return f'<div class="event-list">{"".join(out)}</div>'

    def build_events_index(self) -> None:
        page = Page(self, "events/index.html", "Events",
                    "Exhibitions, Rundgang and festivals of the lab.", "pink")
        events = [s for s in self.site["sections"] if s["group"] == "Events"]
        rows = "".join(
            f"""<a class="index-row reveal" href="{page.url(s['slug'] + '.html')}">
  <span class="num">{i:02d}</span>
  <span class="name"><span data-scramble>{esc(s['title'])}</span></span>
  <span class="blurb">{esc(s.get('blurb', ''))}</span>
  <span class="go">&#8594;</span>
</a>"""
            for i, s in enumerate(events, start=1)
        )
        body = f"""<main>
  <section class="page-head shell">
    <p class="kicker mark reveal">Index</p>
    <h1 class="reveal">Events</h1>
    <p class="lede reveal">Where the lab's work is shown: exhibitions, the Rundgang and festivals.</p>
  </section>
  <section class="shell band" id="upcoming">
    {self.label('Current &amp; upcoming')}
    {self.upcoming_list(page)}
  </section>
  <section class="shell band">
    {self.label('Browse by kind')}
    <div class="index-list">{rows}</div>
  </section>
</main>"""
        page.write(body)

    def build_about(self) -> None:
        meta = self.site["meta"]
        page = Page(self, "digitalities-lab.html", "Digitalities Lab", meta["intro"], "green")
        body = f"""<main>
  <section class="page-head shell">
    <p class="kicker mark reveal">About</p>
    <h1 class="reveal">Digitalities Lab</h1>
    <p class="lede reveal">{esc(meta['intro'])}</p>
  </section>
</main>"""
        page.write(body)

    def build_stub(self, path: str, title: str, kicker: str, description: str, accent: str) -> None:
        """A heading-only page for a top-level nav entry whose content is still to come."""
        page = Page(self, path, title, description, accent)
        body = f"""<main>
  <section class="page-head shell">
    <p class="kicker mark reveal">{esc(kicker)}</p>
    <h1 class="reveal">{esc(title)}</h1>
    <p class="lede reveal">Coming soon.</p>
  </section>
</main>"""
        page.write(body)

    def build_gallery(self) -> None:
        page = Page(self, "gallery.html", "Image Archive",
                    "Every image held by the lab's site, in one gallery.", "amber")
        seen, hashes = set(), []
        for record in self.library:
            for m in record["media"]:
                if m["hash"] in self.media and m["hash"] not in seen:
                    seen.add(m["hash"])
                    hashes.append(m["hash"])
        for h in self.cms_images:
            if h in self.media and h not in seen:
                seen.add(h)
                hashes.append(h)

        body = f"""<main>
  <section class="page-head shell">
    <p class="kicker mark reveal">Archive</p>
    <h1 class="reveal">Image Archive</h1>
    <p class="lede reveal">Every image held across the lab's pages, in one gallery. Select any frame to open it full size.</p>
  </section>
  <section class="shell band">
    {self.gallery(page, hashes, "archive")}
  </section>
</main>"""
        page.write(body)

    def build_legal(self) -> None:
        inst = self.site["meta"]["institution"]

        impressum = Page(self, "impressum.html", "Impressum",
                          "Legal notice for this archival rebuild of the lab's site.", "amber")
        impressum.write(f"""<main>
  <section class="page-head shell">
    <p class="kicker mark reveal">Legal</p>
    <h1 class="reveal">Impressum</h1>
  </section>
  <section class="shell">
    <div class="prose">
      <p class="reveal">This site is an unofficial, privately maintained archival rebuild of the
      lab's original Cargo site. It has no institutional standing of its own and is not operated
      by <a class="link-inline" href="{esc(inst['url'])}" target="_blank" rel="noopener">{esc(inst['label'])}</a>;
      for the institution's own legally binding notice, refer to its site directly.</p>
      <p class="reveal">Angaben gem&auml;&szlig; &sect; 5 TMG</p>
      <p class="reveal">Verantwortlich: [Name einsetzen]<br>
      Anschrift: [Adresse einsetzen]<br>
      Kontakt: [E-Mail einsetzen]</p>
      <p class="reveal">Haftungsausschluss: Trotz sorgf&auml;ltiger inhaltlicher Kontrolle
      &uuml;bernehmen wir keine Haftung f&uuml;r die Inhalte externer Links. F&uuml;r den Inhalt
      der verlinkten Seiten sind ausschlie&szlig;lich deren Betreiber verantwortlich.</p>
      <p class="reveal">Urheberrecht: Texte und Bilder auf dieser Seite sind aus der
      urspr&uuml;nglichen Cargo-Seite archiviert und bleiben Eigentum ihrer jeweiligen
      Urheber:innen.</p>
    </div>
  </section>
</main>""")

        datenschutz = Page(self, "datenschutz.html", "Datenschutz",
                            "Privacy notice for this archival rebuild of the lab's site.", "amber")
        datenschutz.write("""<main>
  <section class="page-head shell">
    <p class="kicker mark reveal">Legal</p>
    <h1 class="reveal">Datenschutz</h1>
  </section>
  <section class="shell">
    <div class="prose">
      <p class="reveal">Diese Seite erhebt bewusst so wenige Daten wie m&ouml;glich: es gibt kein
      Kontaktformular, keine Cookies und keine Analyse- oder Tracking-Werkzeuge.</p>
      <p class="reveal">Hosting: Die Seite wird &uuml;ber GitHub Pages (GitHub, Inc.)
      ausgeliefert. Beim Aufruf verarbeitet GitHub technisch bedingt die IP-Adresse des
      aufrufenden Ger&auml;ts; n&auml;heres dazu in GitHub&rsquo;s eigener
      Datenschutzerkl&auml;rung.</p>
      <p class="reveal">Lokaler Speicher: Der Auf/Zu-Zustand der Navigationsleiste wird
      ausschlie&szlig;lich lokal im Browser &uuml;ber localStorage gespeichert, um sie seiten&uuml;bergreifend
      konsistent zu halten. Diese Angabe verl&auml;sst das Ger&auml;t nie und wird an keinen
      Server &uuml;bertragen.</p>
      <p class="reveal">Betroffenenrechte: Soweit personenbezogene Daten verarbeitet werden,
      haben Sie ein Recht auf Auskunft, Berichtigung, L&ouml;schung und Einschr&auml;nkung der
      Verarbeitung. Anfragen richten Sie bitte an [E-Mail einsetzen].</p>
    </div>
  </section>
</main>""")

    # ------------------------------------------------------------- pager

    def pager(self, page: Page, group: str, slug: str) -> str:
        """Previous / Home / Next, stepping through the given group of pages."""
        if group == "projects":
            items = [(p["slug"], p["title"], "projects/" + p["slug"] + ".html") for p in self.site["projects"]]
        elif group == "works":
            items = [(w["slug"], w["title"], "works/" + w["slug"] + ".html") for w in self.site["works"]]
        elif group == "top":
            items = [(e["href"], e["label"], e["href"]) for e in self.top_level()]
        else:
            items = [(s["slug"], s["title"], s["slug"] + ".html") for s in self.site["sections"]]

        i = next((n for n, item in enumerate(items) if item[0] == slug), None)
        prev = items[i - 1] if i is not None else None
        nxt = items[(i + 1) % len(items)] if i is not None else None

        def cell(kind: str, tag: str, item) -> str:
            if item is None:
                return ""
            return (f'<a class="{kind}" href="{page.url(item[2])}"><span class="tag">{tag}</span>'
                    f'<span data-scramble>{esc(item[1])}</span></a>')

        return f"""<nav class="pager" aria-label="Page navigation">
  {cell('prev', 'Previous', prev)}
  <a class="home" href="{page.url('index.html')}"><span class="tag">Back to</span><span data-scramble>Home</span></a>
  {cell('next', 'Next', nxt)}
</nav>"""

    def top_level(self) -> list:
        """Main navigation entries as (label, href) in order; People points at its first page."""
        out = []
        for entry in self.site["nav"]:
            href = entry.get("href") or (entry["children"][0]["href"] if entry.get("children") else None)
            if href:
                out.append({"label": entry["label"], "href": href})
        return out


def esc(value: str) -> str:
    return html.escape(value or "", quote=True)


TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<meta name="description" content="{description}">
<link rel="icon" href="{favicon}" type="image/svg+xml">
<meta property="og:type" content="website">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{description}">
<meta property="og:image" content="{thumbnail}">
<meta name="twitter:card" content="summary_large_image">
<meta name="theme-color" content="#1b1efa">
<script>
document.documentElement.className += " has-js";
/* Safety net: if the site script has not started within 4 s (a failed or half-deployed load), show the content anyway. */
setTimeout(function () {{
  if (!window.__siteReady) document.documentElement.className = document.documentElement.className.replace(" has-js", "");
}}, 4000);
</script>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;500;600&family=Instrument+Serif&display=swap" rel="stylesheet">
<link rel="stylesheet" href="{css}">
</head>
<body class="{body_class}">
<div class="spotlight" aria-hidden="true"></div>
{header}
<div class="page">
{body}
{footer}
</div>
<div class="toast" role="status" aria-live="polite"></div>
<script src="{js}"></script>
</body>
</html>
"""


if __name__ == "__main__":
    for stale in ("projects", "works", "research", "people", "events"):
        shutil.rmtree(ROOT / stale, ignore_errors=True)
    SiteBuilder().build()
    built = sorted(p.relative_to(ROOT) for p in ROOT.rglob("*.html") if "source" not in p.parts)
    print(f"built {len(built)} pages")
