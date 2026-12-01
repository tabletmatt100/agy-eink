#!/usr/bin/env python3
"""
Local HTTP/SSE bridge between the agy-eink web UI and the local `agy` CLI.
Zero external dependencies (Python 3 standard library only).

Usage:
    python3 bridge.py [--host 127.0.0.1] [--port 8765] [--cwd /path]
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

APP_DIR = Path(__file__).resolve().parent
DEFAULT_CWD = os.getcwd()
BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"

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
            if not title or title.startswith("[UI note:"):
                clean_title = extract_first_user_title(conv_id)
                if clean_title:
                    title = clean_title
            items.append(
                {
                    "id": conv_id,
                    "size": size,
                    "modified": modified,
                    "status": status,
                    "title": title or conv_id[:8],
                    "snippet": "",
                }
            )
    except Exception:
        pass

    # Most recently modified first
    items.sort(key=lambda x: x["modified"], reverse=True)

    q_lower = query.strip().lower()
    if q_lower:
        filtered: list[dict] = []
        for item in items:
            if q_lower in item["title"].lower() or q_lower in item["id"].lower():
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

    return {
        "id": conv_id,
        "title": first_user_title or conv_id[:8],
        "messages": merge_unresponded_turns(messages),
    }


def send_cors_headers(handler: BaseHTTPRequestHandler) -> None:
    origin = handler.headers.get("Origin") or "*"
    handler.send_header("Access-Control-Allow-Origin", origin)
    handler.send_header("Vary", "Origin")
    handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    handler.send_header("Access-Control-Allow-Headers", "Content-Type")
    handler.send_header("Access-Control-Allow-Private-Network", "true")


class AgyBridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    default_cwd = DEFAULT_CWD

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(f"[agy-bridge] {self.address_string()} - {fmt % args}\n")

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        send_cors_headers(self)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        send_cors_headers(self)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "agy": bool(shutil.which("agy")),
                    "cwd": self.default_cwd,
                },
            )
            return

        if path == "/conversations":
            qs = parse_qs(parsed.query)
            q = (qs.get("q") or [""])[0]
            try:
                limit = max(1, min(int((qs.get("limit") or ["50"])[0]), 200))
            except ValueError:
                limit = 50
            items = list_conversations(query=q, limit=limit)
            self._send_json(200, {"conversations": items})
            return

        if path.startswith("/conversations/"):
            conv_id = path[len("/conversations/"):].strip("/")
            conv = load_conversation(conv_id)
            if conv is None:
                self._send_json(404, {"error": "Conversation not found"})
                return
            self._send_json(200, conv)
            return

        if path in ("/", "/index.html"):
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

    def do_POST(self) -> None:
        path = urlparse(self.path).path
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
        cwd = (data.get("cwd") or self.default_cwd).strip()
        if not os.path.isdir(cwd):
            cwd = self.default_cwd

        cmd = [
            "agy",
            "--output-format",
            "stream-json",
            "--mode",
            "auto",
        ]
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
        cmd.append(f"-p={effective_prompt}")

        self.send_response(200)
        send_cors_headers(self)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        def emit(event_name: str, payload: dict) -> bool:
            chunk = f"event: {event_name}\ndata: {json.dumps(payload)}\n\n".encode("utf-8")
            try:
                self.wfile.write(chunk)
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                return False

        active_conv_id = conv_id
        seen_thinking_steps = {idx for idx, _ in read_transcript_thoughts(conv_id)} if conv_id else set()
        native_thinking_steps: set[int] = set()
        result_payload: dict | None = None

        def emit_new_transcript_thoughts() -> bool:
            if not active_conv_id:
                return True
            for idx, thought in read_transcript_thoughts(active_conv_id):
                if idx in seen_thinking_steps or idx in native_thinking_steps:
                    continue
                seen_thinking_steps.add(idx)
                if not emit(
                    "step",
                    {
                        "conversation_id": active_conv_id,
                        "step_index": idx,
                        "step_type": "thinking",
                        "state": "DONE",
                        "text_delta": "",
                        "thinking_delta": thought,
                        "tool_name": "",
                        "tool_info": None,
                        "duration_seconds": None,
                    },
                ):
                    return False
            return True

        proc = None
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )

            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                if not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue

                ev = obj.get("event", "")
                if ev == "init":
                    if obj.get("conversation_id"):
                        active_conv_id = obj["conversation_id"]
                    if not emit("init", {"conversation_id": active_conv_id}):
                        break
                elif ev == "step_update":
                    su = obj.get("step_update") or {}
                    if su.get("conversation_id"):
                        active_conv_id = su["conversation_id"]
                    if su.get("thinking_delta") and su.get("step_index") is not None:
                        native_thinking_steps.add(int(su["step_index"]))
                    payload = {
                        "conversation_id": su.get("conversation_id", "") or active_conv_id,
                        "step_index": su.get("step_index"),
                        "step_type": su.get("step_type", ""),
                        "state": su.get("state", ""),
                        "text_delta": su.get("text_delta", ""),
                        "thinking_delta": su.get("thinking_delta", ""),
                        "tool_name": su.get("tool_name", ""),
                        "tool_info": su.get("tool_info"),
                        "duration_seconds": su.get("duration_seconds"),
                    }
                    if not emit("step", payload):
                        break
                    if su.get("state") == "DONE" or su.get("step_type") == "tool":
                        if not emit_new_transcript_thoughts():
                            break
                elif ev == "result":
                    res = obj.get("result") or {}
                    if res.get("conversation_id"):
                        active_conv_id = res["conversation_id"]
                    result_payload = {
                        "conversation_id": res.get("conversation_id", "") or active_conv_id,
                        "status": res.get("status", ""),
                        "response": res.get("response", ""),
                        "duration_seconds": res.get("duration_seconds"),
                    }

            rc = proc.wait()
            emit_new_transcript_thoughts()
            if result_payload is not None:
                emit("done", result_payload)
            if rc != 0:
                stderr_text = proc.stderr.read().strip() if proc.stderr else ""
                emit("error", {"error": stderr_text or f"agy exited with code {rc}"})
        except FileNotFoundError:
            emit("error", {"error": "`agy` binary not found in PATH"})
        except Exception as exc:
            emit("error", {"error": str(exc)})
        finally:
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()


def main() -> None:
    parser = argparse.ArgumentParser(description="Local HTTP/SSE bridge for agy CLI")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument("--cwd", default=os.path.expanduser("~"), help="Default working directory")
    args = parser.parse_args()

    AgyBridgeHandler.default_cwd = os.path.abspath(os.path.expanduser(args.cwd))
    server = ThreadingHTTPServer((args.host, args.port), AgyBridgeHandler)
    print(f"agy-eink bridge listening on http://{args.host}:{args.port} (cwd: {AgyBridgeHandler.default_cwd})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
