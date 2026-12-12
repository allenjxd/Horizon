"""Run Horizon's pipeline up to the digest and push every item it saw to buzz.

Horizon's own CLI ends in a Markdown digest. buzz does not want the digest:
it wants the whole run, so the items can be read in its own list of
originals, including the ones that did not pass the score threshold.

This wrapper runs the stages the orchestrator runs, in the same order, and
stops before the digest is written:

    fetch -> merge duplicates -> classify + score -> profile threshold
          -> topic dedup -> enrich what passed

Nothing in Horizon's source is changed for this: the orchestrator's own
stage methods are called directly, and the wrapper is the only thing that
talks to buzz.

    python push_to_buzz.py --config /root/workspace/horizon/repo/data/config.json

Environment:
    BUZZ_DIGEST_URL   where to push (default http://127.0.0.1:8000/channels/horizon/digest)
    BUZZ_CHANNEL_TOKEN  the channel's token; must match buzz's channel config
    HORIZON_DATA_DIR  where Horizon keeps its config and digests
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import fcntl
import urllib.parse
import json
import os
import sys
import time
from types import SimpleNamespace
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# The article text goes over the wire; buzz keeps its own originals at 4000
# characters, so the same cap keeps one push from carrying megabytes.
MAX_CONTENT_CHARS = 4000

# The product half of the same classification answer. A product is only taken
# when the item names one and can quote the sentence that says so; the other
# fields come from that item and are left empty when the material has none.
PRODUCT_PROMPT = """# 产品识别
除了 types，还要在同一个 JSON 里给出 product 字段；没有具体产品就输出 "product": null。
有具体产品/项目时，输出：
{"name": "", "website": "", "positioning": "", "form": "", "chains": [], "token": "", "evidence": ""}
- name：产品名，必须是专有名词；AI、agent、稳定币、DeFi 这类类别词不算。
- 判定条件：它在本文里有产品行为（上线、发布、开源、融资、开放注册、给出官网，或本文在介绍它），并且能用 evidence 引一句原文。
- website：正文里出现的官网链接，没有就空。
- positioning：用原文一句话说清它是什么。
- form：仓库 / 协议 / 网页应用 / 移动应用 / 其他。
- chains：本文提到它所在的链，只能用「已有链库」里的名字；没提到给空数组。
- token：代币符号，没有就空。
- evidence：判断依据的原文句子，必须来自本文。
只有 name 和 evidence 同时有内容才算识别到产品；其余字段材料没有就留空。"""

WEB3_WORDS = (
    "ethereum", "solana", "web3", "crypto", "defi", "blockchain",
    "onchain", "on-chain", "token", "wallet", "nft", "bitcoin", "chain",
)
FORM_TYPES = {"仓库": "repository", "协议": "protocol"}

# Which stage a model call belongs to, read from its system prompt. The
# prompts are Horizon's own; if one changes, the call shows as `other`.
_STAGE_MARKERS = (
    ("判断它符合以下哪些类型", "types"),
    ("You route content to exactly one processing profile", "classification"),
    ("You are a content curator", "analysis"),
    ("You are a news deduplication assistant", "dedup"),
    ("# Tool planning", "tool_planning"),
    ("Write the complete artifact in", "enrichment"),
)

# Token usage is recorded inside the client; the sink is per call, and a call
# runs in its own asyncio task, so concurrent calls do not mix their tokens.
_SINK: contextvars.ContextVar = contextvars.ContextVar("ai_call_sink", default=None)


def _stage_of(system: str) -> str:
    for marker, stage in _STAGE_MARKERS:
        if marker in system:
            return stage
    return "other"


def _record_usage_into_sink() -> None:
    """Also put each token count into the current call's sink."""
    import src.ai.client as client_module
    from src.ai.tokens import record_usage as original

    def recording(provider: str, input_tokens: int = 0, output_tokens: int = 0) -> None:
        original(provider, input_tokens, output_tokens)
        sink = _SINK.get()
        if sink is not None:
            sink.append((provider, int(input_tokens or 0), int(output_tokens or 0)))

    client_module.record_usage = recording


