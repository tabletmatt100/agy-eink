#!/usr/bin/env python3
"""
Local HTTP/SSE bridge between the agy-eink web UI and the local `agy` CLI.
Zero external dependencies (Python 3 standard library only).

Usage:
    python3 bridge.py [--host 127.0.0.1] [--port 8765] [--cwd /path]
"""

import argparse
import hmac
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import uuid
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

APP_DIR = Path(__file__).resolve().parent
DEFAULT_CWD = os.getcwd()
BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"
SHORT_TITLES_CACHE_PATH = Path.home() / ".cache" / "agy-eink-short-titles.json"
TOKEN_PATH = Path.home() / ".cache" / "agy-eink-token"
SECRETS_PATH = Path.home() / ".secrets"
DEFAULT_ALLOWED_ORIGINS = {
    "https://tabletmatt100.github.io",
}
GEMINI_MODELS = ("gemini-flash-lite-latest", "gemini-2.5-flash-lite", "gemini-flash-latest")
DEFAULT_MODEL = "gemini-4-neon-medium"
MODEL_ID_RE = re.compile(r"^[a-zA-Z0-9._-]{1,100}$")
FALLBACK_MODELS = [
    {"id": "gemini-4-neon-medium", "label": "Gemini 4 Neon (Medium)"},
    {"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"},
    {"id": "gemini-4-neon-xhigh", "label": "Gemini 4 Neon (XHigh)"},
    {"id": "gemini-4-neon-low", "label": "Gemini 4 Neon (Low)"},
    {"id": "gemini-4-carbon-medium", "label": "Gemini 4 Carbon (Medium)"},
    {"id": "gemini-4-carbon-high", "label": "Gemini 4 Carbon (High)"},
    {"id": "gemini-4-carbon-low", "label": "Gemini 4 Carbon (Low)"},
    {"id": "gemini-4-hydrogen-medium", "label": "Gemini 4 Hydrogen (Medium)"},
    {"id": "gemini-4-hydrogen-high", "label": "Gemini 4 Hydrogen (High)"},
    {"id": "gemini-4-hydrogen-xhigh", "label": "Gemini 4 Hydrogen (XHigh)"},
    {"id": "gemini-4-hydrogen-low", "label": "Gemini 4 Hydrogen (Low)"},
    {"id": "gemini-pro-orchestrator-neon", "label": "Orchestrator (Neon)"},
    {"id": "gemini-pro-orchestrator", "label": "Orchestrator (Carbon)"},
    {"id": "gemini-pro-orchestrator-argon", "label": "Orchestrator (Argon)"},
    {"id": "claude-opus-5-5-medium", "label": "Claude Opus 5.5 (Medium)"},
    {"id": "claude-opus-5-5-high", "label": "Claude Opus 5.5 (High)"},
    {"id": "claude-opus-5-5-low", "label": "Claude Opus 5.5 (Low)"},
    {"id": "claude-sonnet-5-5-medium", "label": "Claude Sonnet 5.5 (Medium)"},
    {"id": "claude-sonnet-5-5-high", "label": "Claude Sonnet 5.5 (High)"},
    {"id": "claude-sonnet-5-5-low", "label": "Claude Sonnet 5.5 (Low)"},
]
UNTITLED_VALUES = {"", "(untitled)", "untitled"}

SHORT_TITLES_LOCK = threading.Lock()
SHORT_TITLES_CACHE: dict[str, dict[str, str]] = {}
SHORT_TITLES_IN_FLIGHT: set[str] = set()
SHORT_TITLES_SEMAPHORE = threading.Semaphore(3)
FIRST_PROMPT_CACHE: dict[str, str] = {}
MODELS_LOCK = threading.Lock()
MODELS_CACHE: list[dict[str, str]] = []
MODELS_CACHE_TS = 0.0
MODELS_CACHE_TTL = 600.0
CONV_LAST_MODEL: dict[str, str] = {}

CONV_LIST_RE = re.compile(
    r"^([0-9a-fA-F-]{36})\s+([0-9.]+\s+[A-Za-z]+)\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+(\S+)\s*(.*)$"
)
USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>")
UI_NOTE_RE = re.compile(r"^\[UI note:[\s\S]*?\]\s*")
CONV_ID_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")


def clean_user_text(raw: str) -> str:
    if not raw:
        return ""
    m = USER_REQ_RE.search(raw)
    text = m.group(1) if m else raw
    text = UI_NOTE_RE.sub("", text.lstrip())
    return text.strip()


def format_local_time(iso_str: str) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%H:%M")
    except Exception:
        return ""


def get_transcript_path(conv_id: str, prefer_full: bool = True) -> Path | None:
    logs_dir = BRAIN_DIR / conv_id / ".system_generated" / "logs"
    names = ("transcript_full.jsonl", "transcript.jsonl") if prefer_full else ("transcript.jsonl", "transcript_full.jsonl")
    for name in names:
        p = logs_dir / name
        if p.is_file():
            return p
    return None


def extract_first_user_title(conv_id: str) -> str:
    p = get_transcript_path(conv_id, prefer_full=False)
    if not p:
        return ""
    try:
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"USER_INPUT"' not in line:
                    continue
                obj = json.loads(line)
                if obj.get("type") == "USER_INPUT" and obj.get("source") == "USER_EXPLICIT":
                    cleaned = clean_user_text(obj.get("content", ""))
                    if cleaned:
                        first_line = cleaned.splitlines()[0].strip()
                        return first_line[:80] + ("…" if len(first_line) > 80 else "")
    except Exception:
        pass
    return ""


