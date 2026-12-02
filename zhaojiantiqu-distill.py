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

SYSTEM_INSTRUCTION = """你是一位精通七政四余（果老星宗）、世俗占星与金融周期择时的资深知识蒸馏专家。
请完整精读输入的每篇文章全文，过滤寒暄与空泛铺垫，将所有可复用的占星/命理推断法则与实战案例提炼为严格的结构化 JSON。

必须遵守以下规则：
1. 全部使用简体中文输出，保留原著核心星曜、宫位、度数、四余（罗计孛气）、神煞、化曜与限运术语。
2. 严格双轨分类（track）：
   - "Track A"：宏观局势、政经事件、天象气候、股市大盘、指数期货、板块轮动与金融择时。
   - "Track B"：个人本命格局、宫主星飞化、四余克应、大限/小限/流年/流月推运与个人事项应期。
3. 每条法则必须拆解为完整的【五元组】，缺一不可：
   - track: "Track A" 或 "Track B"
   - domain: 从 ["宏观局势与政经", "金融市场与交易择时", "个人本命与格局", "个人行限与流年应期"] 中选其一
   - trigger: 具体触发星象（星曜、宫位、度数、相位、四余、流年或大限引动）
   - preconditions: 生效前提条件（庙旺落陷、昼夜生、生克制化、原局与流年配合等；若无特殊限定写"通用/无特殊前置限制"）
   - judgment: 核心断语（具体吉凶、走势方向、事件性质）
   - timing_and_invalidation: 应期时间窗与失效/证伪边界（何时应验、出现何种反向星象或条件时失效）
4. 若文中包含具体的历史天象复盘或个人命盘实战案例，提取至 case_studies（无案例则返回空数组 []）。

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


def call_gemini(batch: list[dict[str, Any]], model: str, api_key: str) -> dict[str, Any]:
    compact_batch = [
        {
            "url": norm_url(item.get("url") or ""),
            "title": str(item.get("title") or "").strip(),
            "date": str(item.get("date") or "").strip(),
            "content": str(item.get("content") or item.get("text") or ""),
        }
        for item in batch
    ]
    user_prompt = (
        f"请完整精读以下 {len(compact_batch)} 篇文章全文，按系统要求提炼双轨五元组规则与实战案例：\n\n"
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
            for idx, r in
