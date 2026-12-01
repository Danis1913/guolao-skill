import json
import os
import random
import re
import time
from html.parser import HTMLParser
from urllib import error, request
from urllib.parse import urljoin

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

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


class ArticleHTMLParser(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.links: list[str] = []
        self.h1_parts: list[str] = []
        self.title_parts: list[str] = []
        self.time_parts: list[str] = []
        self.content_chunks: list[str] = []
        self.fallback_chunks: list[str] = []
        self.images: list[dict[str, str]] = []

        self._raw_ignore_depth = 0
        self._div_ignore_depth = 0
        self._article_depth = 0
        self._div_content_depth = 0
        self._in_h1 = False
        self._in_title = False
        self._in_time = False

    @property
    def _is_ignored(self) -> bool:
        return self._raw_ignore_depth > 0 or self._div_ignore_depth > 0

    @property
    def _is_in_content(self) -> bool:
        return self._article_depth > 0 or self._div_content_depth > 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        tag_lower = tag.lower()
        classes = set(attr_map.get("class", "").split())
        elem_id = attr_map.get("id", "").lower()

        if tag_lower in {"script", "style", "noscript", "svg", "iframe"}:
            self._raw_ignore_depth += 1
            return

        if tag_lower == "div":
            if self._div_ignore_depth > 0 or "comments" in classes or elem_id == "comments":
                self._div_ignore_depth += 1
                return
            if self._div_content_depth > 0 or "entry-content" in classes or "post-content" in classes:
                self._div_content_depth += 1
        elif tag_lower == "article":
            self._article_depth += 1
        elif tag_lower == "h1":
            self._in_h1 = True
        elif tag_lower == "title":
            self._in_title = True
        elif tag_lower == "time":
            self._in_time = True
            dt = attr_map.get("datetime", "").strip()
            if dt:
                self.time_parts.append(dt)
        elif tag_lower == "a":
            href = attr_map.get("href", "").strip()
            if href:
                self.links.append(urljoin(self.base_url, href))
        elif tag_lower == "img" and not self._is_ignored:
            src = (
                attr_map.get("data-src")
                or attr_map.get("data-original")
                or attr_map.get("src")
                or ""
            ).strip()
            if src and not src.startswith("data:"):
                self.images.append(
                    {
                        "src": urljoin(self.base_url, src),
                        "alt": attr_map.get("alt", "").strip(),
                    }
                )

        if tag_lower in {"p", "br", "div", "li", "h1", "h2", "h3", "h4", "blockquote"} and not self._is_ignored:
            if self._is_in_content:
                self.content_chunks.append("\n")
            self.fallback_chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower in {"script", "style", "noscript", "svg", "iframe"} and self._raw_ignore_depth > 0:
            self._raw_ignore_depth -= 1
            return
        if tag_lower == "div":
            if self._div_ignore_depth > 0:
                self._div_ignore_depth -= 1
                return
            if self._div_content_depth > 0:
                self._div_content_depth -= 1
        elif tag_lower == "article" and self._article_depth > 0:
            self._article_depth -= 1
        elif tag_lower == "h1":
            self._in_h1 = False
        elif tag_lower == "title":
            self._in_title = False
        elif tag_lower == "time":
            self._in_time = False

    def handle_data(self, data: str) -> None:
        if self._is_ignored:
            return
        text = data.strip()
        if not text:
            return
        if self._in_h1:
            self.h1_parts.append(text)
        if self._in_title:
            self.title_parts.append(text)
        if self._in_time:
            self.time_parts.append(text)
        if self._is_in_content:
            self.content_chunks.append(text + " ")
        self.fallback_chunks.append(text + " ")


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
        req = request.Request(url, headers=HEADERS, method="GET")
        try:
            with request.urlopen(req, timeout=15) as resp:
                if resp.status == 200:
                    content_type = resp.headers.get("Content-Type", "")
                    match = re.search(r"charset=([A-Za-z0-9_-]+)", content_type, re.IGNORECASE)
                    encoding = match.group(1) if match else "utf-8"
                    return resp.read().decode(encoding, errors="replace")
                return None
        except error.HTTPError as exc:
            if exc.code in (429, 503):
                time.sleep((attempt + 1) * 10 + random.uniform(2.0, 5.0))
            else:
                return None
        except Exception:
            time.sleep(5)
    return None


def normalize_lines(chunks: list[str]) -> str:
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in "".join(chunks).splitlines()]
    return "\n".join(line for line in lines if line)


def parse_article(url: str, html: str) -> tuple[dict | None, str | None]:
    parser = ArticleHTMLParser(url)
    parser.feed(html)

    title = "".join(parser.h1_parts).strip() or "".join(parser.title_parts).strip() or "Untitled"
    pub_date = " ".join(parser.time_parts).strip()
    if not pub_date:
        match = re.search(r"20\d{2}[-/年]\d{1,2}[-/月]\d{1,2}", html)
        pub_date = match.group(0) if match else "UNKNOWN_DATE"

    text = normalize_lines(parser.content_chunks)
    if len(text) < 120:
        text = normalize_lines(parser.fallback_chunks)

    for kw in MEMBER_KEYWORDS:
        if kw in text or kw in html:
            return None, f"EXCLUDED_MEMBER_ONLY:{kw}"

    if len(text) < 120:
        return None, "EXCLUDED_TOO_SHORT"

    record = {
        "url": url,
        "pub_date": pub_date,
        "title": title,
        "content": text,
        "images": parser.images,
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

        parser = ArticleHTMLParser(page_url)
        parser.feed(html)
        links = list(
            dict.fromkeys(
                link.split("#")[0].split("?")[0]
                for link in parser.links
                if re.search(r"guolaoxing\.com/archives/\d+", link)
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
