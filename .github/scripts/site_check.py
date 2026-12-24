#!/usr/bin/env python3
"""Static-site health check (stdlib only).

Fails the build when a change would ship:
  - a page over the size budget, or a large base64 image inlined in HTML
  - a missing / non-absolute / off-host canonical URL
  - invalid JSON-LD structured data
  - a relative og:image / twitter:image
  - an internal link or asset that does not exist in the repo
  - a robots.txt or sitemap.xml that is missing, invalid, or points off-host

Usage: python3 site_check.py --host www.example.com [--root .] [--max-page-kb 1024]
External links are not fetched (keeps CI fast and deterministic).
"""

import argparse
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

SKIP_DIRS = {".git", "node_modules", ".github", ".vercel"}
INLINE_IMAGE_LIMIT = 100 * 1024  # base64 chars


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.canonicals = []
        self.meta = {}
        self.refs = []  # (attr, value)
        self.jsonld = []
        self.imgs = []  # (src, alt or None)
        self.h1_count = 0
        self.h1_text = []
        self.title = []
        self._in_jsonld = False
        self._in_title = False
        self._h1_depth = 0
        self._h1_buf = []
        self._buf = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "link":
            rel = (a.get("rel") or "").lower().split()
            if "canonical" in rel and a.get("href"):
                self.canonicals.append(a["href"])
            if a.get("href") and not {"preconnect", "dns-prefetch", "alternate", "canonical", "sitemap"} & set(rel):
                self.refs.append(("href", a["href"]))
        elif tag == "meta":
            key = a.get("property") or a.get("name")
            if key:
                self.meta.setdefault(key.lower(), a.get("content") or "")
        elif tag == "script":
            if (a.get("type") or "").lower() == "application/ld+json":
                self._in_jsonld, self._buf = True, []
            elif a.get("src"):
                self.refs.append(("src", a["src"]))
        elif tag in ("a",) and a.get("href"):
            self.refs.append(("href", a["href"]))
        elif tag == "img":
            self.imgs.append((a.get("src") or "", a.get("alt")))
            if a.get("src"):
                self.refs.append(("src", a["src"]))
        elif tag in ("source", "video", "audio", "track", "iframe") and a.get("src"):
            self.refs.append(("src", a["src"]))
        elif tag == "h1":
            self.h1_count += 1
            if self._h1_depth == 0:
                self._h1_buf = []
            self._h1_depth += 1
        elif tag == "title":
            self._in_title = True
            self._title_buf = []
        if tag in ("video",) and a.get("poster"):
            self.refs.append(("poster", a["poster"]))

    def handle_endtag(self, tag):
        if tag == "script" and self._in_jsonld:
            self.jsonld.append("".join(self._buf))
            self._in_jsonld = False
        elif tag == "h1" and self._h1_depth:
            self._h1_depth -= 1
            if self._h1_depth == 0:
                self.h1_text.append(" ".join("".join(self._h1_buf).split()))
        elif tag == "title" and self._in_title:
            self.title.append("".join(self._title_buf).strip())
            self._in_title = False

    def handle_data(self, data):
        if self._in_jsonld:
            self._buf.append(data)
        elif self._h1_depth:
            self._h1_buf.append(data)
        elif self._in_title:
            self._title_buf.append(data)


def html_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if name.endswith(".html"):
                yield os.path.join(dirpath, name)


def resolve(root, page_path, url, host):
    """Return the repo file a same-site URL should map to, or None if external/ignorable."""
    if not url or url.startswith(("#", "mailto:", "tel:", "javascript:", "data:", "sms:")):
        return None
    parts = urlsplit(url)
    if parts.scheme in ("http", "https"):
        if parts.hostname not in (host, host.removeprefix("www."), "www." + host.removeprefix("www.")):
            return None
        path = parts.path or "/"
    elif parts.scheme or parts.netloc:
        return None
    else:
        path = parts.path
        if not path:
            return None
    path = unquote(path)
    if path.startswith("/"):
        target = os.path.join(root, path.lstrip("/"))
    else:
        target = os.path.join(os.path.dirname(page_path), path)
    return os.path.normpath(target)


