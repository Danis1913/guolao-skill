import json
import os
import random
import re
import time
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://guolaoxing.com/"
STATE_FILE = "crawler_state.json"
CLEAN_FILE = "articles_clean.jsonl"
SKIP_FILE = "excluded_log.jsonl"

DEFAULT_PILOT_LIMIT = 10
MEMBER_KEYWORDS = [
    "仅限有效年度会员阅读",
    "年度会员专属",
    "会员专属",
    "登录后阅读",
    "付费解锁",
]

session = requests.Session()
session.headers.update(
    {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
)


def get_target_limit() -> int:
    raw = os.environ.get("MAX_ARTICLES", "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_PILOT_LIMIT


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as handle:
            data = json.load(handle)
            return {
                "last_page": int(data.get("last_page", 1) or 1),
                "visited_urls": list(data.get("visited_urls", [])),
            }
    return {"last_page": 1, "visited_urls": []}


def save_state_atomic(state: dict) -> None:
    tmp_path = f"{STATE_FILE}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False, indent=2)
    os.replace(tmp_path, STATE_FILE)


def append_jsonl(path: str, payload: dict) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def fetch_html(url: str) -> str | None:
    for attempt in range(3):
        try:
            resp = session.get(url, timeout=15)
            if resp.status_code == 200:
                resp.encoding = resp.apparent_encoding or "utf-8"
                return resp.text
            if resp.status_code in (429, 503):
                time.sleep((attempt + 1) * 10 + random.uniform(2.0, 5.0))
            else:
                return None
        except Exception:
            time.sleep(5)
    return None


def parse_article(url: str, html: str) -> tuple[dict | None, str | None]:
    soup = BeautifulSoup(html, "html.parser")
    title_el = soup.find("h1") or soup.find("title")
    title = title_el.get_text(strip=True) if title_el else "Untitled"

    time_tag = soup.find("time")
    pub_date = time_tag.get_text(strip=True) if time_tag else ""
    if not pub_date:
        match = re.search(r"20\d{2}[-/年]\d{1,2}[-/月]\d{1,2}", soup.get_text())
        pub_date = match.group(0) if match else "UNKNOWN_DATE"

    node = soup.select_one(".entry-content, .post-content, article") or soup.body
    if node is None:
        return None, "EXCLUDED_NO_BODY"

    for bad in node.select("script, style, .comments, #comments"):
        bad.decompose()

    text = node.get_text("\n", strip=True)
    for kw in MEMBER_KEYWORDS:
        if kw in text:
            return None, f"EXCLUDED_MEMBER_ONLY:{kw}"

    if len(text) < 120:
        return None, "EXCLUDED_TOO_SHORT"

    images = []
    for img in node.find_all("img"):
        src = img.get("data-src") or img.get("data-original") or img.get("src")
        if src and not src.startswith("data:"):
            images.append(
                {
                    "src": urljoin(BASE_URL, src),
                    "alt": (img.get("alt") or "").strip(),
                }
            )

    record = {
        "url": url,
        "pub_date": pub_date,
        "title": title,
        "content": text,
        "images": images,
    }
    return record, None


def main() -> None:
    target_limit = get_target_limit()
    state = load_state()
    visited = set(state["visited_urls"])
    page = state["last_page"]
    collected = 0

    print(f"[Scraper start] target_limit={target_limit}, start_page={page}")

    while collected < target_limit:
        page_url = BASE_URL if page == 1 else f"{BASE_URL}page/{page}/"
        html = fetch_html(page_url)
        if not html:
            print(f"[Page {page}] Failed to fetch listing or reached end.")
            break

        soup = BeautifulSoup(html, "html.parser")
        links = list(
            dict.fromkeys(
                urljoin(BASE_URL, a["href"]).split("#")[0].split("?")[0]
                for a in soup.find_all("a", href=True)
                if re.search(r"guolaoxing\.com/archives/\d+", a["href"])
            )
        )
        if not links:
            print(f"[Page {page}] No article links found.")
            break

        for url in links:
            if collected >= target_limit:
                break
            if url in visited:
                continue

            time.sleep(random.uniform(3.0, 5.5))
            art_html = fetch_html(url)
            visited.add(url)

            if not art_html:
                append_jsonl(SKIP_FILE, {"url": url, "reason": "ACCESS_ERROR"})
                continue

            art, err = parse_article(url, art_html)
            if err:
                append_jsonl(SKIP_FILE, {"url": url, "reason": err})
            else:
                append_jsonl(CLEAN_FILE, art)
                collected += 1
                print(f"[Collected {collected}/{target_limit}] {art['pub_date']} | {art['title']}")

        state["visited_urls"] = list(visited)
        save_state_atomic(state)
        page += 1
        state["last_page"] = page
        save_state_atomic(state)

    print(f"[Scraper done] collected={collected}, last_page={state['last_page']}")


if __name__ == "__main__":
    main()
    
