from pipeline_helpers import should_skip_article, prepare_clipped_text
#!/usr/bin/env python3
"""Dual-track 5-tuple distiller for guolaoxing.com articles."""

import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

INPUT_PATH = Path("articles_clean.jsonl")
LOG_PATH = Path("master_log.jsonl")
SKILL_PATH = Path("SKILL.md")
RULES_DIR = Path("rules")
TRACK_A_PATH = RULES_DIR / "track_a_macro_market.md"
TRACK_B_PATH = RULES_DIR / "track_b_personal.md"
CASES_PATH = Path("cases_index.jsonl")

BATCH_SIZE = int(os.environ.get("BATCH_SIZE", "5") or "5")
COMPILE_EVERY = int(os.environ.get("COMPILE_EVERY", "10") or "10")
DEFAULT_MODEL = "gemini-3.5-flash-lite"
MAX_ARTICLES_ENV = "MAX_ARTICLES"
MAX_ARTICLE_CHARS = int(os.environ.get("MAX_ARTICLE_CHARS", "45000") or "45000")

SYSTEM_INSTRUCTION = """你是一位精通七政四余（果老星宗）、世俗占星与金融周期择时的资深知识蒸馏专家。
请完整精读输入的每篇文章全文，过滤寒暄与空泛铺垫，将所有可复用的占星/命理推断法则、看盘技巧与实战案例提炼为严格的结构化 JSON。

必须遵守以下规则：
1. 全部使用简体中文输出，保留原著核心星曜、宫位、度数、四余（罗计孛气）、神煞、化曜与限运术语。
2. 严格双轨分类（track）：
   - "Track A"：宏观局势、政经事件、天象气候、股市大盘、指数期货、板块轮动与金融择时。
   - "Track B"：个人本命格局、宫主星飞化、四余克应、大限/小限/流年/流月推运、名人星盘深度解盘与个人事项应期。
3. 遇到名人星盘或详细解盘长文时，严禁只做一句话概括或走马观花：必须把其中可复用的【看盘技巧与断法】拆解为独立五元组规则（如：如何定体用/格局、如何看宫主飞化与四余克应、如何结合大限流年与具体应期触发点、出现何种条件时应验或失效），并把有代表性的完整盘例记入 case_studies；若仅为简短模板或纯机械罗列，则精炼提炼核心要点，不强行编造。
4. 每条法则必须拆解为完整的【五元组】，缺一不可：
   - track: "Track A" 或 "Track B"
   - domain: 从 ["宏观局势与政经", "金融市场与交易择时", "个人本命与格局", "个人行限与流年应期"] 中选其一
   - trigger: 具体触发星象（星曜、宫位、度数、相位、四余、流年或大限引动）
   - preconditions: 生效前提条件（庙旺落陷、昼夜生、生克制化、原局与流年配合等；若无特殊限定写"通用/无特殊前置限制"）
   - judgment: 核心断语（具体吉凶、走势方向、事件性质与看盘技法要点）
   - timing_and_invalidation: 应期时间窗与失效/证伪边界（何时应验、出现何种反向星象或条件时失效）
5. 若文中包含具体的历史天象复盘或个人命盘实战案例，提取至 case_studies（无案例则返回空数组 []）。

严格返回如下 JSON 格式（不要输出任何额外解释）：
{
  "articles": [
    {
      "url": "原文章url",
      "title": "原文章标题",
      "structured_rules": [
        {
          "track": "Track A 或 Track B",
          "domain": "所属领域",
          "trigger": "触发星象",
          "preconditions": "生效前提",
          "judgment": "核心断语",
          "timing_and_invalidation": "应期与失效边界"
        }
      ],
      "case_studies": [
        {
          "track": "Track A 或 Track B",
          "title": "案例简题",
          "chart_factors": "盘面与天象要素",
          "outcome": "实际应验结果",
          "key_rule": "印证的核心法则"
        }
      ]
    }
  ]
}"""


def norm_url(url: str) -> str:
    u = str(url or "").strip().replace("http://", "https://")
    u = u.split("#", 1)[0].split("?", 1)[0]
    u = re.sub(r"/comment-page-\d+/?$", "", u)
    return u.rstrip("/")


