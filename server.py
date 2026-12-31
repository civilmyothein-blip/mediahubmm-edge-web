import asyncio
import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import edge_tts

INDEX = Path(__file__).with_name("index.html")
PROMPT_FILE = Path(__file__).with_name("prompt.md")
VOICES = {"my-MM-ThihaNeural", "my-MM-NilarNeural"}


async def synthesize(text, voice):
    chunks = []
    async for item in edge_tts.Communicate(text, voice).stream():
        if item["type"] == "audio":
            chunks.append(item["data"])
    if not chunks:
        raise RuntimeError("No audio returned")
    return b"".join(chunks)


def translate_provider():
    if os.environ.get("GEMINI_API_KEY"):
        return "gemini"
    if os.environ.get("GROQ_API_KEY"):
        return "groq"
    return "none"


def upstream_json(url, payload, headers, timeout=55):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **headers}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def do_translate(items, context):
    prompt = PROMPT_FILE.read_text(encoding="utf-8")
    full = (prompt + "\nContext (reference only, do not translate extra lines): "
        + json.dumps(context, ensure_ascii=False)
        + "\nItems to translate: " + json.dumps(items, ensure_ascii=False))
    provider = translate_provider()
    if provider == "gemini":
        models = [os.environ.get("GEMINI_MODEL", "gemini-2.5-flash"),
                  "gemini-flash-latest", "gemini-2.5-flash-lite", "gemini-flash-lite-latest"]
        data = None
        last_err = None
        for model in dict.fromkeys(models):
            try:
                data = upstream_json(
                    "https://generativelanguage.googleapis.com/v1beta/models/"
                    + urllib.request.quote(model) + ":generateContent",
                    {"contents": [{"role": "user", "parts": [{"text": full}]}],
                     "generationConfig": {"temperature": 0.3}},
                    {"x-goog-api-key": os.environ["GEMINI_API_KEY"]}, timeout=50)
                break
            except urllib.error.HTTPError as e:
                last_err = e
                if e.code not in (404, 429, 500, 503):
                    raise
            except (TimeoutError, urllib.error.URLError):
                continue
        if data is None:
            if last_err is not None:
                raise last_err
            raise urllib.error.HTTPError("", 404, "no gemini model", None, None)
        raw = "".join(part.get("text", "") for part in
            ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
    elif provider == "groq":
        data = upstream_json("https://api.groq.com/openai/v1/chat/completions",
            {"model": "llama-3.3-70b-versatile", "temperature": 0.3,
             "response_format": {"type": "json_object"},
             "messages": [{"role": "user", "content": full}]},
            {"Authorization": "Bearer " + os.environ["GROQ_API_KEY"]})
        raw = data["choices"][0]["message"]["content"]
    else:
        return None
    raw = raw.strip()
    parsed = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
    texts = parsed.get("texts")
    if (not isinstance(texts, list) or len(texts) != len(items)
            or any(not isinstance(t, str) or not t.strip() for t in texts)):
        raise ValueError("count mismatch")
    return texts


LANG_NAMES = {"zh": "Chinese (Mandarin)", "yue": "Cantonese", "ko": "Korean",
              "en": "English", "ja": "Japanese", "th": "Thai", "hi": "Hindi",
              "ta": "Tamil", "te": "Telugu", "id": "Indonesian", "fil": "Filipino",
              "my": "Burmese"}
AUDIO_MIMES = {"audio/wav", "audio/x-wav", "audio/mp3", "audio/mpeg", "audio/aiff",
               "audio/aac", "audio/ogg", "audio/flac", "audio/mp4", "audio/m4a",
               "audio/x-m4a"}


def do_transcribe(audio_b64, mime_type, language, start_offset):
    if language == "auto":
        lang_sentence = "Detect the spoken language automatically. "
    else:
        lang_sentence = ("The spoken language is "
            + LANG_NAMES.get(language, "Chinese (Mandarin)") + ". ")
    prompt = (
        "Transcribe the spoken dialogue in this audio. " + lang_sentence
        + "Transcribe in the original language only; do not translate. "
        "Split into short dialogue segments, one speaker turn or sentence per segment. "
        "Give accurate start and end timestamps in seconds relative to the start of "
        "this audio clip. Skip music, sound effects and silence. "
        'Return ONLY a JSON object {"segments":[{"start":0.0,"end":2.5,"text":"..."}]} '
        "with no markdown and no explanation. If there is no speech, return "
        '{"segments":[]}.')
    # Gemini inline audio accepts audio/aac for AAC-in-MP4 (m4a) data.
    mime = "audio/aac" if mime_type in ("audio/mp4", "audio/m4a", "audio/x-m4a") else mime_type
    models = [os.environ.get("GEMINI_MODEL", "gemini-2.5-flash-lite"),
              "gemini-flash-lite-latest", "gemini-2.5-flash", "gemini-flash-latest"]
    data = None
    last_err = None
    for model in dict.fromkeys(models):
        try:
            data = upstream_json(
                "https://generativelanguage.googleapis.com/v1beta/models/"
                + urllib.request.quote(model) + ":generateContent",
                {"contents": [{"role": "user", "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": mime, "data": audio_b64}}]}],
                 "generationConfig": {"temperature": 0.1}},
                {"x-goog-api-key": os.environ["GEMINI_API_KEY"]}, timeout=90)
            break
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code not in (404, 429, 500, 503):
                raise
        except (TimeoutError, urllib.error.URLError):
            continue
    if data is None:
        if last_err is not None:
            raise last_err
        raise urllib.error.HTTPError("", 404, "no gemini model", None, None)
    raw = "".join(part.get("text", "") for part in
        ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
    raw = raw.strip()
    parsed = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
    segments = parsed.get("segments")
    if not isinstance(segments, list):
        raise ValueError("segments missing")
    out = []
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        text = str(seg.get("text", "")).strip()
        try:
            start = float(seg.get("start", 0)) + start_offset
            end = float(seg.get("end", 0)) + start_offset
        except (TypeError, ValueError):
            continue
        if not text or end <= start:
            continue
        out.append({"start": round(start, 2), "end": round(end, 2), "text": text})
    out.sort(key=lambda x: x["start"])
    return out



# ---- Telegram bot: link -> original SRT + Myanmar SRT ----
URL_RE = re.compile(r"https?://[^\s<>\"']+")
TG_MAX_DURATION = 20 * 60
TG_MAX_AUDIO = 14_000_000
EXT_MIME = {".m4a": "audio/aac", ".mp3": "audio/mp3", ".aac": "audio/aac",
            ".wav": "audio/wav", ".ogg": "audio/ogg", ".flac": "audio/flac",
            ".mp4": "video/mp4", ".webm": "audio/ogg"}


def tg_api(method, payload=None, files=None, timeout=60):
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    url = f"https://api.telegram.org/bot{token}/{method}"
    if files:
        boundary = "----mhm" + uuid.uuid4().hex
        body = b""
        for k, v in (payload or {}).items():
            body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{k}"\r\n\r\n{v}\r\n').encode()
        for k, (fname, data) in files.items():
            body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{k}"; filename="{fname}"\r\n'
                     "Content-Type: application/octet-stream\r\n\r\n").encode()
            body += data + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}"})
    else:
        req = urllib.request.Request(url, data=json.dumps(payload or {}).encode(),
            method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def tg_send(chat_id, text):
    try:
        tg_api("sendMessage", {"chat_id": chat_id, "text": text})
    except Exception:
        pass


def srt_time(sec):
    ms = int(round(max(0.0, float(sec)) * 1000))
    h, ms = divmod(ms, 3600000); m, ms = divmod(ms, 60000); sec_, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{sec_:02d},{ms:03d}"


def make_srt(segments, texts=None):
    lines = []
    for i, seg in enumerate(segments, 1):
        text = texts[i - 1] if texts else seg["text"]
        lines.append(f"{i}\n{srt_time(seg['start'])} --> {srt_time(seg['end'])}\n{text}\n")
    return "\n".join(lines)


def download_audio(url, workdir):
    try:
        import yt_dlp
    except ImportError:
        raise RuntimeError("yt-dlp မရှိပါ (server setup လိုသည်)")
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True,
            "format": "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio[acodec^=mp4a]/best[ext=mp4]/bestaudio/best",
            "outtmpl": os.path.join(workdir, "audio.%(ext)s"),
            "max_filesize": 60_000_000, "socket_timeout": 30, "retries": 2}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        duration = info.get("duration") or 0
        if duration and duration > TG_MAX_DURATION:
            raise RuntimeError("Video က ၂၀ မိနစ်ထက် ရှည်နေပါတယ်။ တိုတဲ့ video ပို့ပေးပါ။")
        ydl.download([url])
    files = [os.path.join(workdir, f) for f in os.listdir(workdir)
             if os.path.splitext(f)[1].lower() in EXT_MIME]
    if not files:
        raise RuntimeError("Audio ထုတ်မရပါ။ တခြား link စမ်းကြည့်ပါ။")
    return max(files, key=os.path.getsize), (info.get("title") or "video")


