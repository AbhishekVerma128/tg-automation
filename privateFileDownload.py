import asyncio
import os
import math
import time
import functools
import inspect
import io
import logging
import threading
import sys
import re
from hashlib import md5
from pathlib import PurePath
from http.server import BaseHTTPRequestHandler, HTTPServer

# Logging setup (Render logs me clean visibility ke liye)
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger(__name__)

# --- PYTHON 3.10+ SAFE EVENT LOOP SETUP ---
loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

# --- RENDER PORT BINDING (HEALTH CHECK SERVER) ---
class Ping(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"running")

    def log_message(self, *a):
        pass

def keep_port_open():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), Ping)
    log.info(f"Ping server listening on port {port}")
    server.serve_forever()

threading.Thread(target=keep_port_open, daemon=True).start()

# --- PYROGRAM & FAST UPLOADER LOGIC ---
from pyrogram import Client, raw
from pyrogram.enums import ParseMode
from pyrogram.errors import (
    FloodWait,
    MessageNotModified,
    ChatForwardsRestricted,
    FileReferenceExpired
)

async def fast_save_file(
    client: Client,
    path,
    file_id=None,
    file_part=0,
    progress=None,
    progress_args=(),
    max_workers=2
):
    """Pyrogram parallel MTProto uploader reusing persistent client session."""
    if path is None:
        return None

    part_size = 512 * 1024  # 512 KB

    if isinstance(path, (str, PurePath)):
        fp = open(path, "rb")
    elif isinstance(path, io.IOBase):
        fp = path
    else:
        raise ValueError("Invalid file. Expected file path or binary pointer")

    file_name = getattr(fp, "name", "file.mp4")
    fp.seek(0, os.SEEK_END)
    file_size = fp.tell()
    fp.seek(0)

    if file_size == 0:
        if isinstance(path, (str, PurePath)):
            fp.close()
        raise ValueError("File size is 0 bytes")

    file_total_parts = int(math.ceil(file_size / part_size))
    is_big = file_size > 10 * 1024 * 1024
    file_id = file_id or client.rnd_id()
    md5_sum = md5() if not is_big else None

    workers_count = 1 if not is_big else min(max_workers, file_total_parts)

    queue = asyncio.Queue(workers_count * 2)
    uploaded_parts = 0
    progress_lock = asyncio.Lock()

    async def worker():
        nonlocal uploaded_parts
        while True:
            item = await queue.get()
            if item is None:
                queue.task_done()
                break
            part_num, chunk_bytes = item

            while True:
                try:
                    if is_big:
                        rpc = raw.functions.upload.SaveBigFilePart(
                            file_id=file_id,
                            file_part=part_num,
                            file_total_parts=file_total_parts,
                            bytes=chunk_bytes
                        )
                    else:
                        rpc = raw.functions.upload.SaveFilePart(
                            file_id=file_id,
                            file_part=part_num,
                            bytes=chunk_bytes
                        )
                    
                    # Persistent client connection reuse
                    await client.invoke(rpc)

                    async with progress_lock:
                        uploaded_parts += 1
                        current = min(uploaded_parts * part_size, file_size)

                    if progress:
                        func = functools.partial(progress, current, file_size, *progress_args)
                        if inspect.iscoroutinefunction(progress):
                            await func()
                        else:
                            await client.loop.run_in_executor(client.executor, func)
                    
                    await asyncio.sleep(0.04)
                    break

                except FloodWait as e:
                    log.warning(f"FloodWait hit ({e.value}s) on part {part_num}. Sleeping...")
                    await asyncio.sleep(e.value + 1)
                except Exception as e:
                    if "FLOOD" in str(e).upper():
                        log.warning(f"Flood throttle on part {part_num}. Sleeping 10s...")
                        await asyncio.sleep(10)
                    else:
                        log.exception("Upload chunk failed: %s", e)
                        raise e

            queue.task_done()

    workers = [
        client.loop.create_task(worker())
        for _ in range(workers_count)
    ]

    try:
        current_part = 0
        while True:
            chunk = fp.read(part_size)
            if not chunk:
                break
            if not is_big:
                md5_sum.update(chunk)
            await queue.put((current_part, chunk))
            current_part += 1

        await queue.join()
    finally:
        for _ in workers:
            await queue.put(None)
        await asyncio.gather(*workers, return_exceptions=True)
        if isinstance(path, (str, PurePath)):
            fp.close()

    if is_big:
        return raw.types.InputFileBig(
            id=file_id,
            parts=file_total_parts,
            name=os.path.basename(file_name)
        )
    else:
        md5_digest = "".join([hex(i)[2:].zfill(2) for i in md5_sum.digest()]) if md5_sum else ""
        return raw.types.InputFile(
            id=file_id,
            parts=file_total_parts,
            name=os.path.basename(file_name),
            md5_checksum=md5_digest
        )