class AiCallRecorder:
    """One record per model call: stage, tokens, cost, duration, previews."""

    def __init__(self, input_price: float | None, output_price: float | None) -> None:
        self.calls: list[dict] = []
        self.input_price = input_price
        self.output_price = output_price

    @staticmethod
    def _off_peak(moment: datetime) -> bool:
        """DeepSeek's peak hours are 01-04 and 06-10 UTC, Monday to Friday."""
        return not (moment.weekday() < 5 and (1 <= moment.hour < 4 or 6 <= moment.hour < 10))

    def cost(self, input_tokens: int, output_tokens: int, moment: datetime | None = None) -> float | None:
        if self.input_price is None or self.output_price is None:
            return None
        factor = 0.5 if moment is not None and self._off_peak(moment) else 1.0
        return round(
            factor * (input_tokens * self.input_price + output_tokens * self.output_price) / 1_000_000,
            6,
        )

    def wrap(self, client, model: str) -> None:
        original = client.complete

        async def complete(*args, **kwargs):
            system = kwargs.get("system") or (args[0] if args else "") or ""
            user = kwargs.get("user") or (args[1] if len(args) > 1 else "") or ""
            sink: list[tuple[str, int, int]] = []
            token = _SINK.set(sink)
            started = time.perf_counter()
            try:
                result = await original(*args, **kwargs)
            finally:
                _SINK.reset(token)
            duration_ms = int((time.perf_counter() - started) * 1000)
            input_tokens = sum(item[1] for item in sink)
            output_tokens = sum(item[2] for item in sink)
            now = datetime.now(timezone.utc)
            self.calls.append(
                {
                    "seq": len(self.calls) + 1,
                    "stage": _stage_of(str(system)),
                    "model": model,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cost_usd": self.cost(input_tokens, output_tokens, now),
                    "duration_ms": duration_ms,
                    # The whole prompt and the whole answer, so a task log can
                    # show what the model actually got and returned.
                    "request_text": f"{system}\n\n---\n\n{user}".strip()[:20000],
                    "response_text": str(result or "").strip()[:20000],
                    "created_at": now.isoformat(),
                }
            )
            return result

        client.complete = complete


def _acquire_run_lock(data_dir: str):
    """One run at a time: a second start exits instead of doubling the work."""
    path = Path(data_dir) / ".push.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise SystemExit("已有一轮任务在跑，这次不启动。")
    return handle


def _add_repo_to_path() -> Path:
    """Make the Horizon package importable, and stand where Horizon expects.

    Horizon resolves `profiles_dir` against the working directory, so the
    script moves into the checkout before running the pipeline. Otherwise a
    run from anywhere else finds no profiles.
    """
    here = Path(__file__).resolve().parent
    for candidate in (here, REPO_ROOT, Path.cwd()):
        if (candidate / "src" / "orchestrator.py").exists():
            sys.path.insert(0, str(candidate))
            return candidate
    raise SystemExit("找不到 Horizon 的源码目录（src/orchestrator.py）")


def _source_line(item) -> str:
    """The same source line the digest shows, so both read alike."""
    meta = item.metadata or {}
    parts = [str(item.source_type.value)]
    if meta.get("subreddit"):
        parts.append(f"r/{meta['subreddit']}")
    elif meta.get("feed_name"):
        parts.append(str(meta["feed_name"]))
    elif item.author:
        parts.append(str(item.author))
    if item.published_at:
        parts.append(f"{item.published_at.month}月{item.published_at.day}日")
    return " · ".join(parts)


def _source_key(item) -> str:
    """Which configured source this item came from.

    The digest shows the author or the publisher; this is the thing we
    configured, so a source page can group the items it produced.
    """
    meta = item.metadata or {}
    if meta.get("feed_name"):
        return str(meta["feed_name"])
    if meta.get("subreddit"):
        return f"r/{meta['subreddit']}"
    if meta.get("gn_query"):
        return f"google_news:{meta['gn_query']}"
    if meta.get("channel"):
        return f"telegram:{meta['channel']}"
    if meta.get("repo"):
        return str(meta["repo"])
    if meta.get("source_name"):
        return str(meta["source_name"])
    return str(item.source_type.value)


def _profiles_path(orchestrator) -> Path:
    return Path(orchestrator.config.processing.profiles_dir)