def load_processed_urls(log_path: Path) -> set[str]:
    processed: set[str] = set()
    if not log_path.exists():
        return processed
    with log_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("status") == "error":
                continue
            if rec.get("url"):
                u = norm_url(rec["url"])
                if u:
                    processed.add(u)
            for item in rec.get("results", []):
                if isinstance(item, dict) and item.get("url"):
                    u = norm_url(item["url"])
                    if u:
                        processed.add(u)
    return processed


def load_articles(path: Path, processed_urls: set[str]) -> list[dict[str, Any]]:
    if not path.exists():
        raise FileNotFoundError(f"Input file not found: {path}")
    articles: list[dict[str, Any]] = []
    seen_queued: set[str] = set()
    with path.open("r", encoding="utf-8") as handle:
        for line_no, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"[WARN] Skipping malformed JSON at {path}:{line_no}: {exc}", flush=True)
                continue
            url = norm_url(item.get("url") or "")
            if url and (url in processed_urls or url in seen_queued):
                continue
            if url:
                seen_queued.add(url)
                item["url"] = url
            articles.append(item)
    limit_str = os.environ.get(MAX_ARTICLES_ENV, "").strip()
    if limit_str.isdigit() and int(limit_str) > 0:
        articles = articles[: int(limit_str)]
    return articles


def clip_content_for_distill(text: str, max_chars: int = MAX_ARTICLE_CHARS) -> str:
    content = str(text or "")
    if max_chars <= 0 or len(content) <= max_chars:
        return content
    head_len = int(max_chars * 0.7)
    tail_len = max_chars - head_len
    omitted = len(content) - max_chars
    return (
        content[:head_len]
        + f"\n\n[... 中间省略 {omitted} 字以控制单次上下文长度，首尾保留完整核心与推演 ...]\n\n"
        + content[-tail_len:]
    )