def search_transcript_snippet(conv_id: str, q_lower: str) -> str:
    p = get_transcript_path(conv_id, prefer_full=False)
    if not p:
        return ""
    try:
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if q_lower not in line.lower():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                t = obj.get("type", "")
                if t == "USER_INPUT" and obj.get("source") == "USER_EXPLICIT":
                    text = clean_user_text(obj.get("content", ""))
                elif t == "PLANNER_RESPONSE":
                    text = (obj.get("content") or "").strip()
                else:
                    continue
                idx = text.lower().find(q_lower)
                if idx != -1:
                    start = max(0, idx - 30)
                    end = min(len(text), idx + len(q_lower) + 60)
                    snippet = " ".join(text[start:end].split())
                    if start > 0:
                        snippet = "…" + snippet
                    if end < len(text):
                        snippet = snippet + "…"
                    return snippet
    except Exception:
        pass
    return ""


def is_untitled(title: str) -> bool:
    t = (title or "").strip()
    return t.lower() in UNTITLED_VALUES or t.startswith("[UI note:")


def format_prompt_as_title(prompt: str) -> str:
    cleaned = clean_user_text(prompt)
    if not cleaned:
        return ""
    first_line = cleaned.splitlines()[0].strip()
    return first_line[:80] + ("…" if len(first_line) > 80 else "")


def _load_short_titles_cache() -> None:
    if not SHORT_TITLES_CACHE_PATH.is_file():
        return
    try:
        data = json.loads(SHORT_TITLES_CACHE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            with SHORT_TITLES_LOCK:
                for k, v in data.items():
                    if isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("short"), str) and v["short"].strip():
                        SHORT_TITLES_CACHE[k] = {"short": v["short"].strip(), "source": str(v.get("source") or "")}
    except Exception:
        pass


def _save_short_titles_cache() -> None:
    try:
        SHORT_TITLES_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with SHORT_TITLES_LOCK:
            payload = json.dumps(SHORT_TITLES_CACHE, ensure_ascii=False, indent=2)
        tmp = SHORT_TITLES_CACHE_PATH.with_suffix(".tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, SHORT_TITLES_CACHE_PATH)
    except Exception:
        pass


def get_gemini_api_key() -> str:
    key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if key:
        return key
    if SECRETS_PATH.is_file():
        try:
            for line in SECRETS_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export "):].strip()
                for var in ("GEMINI_API_KEY=", "GOOGLE_API_KEY="):
                    if line.startswith(var):
                        val = line[len(var):].strip()
                        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                            val = val[1:-1]
                        if val:
                            return val
        except Exception:
            pass
    return ""


def _sanitize_short_title(raw: str) -> str:
    if not raw:
        return ""
    line = ""
    for part in raw.splitlines():
        part = part.strip()
        if part:
            line = part
            break
    if not line:
        return ""
    line = re.sub(r"[*_`#\"'“”‘’]+", "", line)
    line = re.sub(r"^[\-\u2022\d.\s:]+", "", line)
    line = re.sub(r"[.!?:,;]+$", "", line).strip()
    words = [w for w in line.split() if w][:2]
    if not words:
        return ""
    result = " ".join(words)
    if result == result.lower():
        result = result.title()
    return result[:24].strip()


def generate_short_title_gemini(source_text: str) -> str:
    api_key = get_gemini_api_key()
    clean_src = clean_user_text(source_text)
    if not api_key or not clean_src:
        return ""
    prompt_text = (
        "Summarize this chat topic in 1 or 2 short words "
        "(Title Case, plain text only, no quotes, no punctuation). "
        "Examples: CSS Scrolling, Git Login, Math Proof, Termux Colors.\n\n"
        f"Topic: {clean_src[:400]}"
    )
    body = json.dumps(
        {
            "contents": [{"parts": [{"text": prompt_text}]}],
            "generationConfig": {"maxOutputTokens": 16, "temperature": 0.1},
        }
    ).encode("utf-8")

    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            candidates = data.get("candidates") or []
            if not candidates:
                continue
            parts = (candidates[0].get("content") or {}).get("parts") or []
            raw_text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
            short = _sanitize_short_title(raw_text)
            if short:
                return short
        except Exception:
            continue
    return ""


def get_cached_short_title(conv_id: str) -> str:
    with SHORT_TITLES_LOCK:
        entry = SHORT_TITLES_CACHE.get(conv_id)
        return entry["short"] if entry else ""


def request_short_title_async(conv_id: str, source_text: str, on_done=None) -> bool:
    if not conv_id or not source_text or is_untitled(source_text):
        return False
    with SHORT_TITLES_LOCK:
        existing = SHORT_TITLES_CACHE.get(conv_id)
        if existing and existing.get("short"):
            cached = existing["short"]
            if on_done:
                try:
                    on_done(cached)
                except Exception:
                    pass
            return False
        if conv_id in SHORT_TITLES_IN_FLIGHT:
            return True
        if not get_gemini_api_key():
            return False
        SHORT_TITLES_IN_FLIGHT.add(conv_id)

    def _worker() -> None:
        short = ""
        try:
            with SHORT_TITLES_SEMAPHORE:
                short = generate_short_title_gemini(source_text)
            if short:
                with SHORT_TITLES_LOCK:
                    SHORT_TITLES_CACHE[conv_id] = {"short": short, "source": source_text[:120]}
                _save_short_titles_cache()
        finally:
            with SHORT_TITLES_LOCK:
                SHORT_TITLES_IN_FLIGHT.discard(conv_id)
        if short and on_done:
            try:
                on_done(short)
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True).start()
    return True


