import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Literal, Set

from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
MAX_DISTILL_ARTICLES = int(os.getenv("MAX_DISTILL_ARTICLES", "32"))
BATCH_SIZE = int(os.getenv("BATCH_SIZE", "4"))
TIME_BUDGET_SEC = int(os.getenv("DISTILL_TIME_BUDGET_SEC", "900"))
FORCE_COMPILE = os.getenv("FORCE_COMPILE", "false").lower() == "true"

STATE_FILE = Path("crawler_state.json")
ARTICLES_DIR = Path("data/articles")
RULES_JSONL = Path("data/distilled_rules.jsonl")
SKILL_FILE = Path("SKILL.md")

MAX_CHARS_PER_ARTICLE = 3800
COMPILE_THRESHOLD_NEW_RULES = 20


class AstrologyRule(BaseModel):
    category: Literal[
        "定格局与强弱",
        "宫位与星曜组合",
        "行限与流年应期",
        "实战断事案例",
        "避忌与制化法则",
    ] = Field(description="规则所属的果老星宗/七政四余核心分析维度")
    stars_and_palaces: List[str] = Field(
        description="涉及的星曜、神煞与十二宫位标签，如 ['太阳', '官禄宫', '火星', '化禄']"
    )
    condition: str = Field(
        description="触发该断法的精确星盘条件（庙旺陷弱、同宫、三方四正、克战或行限引动）"
    )
    mechanism: str = Field(
        description="果老星宗/七政四余生克制化与度主恩仇难原理，简明扼要"
    )
    prediction: str = Field(
        description="具体吉凶断语、现实事件显象及流年/流月应期判断标准"
    )
    weight: int = Field(
        ge=1, le=5, description="规则确定性与实战权重（1=泛论，3=明确口诀，5=经文铁律或实盘验证）"
    )


class BatchDistillOutput(BaseModel):
    rules: List[AstrologyRule]


EXTRACTION_SYSTEM_PROMPT = """你是精通《果老星宗》与七政四余的古典占星规则提炼专家。
任务：从输入的占星文章批次中，仅提取**可操作、可验证、能直接用于星盘解析与流年吉凶预测**的硬核技法与断语。
严格要求：
1. 剔除所有寒暄、泛泛而谈的哲学感慨、历史掌故和重复废话，最大限度压缩输出冗余。
2. 每条规则必须包含明确的【星盘条件 -> 生克原理 -> 具体断语与应期】，若原文无实质断法则返回空列表。
3. 保留专业术语（如：升殿、入庙、失陷、恩用仇难、洞微大限、流年太岁、化曜、神煞等）。"""


def atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp_path, path)


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {}
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data.get("distilled_hashes"), list):
        data["distilled_hashes"] = []
    if not isinstance(data.get("article_fail_counts"), dict):
        data["article_fail_counts"] = {}
    data.setdefault("total_rules", 0)
    data.setdefault("rules_since_compile", 0)
    return data


