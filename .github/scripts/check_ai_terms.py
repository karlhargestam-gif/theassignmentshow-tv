#!/usr/bin/env python3
"""Fail when published site text or metadata mentions AI.

Scans visitor-facing copy and the text search engines and social previews
read: titles, meta descriptions, Open Graph and Twitter text, image alt text,
JSON-LD strings, link and media URLs, CSS `content` values, sitemap, robots,
and other text content files that ship with the site.

Skips code identifiers, class names, and script logic. Words that merely
contain the letters "ai" (campaign, email, available) are not matches.

False positives go in .github/ai-term-allowlist.txt. A listed phrase suppresses
a hit only when the matched term falls inside that phrase.

Usage: python3 check_ai_terms.py [--root .]
"""

import argparse
import json
import os
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

SKIP_DIRS = {".git", ".github", "node_modules", ".vercel"}
TEXT_EXTENSIONS = {
    ".css", ".html", ".htm", ".json", ".md", ".mdx", ".svg",
    ".txt", ".webmanifest", ".xml", ".yaml", ".yml",
}
PUBLISHED_ATTRS = {
    "alt", "aria-description", "aria-label", "aria-placeholder", "cite",
    "content", "href", "imagesrcset", "placeholder", "poster", "src",
    "srcset", "title",
}
POLICY_LINE = "No references to AI on this site (owner's rule)."

# Longer phrases are kept when a shorter term sits inside them.
PATTERNS = (
    ("artificial intelligence", re.compile(r"artificial\s+intelligence", re.I)),
    ("machine learning", re.compile(r"machine\s+learning", re.I)),
    ("powered by AI", re.compile(r"powered\s+by\s+A\.?I\.?", re.I)),
    ("AI-first", re.compile(r"\bAI[\-\u2010-\u2015]first\b", re.I)),
    ("AI-powered", re.compile(r"\bAI[\-\u2010-\u2015]powered\b", re.I)),
    ("AI-driven", re.compile(r"\bAI[\-\u2010-\u2015]driven\b", re.I)),
    ("A.I.", re.compile(r"(?<![A-Za-z])A\.I\.?(?![A-Za-z])", re.I)),
    ("ChatGPT", re.compile(r"\bchatgpt\b", re.I)),
    ("chatbot", re.compile(r"\bchatbots?\b", re.I)),
    ("Grok", re.compile(r"\bgrok\w*\b", re.I)),
    ("Claude", re.compile(r"\bclaude\b", re.I)),
    ("LLM", re.compile(r"\bllms?\b", re.I)),
    ("GPT", re.compile(r"\bgpt(?:-\d+)?\b", re.I)),
    ("OpenAI", re.compile(r"\bopenai\b", re.I)),
    ("generative", re.compile(r"\bgenerative\b", re.I)),
    ("AI", re.compile(r"\bAI\b", re.I)),
)
CSS_CONTENT = re.compile(
    r"""(?<![-\w])content\s*:\s*(?P<q>["'])(?P<value>.*?)(?P=q)""",
    re.I,
)


class Finding:
    def __init__(self, path, line, kind, term, snippet):
        self.path = path
        self.line = line
        self.kind = kind
        self.term = term
        self.snippet = snippet

    def format(self):
        return f"{self.path}:{self.line}: {self.kind} contains {self.term!r} in {self.snippet!r}"


def load_allowlist(path):
    if not path.is_file():
        return []
    phrases = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            phrases.append(line)
    return phrases


def allowed(text, start, end, phrases):
    folded = text.casefold()
    for phrase in phrases:
        needle = phrase.casefold()
        offset = 0
        while True:
            found = folded.find(needle, offset)
            if found < 0:
                break
            if start >= found and end <= found + len(needle):
                return True
            offset = found + 1
    return False


def find_terms(text, phrases):
    spans = []
    for label, pattern in PATTERNS:
        for match in pattern.finditer(text):
            spans.append((match.start(), match.end(), label, match.group()))
    spans.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    kept = []
    for start, end, label, term in spans:
        if any(start >= prev[0] and end <= prev[1] for prev in kept):
            continue
        kept.append((start, end, label, term))
    hits = []
    for start, end, label, term in kept:
        if not allowed(text, start, end, phrases):
            hits.append((start, end, label, term))
    return hits


def snippet(text, start, end):
    left = max(0, start - 48)
    right = min(len(text), end + 48)
    chunk = " ".join(text[left:right].split())
    if left:
        chunk = "…" + chunk
    if right < len(text):
        chunk = chunk + "…"
    return chunk


def css_content_values(css):
    return [match.group("value") for match in CSS_CONTENT.finditer(css)]


def json_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from json_strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                yield key
            yield from json_strings(item)


def jsonld_items(script_line, raw):
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return [(script_line, "json-ld", raw)]
    items = []
    for value in json_strings(parsed):
        index = raw.find(value)
        line = script_line + (raw[:index].count("\n") if index >= 0 else 0)
        items.append((line, "json-ld", value))
    return items


class PublishedTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items = []
        self._skip = 0
        self._jsonld = False
        self._json_buf = []
        self._json_line = 1
        self._style = False
        self._style_buf = []
        self._style_line = 1

    def handle_starttag(self, tag, attrs):
        line = self.getpos()[0]
        attr_map = {key.lower(): value for key, value in attrs}
        for key, value in attr_map.items():
            if value and key in PUBLISHED_ATTRS:
                self.items.append((line, key, value))
            if value and key == "style":
                for content in css_content_values(value):
                    self.items.append((line, "style", content))
        if tag == "script":
            if (attr_map.get("type") or "").lower() == "application/ld+json":
                self._jsonld = True
                self._json_buf = []
                self._json_line = line
            else:
                self._skip += 1
        elif tag == "style":
            self._style = True
            self._style_buf = []
            self._style_line = line

    def handle_endtag(self, tag):
        if tag == "script" and self._jsonld:
            self.items.extend(jsonld_items(self._json_line, "".join(self._json_buf)))
            self._jsonld = False
        elif tag == "script" and self._skip:
            self._skip -= 1
        elif tag == "style" and self._style:
            for content in css_content_values("".join(self._style_buf)):
                self.items.append((self._style_line, "css", content))
            self._style = False

    def handle_data(self, data):
        if self._jsonld:
            self._json_buf.append(data)
        elif self._style:
            self._style_buf.append(data)
        elif self._skip == 0 and data.strip():
            self.items.append((self.getpos()[0], "text", data))


def published_strings(path, text):
    suffix = path.suffix.lower()
    if suffix in {".html", ".htm"}:
        parser = PublishedTextParser()
        parser.feed(text)
        return parser.items
    if suffix == ".css":
        return [(1, "css", value) for value in css_content_values(text)]
    items = []
    for number, line in enumerate(text.splitlines(), start=1):
        if line.strip():
            items.append((number, "text", line))
    return items


def iter_content_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in SKIP_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            if path.suffix.lower() in TEXT_EXTENSIONS:
                yield path


def scan(root, phrases):
    findings = []
    files = sorted(iter_content_files(root))
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        rel = path.relative_to(root).as_posix()
        for line, kind, value in published_strings(path, text):
            for start, end, label, _term in find_terms(value, phrases):
                findings.append(Finding(rel, line, kind, label, snippet(value, start, end)))
    return files, findings


def expect(text, phrases, labels):
    got = [label for _start, _end, label, _term in find_terms(text, phrases)]
    if got != labels:
        raise AssertionError(f"{text!r}: expected {labels}, got {got}")


def self_test():
    expect("the Pentecostal Church of God's AI-first ministry path", (), ["AI-first"])
    expect("powered by AI", (), ["powered by AI"])
    expect("A.I. and ChatGPT and a chatbot and Claude and an LLM and GPT-4", (),
           ["A.I.", "ChatGPT", "chatbot", "Claude", "LLM", "GPT"])
    expect("https://grokipedia.com/page/example", (), ["Grok"])
    expect("artificial intelligence, machine learning, generative, OpenAI", (),
           ["artificial intelligence", "machine learning", "generative", "OpenAI"])
    expect("Joshua Campaign workers sent an email again", (), [])
    expect("available details said the portrait was raised against the trail", (), [])
    expect("fullmatch https://fonts.googleapis.com/css", (), [])
    expect(POLICY_LINE, [POLICY_LINE], [])
    expect("Use AI. " + POLICY_LINE, [POLICY_LINE], ["AI"])

    sample = (
        "<html><head><title>Show</title>"
        '<meta name="description" content="AI-powered series">'
        '<script type="application/ld+json">{"sameAs":"https://grokipedia.com/x"}</script>'
        "<style>.x::before{content:\"\"}</style></head>"
        '<body><p class="campaign">Joshua Campaign</p>'
        '<a class="email" href="https://fonts.googleapis.com/css">email</a></body></html>'
    )
    parser = PublishedTextParser()
    parser.feed(sample)
    blob = "\n".join(value for _line, _kind, value in parser.items)
    labels = [label for _s, _e, label, _t in find_terms(blob, ())]
    if labels != ["AI-powered", "Grok"]:
        raise AssertionError(f"html sample extracted {labels} from {blob!r}")


def deployment_errors(root):
    """Vercel publishes the repo as the site, so the checker and policy line must be ignored."""
    path = root / ".vercelignore"
    required = (".github", "README.md")
    if not path.is_file():
        return [".vercelignore is missing; .github and README.md must not be deployed"]
    rules = {
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    return [f".vercelignore must include {rule} so it is not published" for rule in required if rule not in rules]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=None)
    args = parser.parse_args()
    root = Path(args.root).resolve() if args.root else Path(__file__).resolve().parents[2]
    allow_path = root / ".github" / "ai-term-allowlist.txt"
    phrases = load_allowlist(allow_path)
    try:
        self_test()
    except AssertionError as exc:
        print(f"error: AI-term check self-test failed: {exc}")
        sys.exit(1)
    if not any(phrase.casefold() == POLICY_LINE.casefold() for phrase in phrases):
        print(f"error: {allow_path} must allow the README policy line")
        sys.exit(1)

    errors = deployment_errors(root)
    files, findings = scan(root, phrases)
    for message in errors:
        print(f"error: {message}")
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::error::{message}")
    for finding in findings:
        message = finding.format()
        print(f"error: {message}")
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::error file={finding.path},line={finding.line}::{message}")
    print(f"\nChecked {len(files)} published file(s): {len(findings)} AI reference(s).")
    sys.exit(1 if findings or errors else 0)


if __name__ == "__main__":
    main()
