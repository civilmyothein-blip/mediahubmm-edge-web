import asyncio
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import edge_tts

INDEX = Path(__file__).with_name("index.html")
VOICES = {"my-MM-ThihaNeural", "my-MM-NilarNeural"}


async def synthesize(text, voice):
    chunks = []
    async for item in edge_tts.Communicate(text, voice).stream():
        if item["type"] == "audio":
            chunks.append(item["data"])
    if not chunks:
        raise RuntimeError("No audio returned")
    return b"".join(chunks)


class Handler(BaseHTTPRequestHandler):
    def send_body(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if urlparse(self.path).path in ("/", "/index.html"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            body = INDEX.read_bytes()
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_body(404, "text/plain", b"Not found")

    def do_POST(self):
        if self.path != "/api/edge-tts":
            self.send_body(404, "text/plain", b"Not found")
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 30000:
                raise ValueError("Invalid size")
            data = json.loads(self.rfile.read(size))
            text, voice = data["text"], data["voice"]
            if not isinstance(text, str) or not 0 < len(text.strip()) <= 5000 or voice not in VOICES:
                raise ValueError("Invalid input")
        except (ValueError, TypeError, KeyError):
            self.send_body(400, "text/plain", b"Invalid request")
            return
        try:
            audio = asyncio.run(asyncio.wait_for(synthesize(text, voice), timeout=60))
        except Exception:
            self.send_body(502, "text/plain", b"Speech service unavailable")
            return
        self.send_body(200, "audio/mpeg", audio)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    print(f"MediaHubMM listening on port {port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
