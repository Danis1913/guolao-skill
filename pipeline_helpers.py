import re

DOMAIN_MARKERS = (
    "星", "盘", "宫", "限", "运", "周期", "趋势", "K线", "支撑", "阻力",
    "果老", "七政", "纳音", "神煞", "交点", "日月食", "案例", "格局"
)


def should_skip_article(article: dict) -> tuple[bool, str]:
    """前置过滤明显不适合抽规则的页面，省下模型调用与额度。"""
    url = (article.get("url") or "").lower()
    title = (article.get("title") or "").strip()
    text = (article.get("content") or article.get("text") or "").strip()

    if "comment-page-" in url or "/feed" in url:
        return True, "comment_or_feed_page"
    if len(text) < 120:
        return True, "content_too_short"
    if len(text) < 400 and not any(k in (title + text) for k in DOMAIN_MARKERS):
        return True, "short_non_domain_note"
    return False, ""


def prepare_clipped_text(text: str, max_chars: int = 12000) -> str:
    """保留开头定义与结尾总结/应期/失效边界，避免只留前半段导致尾部规则丢失。"""
    cleaned = re.sub(r"\n{3,}", "\n\n", (text or "")).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    head_len = int(max_chars * 0.65)
    tail_len = max_chars - head_len - 80
    return (
        cleaned[:head_len]
        + "\n\n...[中间长文已折叠，保留首尾核心段落]...\n\n"
        + cleaned[-tail_len:]
    )
