from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from article_shards import get_active_shard, iter_all_lines, list_shards
import hashlib
import json
import os
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
import requests
from bs4 import BeautifulSoup

BASE_URL = os.getenv("TARGET_BASE_URL", "https://guolaoxing.com").rstrip("/")
MAX_CRAWL_PER_RUN = int(os.getenv("MAX_CRAWL_PER_RUN", "800"))
TIME_BUDGET_SEC = int(os.getenv("CRAWL_TIME_BUDGET_SEC", "420"))
CRAWL_WORKERS = min(int(os.getenv("CRAWL_WORKERS", "3")), 4)
STATE_FILE = Path("crawler_state.json")
ARTICLES_JSONL = Path("articles_clean.jsonl")
EXCLUDED_JSONL = Path("excluded_log.jsonl")
MASTER_JSONL = Path("master_log.jsonl")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

EXCLUDE_EXT_OR_PATH = (
    "/tag/",
    "/tags/",
    "/author/",
    "/search",
    "/login",
    "/register",
    "/wp-admin",
    "/wp-json",
    "/feed",
    "/comment",
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".pdf",
    ".zip",
    ".css",
    ".js",
    ".xml",
)


def canon_host(host: str) -> str:
    h = host.lower().strip()
    return h[4:] if h.startswith("www.") else h


def normalize_url(raw_url: str, current_url: str) -> Optional[str]:
    joined = urljoin(current_url, raw_url.strip())
    parsed = urlparse(joined)
    if parsed.scheme not in ("http", "https"):
        return None
    base_parsed = urlparse(BASE_URL)
    if canon_host(parsed.netloc) != canon_host(base_parsed.netloc):
        return None
    clean_path = parsed.path.rstrip("/") or "/"
    kept_qs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() in ("p", "page_id", "paged")
    ]
    query = urlencode(kept_qs)
    return urlunparse(("https", canon_host(base_parsed.netloc), clean_path, "", query, ""))


def is_article_url(url: str) -> bool:
    return bool(re.search(r"(/archives/\d+|[?&](p|page_id)=\d+)", url))


def is_allowed_url(url: str) -> bool:
    lower = url.lower()
    return not any(k in lower for k in EXCLUDE_EXT_OR_PATH)