def _load_types(profiles_dir: Path) -> list[dict]:
    """The content types, each with its 归类依据 and 输出结构."""
    out = []
    for folder in sorted(profiles_dir.iterdir()):
        definition = folder / "profile.json"
        if not definition.is_file():
            continue
        data = json.loads(definition.read_text(encoding="utf-8"))
        names = data.get("display_names") or {}
        out.append(
            {
                "id": data.get("id") or folder.name,
                "name": names.get("zh") or data.get("name") or folder.name,
                "match": (folder / "match.md").read_text(encoding="utf-8") if (folder / "match.md").is_file() else "",
                "output": (folder / "output.md").read_text(encoding="utf-8") if (folder / "output.md").is_file() else "",
            }
        )
    return out


def _load_chains(profiles_dir: Path) -> list[dict]:
    path = profiles_dir / "chains.json"
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return [row for row in data.get("chains") or [] if isinstance(row, dict) and row.get("name")]


def _system_prompt(profiles_dir: Path, types: list[dict]) -> str:
    classifier = (profiles_dir / "classifier.md").read_text(encoding="utf-8")
    parts = [classifier]
    for item in types:
        parts.append(
            f"## 类型 id：{item['id']}（{item['name']}）\n\n"
            f"归类依据：\n{item['match']}\n\n输出结构：\n{item['output']}"
        )
    chains = _load_chains(profiles_dir)
    if chains:
        lines = [
            f"- {row['name']}（别名：{', '.join(row.get('aliases') or []) or '无'}）"
            for row in chains
        ]
        parts.append("# 已有链库\n" + "\n".join(lines))
    parts.append(PRODUCT_PROMPT)
    return "\n\n".join(parts)


def _item_prompt(item) -> str:
    content = (item.content or "")[:MAX_CONTENT_CHARS]
    return (
        "# 内容\n"
        f"标题：{item.title}\n"
        f"链接：{item.url}\n"
        f"来源：{item.source_type.value} · {_source_line(item)}\n"
        f"作者：{item.author or '未知'}\n"
        f"发布时间：{item.published_at.isoformat() if item.published_at else '未知'}\n"
        f"正文：\n{content or '（没有正文，只有标题）'}\n"
    )


async def _analyze_types(orchestrator, items, system: str) -> tuple[dict[str, dict], list[str]]:
    """One call per item; the answer says which types it fits and their fields.

    Returns the parsed answers and the first errors. A None answer means the
    call failed: the item stays pending, it is not a verdict that nothing fits.
    """
    from src.ai.utils import parse_json_response

    semaphore = asyncio.Semaphore(max(orchestrator.config.ai.analysis_concurrency, 1))
    results: dict[str, dict] = {}
    errors: list[str] = []

    async def one(item) -> None:
        async with semaphore:
            try:
                raw = await orchestrator.ai_client.complete(system=system, user=_item_prompt(item))
                parsed = parse_json_response(raw)
            except Exception as exc:
                parsed = None
                errors.append(f"{type(exc).__name__}: {exc}"[:300])
            results[str(item.id)] = parsed if isinstance(parsed, dict) else None

    await asyncio.gather(*(one(item) for item in items))
    return results, errors


def _matched(result: dict, types: list[dict]) -> list[dict]:
    known = {item["id"] for item in types}
    out = []
    for entry in result.get("types") or []:
        if not isinstance(entry, dict):
            continue
        type_id = str(entry.get("id") or "")
        if type_id not in known or entry.get("matched") is False:
            continue
        fields = entry.get("fields")
        out.append({"id": type_id, "fields": fields if isinstance(fields, dict) else {}})
    return out


def _as_list(value) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [part.strip() for part in value.replace("；", ";").replace(";", ",").split(",") if part.strip()]
    return []


_SUMMARY_FIELD = ("机会理由", "叙事角度", "稀缺叙事核心", "新链（需要收集）", "新链(需要收集)")


def _summary_of(entries: list[dict]) -> str:
    for entry in entries:
        for key in _SUMMARY_FIELD:
            value = entry["fields"].get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:300]
    return ""


def _new_chains_of(entries: list[dict]) -> list[str]:
    out = []
    for entry in entries:
        if entry["id"] != "new-chain":
            continue
        for key in ("新链（需要收集）", "新链(需要收集)", "新链"):
            for name in _as_list(entry["fields"].get(key)):
                if name and name not in out and name not in {"无", "—", "-"}:
                    out.append(name)
    return out


