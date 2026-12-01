import json, os, random, re, time
from urllib.parse import urljoin
import requests
from bs4 import BeautifulSoup

BASE_URL = "https://guolaoxing.com/"
STATE_FILE = "crawler_state.json"
CLEAN_FILE = "articles_clean.jsonl"
SKIP_FILE = "excluded_log.jsonl"
PILOT_LIMIT = 10  # 试跑上限：先抓 10 篇验证；全量跑时改为 9999

MEMBER_KEYWORDS = ["仅限有效年度会员阅读", "年度会员专属", "会员专属", "登录后阅读", "付费解锁"]
session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/128.0.0.0 Safari/537.36",
    "Accept-Language": "zh-CN,zh;q=0.9",
})

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"last_page": 1, "visited_urls": []}

def save_state_atomic(state):
    """原子写入，彻底防止断电或中断损坏断点文件"""
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)

def append_jsonl(path, obj):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")

def fetch_html(url):
    for i in range(3):
        try:
            r = session.get(url, timeout=15)
            if r.status_code == 200:
                r.encoding = r.apparent_encoding or "utf-8"
                return r.text
            if r.status_code in (429, 503):
                time.sleep((i + 1) * 10 + random.uniform(2, 5))
            else:
                return None
        except Exception:
            time.sleep(5)
    return None

def parse_article(url, html):
    soup = BeautifulSoup(html, "html.parser")
    title = (soup.find("h1") or soup.find("title")).get_text(strip=True)
    time_tag = soup.find("time")
    pub_date = time_tag.get_text(strip=True) if time_tag else ""
    if not pub_date:
        m = re.search(r"20\d{2}[-/年]\d{1,2}[-/月]\d{1,2}", soup.get_text())
        pub_date = m.group(0) if m else "未知日期"

    node = soup.select_one(".entry-content, .post-content, article") or soup.body
    # 剥离评论区与脚本，防止提示词注入与 Token 浪费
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
        # 兼容懒加载属性
        src = img.get("data-src") or img.get("data-original") or img.get("src")
        if src and not src.startswith("data:"):
            images.append({"src": urljoin(BASE_URL, src), "alt": img.get("alt", "").strip()})

    return {"url": url, "pub_date": pub_date, "title": title, "content": text, "images": images}, None

def main():
    state = load_state()
    visited = set(state["visited_urls"])
    page, collected = state["last_page"], 0

    while collected < PILOT_LIMIT:
        page_url = BASE_URL if page == 1 else f"{BASE_URL}page/{page}/"
        html = fetch_html(page_url)
        if not html:
            break
        soup = BeautifulSoup(html, "html.parser")
        links = list(dict.fromkeys(
            urljoin(BASE_URL, a["href"]).split("#")[0].split("?")[0]
            for a in soup.find_all("a", href=True)
            if re.search(r"guolaoxing\.com/archives/\d+", a["href"])
        ))
        if not links:
            break

        for url in links:
            if collected >= PILOT_LIMIT:
                break
            if url in visited:
                continue
            time.sleep(random.uniform(3.0, 5.5))
            art_html = fetch_html(url)
            visited.add(url)
            if not art_html:
                append_jsonl(SKIP_FILE, {"url": url, "reason": "ACCESS_ERROR"})
            else:
                art, err = parse_article(url, art_html)
                if err:
                    append_jsonl(SKIP_FILE, {"url": url, "reason": err})
                else:
                    append_jsonl(CLEAN_FILE, art)
                    collected += 1
                    print(f"[收录 {collected}/{PILOT_LIMIT}] {art['pub_date']} | {art['title']}")
            state["visited_urls"] = list(visited)
            save_state_atomic(state)

        page += 1
        state["last_page"] = page
        save_state_atomic(state)

if __name__ == "__main__":
    main()