def rule_fingerprint(rule: dict) -> str:
    key = f"{rule['category']}|{rule['condition'][:28]}|{rule['prediction'][:28]}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def load_existing_rules() -> List[dict]:
    if not RULES_JSONL.exists():
        return []
    rules: List[dict] = []
    with open(RULES_JSONL, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    rules.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return rules


def append_unique_rules(new_rules: List[dict], existing_fps: Set[str]) -> int:
    RULES_JSONL.parent.mkdir(parents=True, exist_ok=True)
    added = 0
    with open(RULES_JSONL, "a", encoding="utf-8") as f:
        for r in new_rules:
            fp = rule_fingerprint(r)
            if fp in existing_fps:
                continue
            r["fingerprint"] = fp
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
            existing_fps.add(fp)
            added += 1
    return added


def compile_skill_markdown(rules: List[dict], distilled_article_count: int) -> None:
    categories = [
        "定格局与强弱",
        "宫位与星曜组合",
        "行限与流年应期",
        "避忌与制化法则",
        "实战断事案例",
    ]
    grouped: dict[str, List[dict]] = {c: [] for c in categories}
    for r in rules:
        cat = r.get("category", "宫位与星曜组合")
        grouped.setdefault(cat, []).append(r)

    for cat in grouped:
        grouped[cat].sort(key=lambda x: x.get("weight", 1), reverse=True)

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines: List[str] = [
        "# 果老星宗与七政四余实战解盘及预测技能书 (`guolao-skill`)",
        "",
        f"> **知识库状态**：已蒸馏 `{distilled_article_count}` 篇文献 | 提炼去重核心断法 `{len(rules)}` 条 | 最后编译：`{now_str}`",
        "",
        "## 一、 标准化星盘解析与流年预测执行协议（AI 读盘强制工作流）",
        "",
        "当用户提供出生时间/星盘配置（命宫、十二宫主星、七政四余落宫度数、神煞、大限与流年）请求**解盘或预测**时，必须严格按以下四步输出：",
        "",
        "1. **第一步：定格局与命主强弱**",
        "   * 锁定命宫、身宫及命度主星，核查七政（日月水火木金土）与四余（罗计孛气）的**庙旺、升殿、入垣、失陷**状态。",
        "   * 判定命主得令与否，识别全盘核心用神（恩星/用星）与忌神（仇星/难星）。",
        "2. **第二步：十二宫象义与克战拆解**",
        "   * 针对用户所问事项（事业官禄、正偏财帛、婚姻夫妻、健康疾厄），提取对应宫位主星、同宫星曜及三方四正对照星。",
        "   * 检索下方《第二章》与《第四章》匹配规则，明确指出“生克制化链条”（谁生谁、谁克谁、有无通关解救）。",
        "3. **第三步：大限与流年应期推演（吉凶触发器）**",
        "   * 结合当前所行**洞微大限**与**流年太岁/流年飞星**，核查是否引动原局忌星或激活贵人禄马，给出明确的时间窗口与事件显象。",
        "4. **第四步：结构化预测结论与趋避建议**",
        "   * 严格按`【原局定性】->【当前行限】->【关键应期】->【实操趋避】`四段式输出。",
        "",
        "---",
        "",
        "## 二、 核心蒸馏法则库（按占星推演维度索引）",
        "",
    ]

    for idx, cat in enumerate(categories, start=1):
        cat_rules = grouped.get(cat, [])
        lines.append(f"### {idx}. {cat}（共 {len(cat_rules)} 条）")
        lines.append("")
        if not cat_rules:
            lines.append("*（持续蒸馏积累中...）*")
            lines.append("")
            continue
        for r in cat_rules:
            tags = " / ".join(r.get("stars_and_palaces", []))
            stars_badge = f"`[{tags}]` " if tags else ""
            w = "★" * int(r.get("weight", 3))
            lines.append(f"- {stars_badge}**条件**：{r['condition']}（{w}）")
            lines.append(f"  * **原理**：{r['mechanism']}")
            lines.append(f"  * **断语与应期**：{r['prediction']}")
        lines.append("")

    atomic_write_text(SKILL_FILE, "\n".join(lines))
    print(f"[Distill] 已编译生成最新 SKILL.md（共 {len(rules)} 条规则）。")


def distill_batch(client: genai.Client, articles: List[dict]) -> List[dict]:
    blocks: List[str] = []
    for i, art in enumerate(articles, start=1):
        truncated_text = art["clean_text"][:MAX_CHARS_PER_ARTICLE]
        blocks.append(f"=== 文章 {i}：《{art['title']}》 ===\n{truncated_text}")
    user_prompt = "\n\n".join(blocks)

    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=user_prompt,
        config=types.GenerateContentConfig(
            system_instruction=EXTRACTION_SYSTEM_PROMPT,
            response_mime_type="application/json",
            response_schema=BatchDistillOutput,
            temperature=0.15,
        ),
    )

    if not response.text:
        return []
    parsed = json.loads(response.text)
    raw_rules = parsed.get("rules", [])
    source_titles = [a["title"] for a in articles]
    for r in raw_rules:
        r["sources"] = source_titles
    return raw_rules


