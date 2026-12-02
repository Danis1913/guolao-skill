import hashlib
import json
import os
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set
from urllib.parse import urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup

BASE_URL = os.getenv("TARGET_BASE_URL", "https://www.guolaoxing.com").rstrip("/")
MAX_CRAWL_PER_RUN = int(os.getenv("MAX_CRAWL_PER_RUN", "45"))
TIME_BUDGET_SEC = int(os.getenv("CRAWL_TIME_BUDGET_SEC", "600"))

STATE_FILE = Path("crawler_state.json")
ARTICLES_DIR = Path("data/articles")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

EXCLUDE_PATH_KEYWORDS = (
    "/tag/", "/tags/", "/author/", "/search", "/login", "/register",
    "/wp-admin", "/wp-json", "/feed", "/comment", "/page/",
    ".jpg", ".png", ".gif", ".pdf", ".zip", ".css", ".js", ".xml"
)


def atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
    else:
        data = {}

    if not isinstance(data, dict):
        data = {}

    # 兼容迁移旧版 crawler_state.json 字段格式
    raw_crawled = data.get("crawled_urls")
    if isinstance(raw_crawled, list):
        data["crawled_urls"] = {u: "LEGACY_MIGRATED" for u in raw_crawled if isinstance(u, str)}
    elif not isinstance(raw_crawled, dict):
        data["crawled_urls"] = {}

    if not isinstance(data.get("pending_urls"), list):
        data["pending_urls"] = [BASE_URL + "/"]
    if not isinstance(data.get("content_hashes"), list):
        data["content_hashes"] = []
    if not isinstance(data.get("distilled_hashes"), list):
        data["distilled_hashes"] = []
    if not isinstance(data.get("fail_counts"), dict):
        data["fail_counts"] = {}
    if not isinstance(data.get("quarantine_urls"), list):
        data["quarantine_urls"] = []

    data.setdefault("total_rules", 0)
    data.setdefault("rules_since_compile", 0)
    data.setdefault("last_run_utc", "")
    return data


def normalize_url(raw_url: str, current_url: str) -> Optional[str]:
    joined = urljoin(current_url, raw_url.strip())
    parsed = urlparse(joined)
    if parsed.scheme not in ("http", "https"):
        return None
    base_domain = urlparse(BASE_URL).netloc
    if parsed.netloc != base_domain:
        return None
    clean_path = parsed.path.rstrip("/") or "/"
    normalized = urlunparse(("https", base_domain, clean_path, "", "", ""))
    return normalized


def is_candidate_link(url: str) -> bool:
    lower = url.lower()
    if any(k in lower for k in EXCLUDE_PATH_KEYWORDS):
        return False
    return True


def fetch_html(session: requests.Session, url: str) -> Optional[str]:
    try:
        resp = session.get(url, headers=HEADERS, timeout=20)
        if resp.status_code != 200:
            return None
        resp.encoding = resp.apparent_encoding or "utf-8"
        return resp.text
    except requests.RequestException:
        return None


def discover_from_sitemap(session: requests.Session) -> List[str]:
    found: List[str] = []
    for sitemap_path in ("/sitemap.xml", "/sitemap_index.xml", "/post-sitemap.xml"):
        xml_text = fetch_html(session, BASE_URL + sitemap_path)
        if not xml_text:
            continue
        locs = re.findall(r"<loc>(.*?)</loc>", xml_text, flags=re.IGNORECASE)
        for loc in locs:
            norm = normalize_url(loc, BASE_URL)
            if norm and is_candidate_link(norm) and norm != BASE_URL + "/":
                found.append(norm)
    return list(dict.fromkeys(found))


