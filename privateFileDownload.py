import asyncio
import os
import time
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

# Pyrogram's synchronous wrappers expect a current loop during import.
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

class Ping(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"running")
    def log_message(self, *a):
        pass

def keep_port_open():
    HTTPServer(("0.0.0.0", int(os.environ.get("PORT", 10000))), Ping).serve_forever()

threading.Thread(target=keep_port_open, daemon=True).start()


from pyrogram import Client
from pyrogram.enums import ParseMode
from pyrogram.errors import FloodWait, MessageNotModified, ChatForwardsRestricted


try:
    from config import API_ID, API_HASH
except ImportError:
    API_ID = 30029090
    API_HASH = "814108c4c350f0fbf4925e3928d3fdb0"

SESSION_STRING = os.environ.get("SESSION_STRING")

SOURCE = -1005768125020   # yahan se download
TARGET = -1006073707457   # yahan upload
DOWNLOAD_DIR = "downloads/"
EDIT_EVERY = 5            # Telegram status har 5 sec me update
PHOTO_UPLOAD_TIMEOUT = 60

MARKER = f"copierprogress{abs(SOURCE)}"

app = Client("copier_user", api_id=int(API_ID), api_hash=API_HASH,
             session_string=SESSION_STRING)


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def bar(pct, width=12):
    filled = int(pct / 100 * width)
    return "█" * filled + "░" * (width - filled)


class Status:
    def __init__(self, msg, last_id):
        self.msg = msg
        self.last_id = last_id
        self.done = 0
        self.total = 0
        self.file = ""
        self.line = "Shuru ho raha hai..."
        self.last_edit = 0
        self.t0 = time.time()
        self.progress_label = None
        self.failed = []

    def text(self):
        return (f"{MARKER} {self.last_id}\n\n"
                f"📦 Overall: {self.done}/{self.total}\n"
                f"📄 {self.file}\n"
                f"{self.line}\n"
                + (f"\n❌ Failed: {len(self.failed)} (ids: {', '.join(map(str, self.failed[-10:]))})\n"
                   if self.failed else "")
                + "\n(channel copier progress, delete mat karna)")

    async def push(self, force=False):
        now = time.time()
        if not force and now - self.last_edit < EDIT_EVERY:
            return
        self.last_edit = now
        try:
            await self.msg.edit_text(self.text())
        except MessageNotModified:
            pass
        except FloodWait as e:
            if force:
                await asyncio.sleep(e.value + 1)
                await self.msg.edit_text(self.text())

    def start_transfer(self):
        self.t0 = time.time()
        self.progress_label = None


status = None


async def progress(cur, total, label):
    if not total:
        return
    force = label != status.progress_label
    status.progress_label = label
    pct = cur * 100 / total
    elapsed = max(time.time() - status.t0, 0.1)
    speed = cur / elapsed
    eta = int((total - cur) / speed) if speed else 0
    status.line = (f"{label} {bar(pct)} {pct:.0f}%\n"
                   f"{human(cur)} / {human(total)}\n"
                   f"⚡ {human(speed)}/s  ⏳ ETA {eta // 60}m {eta % 60}s")
    await status.push(force=force)


async def load_marker():
    async for m in app.search_messages("me", query=MARKER, limit=5):
        if m.text and m.text.startswith(MARKER):
            try:
                return m, int(m.text.split()[1])
            except (IndexError, ValueError):
                pass
    m = await app.send_message("me", f"{MARKER} 0\n(channel copier progress, delete mat karna)")
    return m, 0


def file_name_of(m):
    media = m.video or m.document or m.audio
    if media and getattr(media, "file_name", None):
        return media.file_name
    if m.photo:
        return "photo"
    return f"message {m.id}"