_load_short_titles_cache()


def list_models(force_refresh: bool = False) -> list[dict[str, str]]:
    global MODELS_CACHE, MODELS_CACHE_TS
    now = time.time()
    with MODELS_LOCK:
        if not force_refresh and MODELS_CACHE and (now - MODELS_CACHE_TS) < MODELS_CACHE_TTL:
            return list(MODELS_CACHE)

    parsed: list[dict[str, str]] = []
    try:
        res = subprocess.run(
            ["agy", "models"],
            capture_output=True,
            text=True,
            timeout=12,
        )
        for raw_line in res.stdout.splitlines():
            line = raw_line.split("\r")[-1].strip()
            if not line:
                continue
            if "\t" in line:
                mid, label = line.split("\t", 1)
            else:
                parts = re.split(r"\s{2,}", line, maxsplit=1)
                if len(parts) != 2:
                    continue
                mid, label = parts
            mid = mid.strip()
            label = label.strip()
            if mid and label and MODEL_ID_RE.match(mid):
                parsed.append({"id": mid, "label": label})
    except Exception:
        pass

    if parsed:
        with MODELS_LOCK:
            MODELS_CACHE = parsed
            MODELS_CACHE_TS = time.time()
        return list(parsed)

    with MODELS_LOCK:
        if MODELS_CACHE:
            return list(MODELS_CACHE)
    return list(FALLBACK_MODELS)


def pick_default_model(models: list[dict[str, str]]) -> str:
    ids = {m["id"] for m in models}
    if DEFAULT_MODEL in ids:
        return DEFAULT_MODEL
    for m in models:
        if "neon" in m["id"].lower():
            return m["id"]
    return models[0]["id"] if models else DEFAULT_MODEL


