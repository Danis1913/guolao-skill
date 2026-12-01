#!/usr/bin/env python3
"""Clean full-site Sitemap crawler for guolaoxing.com."""

import gzip
import html
import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

SITEMAP_INDEX_URL = "https://guolaoxing.com/sitemap_index.xml"
ARTICLES_PATH = Path("articles_clean.jsonl")
EXCLUDED_PATH = Path("excluded_log.jsonl")
STATE_PATH = Path("crawler_state.json")

REQUEST_TIMEOUT = 15
MAX_RETRIES = 3
CRAWL_DELAY = float(os.environ.get("CRAWL_DELAY", "0.6"))
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

MEMBER_ONLY_PATTERNS = [
    "此内容仅限",
    "本内容需",
    "该内容仅",
    "仅限会员",
    "仅对会员",
    "会员可见",
    "VIP可见",
    "登录后查看",
    "请先登录",
    "付费查看",
    "付费阅读",
    "购买后查看",
    "赞助后查看",
    "密码保护",
    "输入密码查看",
    "升级会员后查看",
]

NOISE_TOKENS = (
    "comments",
    "comment-list",
    "respond",
    "sidebar",
    "widget",
    "related-posts",
    "post-navigation",
    "nav-links",
    "breadcrumb",
    "social-share",
)

SKIP_EXTENSIONS = (".xml", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".pdf", ".zip")


def norm_url(url: str) -> str:
    u = str(url or "").strip().replace("http://", "https://")
    u = u.split("#", 1)[0].split("?", 1)[0]
    u = re.sub(r"/comment-page-\d+/?$", "", u)
    return u.rstrip("/")


def http_get(url: str, timeout: int = REQUEST_TIMEOUT) -> str:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip",
    }
    last_err: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            return raw.decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 410):
                raise
            last_err = exc
        except Exception as exc:
            last_err = exc
        if attempt < MAX_RETRIES:
            time.sleep(2 * attempt)
    raise RuntimeError(f"GET failed ({url}): {last_err}")


def natural_key(text: str) -> list[int | str]:
    return [int(tok) if tok.isdigit() else tok for tok in re.split(r"(\d+)", text)]


def discover_sitemap_urls() -> list[str]:
    idx_xml = http_get(SITEMAP_INDEX_URL)
    sub_maps = re.findall(r"<loc>\s*(https?://[^<\s]+\.xml)\s*</loc>", idx_xml)
    post_maps = [m for m in sub_maps if "post-sitemap" in m.lower()] or [
        m for m in sub_maps if "post" in m.lower()
    ]
    post_maps = sorted(set(post_maps), key=natural_key)

    seen: set[str] = set()
    urls: list[str] = []
    for sm in post_maps:
        try:
            xml = http_get(sm)
        except Exception as exc:
            print(f"[Sitemap WARN] {sm}: {exc}", flush=True)
            continue
        for raw in re.findall(r"<loc>\s*(https?://[^<\s]+)\s*</loc>", xml):
            nu = norm_url(raw)
            if (
                nu.startswith("https://guolaoxing.com/")
                and nu != "https://guolaoxing.com"
                and "/wp-content/" not in nu
                and not nu.lower().endswith(SKIP_EXTENSIONS)
                and nu not in seen
            ):
                seen.add(nu)
                urls.append(nu)
        print(f"[Sitemap] {sm.rsplit('/', 1)[-1]} -> cumulative {len(urls)} posts", flush=True)
    return urls


def load_urls_from_jsonl(path: Path) -> set[str]:
    found: set[str] = set()
    if not path.exists():
        return found
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            u = norm_url(rec.get("url", ""))
            if u:
                found.add(u)
    return found


class _FallbackExtractor(HTMLParser):
    SKIP_TAGS = {"script", "style", "noscript", "iframe", "nav", "aside", "footer", "header", "form"}

    def __init__(self) -> None:
        super().__init__()
        self.skip_depth = 0
        self.in_title = False
        self.in_h1 = False
        self.title_parts: list[str] = []
        self.h1_parts: list[str] = []
        self.body_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.SKIP_TAGS:
            self.skip_depth += 1
        elif tag == "title":
            self.in_title = True
        elif tag == "h1" and not self.h1_parts:
            self.in_h1 = True

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP_TAGS and self.skip_depth > 0:
            self.skip_depth -= 1
        elif tag == "title":
            self.in_title = False
        elif tag == "h1":
            self.in_h1 = False
        elif tag in ("p", "div", "br", "li", "h2", "h3", "h4") and self.skip_depth == 0:
            self.body_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)
        if self.in_h1:
            self.h1_parts.append(data)
        if self.skip_depth == 0:
            self.body_parts.append(data)


