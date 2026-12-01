import json
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib import error, request

INPUT_FILE = Path("articles_clean.jsonl")
OUTPUT_LOG = Path("master_log.jsonl")
FAILED_LOG = Path("failed_batches.jsonl")
SKILL_FILE = Path("SKILL.md")

BATCH_SIZE = 2
MAX_ARTICLES_ENV = "MAX_ARTICLES"
MODEL_ENV = "GEMINI_MODEL"
DEFAULT_MODEL = "gemini-2.5-flash"

CORE_DOMAINS = [
    "Personal Natal Chart",
    "Macro Politics & Economy",
    "Equities, Indices & Futures",
]

SYSTEM_INSTRUCTION = """You are a domain extraction engine distilling structured rules from source articles.
Keep all code, identifiers, JSON keys, logs, domain tags, and explanations strictly in English.
Only use these exact domain tags: "Personal Natal Chart", "Macro Politics & Economy", "Equities, Indices & Futures".
Return strictly valid JSON with keys:
- "records": list of objects, each having "url", "title", "pub_date", "domains" (subset of ["Personal Natal Chart", "Macro Politics & Economy", "Equities, Indices & Futures"]), "rules" (list of concise English rule strings), and "gaps" (list of missing context/ambiguity strings in English).
"""


def get_validated_api_key() -> str:
    raw_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not raw_key:
        raise RuntimeError("Missing GEMINI_API_KEY environment variable.")
    if any(ord(ch) >= 128 for ch in raw_key):
        raise RuntimeError(
            "GEMINI_API_KEY contains non-ASCII characters (likely non-English text or a placeholder). "
            "Set a pure ASCII key from Google AI Studio."
        )
    lowered = raw_key.lower()
    if lowered in {"your_real_gemini_api_key", "aiza...", "your_api_key", "api_key"} or "..." in raw_key:
        raise RuntimeError(
            f"GEMINI_API_KEY looks like a placeholder ({raw_key!r}). Export your real Google AI Studio key first."
        )
    return raw_key


def load_articles(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise FileNotFoundError(f"Input file not found: {path}")
    articles: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line_no, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                articles.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON at {path}:{line_no}: {exc}") from exc

    limit_str = os.environ.get(MAX_ARTICLES_ENV, "").strip()
    if limit_str:
        limit = int(limit_str)
        if limit > 0:
            articles = articles[:limit]
    return articles


def call_gemini(api_key: str, model: str, batch: list[dict[str, Any]]) -> dict[str, Any]:
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    compact_batch = [
        {
            "url": item.get("url", ""),
            "pub_date": item.get("pub_date", ""),
            "title": item.get("title", ""),
            "content": str(item.get("content", ""))[:4000],
        }
        for item in batch
    ]
    payload = {
        "system_instruction": {"parts": [{"text": SYSTEM_INSTRUCTION}]},
        "contents": [
            {
                "role": "user",
                "parts": [
                    {
                        "text": "Extract structured records from this batch:\n"
                        + json.dumps(compact_batch, ensure_ascii=False)
                    }
                ],
            }
        ],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = request.Request(
        endpoint,
        data=body_bytes,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=60) as resp:
            raw_resp = resp.read().decode("utf-8")
    except error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Gemini HTTP {exc.code}: {detail}") from exc
    except error.URLError as exc:
        raise RuntimeError(f"Network error calling Gemini API: {exc.reason}") from exc

    parsed = json.loads(raw_resp)
    candidates = parsed.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Empty candidates in Gemini response: {raw_resp[:500]}")
    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    text_out = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text_out, flags=re.MULTILINE).strip()
    return json.loads(cleaned)


def append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def compile_skill_md(log_path: Path, skill_path: Path) -> None:
    records: list[dict[str, Any]] = []
    if log_path.exists():
        with log_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                row = json.loads(line)
                if isinstance(row.get("records"), list):
                    records.extend(row["records"])
                elif "rules" in row:
                    records.append(row)

    lines = [
        "# Distilled Skill Reference",
        "",
        f"Total distilled records: {len(records)}",
        "",
    ]
    for domain in CORE_DOMAINS:
        matched = [r for r in records if domain in (r.get("domains") or [])]
        lines.append(f"## Domain: {domain}")
        lines.append("")
        if not matched:
            lines.append("- No rules extracted for this domain yet.")
            lines.append("")
            continue
        for rec in matched:
            title = rec.get("title") or "Untitled"
            lines.append(f"### {title}")
            for rule in rec.get("rules") or []:
                lines.append(f"- Rule: {rule}")
            for gap in rec.get("gaps") or []:
                lines.append(f"- Gap: {gap}")
            lines.append("")

    skill_path.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")


def main() -> None:
    api_key = get_validated_api_key()
    model = os.environ.get(MODEL_ENV, DEFAULT_MODEL).strip() or DEFAULT_MODEL
    articles = load_articles(INPUT_FILE)

    if FAILED_LOG.exists():
        FAILED_LOG.unlink()

    total_batches = (len(articles) + BATCH_SIZE - 1) // BATCH_SIZE
    for idx in range(total_batches):
        batch_num = idx + 1
        batch = articles[idx * BATCH_SIZE : (idx + 1) * BATCH_SIZE]
        try:
            result = call_gemini(api_key, model, batch)
            append_jsonl(
                OUTPUT_LOG,
                {
                    "batch": batch_num,
                    "timestamp": int(time.time()),
                    "records": result.get("records", []),
                },
            )
            print(f"[Batch {batch_num}/{total_batches} OK] Distilled {len(batch)} articles.")
        except Exception as exc:
            append_jsonl(
                FAILED_LOG,
                {
                    "batch": batch_num,
                    "timestamp": int(time.time()),
                    "error": str(exc),
                },
            )
            print(f"[Batch {batch_num}/{total_batches} FAILED] {exc}")

    compile_skill_md(OUTPUT_LOG, SKILL_FILE)
    print(f"=== Compiled modular skill: {SKILL_FILE} ===")


if __name__ == "__main__":
    main()