# Pyrogram default save_file override
Client.save_file = fast_save_file

# --- CONFIG & CREDENTIALS CHECK ---
try:
    from config import API_ID, API_HASH
except ImportError:
    API_ID = 30029090
    API_HASH = "814108c4c350f0fbf4925e3928d3fdb0"

SESSION_STRING = os.environ.get("SESSION_STRING")

if not SESSION_STRING:
    log.error("CRITICAL ERROR: 'SESSION_STRING' environment variable nahi mila! Render Environment me add karein.")
    time.sleep(3600)
    sys.exit(1)

SOURCE = -1005768125020   # yahan se download
TARGET = -1006073707457   # yahan upload
DOWNLOAD_DIR = "downloads/"
EDIT_EVERY = 5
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


def clean_caption(text: str) -> str:
    """Description/caption se promotional link line ko remove karta hai."""
    if not text:
        return ""
    cleaned = re.sub(
        r"(?i)(?:<b>)?Extracted\s+By\s*:\s*(?:</b>)?\s*(?:<a[^>]*>)?https?://t\.me/upsi_vidyagram_batch(?:</a>)?\s*",
        "",
        text
    )
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


class Status:
    def __init__(self, msg, last_id, initial_failed=None):
        self.msg = msg
        self.last_id = last_id
        self.done = 0
        self.total = 0
        self.file = ""
        self.line = "Shuru ho raha hai..."
        self.last_edit = 0
        self.t0 = time.time()
        self.progress_label = None
        self.failed = list(initial_failed) if initial_failed else []

    def text(self):
        failed_str = ",".join(map(str, self.failed))
        return (f"{MARKER} {self.last_id}\n"
                f"FAILED_IDS:{failed_str}\n\n"
                f"📦 Overall: {self.done}/{self.total}\n"
                f"📄 {self.file}\n"
                f"{self.line}\n"
                + (f"\n❌ Pending Failed: {len(self.failed)} (ids: {', '.join(map(str, self.failed[-10:]))})\n"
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


async def progress(cur, total, label="Transfer"):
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
                lines = m.text.split("\n")
                last_id = int(lines[0].split()[1])
                failed_ids = []
                for line in lines:
                    if line.startswith("FAILED_IDS:"):
                        raw_ids = line.replace("FAILED_IDS:", "").strip()
                        if raw_ids:
                            failed_ids = [int(x) for x in raw_ids.split(",") if x.isdigit()]
                        break
                return m, last_id, failed_ids
            except (IndexError, ValueError):
                pass
    m = await app.send_message("me", f"{MARKER} 0\nFAILED_IDS:\n(channel copier progress, delete mat karna)")
    return m, 0, []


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


def is_html(m):
    if not m.document:
        return False
    mime_type = (m.document.mime_type or "").lower()
    file_name = (m.document.file_name or "").lower()
    return mime_type == "text/html" or file_name.endswith((".html", ".htm"))


async def send(m, chat_protected):
    # Fresh message ensure karna taaki FILE_REFERENCE_EXPIRED na ho
    try:
        fresh_m = await app.get_messages(SOURCE, m.id)
        if fresh_m and not fresh_m.empty:
            m = fresh_m
    except Exception as e:
        log.warning(f"Failed to refresh message {m.id}: {e}")

    if m.text:
        cleaned_text = clean_caption(m.text.html)
        if cleaned_text:
            await app.send_message(TARGET, cleaned_text, parse_mode=ParseMode.HTML)
        return

    raw_cap = m.caption.html if m.caption else ""
    cap = clean_caption(raw_cap)

    if not (m.video or m.document or m.photo or m.audio):
        log.info(f"skip {m.id}: unsupported media")
        return

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    status.start_transfer()
    
    # Download with FileReferenceExpired retry handling
    path = None
    try:
        path = await app.download_media(
            m, 
            file_name=DOWNLOAD_DIR,
            progress=progress, 
            progress_args=("📥 Download",)
        )
    except FileReferenceExpired:
        log.warning(f"FileReferenceExpired on {m.id}, refreshing message context and retrying...")
        m = await app.get_messages(SOURCE, m.id)
        path = await app.download_media(
            m, 
            file_name=DOWNLOAD_DIR,
            progress=progress, 
            progress_args=("📥 Download (Retry)",)
        )

    # 0-byte check taaki fast_save_file crash na ho
    if not path or not os.path.exists(path) or os.path.getsize(path) == 0:
        if path and os.path.exists(path):
            os.remove(path)
        raise FileNotFoundError(f"Media download failed or is 0 bytes for message {m.id}")

    thumb_path = None
    if m.video and getattr(m.video, "thumbs", None):
        try:
            thumb_obj = m.video.thumbs[-1]
            thumb_path = await app.download_media(thumb_obj.file_id, file_name=DOWNLOAD_DIR)
        except Exception as e:
            log.warning(f"Thumbnail download fail hua: {e}")
            thumb_path = None

    status.start_transfer()
    up = dict(progress=progress, progress_args=("📤 Upload",))
    
    try:
        status.line = "📤 Upload ho raha hai..."
        await status.push(force=True)
        if m.video:
            await app.send_video(
                TARGET, path, caption=cap, parse_mode=ParseMode.HTML,
                supports_streaming=True, 
                duration=m.video.duration or 0,
                width=m.video.width or 0, 
                height=m.video.height or 0,
                thumb=thumb_path,
                file_name=m.video.file_name, **up)
        elif m.document and (m.document.mime_type or "").startswith("video/"):
            doc_thumb = None
            if getattr(m.document, "thumbs", None):
                try:
                    doc_thumb = await app.download_media(m.document.thumbs[-1].file_id, file_name=DOWNLOAD_DIR)
                except Exception:
                    doc_thumb = None

            await app.send_video(
                TARGET, path, caption=cap, parse_mode=ParseMode.HTML,
                supports_streaming=True, 
                thumb=doc_thumb,
                file_name=m.document.file_name, **up)

            if doc_thumb and os.path.exists(doc_thumb):
                try:
                    os.remove(doc_thumb)
                except Exception:
                    pass
        elif m.document:
            await app.send_document(
                TARGET, path, caption=cap, parse_mode=ParseMode.HTML,
                file_name=m.document.file_name, **up)
        elif m.photo:
            try:
                await asyncio.wait_for(
                    app.send_photo(TARGET, path, caption=cap, parse_mode=ParseMode.HTML, **up),
                    timeout=PHOTO_UPLOAD_TIMEOUT)
            except asyncio.TimeoutError:
                status.line = "⏱️ Photo timeout; document ki tarah bhej raha hoon..."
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
            try:
                os.remove(path)
            except Exception:
                pass
        if thumb_path and os.path.exists(thumb_path):
            try:
                os.remove(thumb_path)
            except Exception:
                pass


async def main():
    global status
    try:
        async with app:
            src = await app.get_chat(SOURCE)
            dst = await app.get_chat(TARGET)
            chat_protected = bool(getattr(src, "has_protected_content", False))
            log.info(f"Source: {src.title} -> Target: {dst.title} (protected: {chat_protected})")

            marker, start, saved_failed = await load_marker()
            status = Status(marker, start, initial_failed=saved_failed)

            # Sirf Message IDs collect karein taaki memory safe rahe aur file_reference expire na ho
            msg_ids_to_process = list(status.failed)

            async for m in app.get_chat_history(SOURCE):
                if m.id > start and not m.service and not m.empty:
                    if m.id not in msg_ids_to_process:
                        msg_ids_to_process.append(m.id)

            msg_ids_to_process.sort()  # Ascending order
            status.total = len(msg_ids_to_process)
            status.line = f"{src.title} ➜ {dst.title}"
            await status.push(force=True)

            for mid in msg_ids_to_process:
                # Runtime par fresh message fetch karein
                try:
                    m = await app.get_messages(SOURCE, mid)
                except Exception as e:
                    log.warning(f"Could not fetch msg {mid}: {e}")
                    continue

                if not m or m.empty:
                    continue

                status.file = file_name_of(m)
                
                # Image check
                if is_image(m):
                    status.done += 1
                    if m.id in status.failed:
                        status.failed.remove(m.id)
                    if m.id > status.last_id:
                        status.last_id = m.id
                    status.line = "⏭️ Image skip ki"
                    await status.push(force=True)
                    log.info(f"skipped image {m.id} ({status.done}/{status.total})")
                    continue

                # HTML check
                if is_html(m):
                    status.done += 1
                    if m.id in status.failed:
                        status.failed.remove(m.id)
                    if m.id > status.last_id:
                        status.last_id = m.id
                    status.line = "⏭️ HTML file skip ki"
                    await status.push(force=True)
                    log.info(f"skipped html file {m.id} ({status.done}/{status.total})")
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
                        log.warning(f"Error on message {m.id} attempt {attempt}: {e}")
                        await asyncio.sleep(8)

                status.done += 1
                
                if ok:
                    if m.id in status.failed:
                        status.failed.remove(m.id)
                    if m.id > status.last_id:
                        status.last_id = m.id
                    status.line = "✅ Ho gaya"
                else:
                    if m.id not in status.failed:
                        status.failed.append(m.id)
                    status.line = f"❌ {m.id} failed (added to retry list)"

                await status.push(force=True)
                log.info(f"Status for {m.id}: {'Success' if ok else 'Failed'} ({status.done}/{status.total})")

            status.file = ""
            status.line = "🎉 Sab copy ho gaya!"
            await status.push(force=True)
    except Exception as err:
        log.exception(f"Fatal error in main loop: {err}")
        await asyncio.sleep(60)


if __name__ == "__main__":
    loop.run_until_complete(main())