def clean_text(raw: str) -> str:
    text = html.unescape(raw or "")
    lines = [re.sub(r"[ \t\u3000]+", " ", ln).strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    return "\n".join(lines)


def parse_article(page_html: str) -> tuple[str, str, str]:
    date_str = ""
    m_date = re.search(
        r'(?:article:published_time|datePublished)["\']?\s*(?:content=|:)\s*["\'](\d{4}-\d{2}-\d{2})',
        page_html,
    )
    if m_date:
        date_str = m_date.group(1)

    if BeautifulSoup is not None:
        soup = BeautifulSoup(page_html, "html.parser")
        title = ""
        h1 = soup.find("h1")
        if h1:
            title = clean_text(h1.get_text(" ", strip=True))
        if not title:
            og = soup.find("meta", attrs={"property": "og:title"})
            if og and og.get("content"):
                title = clean_text(str(og["content"]))
        if not title and soup.title:
            title = clean_text(soup.title.get_text(" ", strip=True))
        title = re.sub(r"\s*[-–|｜_]\s*果老星.*$", "", title).strip()

        if not date_str:
            time_el = soup.find("time")
            if time_el:
                raw_d = str(time_el.get("datetime") or time_el.get_text(" ", strip=True))
                md = re.search(r"\d{4}-\d{2}-\d{2}", raw_d)
                if md:
                    date_str = md.group(0)

        container = None
        for sel in (
            "div.entry-content",
            "div.post-content",
            "div.article-content",
            "div.single-content",
            "div.wp-block-post-content",
            "div.post-body",
            "article",
            "main",
        ):
            found = soup.select_one(sel)
            if found and len(found.get_text(strip=True)) >= 40:
                container = found
                break
        if container is None:
            container = soup.body or soup

        for bad in container.find_all(["script", "style", "noscript", "iframe", "form", "nav", "aside", "footer"]):
            bad.decompose()
        for el in list(container.find_all(True)):
            if not getattr(el, "attrs", None):
                continue
            cls_id = " ".join(
                [str(el.get("id") or "")] + [str(c) for c in (el.get("class") or [])]
            ).lower()
            if any(tok in cls_id for tok in NOISE_TOKENS):
                el.decompose()

        content = clean_text(container.get_text("\n"))
        return title, date_str, content

    parser = _FallbackExtractor()
    parser.feed(page_html)
    title = clean_text("".join(parser.h1_parts) or "".join(parser.title_parts))
    title = re.sub(r"\s*[-–|｜_]\s*果老星.*$", "", title).strip()
    content = clean_text("".join(parser.body_parts))
    return title, date_str, content


def detect_exclusion_reason(content: str) -> str | None:
    for kw in MEMBER_ONLY_PATTERNS:
        if kw in content and len(content) < 900:
            return f"EXCLUDED_MEMBER_ONLY:{kw}"
    if len(content) < 80:
        return f"EXCLUDED_TOO_SHORT:{len(content)}"
    return None


def save_state(total_sitemap: int, total_collected: int, total_excluded: int, last_url: str) -> None:
    payload = {
        "mode": "sitemap",
        "total_sitemap_urls": total_sitemap,
        "total_collected": total_collected,
        "total_excluded": total_excluded,
        "last_url": last_url,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    STATE_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> None:
    limit_raw = os.environ.get("MAX_ARTICLES", "").strip()
    target_limit = int(limit_raw) if limit_raw.isdigit() and int(limit_raw) > 0 else 0

    collected_urls = load_urls_from_jsonl(ARTICLES_PATH)
    excluded_urls = load_urls_from_jsonl(EXCLUDED_PATH)
    done_urls = collected_urls | excluded_urls

    print(
        f"[Scraper start] mode=sitemap, target_limit={target_limit or 'ALL'}, "
        f"already_collected={len(collected_urls)}, already_excluded={len(excluded_urls)}",
        flush=True,
    )

    all_urls = discover_sitemap_urls()
    todo = [u for u in all_urls if u not in done_urls]
    print(
        f"[Sitemap Ready] total={len(all_urls)} | already_done={len(all_urls) - len(todo)} | remaining={len(todo)}",
        flush=True,
    )

    session_collected = 0
    session_excluded = 0
    total_collected = len(collected_urls)
    total_excluded = len(excluded_urls)

    for idx, url in enumerate(todo, start=1):
        if target_limit and session_collected >= target_limit:
            print(f"[Scraper] Reached session target_limit={target_limit}.", flush=True)
            break
        try:
            page_html = http_get(url)
            title, date_str, content = parse_article(page_html)
            reason = detect_exclusion_reason(content)
            if reason:
                rec = {
                    "url": url,
                    "title": title,
                    "reason": reason,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                with EXCLUDED_PATH.open("a", encoding="utf-8") as ef:
                    ef.write(json.dumps(rec, ensure_ascii=False) + "\n")
                session_excluded += 1
                total_excluded += 1
                print(
                    f"[Excluded {total_excluded} | {idx}/{len(todo)}] {reason} | {title[:30]} ({url})",
                    flush=True,
                )
            else:
                rec = {
                    "url": url,
                    "title": title,
                    "date": date_str,
                    "content": content,
                }
                with ARTICLES_PATH.open("a", encoding="utf-8") as af:
                    af.write(json.dumps(rec, ensure_ascii=False) + "\n")
                session_collected += 1
                total_collected += 1
                print(
                    f"[Collected {total_collected} (+{session_collected}) | {idx}/{len(todo)}] "
                    f"{title[:32]} ({len(content)} chars)",
                    flush=True,
                )
            if idx % 10 == 0 or idx == len(todo):
                save_state(len(all_urls), total_collected, total_excluded, url)
        except urllib.error.HTTPError as exc:
            rec = {
                "url": url,
                "reason": f"HTTP_{exc.code}",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            with EXCLUDED_PATH.open("a", encoding="utf-8") as ef:
                ef.write(json.dumps(rec, ensure_ascii=False) + "\n")
            session_excluded += 1
            total_excluded += 1
            print(f"[HTTP {exc.code} | {idx}/{len(todo)}] {url}", flush=True)
        except Exception as exc:
            print(f"[WARN | {idx}/{len(todo)}] {url}: {exc}", flush=True)

        if CRAWL_DELAY > 0:
            time.sleep(CRAWL_DELAY)

    save_state(len(all_urls), total_collected, total_excluded, todo[-1] if todo else "")
    print(
        f"[Crawler DONE] total_collected={total_collected}, total_excluded={total_excluded}",
        flush=True,
    )


if __name__ == "__main__":
    main()