def _tags_of(entries: list[dict]) -> list[str]:
    out = []
    for entry in entries:
        for tag in _as_list(entry["fields"].get("原文标签")):
            if tag not in out:
                out.append(tag)
    return out


def _plain_text(value: str) -> str:
    text = value or ""
    if "<" in text:
        from bs4 import BeautifulSoup

        text = BeautifulSoup(text, "html.parser").get_text(" ")
    return " ".join(text.split())


def _summary_text(item, entries: list[dict]) -> str:
    """The model's summary when there is one, otherwise an excerpt of the original."""
    summary = _summary_of(entries)
    if summary:
        return summary
    text = _plain_text(item.content or "")
    return text[:180] or (item.title or "")[:180]


def _content(item, entries: list[dict], types: list[dict], language: str, merged_into, none_reason: str = "") -> dict:
    """One item with every type it fits and the fields each type asked for."""
    labels = {entry["id"]: entry["name"] for entry in types}
    ids = [entry["id"] for entry in entries]
    published = item.published_at.isoformat() if item.published_at else ""
    fetched = item.fetched_at.isoformat() if item.fetched_at else ""
    return {
        "id": str(item.id),
        "title": item.title,
        "url": str(item.url),
        "source_type": str(item.source_type.value),
        "source_key": _source_key(item),
        "source_line": _source_line(item),
        "author": item.author or "",
        "published_at": published,
        "fetched_at": fetched,
        "content": (item.content or "")[:MAX_CONTENT_CHARS],
        "metadata": dict(item.metadata or {}),
        "types": ids,
        "type_labels": [labels.get(type_id, type_id) for type_id in ids],
        "analysis": {entry["id"]: entry["fields"] for entry in entries},
        "new_chains": _new_chains_of(entries),
        "tags": _tags_of(entries),
        "profile": ids[0] if ids else "",
        "profile_reason": "" if ids else none_reason,
        "profile_confidence": None,
        "score": None,
        "reason": "",
        "summary": _summary_text(item, entries),
        "threshold": None,
        "passed": bool(ids),
        "merged_into": merged_into,
        "enrichment": None,
        "language": language,
    }


class BuzzClient:
    """The small part of buzz's API this script needs: pending items and write-back."""

    def __init__(self) -> None:
        from http.cookiejar import CookieJar, DefaultCookiePolicy

        path = Path(os.getenv("BUZZ_CREDENTIALS", "/root/.config/buzz/credentials.env"))
        values: dict[str, str] = {}
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                if "=" in line and not line.strip().startswith("#"):
                    key, _, value = line.partition("=")
                    values[key.strip()] = value.strip().strip('"').strip("'")
        self.base = (os.getenv("BUZZ_BASE_URL") or values.get("BUZZ_BASE_URL") or "").rstrip("/")
        username = os.getenv("BUZZ_USERNAME") or values.get("BUZZ_USERNAME") or ""
        password = os.getenv("BUZZ_PASSWORD") or values.get("BUZZ_PASSWORD") or ""
        if not self.base or not username or not password:
            raise RuntimeError("缺少 buzz 凭据（BUZZ_CREDENTIALS）")

        class LocalPolicy(DefaultCookiePolicy):
            def return_ok_secure(self, cookie, request):
                host = urllib.parse.urlsplit(request.get_full_url()).hostname or ""
                if host in {"127.0.0.1", "localhost", "::1"}:
                    return True
                return super().return_ok_secure(cookie, request)

        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(CookieJar(policy=LocalPolicy()))
        )
        status, body = self.request("POST", "/auth/login", {"username": username, "password": password})
        if status != 200:
            raise RuntimeError(f"登录 buzz 失败：HTTP {status}")

    def request(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=120) as response:
                text = response.read().decode("utf-8", "replace")
                return response.status, (json.loads(text) if text else {})
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(text) if text else {}
            except ValueError:
                parsed = {"message": text[:300]}
            return exc.code, parsed

    def pending(self, *, days: int = 0, since: str = "", until: str = "", limit: int = 0) -> list[dict]:
        out: list[dict] = []
        cursor = ""
        while True:
            query = "/platforms/horizon/contents?classified=no&sort=fetched&limit=30"
            if days:
                query += f"&days={days}"
            if since:
                query += "&since=" + urllib.parse.quote(since)
            if until:
                query += "&until=" + urllib.parse.quote(until)
            if cursor:
                query += "&cursor=" + urllib.parse.quote(cursor)
            status, page = self.request("GET", query)
            if status != 200:
                raise RuntimeError(f"取待处理条目失败：HTTP {status}")
            rows = page.get("items") or []
            for row in rows:
                status, detail = self.request("GET", f"/platforms/horizon/contents/{row['id']}")
                if status == 200:
                    out.append(detail)
                    if limit and len(out) >= limit:
                        return out
            cursor = page.get("next_cursor") or ""
            if not cursor or not rows:
                return out

    def write_classification(self, content_id: int, entries: list[dict], item, summary: str) -> None:
        status, body = self.request(
            "POST",
            f"/platforms/horizon/contents/{content_id}/classification",
            {
                "types": [{"id": entry["id"], "matched": True, "fields": entry["fields"]} for entry in entries],
                "summary": summary,
                "none": not entries,
                "none_reason": "" if entries else "四个类型都不适用",
            },
        )
        if status != 200:
            raise RuntimeError(f"写回分类失败 {content_id}：HTTP {status} {body.get('message') or ''}")


