from astro_filter import is_high_value_astro as _astro_check


def _filter_astro_records(records):
    kept = []
    ex_path = Path("excluded_log.jsonl")
    for r in records:
        ok, reason = _astro_check(r.get("title", ""), r.get("content", "") or r.get("text", ""))
        if ok:
            kept.append(r)
        else:
            with ex_path.open("a", encoding="utf-8") as ef:
                ef.write(json.dumps({"url": r.get("url", ""), "title": r.get("title", ""), "reason": f"astro_filter:{reason}"}, ensure_ascii=False) + "\n")
    return kept


from contextlib import nullcontext
from article_shards import get_active_shard, iter_all_lines, list_shards
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Literal, Optional, Set
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field, ValidationError

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
GEMINI_FALLBACK_MODELS = [
    m.strip()
    for m in os.getenv(
        "GEMINI_FALLBACK_MODELS",
        "gemini-2.5-flash-lite,gemini-2.5-flash",
    ).split(",")
    if m.strip()
]
MAX_DISTILL_ARTICLES = int(os.getenv("MAX_DISTILL_ARTICLES", "800"))
BATCH_SIZE = int(os.getenv("BATCH_SIZE", "12"))
TIME_BUDGET_SEC = int(os.getenv("DISTILL_TIME_BUDGET_SEC", "1100"))
STATE_FILE = Path("crawler_state.json")
ARTICLES_JSONL = Path("articles_clean.jsonl")
CASES_JSONL = Path("cases_index.jsonl")
MASTER_JSONL = Path("master_log.jsonl")
SKILL_FILE = Path("SKILL.md")
TRACK_A_MD = Path("rules/track_a_macro_market.md")
TRACK_B_MD = Path("rules/track_b_personal.md")
MAX_CHARS_PER_ARTICLE = 3500


def _build_model_chain() -> List[str]:
    ordered: List[str] = []
    for m in [GEMINI_MODEL] + GEMINI_FALLBACK_MODELS:
        if m and m not in ordered:
            ordered.append(m)
    return ordered


def _create_fast_fail_client(api_key: str) -> genai.Client:
    try:
        http_opts = types.HttpOptions(
            timeout=60_000,
            retry_options=types.HttpRetryOptions(attempts=1),
        )
        return genai.Client(api_key=api_key, http_options=http_opts)
    except Exception:
        return genai.Client(api_key=api_key)


class DistilledRuleItem(BaseModel):
    article_index: int = Field(description="对应输入批次中的文章编号（1 到 N）")
    track: Literal["Track A", "Track B"] = Field(description="Track A=宏观政经/天象气候/金融周期；Track B=个人命盘/格局/行限流年/六亲事业健康")
    section: str = Field(description="Track B 填：个人本命与格局 或 个人行限与流年应期；Track A 填：宏观局势与政经、金融市场与商品周期 或 天象气候与灾异")
    trigger: str = Field(description="【触发星象】精确的星曜、宫位、度主、神煞或行限组合条件")
    precondition: str = Field(description="【生效前提】庙旺陷弱、生克制化、喜忌或季节昼夜前提条件")
    verdict: str = Field(description="【核心断语】明确的吉凶结论与现实事件显象")
    timing_and_boundary: str = Field(description="【应期与失效边界】流年/流月应期触发点及破格/失效条件")


class DistilledCaseItem(BaseModel):
    article_index: int = Field(description="对应输入批次中的文章编号（1 到 N）")
    track: Literal["Track A", "Track B"] = Field(description="Track A 或 Track B")
    chart_factors: str = Field(description="案例关键星盘配置与行限要素摘要")
    outcome: str = Field(description="案例实际应验结果与发生时间")
    key_rule: str = Field(description="该案例印证的核心果老星宗断法口诀")


class BatchDistillResponse(BaseModel):
    rules: List[DistilledRuleItem] = Field(default_factory=list)
    cases: List[DistilledCaseItem] = Field(default_factory=list)


SYSTEM_PROMPT = """你是精通《果老星宗》与七政四余的古典占星知识蒸馏引擎。
任务：从输入的占星文章批次中提炼可验证、可直接用于解盘与预测的五元组规则，以及文中包含的真实已验案例。
要求：
1. 严格区分轨道：国家政经、天象灾异、金融市场周期归入 Track A；个人命盘格局、六亲、事业财运、婚姻健康及洞微大限流年应期归入 Track B。
2. 剔除所有寒暄与重复废话，仅保留硬核断法；若某篇文章无实质断法或无具体案例，对应列表留空即可。
3. 保留果老星宗专业术语（升殿、入庙、失陷、恩用仇难、洞微大限、流年太岁、化曜、神煞等）。"""