def main() -> None:
    start_ts = time.time()
    state = load_state()
    if not state:
        print("[Distill] 未找到 crawler_state.json，跳过蒸馏。")
        return

    distilled_set: Set[str] = set(state.get("distilled_hashes", []))
    fail_counts: dict = state.get("article_fail_counts", {})
    existing_rules = load_existing_rules()
    existing_fps: Set[str] = {
        r.get("fingerprint") or rule_fingerprint(r) for r in existing_rules
    }

    pending_articles: List[dict] = []
    if ARTICLES_DIR.exists():
        for file_path in sorted(ARTICLES_DIR.glob("*.json")):
            uhash = file_path.stem
            if uhash in distilled_set or fail_counts.get(uhash, 0) >= 3:
                continue
            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    art = json.load(f)
                pending_articles.append(art)
            except Exception:
                fail_counts[uhash] = 3

    target_articles = pending_articles[:MAX_DISTILL_ARTICLES]
    if not target_articles:
        print("[Distill] 当前无新增待蒸馏文章。")
        if FORCE_COMPILE or not SKILL_FILE.exists():
            compile_skill_markdown(existing_rules, len(distilled_set))
            state["rules_since_compile"] = 0
            atomic_write_json(STATE_FILE, state)
        return

    if not GEMINI_API_KEY:
        print("[Distill] 警告：未配置 GEMINI_API_KEY，跳过模型蒸馏。")
        return

    client = genai.Client(api_key=GEMINI_API_KEY)
    new_rules_added_total = 0

    for i in range(0, len(target_articles), BATCH_SIZE):
        if time.time() - start_ts > TIME_BUDGET_SEC:
            print("[Distill] 达到单轮时间预算，安全保存当前进度。")
            break

        batch = target_articles[i : i + BATCH_SIZE]
        batch_hashes = [a["url_hash"] for a in batch]

        try:
            extracted = distill_batch(client, batch)
            added = append_unique_rules(extracted, existing_fps)
            new_rules_added_total += added

            for h in batch_hashes:
                distilled_set.add(h)

            state["distilled_hashes"] = list(distilled_set)
            state["total_rules"] = len(existing_fps)
            state["rules_since_compile"] = state.get("rules_since_compile", 0) + added
            state["article_fail_counts"] = fail_counts
            atomic_write_json(STATE_FILE, state)
            print(f"[Distill] 批次完成 ({len(batch)} 篇) -> 新增 {added} 条去重规则，累计 {len(existing_fps)} 条。")

            time.sleep(2.5)

        except errors.APIError as e:
            if getattr(e, "code", None) == 429:
                print("[Distill] 触发 Gemini 429 速率限制，已保存当前全部进度，下个周期自动续跑。")
                break
            print(f"[Distill] API 异常 ({e})，记录批次失败计数。")
            for h in batch_hashes:
                fail_counts[h] = fail_counts.get(h, 0) + 1
            state["article_fail_counts"] = fail_counts
            atomic_write_json(STATE_FILE, state)
        except Exception as e:
            print(f"[Distill] 解析异常 ({e})，记录批次失败计数。")
            for h in batch_hashes:
                fail_counts[h] = fail_counts.get(h, 0) + 1
            state["article_fail_counts"] = fail_counts
            atomic_write_json(STATE_FILE, state)

    remaining_after = len(pending_articles) - len(target_articles)
    if (
        FORCE_COMPILE
        or not SKILL_FILE.exists()
        or state.get("rules_since_compile", 0) >= COMPILE_THRESHOLD_NEW_RULES
        or (remaining_after <= 0 and new_rules_added_total > 0)
    ):
        all_rules = load_existing_rules()
        compile_skill_markdown(all_rules, len(distilled_set))
        state["rules_since_compile"] = 0
        state["total_rules"] = len(all_rules)
        atomic_write_json(STATE_FILE, state)


if __name__ == "__main__":
    main()