def _parse_time(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _as_item(row: dict):
    """A pending buzz item in the small shape the prompt builders use."""
    return SimpleNamespace(
        id=str(row.get("id")),
        title=row.get("title") or "",
        url=row.get("url") or "",
        content=row.get("content") or "",
        author=row.get("author") or "",
        published_at=_parse_time(row.get("published_at")),
        source_type=SimpleNamespace(value=row.get("source_type") or "rss"),
        metadata=row.get("metadata") or {},
    )


async def _analyze_items(orchestrator, items: list, types: list[dict]):
    if not items:
        return {}, []
    system = _system_prompt(_profiles_path(orchestrator), types)
    return await _analyze_types(orchestrator, items, system)


async def run_pipeline(orchestrator, hours: int, types: list[dict], mode: str,
                       analyze_limit: int = 0, analyze_days: int = 0,
                       analyze_since: str = "", analyze_until: str = "",
                       content_id: int = 0):
    """fetch: fetch only. both: fetch, then analyse the newest N fetched.

    analyze: no fetch; analyse buzz's pending items and write the result back.
    """
    fetched = 0
    merged_items: list = []
    results: dict[str, dict] = {}
    errors: list[str] = []
    stats = {
        "mode": mode,
        "window_hours": hours,
        "analyze_limit": analyze_limit,
        "analyze_days": analyze_days,
        "analyze_since": analyze_since,
        "analyze_until": analyze_until,
        "fetched": 0,
        "analyzed": 0,
        "failed": 0,
        "written": 0,
    }

    if mode in {"fetch", "both"}:
        since = orchestrator._determine_time_window(hours)
        all_items = await orchestrator.fetch_all_sources(since)
        if orchestrator.last_fetch_report and orchestrator.last_fetch_report.all_failed:
            raise RuntimeError(orchestrator.last_fetch_report.failure_message())
        fetched = len(all_items)
        merged_items = orchestrator.merge_cross_source_duplicates(all_items)
        stats["fetched"] = fetched
        stats["written"] = fetched

    if mode == "both":
        targets = merged_items
        if analyze_limit and analyze_limit > 0:
            targets = sorted(merged_items, key=lambda item: item.published_at, reverse=True)[:analyze_limit]
        results, errors = await _analyze_items(orchestrator, targets, types)
        stats["analyzed"] = sum(1 for value in results.values() if isinstance(value, dict))
        stats["failed"] = len(targets) - stats["analyzed"]
    elif mode == "reclassify":
        client = BuzzClient()
        status, detail = client.request("GET", f"/platforms/horizon/contents/{content_id}")
        if status != 200 or not isinstance(detail, dict):
            raise RuntimeError(f"没有这条内容：{content_id}")
        item = _as_item(detail)
        results, errors = await _analyze_items(orchestrator, [item], types)
        result = results.get(item.id)
        written = 0
        if isinstance(result, dict):
            entries = _matched(result, types)
            client.write_classification(int(item.id), entries, item, _summary_text(item, entries))
            written = 1
        stats.update({"analyzed": 1 if isinstance(result, dict) else 0,
                      "failed": 0 if written else 1, "written": written,
                      "content_id": content_id, "error": errors[0] if errors else ""})
        return 0, [], results, stats
    elif mode == "analyze":
        client = BuzzClient()
        rows = client.pending(days=analyze_days, since=analyze_since, until=analyze_until, limit=analyze_limit)
        pending = [_as_item(row) for row in rows]
        results, errors = await _analyze_items(orchestrator, pending, types)
        written = 0
        for item in pending:
            result = results.get(item.id)
            if not isinstance(result, dict):
                continue
            entries = _matched(result, types)
            client.write_classification(int(item.id), entries, item, _summary_text(item, entries))
            written += 1
        stats.update({"analyzed": sum(1 for value in results.values() if isinstance(value, dict)),
                      "failed": len(pending) - written, "written": written})
        stats["pending_selected"] = len(pending)
        stats["error"] = errors[0] if errors else ""
        return 0, [], results, stats

    stats["error"] = errors[0] if errors else ""
    return fetched, merged_items, results, stats


def _run_record(recorder: AiCallRecorder, config, started_at: datetime, finished_at: datetime, status: str, stats: dict | None) -> dict:
    """The task this run was: one record with its calls' totals."""
    calls = recorder.calls
    input_tokens = sum(call["input_tokens"] for call in calls)
    output_tokens = sum(call["output_tokens"] for call in calls)
    costs = [call["cost_usd"] for call in calls]
    total_cost = round(sum(costs), 6) if costs and all(cost is not None for cost in costs) else None
    return {
        "key": started_at.strftime("%Y%m%dT%H%M%S"),
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "status": status,
        "model": config.ai.model,
        "call_count": len(calls),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": total_cost,
        "duration_ms": int((finished_at - started_at).total_seconds() * 1000),
        "stats": stats or {},
    }


def _product_of(result: dict) -> dict | None:
    """The product block one item's answer named, or None.

    A name alone is not enough: the answer has to quote the sentence that
    makes this a product, or the product would be an invention of the model.
    """
    value = result.get("product") if isinstance(result, dict) else None
    if not isinstance(value, dict):
        return None
    name = " ".join(str(value.get("name") or "").split())
    evidence = " ".join(str(value.get("evidence") or "").split())
    if not name or not evidence:
        return None
    if name.casefold() in {"ai", "agent", "defi", "稳定币", "区块链", "加密货币"}:
        return None
    chains = [str(item).strip() for item in value.get("chains") or [] if str(item).strip()]
    return {
        "name": name[:300],
        "website": str(value.get("website") or "").strip()[:1000],
        "positioning": " ".join(str(value.get("positioning") or "").split())[:1000],
        "form": str(value.get("form") or "").strip()[:32],
        "chains": chains,
        "token": str(value.get("token") or "").strip().lstrip("$")[:32],
        "evidence": evidence[:500],
    }


def _product_key(product: dict) -> str:
    """官网域名 → 代币 → 规范化名称：the same product keeps one key."""
    website = product.get("website") or ""
    if website.startswith("http"):
        host = urllib.parse.urlsplit(website).hostname or ""
        if host:
            return f"domain:{host}"
    if product.get("token"):
        return f"token:{product['token'].casefold()}"
    return "name:" + " ".join(product["name"].casefold().split())


def _product_category(product: dict) -> str:
    blob = f"{product.get('name') or ''} {product.get('positioning') or ''}".casefold()
    if product.get("chains") or product.get("token") or any(word in blob for word in WEB3_WORDS):
        return "web3"
    return "web2"


def _product_record(product: dict, item) -> dict:
    """One product as buzz stores it, plus the mention of the item that named it."""
    published = item.published_at.isoformat() if item.published_at else ""
    fetched = item.fetched_at.isoformat() if item.fetched_at else ""
    form = product["form"]
    return {
        "dedupe_key": _product_key(product),
        "name": product["name"],
        "website": product["website"],
        "positioning": product["positioning"],
        "description": product["positioning"],
        "form": form,
        "product_type": FORM_TYPES.get(form, "app"),
        "category_web": _product_category(product),
        "open_source": True if form == "仓库" else None,
        "token_symbol": product["token"],
        "chains": product["chains"],
        "discovery_source": "Horizon",
        "evidence": product["evidence"],
        "first_seen_at": published or fetched,
        "last_seen_at": published or fetched,
        "mention": {
            "external_id": str(item.id),
            "title": item.title,
            "url": str(item.url),
            "source_name": _source_line(item),
            "published_at": published,
            "fetched_at": fetched,
        },
    }


def build_payload(orchestrator, fetched: int, items: list, results: dict[str, dict], types: list[dict], language: str, hours: int) -> dict:
    """Turn the run into the payload buzz expects: every item, with the types it fits."""
    merged_into: dict[str, str] = {}
    for item in items:
        for duplicate_id in (item.metadata or {}).get("merged_item_ids") or []:
            merged_into[str(duplicate_id)] = str(item.id)

    contents = []
    for item in items:
        item_id = str(item.id)
        result = results.get(item_id) or {}
        entries = _matched(result, types)
        none_reason = str(result.get("none_reason") or "").strip()
        contents.append(_content(item, entries, types, language, merged_into.get(item_id), none_reason))
    contents = [item for item in contents if item["title"] and item["url"].startswith("http")]

    # Products the items named. One key per product; every naming item becomes
    # a mention, and the item that names it first sets first_seen_at.
    kept = {item["id"] for item in contents}
    products: dict[str, dict] = {}
    for item in items:
        if str(item.id) not in kept:
            continue
        product = _product_of(results.get(str(item.id)) or {})
        if product is None:
            continue
        record = _product_record(product, item)
        current = products.get(record["dedupe_key"])
        if current is None:
            current = {key: value for key, value in record.items() if key != "mention"}
            current["mentions"] = []
            products[record["dedupe_key"]] = current
        else:
            for key in ("name", "website", "positioning", "description", "form",
                        "product_type", "category_web", "open_source", "token_symbol"):
                if current.get(key) in (None, "") and record.get(key) not in (None, ""):
                    current[key] = record[key]
            for key in ("first_seen_at", "last_seen_at"):
                values = [value for value in (current.get(key), record.get(key)) if value]
                if values:
                    current[key] = min(values) if key == "first_seen_at" else max(values)
        current["mentions"].append(record["mention"])

    window = f"过去 {hours} 小时" if hours != 24 else "过去 24 小时"
    return {
        "channel": "horizon",
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "window": window,
        "total_fetched": fetched,
        "model_version": f"horizon-types-{language}",
        "stats": {
            "fetched": fetched,
            "analyzed": len(contents),
            "passed": sum(1 for item in contents if item["passed"]),
            "with_new_chain": sum(1 for item in contents if item["new_chains"]),
            "products": len(products),
        },
        "contents": contents,
        "products": list(products.values()),
    }


def build_payload_with_run(payload: dict, run: dict, calls: list[dict]) -> dict:
    return {**payload, "run": run, "ai_calls": calls}


def push(payload: dict, url: str, token: str) -> dict:
    body = json.dumps({"payload": payload}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "X-Buzz-Channel-Token": token},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise SystemExit(f"buzz 拒绝了这次推送：HTTP {exc.code} {detail}") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"连不上 buzz：{exc.reason}") from exc