def atomic_write_json(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def append_jsonl(path: Path, record: dict) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()


def norm_url(u: str) -> str:
    return re.sub(r"^https?://(www\.)?", "https://", u.strip().rstrip("/"), flags=re.IGNORECASE)


def bootstrap_distilled_urls(state: dict) -> Set[str]:
    """联合历史日志、案例库与双轨规则文件，无损恢复已蒸馏 URL 基线。"""
    distilled: Set[str] = {norm_url(u) for u in state.get("distilled_urls", []) if isinstance(u, str)}
    for p in (CASES_JSONL, MASTER_JSONL):
        if not p.exists():
            continue
        with open(p, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj.get("url"), str) and obj["url"]:
                    distilled.add(norm_url(obj["url"]))
    for md in (TRACK_A_MD, TRACK_B_MD):
        if not md.exists():
            continue
        text = md.read_text(encoding="utf-8")
        for m in re.findall(r"\*来源\*：\[[^\]]*\]\((https?://[^)]+)\)", text):
            distilled.add(norm_url(m))
    legacy_count = int(state.get("total_distilled", 0) or 0)
    if legacy_count > 0 and ARTICLES_JSONL.exists() and len(distilled) < legacy_count:
        with open(ARTICLES_JSONL, "r", encoding="utf-8") as f:
            for idx, line in enumerate(f):
                if idx >= legacy_count:
                    break
                try:
                    obj = json.loads(line.strip())
                    if obj.get("url"):
                        distilled.add(norm_url(obj["url"]))
                except Exception:
                    continue
    return distilled


def _route_section(raw_sec: str, section_order: List[str]) -> str:
    s = raw_sec.strip()
    if s in section_order:
        return s
    for existing in section_order:
        if s and (s in existing or existing in s):
            return existing
    if any(k in s for k in ("行限", "流年", "应期", "大限", "太岁")):
        for existing in section_order:
            if "行限" in existing or "流年" in existing:
                return existing
    if any(k in s for k in ("金融", "市场", "商品", "股市", "经济")):
        for existing in section_order:
            if "金融" in existing or "市场" in existing:
                return existing
    if any(k in s for k in ("天象", "气候", "灾", "气象")):
        for existing in section_order:
            if "天象" in existing or "气候" in existing:
                return existing
    return section_order[0]


def update_track_markdown(md_path: Path, new_rules: List[dict], default_h1: str, default_section: str) -> int:
    raw_lines = md_path.read_text(encoding="utf-8").splitlines() if md_path.exists() else [f"# {default_h1}（共 0 条）", ""]
    h1_base = default_h1
    preamble: List[str] = []
    sections: Dict[str, List[str]] = {}
    section_order: List[str] = []
    current_sec: Optional[str] = None
    for line in raw_lines:
        if line.startswith("# ") and current_sec is None and not preamble:
            h1_base = re.sub(r"（共\s*\d+\s*条）\s*$", "", line[2:].strip())
            continue
        m_sec = re.match(r"^##\s+(.+?)(?:（共\s*\d+\s*条）)?\s*$", line.strip())
        if m_sec:
            current_sec = m_sec.group(1).strip()
            if current_sec not in sections:
                sections[current_sec] = []
                section_order.append(current_sec)
            continue
        if current_sec is None:
            preamble.append(line)
        else:
            sections[current_sec].append(line)
    if not section_order:
        sections[default_section] = []
        section_order.append(default_section)
    existing_triggers: Set[str] = set()
    for sec_lines in sections.values():
        for ln in sec_lines:
            m_tr = re.search(r"\*\*【触发星象】\*\*[：:]\s*(.+)", ln)
            if m_tr:
                existing_triggers.add(m_tr.group(1).strip()[:36])
    for r in new_rules:
        trig_key = r["trigger"].strip()[:36]
        if not trig_key or trig_key in existing_triggers:
            continue
        existing_triggers.add(trig_key)
        target_sec = _route_section(r.get("section", ""), section_order)
        block = [
            f"- **【触发星象】**：{r['trigger'].strip()}",
            f"  - **生效前提**：{r['precondition'].strip()}",
            f"  - **核心断语**：{r['verdict'].strip()}",
            f"  - **应期与失效边界**：{r['timing_and_boundary'].strip()}",
            f"  - *来源*：[{r['title']}]({r['url']})",
        ]
        if sections[target_sec] and sections[target_sec][-1].strip() != "":
            sections[target_sec].append("")
        sections[target_sec].extend(block)
    total_rules = 0
    out_lines: List[str] = ["", *preamble]
    for sec in section_order:
        sec_lines = sections[sec]
        count = sum(1 for ln in sec_lines if ln.lstrip().startswith("- **【触发星象】**"))
        total_rules += count
        if out_lines and out_lines[-1].strip() != "":
            out_lines.append("")
        out_lines.append(f"## {sec}（共 {count} 条）")
        out_lines.append("")
        trimmed = list(sec_lines)
        while trimmed and trimmed[0].strip() == "":
            trimmed.pop(0)
        while trimmed and trimmed[-1].strip() == "":
            trimmed.pop()
        out_lines.extend(trimmed)
        out_lines.append("")
    out_lines[0] = f"# {h1_base}（共 {total_rules} 条）"
    atomic_write_text(md_path, "\n".join(out_lines).rstrip() + "\n")
    return total_rules


def sync_skill_status(distilled_count: int, track_a_count: int, track_b_count: int, cases_count: int) -> None:
    if not SKILL_FILE.exists():
        return
    text = SKILL_FILE.read_text(encoding="utf-8")
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    status_line = (
        f"> **实时知识库规模**：已蒸馏 `{distilled_count}` 篇文献 | "
        f"Track A 宏观金融 `{track_a_count}` 条 | "
        f"Track B 个人命盘 `{track_b_count}` 条 | "
        f"案例 `{cases_count}` 例（更新：`{now_str}`）"
    )
    if "> **实时知识库规模**：" in text:
        text = re.sub(r"> \*\*实时知识库规模\*\*：.*", status_line, text, count=1)
    else:
        lines = text.splitlines()
        idx = 1 if lines and lines[0].startswith("# ") else 0
        lines[idx + 1 : idx + 1] = ["", status_line]
        text = "\n".join(lines) + "\n"
    atomic_write_text(SKILL_FILE, text)


def load_pending_articles(distilled_urls: Set[str], fail_counts: Dict[str, int]) -> List[dict]:
    files = sorted(ARTICLES_JSONL.parent.glob("articles_*.jsonl"))
    if ARTICLES_JSONL.exists() and ARTICLES_JSONL not in files:
        files.append(ARTICLES_JSONL)
    if not files:
        return []
    pending: List[dict] = []
    seen_urls: Set[str] = set()
    for fp in files:
        with open(fp, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    art = json.loads(line)
                except json.JSONDecodeError:
                    continue
                u = norm_url(art.get("url", ""))
                if not u or u in seen_urls or u in distilled_urls or fail_counts.get(u, 0) >= 3:
                    continue
                seen_urls.add(u)
                pending.append(art)
    return pending


def _is_transient_overload(err: Exception) -> bool:
    code = getattr(err, "code", None)
    if code in (429, 500, 502, 503, 504):
        return True
    msg = str(err).upper()
    return any(k in msg for k in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "HIGH DEMAND", "OVERLOADED", "DEADLINE_EXCEEDED", "TIMEOUT"))


def distill_batch(client: genai.Client, batch: List[dict], model_chain: List[str]) -> tuple[BatchDistillResponse, str]:
    parts: List[str] = []
    for idx, art in enumerate(batch, start=1):
        snippet = art.get("content", "")[:MAX_CHARS_PER_ARTICLE]
        parts.append(f"=== 文章 {idx} | 标题：《{art.get('title', '')}》 ===\n{snippet}")
    prompt_text = "\n\n".join(parts)

    last_err: Optional[Exception] = None
    for m_idx, model_name in enumerate(model_chain):
        try:
            cfg_kwargs = {
                "max_output_tokens": 8192,
                "system_instruction": SYSTEM_PROMPT,
                "response_mime_type": "application/json",
                "response_schema": BatchDistillResponse,
            }
            if "2.5" in model_name:
                cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
            elif "3." in model_name:
                cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level="minimal")
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt_text,
                config=types.GenerateContentConfig(**cfg_kwargs),
            )
            parsed = BatchDistillResponse.model_validate_json(resp.text) if resp.text else BatchDistillResponse()
            return parsed, model_name
        except ValidationError as ve:
            last_err = ve
            if m_idx < len(model_chain) - 1:
                next_model = model_chain[m_idx + 1]
                print(f"[Distill] 模型 {model_name} 输出 JSON 截断，借道备用模型重试 -> {next_model}")
                continue
            raise
        except Exception as e:
            last_err = e
            if _is_transient_overload(e) and m_idx < len(model_chain) - 1:
                next_model = model_chain[m_idx + 1]
                print(f"[Distill] 主模型 {model_name} 拥堵/限流 ({getattr(e, 'code', 'transient')})，本批次临时借道 -> {next_model}")
                time.sleep(1.0)
                continue
            raise
    if last_err:
        raise last_err
    return BatchDistillResponse(), model_chain[0]


