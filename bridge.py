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
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

APP_DIR = Path(__file__).resolve().parent
DEFAULT_CWD = os.getcwd()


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
        path = urlparse(self.path).path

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
                "and whitespace instead of heavy black borders, with no animations.]\n\n"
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
                    if not emit("init", {"conversation_id": obj.get("conversation_id", "")}):
                        break
                elif ev == "step_update":
                    su = obj.get("step_update") or {}
                    payload = {
                        "conversation_id": su.get("conversation_id", ""),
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
                elif ev == "result":
                    res = obj.get("result") or {}
                    emit(
                        "done",
                        {
                            "conversation_id": res.get("conversation_id", ""),
                            "status": res.get("status", ""),
                            "response": res.get("response", ""),
                            "duration_seconds": res.get("duration_seconds"),
                        },
                    )

            rc = proc.wait()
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
