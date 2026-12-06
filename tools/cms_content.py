"""Merge CMS-managed content (``content/cms/``) into the site model before the build.

The web CMS (Pages CMS, configured in ``.pages.yml``) edits small JSON files:

    content/cms/works/<slug>.json    one student work per file
    content/cms/events/<slug>.json   one current/upcoming event per file
    content/cms/students.json        the Students name list
    content/cms/announcement.json    the landing-page pop-up

and stores uploaded images in ``assets/img/uploads/``. This module turns those into the same
structures the rest of build.py already understands (``site["works"]``, ``text[slug]``,
``site["upcoming"]``, ...), so the CMS never touches the hand-written content files.

Uploaded images are registered on the fly: each gets a content hash, a 700 px thumbnail in
``assets/img/thumb/`` and an entry in the in-memory media index. Thumbnails use Pillow when it is
installed (the deploy workflow installs it) and fall back to macOS ``sips`` otherwise.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path

try:  # Pillow is optional locally (sips is used instead) but installed in CI.
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover
    Image = ImageOps = None

ROOT = Path(__file__).resolve().parent.parent
CMS = ROOT / "content" / "cms"
UPLOADS = ROOT / "assets" / "img" / "uploads"
THUMB_DIR = ROOT / "assets" / "img" / "thumb"
THUMB_WIDTH = 700
IMAGE_EXTS = {"jpg", "jpeg", "png", "gif", "webp"}


def warn(message: str) -> None:
    print(f"CMS: {message}")


def slugify(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-") or "item"


# ------------------------------------------------------------------ images


def _make_thumb(src: Path, dst: Path) -> tuple[int, int]:
    """Write a copy of ``src`` at most THUMB_WIDTH wide to ``dst``; return the image's size."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if Image is not None:
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im)
            width, height = im.size
            if width <= THUMB_WIDTH:
                shutil.copyfile(src, dst)
            else:
                im = im.resize((THUMB_WIDTH, max(1, round(height * THUMB_WIDTH / width))), Image.LANCZOS)
                if dst.suffix.lower() in (".jpg", ".jpeg") and im.mode not in ("RGB", "L"):
                    im = im.convert("RGB")
                im.save(dst, quality=85)
            return width, height

    out = subprocess.run(["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(src)],
                         check=True, capture_output=True, text=True).stdout
    width = int(re.search(r"pixelWidth: (\d+)", out).group(1))
    height = int(re.search(r"pixelHeight: (\d+)", out).group(1))
    if width > THUMB_WIDTH:
        subprocess.run(["sips", "--resampleWidth", str(THUMB_WIDTH), str(src), "--out", str(dst)],
                       check=True, capture_output=True, text=True)
    else:
        shutil.copyfile(src, dst)
    return width, height


def ingest_uploads(index: dict) -> dict:
    """Register every image in assets/img/uploads/ in ``index`` (mutated); return {repo path: hash}."""
    paths: dict[str, str] = {}
    if not UPLOADS.is_dir():
        return paths
    taken = {rec["file"] for rec in index.values()}
    for src in sorted(UPLOADS.iterdir()):
        ext = src.suffix.lstrip(".").lower()
        if ext not in IMAGE_EXTS:
            continue
        media_hash = hashlib.sha1(src.read_bytes()).hexdigest()[:24].upper()
        paths[f"assets/img/uploads/{src.name}"] = media_hash
        if media_hash in index:
            continue
        name = src.name
        if name in taken:
            name = f"{src.stem}-{media_hash[:6].lower()}{src.suffix}"
        try:
            width, height = _make_thumb(src, THUMB_DIR / name)
        except Exception as exc:  # a broken upload must not stop the whole build
            warn(f"skipping {src.name}: {exc}")
            paths.pop(f"assets/img/uploads/{src.name}", None)
            continue
        index[media_hash] = {"file": name, "name": src.name, "w": width, "h": height, "type": ext}
        taken.add(name)
    return paths


class Resolver:
    """Turn whatever the CMS stored for an image into a media hash."""

    def __init__(self, index: dict, uploads: dict):
        self.index = index
        self.uploads = uploads
        self.by_file = {rec["file"]: h for h, rec in index.items()}

    def __call__(self, value) -> str | None:
        if not value:
            return None
        text = str(value).strip().lstrip("/")
        if text in self.index:
            return text
        if text in self.uploads:
            return self.uploads[text]
        return self.by_file.get(text.rsplit("/", 1)[-1])


# ----------------------------------------------------------------- content


def _entries(folder: str) -> list[dict]:
    out = []
    for path in sorted((CMS / folder).glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            warn(f"{path.name} is not valid JSON ({exc}); skipped")
            continue
        data["_slug"] = slugify(path.stem)
        out.append(data)
    out.sort(key=lambda d: (d.get("order") if isinstance(d.get("order"), (int, float)) else 1000, d["_slug"]))
    return out


def _paragraph_blocks(body: str) -> list[dict]:
    blocks = []
    for chunk in re.split(r"\n\s*\n", (body or "").strip()):
        lines = [line.strip() for line in chunk.splitlines() if line.strip()]
        if lines:
            blocks.append({"kind": "p", "lines": lines})
    return blocks


def merge(site: dict, text: dict, index: dict) -> list[str]:
    """Merge content/cms/* into ``site`` and ``text`` (mutated). Returns the CMS image hashes."""
    uploads = ingest_uploads(index)
    resolve = Resolver(index, uploads)
    project_slugs = {p["slug"] for p in site["projects"]}
    taken = {w["slug"] for w in site["works"]}
    gallery: list[str] = []

    for data in _entries("works"):
        slug = data["_slug"]
        title, author, project = data.get("title"), data.get("author"), data.get("project")
        images = [h for h in (resolve(v) for v in data.get("images") or []) if h]
        if not (title and author and images):
            warn(f"work '{slug}' needs a title, an author and at least one image; skipped")
            continue
        if project not in project_slugs:
            warn(f"work '{slug}' has no valid project ('{project}'); skipped")
            continue
        if slug in taken:
            warn(f"work '{slug}' clashes with an existing page; skipped")
            continue
        taken.add(slug)

        blocks = [{"kind": "p", "lines": [title]}, {"kind": "p", "lines": [author]}]
        blocks += _paragraph_blocks(data.get("body"))
        text[slug] = {"title": author, "type": "page", "blocks": blocks, "images": images, "captions": {}}
        work = {"slug": slug, "source": slug, "title": title, "author": author,
                "cover": images[0], "project": project, "skip": 2}
        for key in ("subtitle", "note", "link", "link_label"):
            if data.get(key):
                work[key] = data[key]
        site["works"].append(work)
        for h in images:
            site["captions"].setdefault(h, f"{title}, {author}")
            gallery.append(h)

    events = []
    for data in _entries("events"):
        if not data.get("title"):
            warn(f"event '{data['_slug']}' has no title; skipped")
            continue
        event = {"slug": data["_slug"], "title": data["title"]}
        for key in ("date", "place", "blurb", "link", "link_label"):
            if data.get(key):
                event[key] = data[key]
        image = resolve(data.get("image"))
        if image:
            event["image"] = image
        events.append(event)
    if events:
        site["upcoming"] = list(site.get("upcoming") or []) + events

    students = CMS / "students.json"
    if students.is_file():
        names = [n.strip() for n in json.loads(students.read_text(encoding="utf-8")).get("names", []) if str(n).strip()]
        section = next((s for s in site["sections"] if s["slug"] == "people/students"), None)
        if section is not None and names:
            section["names"] = sorted(names, key=lambda n: unicodedata.normalize("NFKD", n).casefold())

    announcement = CMS / "announcement.json"
    if announcement.is_file():
        site["announcement"] = json.loads(announcement.read_text(encoding="utf-8"))

    return gallery
