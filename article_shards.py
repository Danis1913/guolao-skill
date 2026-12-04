import os, re, glob

SHARD_PREFIX = "articles_"
SHARD_EXT = ".jsonl"
SHARD_MAX_LINES = 5000
SHARD_MAX_BYTES = 45 * 1024 * 1024  # 45MB 硬保护，永不触碰 GitHub 50MB/100MB 限制

def list_shards() -> list[str]:
    files = []
    for p in glob.glob(f"{SHARD_PREFIX}[0-9][0-9][0-9]{SHARD_EXT}"):
        if re.match(r"^articles_\d{3}\.jsonl$", os.path.basename(p)):
            files.append(p)
    files.sort()
    if os.path.exists("articles_clean.jsonl"):
        files.append("articles_clean.jsonl")
    return files

def _count_lines(path: str) -> int:
    if not os.path.exists(path):
        return 0
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        return sum(1 for line in f if line.strip())

def get_active_shard() -> str:
    numbered = [p for p in list_shards() if re.match(r"^articles_\d{3}\.jsonl$", p)]
    if not numbered:
        return "articles_001.jsonl"
    latest = numbered[-1]
    idx = int(re.search(r"(\d{3})", latest).group(1))
    if os.path.getsize(latest) >= SHARD_MAX_BYTES or _count_lines(latest) >= SHARD_MAX_LINES:
        return f"articles_{idx + 1:03d}.jsonl"
    return latest

def iter_all_lines():
    for path in list_shards():
        if not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if line.strip():
                    yield line

def migrate_legacy_file():
    legacy = "articles_clean.jsonl"
    if not os.path.exists(legacy):
        print("MIGRATE: no legacy articles_clean.jsonl found")
        return
    with open(legacy, "r", encoding="utf-8", errors="ignore") as f:
        lines = [ln for ln in f if ln.strip()]
    written = 0
    for ln in lines:
        target = get_active_shard()
        with open(target, "a", encoding="utf-8") as out:
            out.write(ln if ln.endswith("\n") else ln + "\n")
        written += 1
    if written == len(lines):
        os.remove(legacy)
        print(f"MIGRATE_OK: moved {written} records into {list_shards()}")
    else:
        raise RuntimeError(f"Line count mismatch: {written} != {len(lines)}")