def transcribe_file(path):
    size = os.path.getsize(path)
    mime = EXT_MIME.get(os.path.splitext(path)[1].lower(), "audio/aac")
    if size <= TG_MAX_AUDIO:
        b64 = base64.b64encode(Path(path).read_bytes()).decode()
        return do_transcribe(b64, mime, "auto", 0)
    if not shutil.which("ffmpeg"):
        raise RuntimeError("Audio file ကြီးနေပါတယ်။ တိုတဲ့ video (၁၀ မိနစ်အောက်) ပို့ပေးပါ။")
    segments, offset = [], 0
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["ffmpeg", "-y", "-i", path, "-vn", "-ac", "1", "-ar", "16000",
                        "-f", "segment", "-segment_time", "600",
                        os.path.join(td, "chunk%03d.m4a")],
                       check=True, capture_output=True, timeout=300)
        for name in sorted(os.listdir(td)):
            chunk = os.path.join(td, name)
            b64 = base64.b64encode(Path(chunk).read_bytes()).decode()
            segments += do_transcribe(b64, "audio/aac", "auto", offset)
            offset += 600
    return segments


def process_telegram(chat_id, url):
    try:
        tg_send(chat_id, "⏳ Link လက်ခံရရှိပြီ။ Audio ထုတ်နေပါတယ်…")
        with tempfile.TemporaryDirectory() as td:
            path, title = download_audio(url, td)
            tg_send(chat_id, "🎧 စာတန်းထုတ်နေပါတယ်…")
            segments = transcribe_file(path)
        if not segments:
            tg_send(chat_id, "❌ စကားပြောသံ မတွေ့ပါ။ တခြား video စမ်းကြည့်ပါ။")
            return
        tg_send(chat_id, f"✍️ စာကြောင်း {len(segments)} ကြောင်း ရပြီ။ မြန်မာဘာသာ ပြန်နေပါတယ်…")
        texts = [s["text"] for s in segments]
        translated = []
        for i in range(0, len(texts), 12):
            batch = texts[i:i + 12]
            context = texts[max(0, i - 4):i]
            out = do_translate(batch, context)
            if out is None:
                raise RuntimeError("Server မှာ API key မထည့်ရသေးပါ")
            translated += out
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", title)[:40].strip("_") or "video"
        tg_api("sendDocument", {"chat_id": chat_id, "caption": "📄 မူရင်း SRT"},
               files={"document": (f"{safe}_original.srt",
                                   make_srt(segments).encode("utf-8"))})
        tg_api("sendDocument", {"chat_id": chat_id, "caption": "📄 မြန်မာ SRT"},
               files={"document": (f"{safe}_myanmar.srt",
                                   make_srt(segments, translated).encode("utf-8"))})
        tg_send(chat_id, "✅ ပြီးပါပြီ။ နောက် link ထပ်ပို့နိုင်ပါတယ်။")
    except RuntimeError as e:
        tg_send(chat_id, "❌ " + str(e))
    except Exception as e:
        tg_send(chat_id, f"❌ မအောင်မြင်ပါ ({type(e).__name__})။ Link မှန်လား စစ်ပြီး ထပ်ပို့ကြည့်ပါ။")