def list_conversations(query: str = "", limit: int = 50) -> list[dict]:
    items: list[dict] = []
    try:
        res = subprocess.run(
            ["agy", "conversations", "list", "--limit", "0", "--sort", "age"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        for line in res.stdout.splitlines():
            m = CONV_LIST_RE.match(line.strip())
            if not m:
                continue
            conv_id, size, modified, status, title = m.groups()
            title = title.strip()
            cached_prompt = FIRST_PROMPT_CACHE.get(conv_id, "")
            if is_untitled(title):
                clean_title = format_prompt_as_title(cached_prompt) if cached_prompt else ""
                if not clean_title:
                    clean_title = extract_first_user_title(conv_id)
                if clean_title:
                    title = clean_title
                else:
                    title = ""
            short_title = get_cached_short_title(conv_id)
            items.append(
                {
                    "id": conv_id,
                    "size": size,
                    "modified": modified,
                    "status": status,
                    "title": title or conv_id[:8],
                    "short_title": short_title,
                    "snippet": "",
                }
            )
    except Exception:
        pass

    # Most recently modified first
    items.sort(key=lambda x: x["modified"], reverse=True)

    # Trigger background 1-2 word Gemini summaries for the most recent conversations
    for item in items[:24]:
        if not item["short_title"] and item["title"] != item["id"][:8] and not is_untitled(item["title"]):
            src = FIRST_PROMPT_CACHE.get(item["id"]) or item["title"]
            request_short_title_async(item["id"], src)

    q_lower = query.strip().lower()
    if q_lower:
        filtered: list[dict] = []
        for item in items:
            if (
                q_lower in item["title"].lower()
                or q_lower in (item.get("short_title") or "").lower()
                or q_lower in item["id"].lower()
            ):
                filtered.append(item)
            else:
                snippet = search_transcript_snippet(item["id"], q_lower)
                if snippet:
                    item["snippet"] = snippet
                    filtered.append(item)
            if len(filtered) >= limit:
                break
        return filtered

    return items[:limit]


def read_transcript_thoughts(conv_id: str) -> list[tuple[int, str]]:
    if not CONV_ID_RE.match(conv_id):
        return []
    p = get_transcript_path(conv_id, prefer_full=True)
    if not p:
        return []
    out: list[tuple[int, str]] = []
    try:
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for raw_line in f:
                if '"PLANNER_RESPONSE"' not in raw_line or '"thinking"' not in raw_line:
                    continue
                try:
                    obj = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") != "PLANNER_RESPONSE":
                    continue
                thinking = (obj.get("thinking") or "").strip()
                if thinking:
                    out.append((int(obj.get("step_index") or 0), thinking))
    except Exception:
        pass
    return out


def unwrap_tool_args(args: dict | None) -> dict:
    if not isinstance(args, dict):
        return {}
    out = {}
    for k, v in args.items():
        if isinstance(v, str) and len(v) >= 2 and v[0] == '"' and v[-1] == '"':
            try:
                out[k] = json.loads(v)
                continue
            except Exception:
                pass
        out[k] = v
    return out


def merge_unresponded_turns(messages: list[dict]) -> list[dict]:
    """Merge consecutive user/tool turns until the LLM actually responds with text."""
    merged: list[dict] = []
    pending_user: dict | None = None
    pending_bot: dict | None = None

    def flush() -> None:
        nonlocal pending_user, pending_bot
        if pending_user is not None:
            merged.append(pending_user)
        if pending_bot is not None:
            for idx, t in enumerate(pending_bot["tools"]):
                t["step_index"] = idx
            merged.append(pending_bot)
        pending_user = None
        pending_bot = None

    def join_user_text(a: str, b: str) -> str:
        a = (a or "").strip()
        b = (b or "").strip()
        if not a:
            return b
        if not b:
            return a
        last_chunk = a.split("\n\n")[-1].strip()
        if last_chunk == b:
            return a
        return f"{a}\n\n{b}"

    for msg in messages:
        role = msg.get("role")
        if role == "user":
            if pending_bot is not None and (pending_bot.get("text") or "").strip():
                flush()
                pending_user = dict(msg)
            else:
                if pending_user is None:
                    pending_user = dict(msg)
                else:
                    pending_user["text"] = join_user_text(pending_user.get("text", ""), msg.get("text", ""))
        elif role == "assistant":
            tools = [dict(t) for t in (msg.get("tools") or [])]
            if pending_bot is None:
                pending_bot = {**msg, "tools": tools}
            else:
                pending_bot["tools"].extend(tools)
                new_thinking = (msg.get("thinking") or "").strip()
                if new_thinking:
                    cur_thinking = (pending_bot.get("thinking") or "").strip()
                    pending_bot["thinking"] = f"{cur_thinking}\n\n{new_thinking}" if cur_thinking else new_thinking
                new_text = (msg.get("text") or "").strip()
                if new_text:
                    cur_text = (pending_bot.get("text") or "").strip()
                    pending_bot["text"] = f"{cur_text}\n\n{new_text}" if cur_text else new_text
                if msg.get("time"):
                    pending_bot["time"] = msg["time"]
                if msg.get("duration"):
                    pending_bot["duration"] = msg["duration"]
                pending_bot["status"] = msg.get("status", "")
                pending_bot["error"] = msg.get("error", "")

    flush()
    return merged


def load_conversation(conv_id: str) -> dict | None:
    if not CONV_ID_RE.match(conv_id):
        return None
    p = get_transcript_path(conv_id, prefer_full=True)
    if not p:
        return None

    messages: list[dict] = []
    current_user: dict | None = None
    current_bot: dict | None = None
    pending_tools: list[dict] = []
    first_user_title = ""
    last_model = ""

    with p.open("r", encoding="utf-8", errors="replace") as f:
        for raw_line in f:
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                obj = json.loads(raw_line)
            except json.JSONDecodeError:
                continue

            step_type = obj.get("type", "")
            step_idx = obj.get("step_index") or 0
            ts = format_local_time(obj.get("created_at", ""))

            if step_type == "USER_INPUT" and obj.get("source") == "USER_EXPLICIT":
                text = clean_user_text(obj.get("content", ""))
                if not text:
                    continue
                if not first_user_title:
                    first_line = text.splitlines()[0].strip()
                    first_user_title = first_line[:80]
                if current_user is not None and (current_bot is None or not current_bot["text"].strip()):
                    # Previous turn had no LLM text response: merge into the same user message & keep tools
                    current_user["text"] = (current_user["text"] + "\n\n" + text).strip()
                    pending_tools = []
                else:
                    current_user = {"role": "user", "text": text, "time": ts}
                    messages.append(current_user)
                    current_bot = None
                    pending_tools = []
            elif step_type == "PLANNER_RESPONSE":
                step_model = (obj.get("model") or "").strip()
                if step_model and MODEL_ID_RE.match(step_model):
                    last_model = step_model
                content = (obj.get("content") or "").strip()
                thinking = (obj.get("thinking") or "").strip()
                tool_calls = obj.get("tool_calls") or []
                if not content and not tool_calls and not thinking:
                    continue
                if current_bot is None:
                    current_bot = {
                        "role": "assistant",
                        "text": "",
                        "thinking": "",
                        "time": ts,
                        "duration": "",
                        "tools": [],
                        "status": "",
                        "error": "",
                    }
                    messages.append(current_bot)
                if thinking:
                    if current_bot["thinking"]:
                        current_bot["thinking"] += "\n\n" + thinking
                    else:
                        current_bot["thinking"] = thinking
                for idx, tc in enumerate(tool_calls):
                    if not isinstance(tc, dict):
                        continue
                    tool_entry = {
                        "step_index": step_idx * 100 + idx,
                        "name": tc.get("name") or "tool",
                        "state": "DONE",
                        "parameters": unwrap_tool_args(tc.get("args")),
                        "output": "",
                        "duration_seconds": None,
                    }
                    current_bot["tools"].append(tool_entry)
                    pending_tools.append(tool_entry)
                if content:
                    if current_bot["text"]:
                        current_bot["text"] += "\n\n" + content
                    else:
                        current_bot["text"] = content
                    if ts:
                        current_bot["time"] = ts
            elif step_type == "GENERIC":
                content = obj.get("content")
                if pending_tools and isinstance(content, str):
                    tool_entry = pending_tools.pop(0)
                    if len(content) > 6000:
                        content = content[:6000] + "\n... [truncated]"
                    tool_entry["output"] = content

    if not last_model:
        last_model = CONV_LAST_MODEL.get(conv_id, "")
    elif conv_id not in CONV_LAST_MODEL:
        CONV_LAST_MODEL[conv_id] = last_model

    return {
        "id": conv_id,
        "title": first_user_title or conv_id[:8],
        "model": last_model,
        "messages": merge_unresponded_turns(messages),
    }


RUNS_LOCK = threading.Lock()
RUNS_BY_ID: dict[str, "ChatRun"] = {}
RUNS_BY_CONV: dict[str, "ChatRun"] = {}
RUN_RETENTION_SECONDS = 600


class ChatRun:
    """Runs `agy` in a background thread so page refreshes/disconnects don't kill it."""

    def __init__(
        self,
        cmd: list[str],
        cwd: str,
        first_prompt: str,
        conv_id: str = "",
        initial_prompt: str = "",
        model: str = "",
    ) -> None:
        self.run_id = uuid.uuid4().hex
        self.cmd = cmd
        self.cwd = cwd
        self.first_prompt = first_prompt
        self.conv_id = conv_id
        self.initial_prompt = initial_prompt
        self.model = model
        if conv_id and model:
            CONV_LAST_MODEL[conv_id] = model
        self._title_triggered = False
        self.events: list[tuple[str, dict]] = []
        self.pending_queue: list[dict[str, str]] = []
        self.turn_index = 0
        self.accepting_queue = True
        self.subscribers: set[queue.Queue] = set()
        self.lock = threading.Lock()
        self.done = False
        self.stopped = False
        self.proc: subprocess.Popen | None = None
        self.started_at = time.time()
        self.finished_at: float | None = None

    def _register_conv(self, conv_id: str) -> None:
        if not conv_id:
            return
        self.conv_id = conv_id
        if self.model:
            CONV_LAST_MODEL[conv_id] = self.model
        with RUNS_LOCK:
            RUNS_BY_CONV[conv_id] = self
        if self.initial_prompt and not self._title_triggered:
            self._title_triggered = True
            FIRST_PROMPT_CACHE[conv_id] = self.initial_prompt
            fallback_title = format_prompt_as_title(self.initial_prompt)
            cached_short = get_cached_short_title(conv_id)
            self._emit(
                "title",
                {
                    "conversation_id": conv_id,
                    "title": fallback_title,
                    "short_title": cached_short,
                },
            )
            if not cached_short:
                request_short_title_async(
                    conv_id,
                    self.initial_prompt,
                    on_done=lambda short: self._emit(
                        "title",
                        {
                            "conversation_id": conv_id,
                            "title": fallback_title,
                            "short_title": short,
                        },
                    ),
                )

    def _emit(self, event_name: str, payload: dict, record: bool = True) -> None:
        item = (event_name, payload)
        with self.lock:
            if record:
                self.events.append(item)
            subs = list(self.subscribers)
        for q in subs:
            q.put(item)

    def _reset_backlog_for_turn(self) -> None:
        with self.lock:
            base: list[tuple[str, dict]] = [
                ("run", {"run_id": self.run_id, "conversation_id": self.conv_id}),
            ]
            if self.conv_id:
                base.append(("init", {"conversation_id": self.conv_id, "run_id": self.run_id}))
            self.events = base

    def enqueue(self, text: str) -> dict[str, str] | None:
        clean = (text or "").strip()
        if not clean:
            return None
        with self.lock:
            if self.done or self.stopped or not self.accepting_queue:
                return None
            item = {"id": uuid.uuid4().hex[:8], "text": clean}
            self.pending_queue.append(item)
            qlen = len(self.pending_queue)
        self._emit(
            "queued",
            {
                "run_id": self.run_id,
                "conversation_id": self.conv_id,
                "queue_id": item["id"],
                "prompt": clean,
                "queue_length": qlen,
            },
            record=False,
        )
        return item

    def _finish(self) -> None:
        with self.lock:
            self.done = True
            self.accepting_queue = False
            self.pending_queue.clear()
            self.finished_at = time.time()
            subs = list(self.subscribers)
        for q in subs:
            q.put(None)

    def subscribe(self, after_index: int = 0) -> tuple[list[tuple[str, dict]], queue.Queue | None]:
        with self.lock:
            backlog = list(self.events[after_index:])
            if not self.done and self.pending_queue:
                qlen = len(self.pending_queue)
                for item in self.pending_queue:
                    backlog.append(
                        (
                            "queued",
                            {
                                "run_id": self.run_id,
                                "conversation_id": self.conv_id,
                                "queue_id": item["id"],
                                "prompt": item["text"],
                                "queue_length": qlen,
                            },
                        )
                    )
            if self.done:
                return backlog, None
            q: queue.Queue = queue.Queue()
            self.subscribers.add(q)
            return backlog, q

    def unsubscribe(self, q: queue.Queue | None) -> None:
        if q is None:
            return
        with self.lock:
            self.subscribers.discard(q)

    def stop(self) -> bool:
        with self.lock:
            if self.done:
                return False
            self.stopped = True
            self.accepting_queue = False
            self.pending_queue.clear()
            proc = self.proc
        if proc and proc.stdin and not proc.stdin.closed:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

            def _force_kill() -> None:
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass

            threading.Thread(target=_force_kill, daemon=True).start()
        return True

    def start(self) -> None:
        with RUNS_LOCK:
            RUNS_BY_ID[self.run_id] = self
            if self.conv_id:
                RUNS_BY_CONV[self.conv_id] = self
        threading.Thread(target=self._worker, daemon=True).start()

    @staticmethod
    def _write_user_message(proc: subprocess.Popen, content: str) -> None:
        assert proc.stdin is not None
        msg = {"event": "user", "message": {"content": content}}
        proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def _worker(self) -> None:
        self._emit("run", {"run_id": self.run_id, "conversation_id": self.conv_id, "model": self.model})
        seen_thinking_steps = {idx for idx, _ in read_transcript_thoughts(self.conv_id)} if self.conv_id else set()
        native_thinking_steps: set[int] = set()

        def emit_new_transcript_thoughts() -> None:
            if not self.conv_id:
                return
            for idx, thought in read_transcript_thoughts(self.conv_id):
                if idx in seen_thinking_steps or idx in native_thinking_steps:
                    continue
                seen_thinking_steps.add(idx)
                self._emit(
                    "step",
                    {
                        "conversation_id": self.conv_id,
                        "step_index": idx,
                        "step_type": "thinking",
                        "state": "DONE",
                        "text_delta": "",
                        "thinking_delta": thought,
                        "tool_name": "",
                        "tool_info": None,
                        "duration_seconds": None,
                    },
                )

        proc = None
        try:
            proc = subprocess.Popen(
                self.cmd,
                cwd=self.cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            with self.lock:
                self.proc = proc
                already_stopped = self.stopped
            if already_stopped:
                if proc.stdin and not proc.stdin.closed:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                if proc.poll() is None:
                    proc.terminate()
            else:
                self._write_user_message(proc, self.first_prompt)

            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue

                ev = obj.get("event", "")
                if ev == "init":
                    cid = obj.get("conversation_id", "")
                    if cid:
                        self._register_conv(cid)
                    self._emit("init", {"conversation_id": self.conv_id, "run_id": self.run_id, "model": self.model})
                elif ev == "step_update":
                    su = obj.get("step_update") or {}
                    cid = su.get("conversation_id", "")
                    if cid:
                        self._register_conv(cid)
                    if su.get("thinking_delta") and su.get("step_index") is not None:
                        native_thinking_steps.add(int(su["step_index"]))
                    payload = {
                        "conversation_id": cid or self.conv_id,
                        "step_index": su.get("step_index"),
                        "step_type": su.get("step_type", ""),
                        "state": su.get("state", ""),
                        "text_delta": su.get("text_delta", ""),
                        "thinking_delta": su.get("thinking_delta", ""),
                        "tool_name": su.get("tool_name", ""),
                        "tool_info": su.get("tool_info"),
                        "duration_seconds": su.get("duration_seconds"),
                    }
                    self._emit("step", payload)
                    if su.get("state") == "DONE" or su.get("step_type") == "tool":
                        emit_new_transcript_thoughts()
                elif ev == "result":
                    res = obj.get("result") or {}
                    cid = res.get("conversation_id", "")
                    if cid:
                        self._register_conv(cid)
                    emit_new_transcript_thoughts()
                    with self.lock:
                        if not self.stopped and self.pending_queue:
                            next_item = self.pending_queue.pop(0)
                            remaining = len(self.pending_queue)
                        else:
                            next_item = None
                            remaining = 0
                            self.accepting_queue = False
                    result_payload = {
                        "conversation_id": cid or self.conv_id,
                        "status": res.get("status", ""),
                        "response": res.get("response", ""),
                        "duration_seconds": res.get("duration_seconds"),
                        "turn_index": self.turn_index,
                        "has_more": next_item is not None,
                    }
                    if not self.stopped:
                        self._emit("done", result_payload)
                    if next_item is not None:
                        self.turn_index += 1
                        self._reset_backlog_for_turn()
                        self._emit(
                            "turn_start",
                            {
                                "run_id": self.run_id,
                                "conversation_id": self.conv_id,
                                "turn_index": self.turn_index,
                                "queue_id": next_item["id"],
                                "prompt": next_item["text"],
                                "remaining_queue": remaining,
                            },
                            record=False,
                        )
                        try:
                            self._write_user_message(proc, next_item["text"])
                        except OSError:
                            with self.lock:
                                self.accepting_queue = False
                                self.pending_queue.clear()
                            break
                    else:
                        if proc.stdin and not proc.stdin.closed:
                            try:
                                proc.stdin.close()
                            except OSError:
                                pass

            rc = proc.wait()
            emit_new_transcript_thoughts()
            if self.stopped:
                self._emit("stopped", {"run_id": self.run_id, "conversation_id": self.conv_id})
            else:
                if rc != 0:
                    stderr_text = proc.stderr.read().strip() if proc.stderr else ""
                    self._emit("error", {"error": stderr_text or f"agy exited with code {rc}"})
        except FileNotFoundError:
            self._emit("error", {"error": "`agy` binary not found in PATH"})
        except Exception as exc:
            self._emit("error", {"error": str(exc)})
        finally:
            if proc and proc.stdin and not proc.stdin.closed:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            self._finish()


def cleanup_old_runs() -> None:
    now = time.time()
    with RUNS_LOCK:
        stale_ids = [
            rid
            for rid, r in RUNS_BY_ID.items()
            if r.done and r.finished_at and (now - r.finished_at) > RUN_RETENTION_SECONDS
        ]
        for rid in stale_ids:
            r = RUNS_BY_ID.pop(rid, None)
            if r and r.conv_id and RUNS_BY_CONV.get(r.conv_id) is r:
                RUNS_BY_CONV.pop(r.conv_id, None)


def get_run(ident: str) -> ChatRun | None:
    if not ident:
        return None
    with RUNS_LOCK:
        return RUNS_BY_ID.get(ident) or RUNS_BY_CONV.get(ident)


def get_active_run_for_conv(conv_id: str) -> ChatRun | None:
    if not conv_id:
        return None
    with RUNS_LOCK:
        r = RUNS_BY_CONV.get(conv_id)
        if r and not r.done:
            return r
    return None


def list_active_runs() -> list[dict]:
    with RUNS_LOCK:
        return [
            {
                "run_id": r.run_id,
                "conversation_id": r.conv_id,
                "running": not r.done,
            }
            for r in RUNS_BY_ID.values()
            if not r.done
        ]


def load_or_create_token(explicit_token: str = "") -> str:
    tok = (explicit_token or os.environ.get("AGY_EINK_TOKEN") or "").strip()
    if tok:
        return tok
    if TOKEN_PATH.is_file():
        try:
            existing = TOKEN_PATH.read_text(encoding="utf-8").strip()
            if existing:
                return existing
        except Exception:
            pass
    tok = secrets.token_hex(32)
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(TOKEN_PATH), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(tok + "\n")
    try:
        os.chmod(TOKEN_PATH, 0o600)
    except OSError:
        pass
    return tok


def send_cors_headers(handler: BaseHTTPRequestHandler) -> None:
    origin = (handler.headers.get("Origin") or "").strip()
    allowed = getattr(handler, "allowed_origins", DEFAULT_ALLOWED_ORIGINS)
    if origin and origin in allowed:
        handler.send_header("Access-Control-Allow-Origin", origin)
        handler.send_header("Vary", "Origin")
        handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        handler.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        handler.send_header("Access-Control-Allow-Private-Network", "true")


class AgyBridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    default_cwd = DEFAULT_CWD
    auth_token = ""
    allowed_origins = set(DEFAULT_ALLOWED_ORIGINS)

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(f"[agy-bridge] {self.address_string()} - {fmt % args}\n")

    def _is_origin_allowed(self) -> bool:
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        return origin in self.allowed_origins

    def _is_authorized(self) -> bool:
        if not self.auth_token:
            return True
        auth = (self.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
            if provided and hmac.compare_digest(provided, self.auth_token):
                return True
        return False

    def _require_origin_and_auth(self, require_auth: bool = True) -> bool:
        if not self._is_origin_allowed():
            self._send_json(403, {"error": "Origin not allowed"})
            return False
        if require_auth and not self._is_authorized():
            self._send_json(401, {"error": "Unauthorized", "auth_required": True})
            return False
        return True

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        send_cors_headers(self)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        if not self._is_origin_allowed():
            self._send_json(403, {"error": "Origin not allowed"})
            return
        self.send_response(204)
        send_cors_headers(self)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            if not self._require_origin_and_auth(require_auth=False):
                return
            index_file = APP_DIR / "index.html"
            if index_file.exists():
                body = index_file.read_bytes()
                self.send_response(200)
                send_cors_headers(self)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self._send_json(404, {"error": "Not found"})
            return

        if not self._require_origin_and_auth(require_auth=True):
            return

        if path == "/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "agy": bool(shutil.which("agy")),
                    "cwd": self.default_cwd,
                    "active_runs": list_active_runs(),
                },
            )
            return

        if path == "/runs":
            self._send_json(200, {"runs": list_active_runs()})
            return

        if path == "/models":
            qs = parse_qs(parsed.query)
            force = (qs.get("refresh") or [""])[0] in ("1", "true", "yes")
            models = list_models(force_refresh=force)
            self._send_json(200, {"models": models, "default_model": pick_default_model(models)})
            return

        if path.startswith("/runs/") and path.endswith("/stream"):
            ident = path[len("/runs/") : -len("/stream")].strip("/")
            run = get_run(ident)
            if run is None:
                self._send_json(404, {"error": "Run not found"})
                return
            self._stream_run(run)
            return

        if path == "/conversations":
            qs = parse_qs(parsed.query)
            q = (qs.get("q") or [""])[0]
            try:
                limit = max(1, min(int((qs.get("limit") or ["50"])[0]), 200))
            except ValueError:
                limit = 50
            items = list_conversations(query=q, limit=limit)
            with SHORT_TITLES_LOCK:
                pending = any(item["id"] in SHORT_TITLES_IN_FLIGHT for item in items[:24])
            self._send_json(200, {"conversations": items, "short_titles_pending": pending})
            return

        if path.startswith("/conversations/"):
            conv_id = path[len("/conversations/"):].strip("/")
            conv = load_conversation(conv_id)
            if conv is None:
                self._send_json(404, {"error": "Conversation not found"})
                return
            active_run = get_active_run_for_conv(conv_id)
            conv["active_run_id"] = active_run.run_id if active_run else ""
            self._send_json(200, conv)
            return

        self._send_json(404, {"error": "Not found"})

    def _stream_run(self, run: ChatRun) -> None:
        self.send_response(200)
        send_cors_headers(self)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        def write_event(event_name: str, payload: dict) -> bool:
            chunk = f"event: {event_name}\ndata: {json.dumps(payload)}\n\n".encode("utf-8")
            try:
                self.wfile.write(chunk)
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                return False

        backlog, q = run.subscribe(0)
        try:
            for ev_name, payload in backlog:
                if not write_event(ev_name, payload):
                    return
            if q is None:
                return
            while True:
                try:
                    item = q.get(timeout=15)
                except queue.Empty:
                    try:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return
                    continue
                if item is None:
                    return
                ev_name, payload = item
                if not write_event(ev_name, payload):
                    return
        finally:
            run.unsubscribe(q)

    def do_POST(self) -> None:
        if not self._require_origin_and_auth(require_auth=True):
            return

        path = urlparse(self.path).path

        if path.startswith("/runs/") and path.endswith("/stop"):
            ident = path[len("/runs/") : -len("/stop")].strip("/")
            run = get_run(ident)
            if run is None:
                self._send_json(404, {"error": "Run not found"})
                return
            stopped = run.stop()
            self._send_json(200, {"ok": True, "stopped": stopped, "run_id": run.run_id})
            return

        if path.startswith("/runs/") and path.endswith("/queue"):
            ident = path[len("/runs/") : -len("/queue")].strip("/")
            run = get_run(ident)
            if run is None:
                self._send_json(404, {"error": "Run not found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                data = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                self._send_json(400, {"error": f"Invalid JSON: {exc}"})
                return
            prompt = (data.get("prompt") or "").strip()
            if not prompt:
                self._send_json(400, {"error": "Missing prompt"})
                return
            item = run.enqueue(prompt)
            if item is None:
                self._send_json(
                    409,
                    {"ok": False, "queued": False, "error": "Run is not accepting queued messages"},
                )
                return
            self._send_json(
                200,
                {
                    "ok": True,
                    "queued": True,
                    "run_id": run.run_id,
                    "conversation_id": run.conv_id,
                    "queue_id": item["id"],
                },
            )
            return

        if path != "/chat":
            self._send_json(404, {"error": "Not found"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            self._send_json(400, {"error": f"Invalid JSON: {exc}"})
            return

        prompt = (data.get("prompt") or "").strip()
        if not prompt:
            self._send_json(400, {"error": "Missing prompt"})
            return

        conv_id = (data.get("conversation_id") or "").strip()
        model = (data.get("model") or "").strip()
        if model and not MODEL_ID_RE.match(model):
            self._send_json(400, {"error": "Invalid model"})
            return
        if not conv_id and not model:
            model = DEFAULT_MODEL
        cwd = (data.get("cwd") or self.default_cwd).strip()
        if not os.path.isdir(cwd):
            cwd = self.default_cwd

        cmd = [
            "agy",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--mode",
            "auto",
        ]
        if model:
            cmd.extend(["--model", model])
        effective_prompt = prompt
        if conv_id:
            cmd.extend(["--conversation", conv_id])
        else:
            effective_prompt = (
                "[UI note: You are replying inside agy-eink, an E-ink web UI. "
                "LaTeX ($...$ and $$...$$) renders via KaTeX. "
                "Any fenced ```html code block (with inline <style>/<script>) "
                "renders live as an interactive widget in the chat. "
                "For widgets, use soft grays (#f4f4f4, #eaeaea), muted gray labels, "
                "and whitespace instead of heavy black borders.]\n\n"
                + prompt
            )

        cleanup_old_runs()
        run = ChatRun(
            cmd=cmd,
            cwd=cwd,
            first_prompt=effective_prompt,
            conv_id=conv_id,
            initial_prompt="" if conv_id else prompt,
            model=model,
        )
        run.start()
        self._stream_run(run)


def main() -> None:
    parser = argparse.ArgumentParser(description="Local HTTP/SSE bridge for agy CLI")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument("--cwd", default=os.path.expanduser("~"), help="Default working directory")
    parser.add_argument("--token", default="", help="API bearer token (defaults to ~/.cache/agy-eink-token)")
    parser.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        help="Additional allowed CORS origin (repeatable)",
    )
    args = parser.parse_args()

    AgyBridgeHandler.default_cwd = os.path.abspath(os.path.expanduser(args.cwd))
    AgyBridgeHandler.auth_token = load_or_create_token(args.token)
    AgyBridgeHandler.allowed_origins = set(DEFAULT_ALLOWED_ORIGINS) | {
        f"http://127.0.0.1:{args.port}",
        f"http://localhost:{args.port}",
        *(o.strip().rstrip("/") for o in args.allow_origin if o and o.strip()),
    }
    threading.Thread(target=list_models, daemon=True).start()
    server = ThreadingHTTPServer((args.host, args.port), AgyBridgeHandler)
    print(
        f"agy-eink bridge listening on http://{args.host}:{args.port} "
        f"(cwd: {AgyBridgeHandler.default_cwd}, token: {TOKEN_PATH})"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