def atomic_write_json(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def append_jsonl(path: Path, record: dict) -> None:
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(line)
        f.flush()


def bootstrap_existing_corpus() -> Tuple[Set[str], Set[str], Set[str]]:
    """从现有分片与 excluded_log.jsonl 重建全量去重指纹。"""
    collected_urls: Set[str] = set()
    content_hashes: Set[str] = set()
    excluded_urls: Set[str] = set()
    if bool(list_shards()):
        with nullcontext(iter_all_lines()) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                u = normalize_url(obj.get("url", ""), BASE_URL)
                if u:
                    collected_urls.add(u)
                c = obj.get("content", "")
                if c:
                    content_hashes.add(hashlib.sha256(c.encode("utf-8")).hexdigest())
    if EXCLUDED_JSONL.exists():
        with open(EXCLUDED_JSONL, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                u = normalize_url(obj.get("url", ""), BASE_URL)
                if u:
                    excluded_urls.add(u)
    return collected_urls, content_hashes, excluded_urls


def load_state() -> dict:
    data = {}
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("pending_urls", [BASE_URL + "/"])
    data.setdefault("fail_counts", {})
    data.setdefault("sitemap_total", 0)
    data.setdefault("total_collected", 0)
    data.setdefault("total_excluded", 0)
    data.setdefault("total_distilled", 0)
    data.setdefault("last_crawl_utc", "")
    return data


def fetch_text(session: requests.Session, url: str) -> Optional[str]:
    try:
        resp = session.get(url, headers=HEADERS, timeout=10)
        if resp.status_code != 200:
            return None
        resp.encoding = resp.apparent_encoding or "utf-8"
        return resp.text
    except requests.RequestException:
        return None


def discover_sitemap_urls(session: requests.Session) -> List[str]:
    discovered: List[str] = []
    visited_maps: Set[str] = set()
    map_queue = [BASE_URL + "/sitemap.xml", BASE_URL + "/sitemap_index.xml"]
    while map_queue and len(visited_maps) < 200:
        sm_url = map_queue.pop(0)
        if sm_url in visited_maps:
            continue
        visited_maps.add(sm_url)
        xml = fetch_text(session, sm_url)
        if not xml:
            continue
        for loc in re.findall(r"<loc>(.*?)</loc>", xml, flags=re.IGNORECASE):
            loc = loc.strip()
            if loc.endswith(".xml") and canon_host(urlparse(loc).netloc) == canon_host(urlparse(BASE_URL).netloc):
                if loc not in visited_maps:
                    map_queue.append(loc)
                continue
            norm = normalize_url(loc, BASE_URL)
            if norm and is_allowed_url(norm) and norm != BASE_URL + "/":
                discovered.append(norm)
    return list(dict.fromkeys(discovered))


def parse_page(html: str, url: str) -> Tuple[Optional[dict], List[str]]:
    soup = BeautifulSoup(html, "lxml")
    links: List[str] = []
    for a in soup.find_all("a", href=True):
        norm = normalize_url(a["href"], url)
        if norm and norm != url and is_allowed_url(norm):
            links.append(norm)
    if not is_article_url(url) and ("/category/" in url or "/page/" in url or url == BASE_URL + "/"):
        return None, links
    pub_date = ""
    meta_time = soup.find("meta", attrs={"property": "article:published_time"}) or soup.find("time")
    if meta_time:
        pub_date = (meta_time.get("content") or meta_time.get("datetime") or meta_time.get_text(strip=True))[:32]
    for tag in soup(["script", "style", "nav", "header", "footer", "aside", "iframe", "form", "noscript"]):
        tag.decompose()
    for sel in [".sidebar", ".widget", ".comments", ".comment-list", ".share", ".related", ".nav-links", ".breadcrumb"]:
        for el in soup.select(sel):
            el.decompose()
    title_el = soup.find("h1") or soup.find("title")
    title = re.sub(r"\s+", " ", title_el.get_text(strip=True)) if title_el else ""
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
        return None, links
    images = [
        urljoin(url, img["src"].strip())
        for img in container.find_all("img", src=True)
        if not img["src"].startswith("data:")
    ]
    raw_text = container.get_text("\n", strip=True)
    clean_lines = [
        re.sub(r"[ \t]+", " ", ln).strip()
        for ln in raw_text.splitlines()
        if len(ln.strip()) > 1
        and not any(noise in ln for noise in ("版权声明", "上一篇：", "下一篇：", "相关文章", "微信扫一扫"))
    ]
    content = "\n".join(clean_lines)
    if len(content) < 180:
        return None, links
    return {
        "url": url,
        "pub_date": pub_date,
        "title": title or url,
        "content": content,
        "images": images[:10],
    }, links


def push_queue(pending: List[str], seen: Set[str], url: str) -> None:
    if url in seen:
        return
    seen.add(url)
    if is_article_url(url):
        pending.insert(0, url)
    else:
        pending.append(url)


def _fetch_and_parse_worker(url: str) -> Tuple[str, Optional[str], Optional[dict], List[str]]:
    with requests.Session() as s:
        html = fetch_text(s, url)
    if not html:
        return url, None, None, []
    article, links = parse_page(html, url)
    return url, html, article, links


def main() -> None:
    start_ts = time.time()
    state = load_state()
    collected_urls, content_hashes, excluded_urls = bootstrap_existing_corpus()
    fail_counts: Dict[str, int] = state.get("fail_counts", {})
    pending: List[str] = []
    seen_queue: Set[str] = set()
    for u in state.get("pending_urls", []):
        norm = normalize_url(u, BASE_URL)
        if norm and norm not in collected_urls and norm not in excluded_urls:
            push_queue(pending, seen_queue, norm)

    session = requests.Session()
    if len(pending) < 20:
        sm_urls = discover_sitemap_urls(session)
        if sm_urls:
            state["sitemap_total"] = max(state.get("sitemap_total", 0), len(sm_urls))
            for u in sm_urls:
                if u not in collected_urls and u not in excluded_urls:
                    push_queue(pending, seen_queue, u)

    inspected = 0
    added = 0
    last_saved_added = 0

    def _pop_best_url(q: List[str]) -> str:
        for i, _u in enumerate(q):
            if isinstance(_u, str) and "/category/" not in _u and "/page/" not in _u:
                del q[i]
                return _u
        return q.pop(0)

    batch_limit = CRAWL_WORKERS * 2
    with ThreadPoolExecutor(max_workers=CRAWL_WORKERS) as pool:
        while pending and inspected < MAX_CRAWL_PER_RUN:
            if time.time() - start_ts > TIME_BUDGET_SEC:
                print("[Crawler] 达到时间预算上限，安全保存退出。")
                break

            batch_urls: List[str] = []
            while pending and len(batch_urls) < batch_limit and (inspected + len(batch_urls)) < MAX_CRAWL_PER_RUN:
                u = _pop_best_url(pending)
                seen_queue.discard(u)
                if u in collected_urls or u in excluded_urls:
                    continue
                batch_urls.append(u)

            if not batch_urls:
                continue

            futures = {pool.submit(_fetch_and_parse_worker, u): u for u in batch_urls}
            for fut in as_completed(futures):
                url, html, article, links = fut.result()
                inspected += 1
                if not html:
                    cnt = fail_counts.get(url, 0) + 1
                    fail_counts[url] = cnt
                    if cnt >= 3:
                        excluded_urls.add(url)
                        append_jsonl(
                            EXCLUDED_JSONL,
                            {"url": url, "reason": "http_fail_3x", "ts": datetime.now(timezone.utc).isoformat()},
                        )
                    else:
                        pending.append(url)
                        seen_queue.add(url)
                    continue

                for lk in links:
                    if lk not in collected_urls and lk not in excluded_urls:
                        push_queue(pending, seen_queue, lk)

                if article:
                    c_hash = hashlib.sha256(article["content"].encode("utf-8")).hexdigest()
                    if c_hash in content_hashes:
                        excluded_urls.add(url)
                        append_jsonl(
                            EXCLUDED_JSONL,
                            {"url": url, "reason": "duplicate_content", "ts": datetime.now(timezone.utc).isoformat()},
                        )
                    else:
                        append_jsonl(get_active_shard(), article)
                        collected_urls.add(url)
                        content_hashes.add(c_hash)
                        added += 1
                        print(f"[Crawler] +{added} | {article['title']} ({len(article['content'])}字)")
                else:
                    if is_article_url(url):
                        excluded_urls.add(url)
                        append_jsonl(
                            EXCLUDED_JSONL,
                            {"url": url, "reason": "short_or_empty", "ts": datetime.now(timezone.utc).isoformat()},
                        )

            if added > last_saved_added and (added - last_saved_added) >= 5:
                last_saved_added = added
                state.update(
                    {
                        "pending_urls": pending[:5000],
                        "fail_counts": fail_counts,
                        "total_collected": len(collected_urls),
                        "total_excluded": len(excluded_urls),
                        "last_crawl_utc": datetime.now(timezone.utc).isoformat(),
                    }
                )
                atomic_write_json(STATE_FILE, state)

            time.sleep(random.uniform(0.1, 0.2))

    now_iso = datetime.now(timezone.utc).isoformat()
    state.update(
        {
            "pending_urls": pending[:5000],
            "fail_counts": fail_counts,
            "total_collected": len(collected_urls),
            "total_excluded": len(excluded_urls),
            "last_crawl_utc": now_iso,
        }
    )
    atomic_write_json(STATE_FILE, state)
    append_jsonl(
        MASTER_JSONL,
        {
            "ts": now_iso,
            "stage": "crawl",
            "inspected": inspected,
            "added": added,
            "total_collected": len(collected_urls),
            "queue_remaining": len(pending),
        },
    )
    print(f"[Crawler] 本轮结束 (workers={CRAWL_WORKERS}): 巡检 {inspected} 页, 新增 {added} 篇 (累计 {len(collected_urls)} 篇), 队列剩余 {len(pending)}。")


if __name__ == "__main__":
    main()