def handle_telegram_update(update):
    msg = update.get("message") or update.get("edited_message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    text = (msg.get("text") or "").strip()
    if chat_id is None:
        return
    if text.startswith("/start") or text.startswith("/help"):
        tg_send(chat_id, "မင်္ဂလာပါ 🙏 MediaHubMM Bot ပါ။\n\n"
                "TikTok / YouTube link ပို့ပေးပါ။\n"
                "မူရင်း SRT နဲ့ မြန်မာဘာသာပြန် SRT ဖိုင် ၂ ဖိုင် ပြန်ပို့ပေးပါမယ်။\n"
                "(Video ၂၀ မိနစ်အောက် ဖြစ်ရပါမယ်)")
        return
    m = URL_RE.search(text)
    if not m:
        tg_send(chat_id, "TikTok / YouTube link ပို့ပေးပါ။ ဥပမာ https://vt.tiktok.com/…")
        return
    threading.Thread(target=process_telegram, args=(chat_id, m.group(0)),
                     daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    def send_body(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, obj):
        self.send_body(status, "application/json; charset=utf-8",
            json.dumps(obj, ensure_ascii=False).encode())

    def do_OPTIONS(self):
        self.send_body(204, "text/plain", b"")

    def do_GET(self):
        if urlparse(self.path).path == "/api/models":
            if not os.environ.get("GEMINI_API_KEY"):
                self.send_json(503, {"error": "no gemini key"}); return
            try:
                req = urllib.request.Request(
                    "https://generativelanguage.googleapis.com/v1beta/models?pageSize=100",
                    headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]})
                with urllib.request.urlopen(req, timeout=25) as resp:
                    data = json.loads(resp.read().decode())
                names = [m.get("name", "") for m in data.get("models", [])
                         if "generateContent" in (m.get("supportedGenerationMethods") or [])]
                self.send_json(200, {"models": names})
            except Exception as e:
                code = getattr(e, "code", type(e).__name__)
                self.send_json(502, {"error": f"models error ({code})"})
        elif urlparse(self.path).path == "/api/health":
            provider = translate_provider()
            self.send_json(200, {"ok": True, "translate": provider != "none",
                "provider": provider,
                "transcribe": bool(os.environ.get("GEMINI_API_KEY")),
                "telegram": bool(os.environ.get("TELEGRAM_BOT_TOKEN"))})
        elif urlparse(self.path).path == "/api/telegram/setup":
            token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
            if not token:
                self.send_json(503, {"error": "telegram bot not configured"})
            else:
                try:
                    payload = {"url": "https://mediahubmm-edge-web.onrender.com/api/telegram/webhook"}
                    secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
                    if secret:
                        payload["secret_token"] = secret
                    req = urllib.request.Request(
                        f"https://api.telegram.org/bot{token}/setWebhook",
                        data=json.dumps(payload).encode(),
                        headers={"Content-Type": "application/json"})
                    with urllib.request.urlopen(req, timeout=30) as r:
                        result = json.loads(r.read())
                    me = {}
                    try:
                        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getMe", timeout=30) as r:
                            me = json.loads(r.read()).get("result", {})
                    except Exception:
                        pass
                    self.send_json(200, {"ok": bool(result.get("ok")),
                        "bot": me.get("username"), "description": result.get("description")})
                except Exception as e:
                    self.send_json(502, {"error": f"setup error ({type(e).__name__})"})
        elif urlparse(self.path).path in ("/", "/index.html"):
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
        if urlparse(self.path).path == "/api/telegram/webhook":
            if not os.environ.get("TELEGRAM_BOT_TOKEN"):
                self.send_json(503, {"error": "telegram bot not configured"})
                return
            secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET")
            if secret and self.headers.get("X-Telegram-Bot-Api-Secret-Token") != secret:
                self.send_json(403, {"error": "bad secret"})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                update = json.loads(self.rfile.read(size)) if 0 < size <= 1_000_000 else {}
            except Exception:
                update = {}
            try:
                handle_telegram_update(update)
            except Exception:
                pass
            self.send_json(200, {"ok": True})
            return
        if urlparse(self.path).path == "/api/transcribe":
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 16_000_000:
                    raise ValueError("size")
                data = json.loads(self.rfile.read(size))
                audio_b64 = data.get("audio_base64")
                mime_type = str(data.get("mime_type") or "audio/aac").lower()
                language = str(data.get("language") or "zh").lower()
                start_offset = float(data.get("start_offset") or 0)
                if (not isinstance(audio_b64, str) or not audio_b64
                        or len(audio_b64) > 15_000_000
                        or mime_type not in AUDIO_MIMES
                        or not 0 <= start_offset <= 86400):
                    raise ValueError("audio")
            except (ValueError, TypeError, KeyError):
                self.send_json(400, {"error": "ပို့လိုက်တဲ့ audio မမှန်ပါ (အရွယ်အစား 15MB ထက် မကြီးရပါ)။"})
                return
            if not os.environ.get("GEMINI_API_KEY"):
                self.send_json(503, {"error": "Server မှာ API key မထည့်ရသေးပါ"})
                return
            try:
                segments = do_transcribe(audio_b64, mime_type, language, start_offset)
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = json.loads(e.read().decode()).get("error", {}).get("message", "")[:200]
                except Exception:
                    pass
                self.send_json(502, {"error": f"AI service error ({e.code}) {detail}"})
                return
            except Exception as e:
                self.send_json(502, {"error": f"AI service ချိတ်ဆက်မရပါ ({type(e).__name__})။ ခဏနေမှ ထပ်ကြိုးစားပါ။"})
                return
            self.send_json(200, {"segments": segments})
            return
        if urlparse(self.path).path == "/api/translate":
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 200000:
                    raise ValueError("size")
                data = json.loads(self.rfile.read(size))
                items, context = data.get("items"), data.get("context") or []
                if (not isinstance(items, list) or not 1 <= len(items) <= 50
                        or any(not isinstance(x, str) or len(x) > 2000 for x in items)
                        or not isinstance(context, list) or len(context) > 100
                        or any(not isinstance(x, str) or len(x) > 2000 for x in context)):
                    raise ValueError("items")
            except (ValueError, TypeError, KeyError):
                self.send_json(400, {"error": "ပို့လိုက်တဲ့ စာသား မမှန်ပါ။"})
                return
            if translate_provider() == "none":
                self.send_json(503, {"error": "Server မှာ API key မထည့်ရသေးပါ"})
                return
            try:
                texts = do_translate(items, context)
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = json.loads(e.read().decode()).get("error", {}).get("message", "")[:200]
                except Exception:
                    pass
                self.send_json(502, {"error": f"AI service error ({e.code}) {detail}"})
                return
            except Exception as e:
                self.send_json(502, {"error": f"AI service ချိတ်ဆက်မရပါ ({type(e).__name__})။ ခဏနေမှ ထပ်ကြိုးစားပါ။"})
                return
            self.send_json(200, {"texts": texts})
            return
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