def extract_clean_article(html: str, url: str) -> tuple[Optional[dict], List[str]]:
    soup = BeautifulSoup(html, "lxml")

    discovered_links: List[str] = []
    for a in soup.find_all("a", href=True):
        norm = normalize_url(a["href"], url)
        if norm and norm != url:
            if "/page/" in norm or "/category/" in norm or is_candidate_link(norm):
                discovered_links.append(norm)

    for tag in soup(["script", "style", "nav", "header", "footer", "aside", "iframe", "form", "noscript"]):
        tag.decompose()
    for noisy_sel in [".sidebar", ".widget", ".comments", ".comment-list", ".share", ".related", ".nav-links", ".breadcrumb"]:
        for el in soup.select(noisy_sel):
            el.decompose()

    title_tag = soup.find("h1") or soup.find("title")
    title = re.sub(r"\s+", " ", title_tag.get_text(strip=True)) if title_tag else ""
    title = re.sub(r"[-_|｜].*果老星宗.*$", "", title).strip()

    container = (
        soup.select_one("article")
        or soup.select_one(".entry-content")
        or soup.select_one(".post-content")
        or soup.select_one(".article-content")
        or soup.select_one("main")
        or soup.body
    )
    if not container:
        return None, discovered_links

    raw_text = container.get_text("\n", strip=True)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw_text.splitlines()]
    filtered_lines = [
        ln for ln in lines
        if len(ln) > 1 and not any(noise in ln for noise in ("版权声明", "上一篇：", "下一篇：", "相关文章", "微信扫一扫"))
    ]
    clean_text = "\n".join(filtered_lines)

    if url == BASE_URL + "/" or "/category/" in url or "/page/" in url:
        return None, discovered_links
    if len(clean_text) < 220:
        return None, discovered_links

    url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    content_hash = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()

    article_payload = {
        "url_hash": url_hash,
        "url": url,
        "title": title or f"未命名占星文献_{url_hash}",
        "content_hash": content_hash,
        "char_count": len(clean_text),
        "crawled_at": datetime.now(timezone.utc).isoformat(),
        "clean_text": clean_text,
    }
    return article_payload, discovered_links


def main() -> None:
    start_ts = time.time()
    ARTICLES_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()

    crawled_urls: Dict[str, str] = state["crawled_urls"]
    content_hashes: Set[str] = set(state["content_hashes"])
    quarantine: Set[str] = set(state["quarantine_urls"])
    fail_counts: Dict[str, int] = state["fail_counts"]

    seen_queue: Set[str] = set(state["pending_urls"])
    pending: List[str] = list(state["pending_urls"])

    session = requests.Session()

    if len(pending) < 10:
        sitemap_urls = discover_from_sitemap(session)
        for u in sitemap_urls:
            if u not in crawled_urls and u not in quarantine and u not in seen_queue:
                pending.append(u)
                seen_queue.add(u)

    crawled_this_run = 0
    saved_articles_this_run = 0

    while pending and crawled_this_run < MAX_CRAWL_PER_RUN:
        if time.time() - start_ts > TIME_BUDGET_SEC:
            print("[Crawler] 达到单轮时间预算上限，安全保存退出。")
            break

        url = pending.pop(0)
        seen_queue.discard(url)

        if url in crawled_urls or url in quarantine:
            continue

        html = fetch_html(session, url)
        crawled_this_run += 1

        if not html:
            cnt = fail_counts.get(url, 0) + 1
            fail_counts[url] = cnt
            if cnt >= 3:
                quarantine.add(url)
                print(f"[Crawler] 隔离死链 (失败3次): {url}")
            else:
                pending.append(url)
                seen_queue.add(url)
            continue

        article, links = extract_clean_article(html, url)

        for lk in links:
            if lk not in crawled_urls and lk not in quarantine and lk not in seen_queue:
                pending.append(lk)
                seen_queue.add(lk)

        if article:
            if article["content_hash"] in content_hashes:
                crawled_urls[url] = "DUPLICATE_SKIPPED"
            else:
                out_file = ARTICLES_DIR / f"{article['url_hash']}.json"
                atomic_write_json(out_file, article)
                crawled_urls[url] = article["url_hash"]
                content_hashes.add(article["content_hash"])
                saved_articles_this_run += 1
                print(f"[Crawler] 入库 ({saved_articles_this_run}): {article['title']} ({article['char_count']}字)")
        else:
            crawled_urls[url] = "NAV_OR_SHORT_SKIPPED"

        if crawled_this_run % 10 == 0:
            state["pending_urls"] = pending
            state["crawled_urls"] = crawled_urls
            state["content_hashes"] = list(content_hashes)
            state["fail_counts"] = fail_counts
            state["quarantine_urls"] = list(quarantine)
            state["last_run_utc"] = datetime.now(timezone.utc).isoformat()
            atomic_write_json(STATE_FILE, state)

        time.sleep(random.uniform(0.8, 1.8))

    state["pending_urls"] = pending
    state["crawled_urls"] = crawled_urls
    state["content_hashes"] = list(content_hashes)
    state["fail_counts"] = fail_counts
    state["quarantine_urls"] = list(quarantine)
    state["last_run_utc"] = datetime.now(timezone.utc).isoformat()
    atomic_write_json(STATE_FILE, state)
    print(f"[Crawler] 完成本轮: 巡检 {crawled_this_run} 页, 新增有效文章 {saved_articles_this_run} 篇, 待抓队列剩余 {len(pending)}。")


if __name__ == "__main__":
    main()