def call_gemini(batch: list[dict[str, Any]], model: str, api_key: str) -> dict[str, Any]:
    compact_batch = [
        {
            "url": norm_url(item.get("url") or ""),
            "title": str(item.get("title") or "").strip(),
            "date": str(item.get("date") or "").strip(),
            "content": clip_content_for_distill(
                str(item.get("content") or item.get("text") or "")
            ),
        }
        for item in batch
    ]
    user_prompt = (
        f"请完整精读以下 {len(compact_batch)} 篇文章全文，按系统要求提炼双轨五元组规则、看盘技巧与实战案例：\n\n"
        + json.dumps(compact_batch, ensure_ascii=False)
    )
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "systemInstruction": {"parts": [{"text": SYSTEM_INSTRUCTION}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    last_err: Exception | None = None
    max_attempts = 5
    for attempt in range(1, max_attempts + 1):
        req = urllib.request.Request(
            endpoint,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                raw = resp.read().decode("utf-8")
            parsed = json.loads(raw)
            text = parsed["candidates"][0]["content"]["parts"][0]["text"].strip()
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
            return json.loads(text)
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="ignore")[:300]
            except Exception:
                pass
            last_err = RuntimeError(f"HTTP {exc.code}: {err_body or exc.reason}")
            if exc.code in (429, 500, 502, 503, 504) and attempt < max_attempts:
                time.sleep(min(60, 5 * (2 ** (attempt - 1))))
                continue
            if attempt < max_attempts:
                time.sleep(5 * attempt)
        except (urllib.error.URLError, TimeoutError, KeyError, IndexError, json.JSONDecodeError) as exc:
            last_err = exc
            if attempt < max_attempts:
                time.sleep(5 * attempt)
    raise RuntimeError(f"Gemini call failed after {max_attempts} attempts: {last_err}")


def compile_skill_md(log_path: Path, skill_path: Path) -> None:
    RULES_DIR.mkdir(parents=True, exist_ok=True)
    by_url: dict[str, dict[str, Any]] = {}
    if log_path.exists():
        with log_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("status") == "error":
                    continue
                if rec.get("url"):
                    u = norm_url(rec["url"])
                    if u:
                        by_url[u] = rec
                for item in rec.get("results", []):
                    if isinstance(item, dict) and item.get("url"):
                        u = norm_url(item["url"])
                        if u:
                            by_url[u] = item

    track_a_groups: dict[str, list[dict[str, Any]]] = {
        "宏观局势与政经": [],
        "金融市场与交易择时": [],
    }
    track_b_groups: dict[str, list[dict[str, Any]]] = {
        "个人本命与格局": [],
        "个人行限与流年应期": [],
    }
    legacy_rules: list[tuple[str, str, str]] = []
    cases_dedup: dict[str, dict[str, Any]] = {}

    for url, item in by_url.items():
        title = str(item.get("title") or url).strip()
        s_rules = item.get("structured_rules") or []
        if s_rules:
            for r in s_rules:
                if not isinstance(r, dict):
                    continue
                entry = {**r, "_title": title, "_url": url}
                track = str(r.get("track") or "")
                domain = str(r.get("domain") or "")
                if "Track A" in track or domain in track_a_groups:
                    target = domain if domain in track_a_groups else "宏观局势与政经"
                    track_a_groups[target].append(entry)
                else:
                    target = domain if domain in track_b_groups else "个人本命与格局"
                    track_b_groups[target].append(entry)
        else:
            for raw_r in item.get("rules", []):
                if isinstance(raw_r, str) and raw_r.strip():
                    legacy_rules.append((title, url, raw_r.strip()))

        for c in item.get("case_studies") or []:
            if not isinstance(c, dict):
                continue
            c_title = str(c.get("title") or "").strip()
            key = f"{url}::{c_title}"
            cases_dedup[key] = {
                "url": url,
                "article_title": title,
                "track": c.get("track", ""),
                "title": c_title,
                "chart_factors": c.get("chart_factors", ""),
                "outcome": c.get("outcome", ""),
                "key_rule": c.get("key_rule", ""),
            }

    def render_track_md(header: str, desc: str, groups: dict[str, list[dict[str, Any]]]) -> str:
        lines = [f"# {header}", "", f"> {desc}", ""]
        for dom, items in groups.items():
            lines.append(f"## {dom}（共 {len(items)} 条）")
            lines.append("")
            if not items:
                lines.append("- *暂无新增条目*")
                lines.append("")
                continue
            for idx, r in enumerate(items, start=1):
                lines.append(f"{idx}. **【触发星象】** {r.get('trigger', '')}")
                lines.append(f"   - **生效前提**：{r.get('preconditions', '通用')}")
                lines.append(f"   - **核心断语**：{r.get('judgment', '')}")
                lines.append(f"   - **应期与失效边界**：{r.get('timing_and_invalidation', '')}")
                lines.append(f"   - *来源*：[{r['_title']}]({r['_url']})")
            lines.append("")
        return "\n".join(lines)

    TRACK_A_PATH.write_text(
        render_track_md(
            "Track A｜宏观事件与金融周期规则库",
            "专用于未来政经大事、天象周期、股市大盘与板块择时推演。",
            track_a_groups,
        ),
        encoding="utf-8",
    )
    TRACK_B_PATH.write_text(
        render_track_md(
            "Track B｜个人命盘格局与流年推运规则库",
            "专用于个人本命体用判定、宫主星飞化、四余克应及大限/流年应期预测。",
            track_b_groups,
        ),
        encoding="utf-8",
    )
    with CASES_PATH.open("w", encoding="utf-8") as cf:
        for case_obj in cases_dedup.values():
            cf.write(json.dumps(case_obj, ensure_ascii=False) + "\n")

    a_count = sum(len(v) for v in track_a_groups.values())
    b_count = sum(len(v) for v in track_b_groups.values())
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    master_lines = [
        "# 果老星宗与世俗金融占星推理总纲 (SKILL)",
        "",
        f"- **最后编译时间**：{now_str}",
        f"- **已蒸馏文章总数**：{len(by_url)} 篇",
        f"- **Track A（宏观与金融周期）五元组规则**：{a_count} 条 → 详见 `rules/track_a_macro_market.md`",
        f"- **Track B（个人命盘与流年推运）五元组规则**：{b_count} 条 → 详见 `rules/track_b_personal.md`",
        f"- **历史与命盘实战案例库**：{len(cases_dedup)} 例 → 详见 `cases_index.jsonl`",
        f"- **早期过渡扁平规则（待归并）**：{len(legacy_rules)} 条",
        "",
        "## 一、 双轨隔离与调用协议（Reasoning SOP）",
        "",
        "1. **预测未来宏观事件 / 市场走势时**：仅检索 `rules/track_a_macro_market.md` 与 `cases_index.jsonl` 中的 Track A 案例，严禁混入个人命盘断语。",
        "   - 步骤：① 排布目标时段慢行星相位、交食点与逆行停滞点 → ② 匹配触发星象与生效前提 → ③ 寻找 ≥2 组独立星象共振点 → ④ 输出基准情景、关键变盘时间窗与证伪失效边界。",
        "2. **预测个人本命格局 / 流年运势时**：仅检索 `rules/track_b_personal.md` 与 `cases_index.jsonl` 中的 Track B 案例。",
        "   - 步骤：① 先定原局体用（命度、命主星、财官宫主庙旺陷与昼夜生）定格局高低 → ② 查当前大限、小限与流年引动 → ③ 叠合流月流日锁应期 → ④ 核对失效前提。",
        "",
        "## 二、 冲突裁决优先级",
        "",
        "1. **先分体用，后看生克**：原局星曜无力或落陷受克时，流年吉星引动仅主阶段性小利，不可作大格局断。",
        "2. **前提优先于结论**：任何规则必须先核验【生效前提】（昼夜生、庙旺陷、四余顺逆），前提不符则直接跳过该条断语。",
        "3. **多星共振优先于孤证**：单一相位仅作参考，多星同聚或三方四正交会引动方定实质应期。",
        "",
    ]
    if legacy_rules:
        master_lines.append("## 三、 早期批次原始规则索引（兼容保留）")
        master_lines.append("")
        for title, url, r_text in legacy_rules:
            master_lines.append(f"- {r_text}（[{title}]({url})）")
        master_lines.append("")

    skill_path.write_text("\n".join(master_lines), encoding="utf-8")


def main() -> None:
    api_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY in environment.")
    model = os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_MODEL

    processed_urls = load_processed_urls(LOG_PATH)
    articles = load_articles(INPUT_PATH, processed_urls)
    if not articles:
        compile_skill_md(LOG_PATH, SKILL_PATH)
        print(f"No new articles to distill. Compiled modular skill: {SKILL_PATH}", flush=True)
        return

    total_batches = (len(articles) + BATCH_SIZE - 1) // BATCH_SIZE
    for batch_idx in range(total_batches):
        batch = articles[batch_idx * BATCH_SIZE : (batch_idx + 1) * BATCH_SIZE]
        batch_num = batch_idx + 1
        try:
            res = call_gemini(batch, model=model, api_key=api_key)
            returned = res.get("articles") if isinstance(res, dict) else []
            by_ret_url = {
                norm_url(x.get("url") or ""): x
                for x in (returned or [])
                if isinstance(x, dict) and x.get("url")
            }
            merged_results: list[dict[str, Any]] = []
            for idx, src in enumerate(batch):
                u = norm_url(src.get("url") or "")
                t = str(src.get("title") or "").strip()
                matched = by_ret_url.get(u)
                if matched is None and isinstance(returned, list) and idx < len(returned) and isinstance(returned[idx], dict):
                    matched = returned[idx]
                matched = matched or {}
                merged_results.append(
                    {
                        "url": u,
                        "title": t or str(matched.get("title") or "").strip(),
                        "structured_rules": matched.get("structured_rules") or [],
                        "case_studies": matched.get("case_studies") or [],
                    }
                )
            record = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "model": model,
                "batch": f"{batch_num}/{total_batches}",
                "results": merged_results,
            }
            with LOG_PATH.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            print(f"[Batch {batch_num}/{total_batches} OK] Distilled {len(batch)} articles.", flush=True)
            if COMPILE_EVERY > 0 and batch_num % COMPILE_EVERY == 0:
                compile_skill_md(LOG_PATH, SKILL_PATH)
                print(f"[Checkpoint] Compiled modular skill at batch {batch_num}/{total_batches}.", flush=True)
        except Exception as exc:
            err_rec = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "status": "error",
                "batch": f"{batch_num}/{total_batches}",
                "error": str(exc),
            }
            with LOG_PATH.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(err_rec, ensure_ascii=False) + "\n")
            print(f"[Batch {batch_num}/{total_batches} ERR] {exc}", flush=True)

    compile_skill_md(LOG_PATH, SKILL_PATH)
    print(f"=== Compiled modular skill: {SKILL_PATH} ===", flush=True)


if __name__ == "__main__":
    main()