def main() -> None:
    start_ts = time.time()
    force_compile = os.getenv("FORCE_COMPILE", "false").lower() == "true"
    state = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
    distilled_urls = bootstrap_distilled_urls(state)
    fail_counts: Dict[str, int] = state.get("distill_fail_counts", {})
    pending_all = load_pending_articles(distilled_urls, fail_counts)
    target_pool = pending_all[:MAX_DISTILL_ARTICLES]
    if not target_pool and not force_compile:
        print(f"[Distill] 当前无新增待蒸馏文章（已蒸馏基线: {len(distilled_urls)} 篇）。")
        state.update({"distilled_urls": sorted(distilled_urls), "total_distilled": len(distilled_urls)})
        atomic_write_json(STATE_FILE, state)
        return
    if target_pool and not GEMINI_API_KEY:
        print("[Distill] 未检测到 GEMINI_API_KEY，跳过模型调用。")
        return

    model_chain = _build_model_chain()
    print(f"[Distill] 主模型={GEMINI_MODEL} | 拥堵备用链={' -> '.join(model_chain)} | batch={BATCH_SIZE} | max={MAX_DISTILL_ARTICLES} | budget={TIME_BUDGET_SEC}s")
    client = _create_fast_fail_client(GEMINI_API_KEY) if target_pool else None
    processed, new_a, new_b = 0, [], []
    overload_hits = 0

    for i in range(0, len(target_pool), BATCH_SIZE):
        if time.time() - start_ts > TIME_BUDGET_SEC:
            print("[Distill] 达到时间预算上限，安全保存当前进度。")
            break
        batch = target_pool[i : i + BATCH_SIZE]
        try:
            parsed, used_model = distill_batch(client, batch, model_chain)
            for r in parsed.rules:
                if 1 <= r.article_index <= len(batch):
                    src = batch[r.article_index - 1]
                    item = {**r.model_dump(), "url": src["url"], "title": src.get("title", src["url"])}
                    (new_a if r.track == "Track A" else new_b).append(item)
            for c in parsed.cases:
                if 1 <= c.article_index <= len(batch):
                    src = batch[c.article_index - 1]
                    append_jsonl(
                        CASES_JSONL,
                        {
                            "url": src["url"],
                            "title": src.get("title", src["url"]),
                            "track": c.track,
                            "chart_factors": c.chart_factors,
                            "outcome": c.outcome,
                            "key_rule": c.key_rule,
                        },
                    )
            now_iso = datetime.now(timezone.utc).isoformat()
            for art in batch:
                distilled_urls.add(norm_url(art["url"]))
                append_jsonl(MASTER_JSONL, {"ts": now_iso, "stage": "distill", "url": art["url"], "status": "ok", "model": used_model})
            processed += 1
            state.update({"distilled_urls": sorted(distilled_urls), "total_distilled": len(distilled_urls), "distill_fail_counts": fail_counts})
            atomic_write_json(STATE_FILE, state)
            print(f"[Distill] 批次完成 (+{len(batch)} 篇, 模型={used_model}) -> 累计已蒸馏 {len(distilled_urls)} 篇。")
            overload_hits = 0
            time.sleep(2.5)
        except Exception as e:
            if _is_transient_overload(e):
                overload_hits += 1
                print(f"[Distill] 主备模型链全线拥堵 ({overload_hits}/3): {e}")
                if overload_hits >= 3:
                    print("[Distill] 连续 3 次全链拥堵，安全保存退出，下个周期续跑（未计入文章失败次数）。")
                    break
                time.sleep(20)
                continue
            for art in batch:
                u = norm_url(art["url"])
                fail_counts[u] = fail_counts.get(u, 0) + 1
            state["distill_fail_counts"] = fail_counts
            atomic_write_json(STATE_FILE, state)
            print(f"[Distill] 非拥堵异常: {e}")

    if processed > 0 or force_compile:
        count_a = update_track_markdown(TRACK_A_MD, new_a, "Track A | 宏观事件与金融周期规则库", "宏观局势与政经")
        count_b = update_track_markdown(TRACK_B_MD, new_b, "Track B | 个人命盘规则库", "个人本命与格局")
        cases_total = sum(1 for ln in open(CASES_JSONL, "r", encoding="utf-8") if ln.strip()) if CASES_JSONL.exists() else 0
        state.update({"track_a_rules": count_a, "track_b_rules": count_b, "total_cases": cases_total, "last_distill_utc": datetime.now(timezone.utc).isoformat()})
        atomic_write_json(STATE_FILE, state)
        sync_skill_status(len(distilled_urls), count_a, count_b, cases_total)
        print(f"[Distill] 规则库编译完成: Track A={count_a} 条, Track B={count_b} 条, 案例={cases_total} 例。")


if __name__ == "__main__":
    main()