def is_image(m):
    if m.photo:
        return True
    if not m.document:
        return False
    mime_type = (m.document.mime_type or "").lower()
    file_name = (m.document.file_name or "").lower()
    return mime_type.startswith("image/") or file_name.endswith(
        (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff")
    )


async def send(m, chat_protected):
    if m.text:
        await app.send_message(TARGET, m.text.html, parse_mode=ParseMode.HTML)
        return

    cap = m.caption.html if m.caption else ""

    # Restriction off ho toh seedha copy; block ho toh download + upload
    if not (chat_protected or m.has_protected_content):
        try:
            status.line = "⚡ Seedha copy ho raha hai"
            await status.push()
            await m.copy(TARGET)
            return
        except ChatForwardsRestricted:
            pass

    if not (m.video or m.document or m.photo or m.audio):
        print(f"skip {m.id}: unsupported media")
        return

    status.start_transfer()
    path = await app.download_media(m, file_name=DOWNLOAD_DIR,
                                    progress=progress, progress_args=("📥 Download",))
    status.start_transfer()
    up = dict(progress=progress, progress_args=("📤 Upload",))
    try:
        status.line = "📤 Upload ho raha hai..."
        await status.push(force=True)
        if m.video:
            await app.send_video(
                TARGET, path, caption=cap, parse_mode=ParseMode.HTML,
                supports_streaming=True, duration=m.video.duration or 0,
                width=m.video.width or 0, height=m.video.height or 0,
                file_name=m.video.file_name, **up)
        elif m.document and (m.document.mime_type or "").startswith("video/"):
            await app.send_video(
                TARGET, path, caption=cap, parse_mode=ParseMode.HTML,
                supports_streaming=True, file_name=m.document.file_name, **up)
        elif m.document:  # PDF aur baaki files
            await app.send_document(
                TARGET, path, caption=cap, parse_mode=ParseMode.HTML,
                file_name=m.document.file_name, **up)
        elif m.photo:
            try:
                await asyncio.wait_for(
                    app.send_photo(TARGET, path, caption=cap, parse_mode=ParseMode.HTML, **up),
                    timeout=PHOTO_UPLOAD_TIMEOUT)
            except asyncio.TimeoutError:
                status.line = "⏱️ Photo upload timeout; document ke roop mein bhej raha hoon..."
                await status.push(force=True)
                status.start_transfer()
                await asyncio.wait_for(
                    app.send_document(
                        TARGET, path, caption=cap, parse_mode=ParseMode.HTML,
                        file_name=os.path.basename(path), **up),
                    timeout=PHOTO_UPLOAD_TIMEOUT)
        elif m.audio:
            await app.send_audio(TARGET, path, caption=cap, parse_mode=ParseMode.HTML, **up)
    finally:
        if path and os.path.exists(path):
            os.remove(path)


async def main():
    global status
    async with app:
        src = await app.get_chat(SOURCE)
        dst = await app.get_chat(TARGET)
        chat_protected = bool(getattr(src, "has_protected_content", False))
        print(f"Source: {src.title} -> Target: {dst.title} (protected: {chat_protected})")

        marker, start = await load_marker()
        status = Status(marker, start)

        msgs = [m async for m in app.get_chat_history(SOURCE)
                if m.id > start and not m.service and not m.empty]
        msgs.reverse()
        status.total = len(msgs)
        status.line = f"{src.title} ➜ {dst.title}"
        await status.push(force=True)

        for m in msgs:
            status.file = file_name_of(m)
            if is_image(m):
                status.done += 1
                status.last_id = m.id
                status.line = "⏭️ Image skip ki"
                await status.push(force=True)
                print(f"skipped image {m.id} ({status.done}/{status.total})")
                continue

            ok = False
            for attempt in range(1, 4):
                try:
                    await send(m, chat_protected)
                    ok = True
                    break
                except FloodWait as e:
                    status.line = f"⏸ FloodWait: {e.value}s ruk raha hoon"
                    await status.push(force=True)
                    await asyncio.sleep(e.value + 2)
                except Exception as e:
                    status.line = f"⚠️ Error (try {attempt}/3): {e!r}"[:300]
                    await status.push(force=True)
                    await asyncio.sleep(10)
            status.done += 1
            status.last_id = m.id
            if not ok:
                status.failed.append(m.id)
            status.line = "✅ Ho gaya" if ok else f"❌ {m.id} skip kiya (3 baar fail)"
            await status.push(force=True)
            print(f"done {m.id} ({status.done}/{status.total})")

        status.file = ""
        status.line = "🎉 Sab copy ho gaya!"
        await status.push(force=True)


if __name__ == "__main__":
    asyncio.run(main())