def cache_path(data_dir: str) -> Path:
    return Path(data_dir) / "last_payload.json"


def read_cached(data_dir: str) -> dict:
    path = cache_path(data_dir)
    if not path.exists():
        raise SystemExit(f"没有缓存的载荷（{path}），先跑一次。")
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> None:
    # The token lives in Horizon's .env. When buzz starts this script from its
    # own scheduler, the environment has no BUZZ_CHANNEL_TOKEN, so the file has
    # to be read before the defaults below are resolved.
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent / ".env")

    parser = argparse.ArgumentParser(description="跑一遍 Horizon 的管线（不出日报），把全部条目推给 buzz")
    parser.add_argument("--config", default=os.getenv("HORIZON_CONFIG", "data/config.json"))
    parser.add_argument("--data-dir", default=os.getenv("HORIZON_DATA_DIR", "data"))
    parser.add_argument("--hours", type=int, default=None, help="采集窗口的小时数，默认用配置里的值")
    parser.add_argument("--mode", choices=["fetch", "both", "analyze", "reclassify"], default="both",
                        help="只抓取 / 抓取并分析 / 只分析")
    parser.add_argument("--analyze-limit", type=int, default=0, help="抓取并分析：只分析最新 N 条；0 为全部")
    parser.add_argument("--analyze-days", type=int, default=0, help="只分析：最近 N 天")
    parser.add_argument("--analyze-since", default="", help="只分析：起始日期 YYYY-MM-DD")
    parser.add_argument("--analyze-until", default="", help="只分析：截止日期 YYYY-MM-DD（含当天）")
    parser.add_argument("--content-id", type=int, default=0, help="重新分类：buzz 条目 id")
    parser.add_argument("--language", default="zh", help="富化内容用哪种语言，默认中文")
    parser.add_argument("--url", default=os.getenv("BUZZ_DIGEST_URL", "http://127.0.0.1:8000/channels/horizon/digest"))
    parser.add_argument("--token", default=os.getenv("BUZZ_CHANNEL_TOKEN", ""))
    parser.add_argument("--dry-run", action="store_true", help="只打印载荷，不推送")
    parser.add_argument(
        "--repush",
        action="store_true",
        help="不重跑管线，直接把上一次缓存的载荷再推一次",
    )
    args = parser.parse_args()

    # Held for the whole process; released automatically when it exits.
    run_lock = _acquire_run_lock(args.data_dir)

    token = args.token
    if not token and not args.dry_run:
        raise SystemExit("没有 BUZZ_CHANNEL_TOKEN，推送会被 buzz 拒绝。")

    if args.repush:
        payload = read_cached(args.data_dir)
        result = push(payload, args.url, token)
        print(f"已重推缓存的载荷：{json.dumps(result, ensure_ascii=False)}")
        return

    root = _add_repo_to_path()
    # Horizon's profile directory is a relative path; stand in the checkout
    # before loading anything that resolves against it.
    os.chdir(root)

    from src.collection_window import collection_hours
    from src.orchestrator import HorizonOrchestrator
    from src.storage.manager import StorageManager

    storage = StorageManager(data_dir=args.data_dir, config_path=args.config)
    config = storage.load_config()
    hours = collection_hours(config.collection.time_window_hours, args.hours)
    orchestrator = HorizonOrchestrator(config, storage)
    types = _load_types(Path(config.processing.profiles_dir))

    # Every model call this run makes is recorded with its stage, tokens,
    # cost and duration; the run becomes one task in buzz's task log.
    recorder = AiCallRecorder(
        config.ai.price_input_usd_per_mtok,
        config.ai.price_output_usd_per_mtok,
    )
    _record_usage_into_sink()
    recorder.wrap(orchestrator.ai_client, config.ai.model)

    started_at = datetime.now(timezone.utc)
    status = "succeeded"
    failure: Exception | None = None
    payload: dict = {}
    try:
        fetched, items, results, stats = asyncio.run(
            run_pipeline(
                orchestrator, hours, types, args.mode,
                analyze_limit=args.analyze_limit,
                analyze_days=args.analyze_days,
                analyze_since=args.analyze_since,
                analyze_until=args.analyze_until,
                content_id=args.content_id,
            )
        )
        payload = build_payload(orchestrator, fetched, items, results, types, args.language, hours)
        payload["stats"] = {**payload.get("stats", {}), **stats}
        if stats.get("failed"):
            status = "failed" if not stats.get("analyzed") else "partial"
    except Exception as exc:
        # A failed run is still a task: push its log, then exit non-zero.
        status = "failed"
        failure = exc
        payload = {
            "channel": "horizon",
            "date": started_at.strftime("%Y-%m-%d"),
            "window": f"过去 {hours} 小时",
            "total_fetched": 0,
            "model_version": f"horizon-pipeline-{args.language}",
            "stats": {"mode": args.mode, "error": f"{type(exc).__name__}: {exc}"[:300]},
            "contents": [],
        }
    finished_at = datetime.now(timezone.utc)
    run = _run_record(recorder, config, started_at, finished_at, status, payload.get("stats"))
    payload = build_payload_with_run(payload, run, recorder.calls)

    if not payload["contents"] and status == "succeeded" and args.mode not in {"analyze", "reclassify"}:
        # 这一轮什么都没抓到。不推：buzz 那边不会多出一份空记录。
        print("这轮没有条目，不推送。")
        return
    # 存一份，重推时不用再抓一遍再分析一遍。
    cache_path(args.data_dir).write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    if args.dry_run:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    result = push(payload, args.url, token)
    print(f"已推送：{json.dumps(result, ensure_ascii=False)}")
    if failure is not None:
        raise failure


if __name__ == "__main__":
    main()