def schema_types(node):
    found = set()

    def walk(value):
        if isinstance(value, dict):
            kind = value.get("@type")
            if isinstance(kind, str):
                found.add(kind)
            elif isinstance(kind, list):
                found.update(item for item in kind if isinstance(item, str))
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(node)
    return found


def schema_nodes(node, kind):
    found = []

    def walk(value):
        if isinstance(value, dict):
            node_type = value.get("@type")
            types = node_type if isinstance(node_type, list) else [node_type]
            if kind in types:
                found.append(value)
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(node)
    return found


def exists_as_page(target):
    if os.path.isfile(target):
        return True
    if os.path.isdir(target) and os.path.isfile(os.path.join(target, "index.html")):
        return True
    return os.path.isfile(target.rstrip("/") + ".html")  # cleanUrls


def check(root, host, max_page_kb):
    errors, warnings = [], []
    root = os.path.abspath(root)
    pages = sorted(html_files(root))
    titles = {}
    descriptions = {}
    if not pages:
        errors.append("no .html files found")

    for page in pages:
        rel = os.path.relpath(page, root)
        with open(page, encoding="utf-8", errors="replace") as fh:
            html = fh.read()
        size_kb = len(html.encode("utf-8")) / 1024
        if size_kb > max_page_kb:
            errors.append(f"{rel}: page is {size_kb:,.0f} KB (budget {max_page_kb} KB)")
        big_inline = [m for m in re.finditer(r"data:image/[a-z0-9.+-]+;base64,([A-Za-z0-9+/=]+)", html)
                      if len(m.group(1)) > INLINE_IMAGE_LIMIT]
        if big_inline:
            total = sum(len(m.group(1)) for m in big_inline) * 3 / 4 / 1024
            errors.append(f"{rel}: {len(big_inline)} large base64 image(s) inlined (~{total:,.0f} KB) — "
                          "save them as files and reference them")

        p = PageParser()
        p.feed(html)

        if len(p.canonicals) != 1:
            errors.append(f"{rel}: expected exactly one canonical URL, found {len(p.canonicals)}")
        if p.h1_count != 1:
            errors.append(f"{rel}: expected exactly one <h1>, found {p.h1_count}")
        if len(p.title) != 1 or not p.title[0]:
            errors.append(f"{rel}: missing <title>")
        elif p.title[0] in titles:
            errors.append(f"{rel}: title duplicates {titles[p.title[0]]}")
        else:
            titles[p.title[0]] = rel
        description = (p.meta.get("description") or "").strip()
        if not description:
            errors.append(f"{rel}: missing meta description")
        elif description in descriptions:
            errors.append(f"{rel}: meta description duplicates {descriptions[description]}")
        else:
            descriptions[description] = rel
        if description and "The Assignment Show" not in description:
            errors.append(f"{rel}: meta description must name The Assignment Show")
        if p.title and "The Assignment Show" not in p.title[0]:
            errors.append(f"{rel}: title must name The Assignment Show")
        for src, alt in p.imgs:
            if alt is None:
                errors.append(f"{rel}: image {src or '(no src)'} is missing alt text")
            elif not alt.strip():
                errors.append(f"{rel}: image {src or '(no src)'} has empty alt text")
        for c in p.canonicals:
            cp = urlsplit(c)
            if cp.scheme != "https" or cp.hostname != host:
                errors.append(f"{rel}: canonical {c!r} must be an absolute https URL on {host}")

        for key in ("og:image", "twitter:image"):
            v = p.meta.get(key)
            if v and not v.startswith("https://"):
                errors.append(f"{rel}: {key} must be an absolute https URL, got {v!r}")

        parsed_ld = []
        for block in p.jsonld:
            try:
                parsed_ld.append(json.loads(block))
            except json.JSONDecodeError as exc:
                errors.append(f"{rel}: invalid JSON-LD ({exc.msg} at line {exc.lineno})")
        types = set()
        for doc in parsed_ld:
            types |= schema_types(doc)
        if rel == "index.html":
            if not {"TVSeries", "WebSite", "BreadcrumbList"} <= types:
                missing = {"TVSeries", "WebSite", "BreadcrumbList"} - types
                errors.append(f"{rel}: homepage JSON-LD is missing {', '.join(sorted(missing))}")
            websites = [n for doc in parsed_ld for n in schema_nodes(doc, "WebSite")]
            if not any(node.get("name") == "The Assignment Show" for node in websites):
                errors.append(f"{rel}: WebSite name must be The Assignment Show")
            if not p.title or not p.title[0].startswith("The Assignment Show"):
                errors.append(f"{rel}: title must lead with The Assignment Show")
            if not description.startswith("The Assignment Show"):
                errors.append(f"{rel}: meta description must lead with The Assignment Show")
            h1 = p.h1_text[0] if p.h1_text else ""
            if not h1.startswith("The Assignment Show"):
                errors.append(f"{rel}: h1 {h1!r} must lead with The Assignment Show")
            for episode_number in range(1, 14):
                if f'href="/episode-{episode_number}/"' not in html:
                    errors.append(f"{rel}: missing link to /episode-{episode_number}/")
            for node in (n for doc in parsed_ld for n in schema_nodes(doc, "TVEpisode")):
                episode_url = node.get("url") or ""
                if "/episode-" not in episode_url or urlsplit(episode_url).hostname != host:
                    errors.append(f"{rel}: TVEpisode {node.get('name')!r} must link to its own page on {host}")
        elif re.fullmatch(r"episode-(\d+)/index\.html", rel):
            number = int(re.fullmatch(r"episode-(\d+)/index\.html", rel).group(1))
            if not {"TVEpisode", "VideoObject", "BreadcrumbList", "WebSite", "TVSeries"} <= types:
                missing = {"TVEpisode", "VideoObject", "BreadcrumbList", "WebSite", "TVSeries"} - types
                errors.append(f"{rel}: JSON-LD missing {', '.join(sorted(missing))}")
            for other in range(1, 14):
                if other != number and f'href="/episode-{other}/"' not in html:
                    errors.append(f"{rel}: missing link to /episode-{other}/")
            episodes = [n for doc in parsed_ld for n in schema_nodes(doc, "TVEpisode")]
            videos = [n for doc in parsed_ld for n in schema_nodes(doc, "VideoObject")]
            if len(episodes) != 1 or len(videos) != 1:
                errors.append(f"{rel}: expected one TVEpisode and one VideoObject")
            for node in episodes:
                if node.get("episodeNumber") != number:
                    errors.append(f"{rel}: TVEpisode episodeNumber is {node.get('episodeNumber')!r}")
                if node.get("url") != f"https://{host}/episode-{number}/":
                    errors.append(f"{rel}: TVEpisode url must be the episode canonical URL")
                if not (node.get("name") and node.get("description")):
                    errors.append(f"{rel}: TVEpisode needs the on-page name and description")
            for node in videos:
                video_url = node.get("url") or ""
                if not video_url.startswith("https://youtu.be/"):
                    errors.append(f"{rel}: VideoObject url must be the episode's YouTube URL")
                if not (node.get("name") and node.get("description") and node.get("thumbnailUrl")):
                    errors.append(f"{rel}: VideoObject needs name, description, and thumbnailUrl")
            if p.canonicals and p.canonicals[0] != f"https://{host}/episode-{number}/":
                errors.append(f"{rel}: canonical must be https://{host}/episode-{number}/")

        seen = set()
        for attr, url in p.refs:
            target = resolve(root, page, url, host)
            if target is None or target in seen:
                continue
            seen.add(target)
            if not target.startswith(root):
                errors.append(f"{rel}: {attr}={url!r} points outside the site")
            elif not exists_as_page(target):
                errors.append(f"{rel}: broken internal {attr} {url!r}")

    robots = os.path.join(root, "robots.txt")
    if not os.path.isfile(robots):
        errors.append("robots.txt is missing")
    else:
        with open(robots, encoding="utf-8") as fh:
            sitemaps = [ln.split(":", 1)[1].strip() for ln in fh if ln.lower().startswith("sitemap:")]
        if not sitemaps:
            errors.append("robots.txt has no Sitemap: line")
        for s in sitemaps:
            if urlsplit(s).hostname != host:
                errors.append(f"robots.txt Sitemap {s!r} is not on {host}")

    sitemap = os.path.join(root, "sitemap.xml")
    if not os.path.isfile(sitemap):
        errors.append("sitemap.xml is missing")
    else:
        try:
            tree = ET.parse(sitemap)
            sitemap_ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
            image_ns = "{http://www.google.com/schemas/sitemap-image/1.1}"
            url_nodes = [
                node for node in tree.getroot()
                if node.tag in (f"{sitemap_ns}url", "url")
            ]
            locs = []
            lastmods = []
            image_locs = []
            for url_node in url_nodes:
                loc_el = url_node.find(f"{sitemap_ns}loc")
                if loc_el is None:
                    loc_el = url_node.find("loc")
                lastmod_el = url_node.find(f"{sitemap_ns}lastmod")
                if lastmod_el is None:
                    lastmod_el = url_node.find("lastmod")
                if loc_el is not None and loc_el.text:
                    locs.append(loc_el.text.strip())
                if lastmod_el is not None and lastmod_el.text:
                    lastmods.append(lastmod_el.text.strip())
                for image_node in list(url_node):
                    if image_node.tag not in (f"{image_ns}image", "image"):
                        continue
                    image_loc_el = image_node.find(f"{image_ns}loc")
                    if image_loc_el is None:
                        image_loc_el = image_node.find("loc")
                    if image_loc_el is not None and image_loc_el.text:
                        image_locs.append(image_loc_el.text.strip())
            if not locs:
                errors.append("sitemap.xml lists no URLs")
            if len(lastmods) != len(locs):
                errors.append("sitemap.xml lastmod count does not match its URL count")
            for value in lastmods:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    errors.append(f"sitemap.xml lastmod {value!r} is not a YYYY-MM-DD date")
            expected = [f"https://{host}/"] + [f"https://{host}/episode-{n}/" for n in range(1, 14)]
            missing = [loc for loc in expected if loc not in locs]
            if missing:
                errors.append("sitemap.xml is missing " + ", ".join(missing))
            for loc in locs:
                if urlsplit(loc).hostname != host:
                    errors.append(f"sitemap.xml URL {loc!r} is not on {host}")
                    continue
                target = resolve(root, os.path.join(root, "index.html"), loc, host)
                if target and not exists_as_page(target):
                    errors.append(f"sitemap.xml URL {loc!r} has no matching page")
            for loc in image_locs:
                if urlsplit(loc).hostname != host:
                    errors.append(f"sitemap.xml image URL {loc!r} is not on {host}")
                    continue
                target = resolve(root, os.path.join(root, "index.html"), loc, host)
                if not target or not os.path.isfile(target):
                    errors.append(f"sitemap.xml image URL {loc!r} has no matching file")
        except ET.ParseError as exc:
            errors.append(f"sitemap.xml is not valid XML ({exc})")

    return pages, errors, warnings


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", required=True, help="canonical host, e.g. www.example.com")
    ap.add_argument("--root", default=".")
    ap.add_argument("--max-page-kb", type=int, default=1024)
    args = ap.parse_args()

    pages, errors, warnings = check(args.root, args.host, args.max_page_kb)
    for w in warnings:
        print(f"warning: {w}")
    for e in errors:
        print(f"error: {e}")
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::error::{e}")
    print(f"\nChecked {len(pages)} page(s) for {args.host}: {len(errors)} error(s).")
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
