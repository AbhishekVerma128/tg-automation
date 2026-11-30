import os
import re
import json
import asyncio
import threading
from urllib.parse import unquote, quote, urlsplit, urlunsplit
from http.server import HTTPServer, BaseHTTPRequestHandler

# Python 3.12+ / Render event loop guard
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from pyrogram import Client

# ================= DUMMY HEALTH SERVER =================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Feeder is running!")

    def log_message(self, format, *args):
        return

def run_health_server():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()

# ================= CONFIGURATION =================
API_ID = int(os.environ.get("API_ID", 30029090))
API_HASH = os.environ.get("API_HASH", "814108c4c350f0fbf4925e3928d3fdb0")
SESSION_STRING = os.environ.get("SESSION_STRING", "")

BOT_USERNAME = os.environ.get("BOT_USERNAME", "@notescarrier_video_extractor_bot")
JSON_FILE = os.environ.get("JSON_FILE", "selectionBatch12Updated.json")

TAG_PREFIXES = ["[SEL12_DONE]", "[STATION_MASTER_DONE]", "[FEEDER_DONE]"]
DEFAULT_TAG = "[SEL12_DONE]"

def clean_filename(name: str) -> str:
    name = re.sub(r'[\\/*?:"<>|]', '', name)
    return " ".join(name.split()).strip()

def normalize_key(text: str) -> str:
    """Duplicate skip check ke liye text normalize karta hai"""
    if not text:
        return ""
    text = unquote(text.strip().lower())
    return re.sub(r'[^a-z0-9]', '', text)

def encode_url_safely(raw_url: str) -> str:
    """
    Spaces aur brackets ko safely percent-encode karta hai
    bina original file name ya underscores ko chhede.
    """
    raw_url = raw_url.strip().rstrip(",")
    if not raw_url:
        return ""
    try:
        parts = urlsplit(raw_url)
        # pehle unquote karenge taaki double encoding (%2520) na ho
        decoded_path = unquote(parts.path)
        # safe characters me '/', underscores, aur standard symbols allow hain
        encoded_path = quote(decoded_path, safe="/:@!$&'()*+,;=-_~")
        encoded_query = quote(unquote(parts.query), safe="=&?/:@!$'()*+,;=-_~")
        return urlunsplit((parts.scheme, parts.netloc, encoded_path, encoded_query, parts.fragment))
    except Exception:
        return raw_url.replace(" ", "%20")

def pick_best_video(cls: dict) -> tuple[str | None, str | None]:
    recs = cls.get("mp4Recordings", [])
    c_link = cls.get("class_link", "").strip()

    all_recs = list(recs)
    if c_link and not any(r.get("url") == c_link for r in recs):
        all_recs.append({"url": c_link, "quality": "ClassLink"})

    mp4_candidates = []
    m3u8_candidates = []
    other_candidates = []

    for r in all_recs:
        url = r.get("url", "").strip()
        quality = str(r.get("quality", "")).lower()
        if not url:
            continue

        url_lower = url.lower()
        if ".mp4" in url_lower:
            mp4_candidates.append((url, quality))
        elif ".m3u8" in url_lower:
            m3u8_candidates.append((url, quality))
        else:
            other_candidates.append((url, quality))

    # 1. MP4 Preference (prefer 720p)
    if mp4_candidates:
        for u, q in mp4_candidates:
            if "720" in q:
                return encode_url_safely(u), "mp4"
        return encode_url_safely(mp4_candidates[0][0]), "mp4"

    # 2. m3u8 Fallback
    if m3u8_candidates:
        for u, q in m3u8_candidates:
            if "720" in q or "vod" in u.lower():
                return encode_url_safely(u), "m3u8"
        return encode_url_safely(m3u8_candidates[0][0]), "m3u8"

    # 3. Direct/Other fallback
    if other_candidates:
        return encode_url_safely(other_candidates[0][0]), "video"

    return None, None

def extract_pdf_urls(class_pdf_list: list) -> list:
    results = []
    for item in class_pdf_list:
        raw_url = item.get("url") or item.get("uploadPdf") or ""
        item_name = item.get("name")
        for u in raw_url.split(","):
            u = u.strip().rstrip(",")
            if u.startswith("http"):
                clean_url = encode_url_safely(u)
                results.append((clean_url, item_name))
    return results

def load_tasks_from_json(filepath: str) -> list:
    if not os.path.exists(filepath):
        print(f"❌ File not found: {filepath}")
        return []

    with open(filepath, "r", encoding="utf-8") as f:
        data = json.load(f)

    course_info = data.get("course", {})
    batch_title = course_info.get("title", "SELECTION BATCH 12.0")

    classes_root = data.get("classes", {})
    if isinstance(classes_root, dict):
        topic_groups = classes_root.get("classes", [])
    elif isinstance(classes_root, list):
        topic_groups = classes_root
    else:
        topic_groups = []

    tasks = []

    for topic_group in topic_groups:
        topic_name = topic_group.get("topicName", "General").strip()
        class_items = topic_group.get("classes", [])

        for cls in class_items:
            cls_title = cls.get("title", "Lecture").strip()

            # 1. Video task
            v_url, v_fmt = pick_best_video(cls)
            if v_url:
                v_filename = clean_filename(f"{cls_title}.mp4")
                tasks.append({
                    "type": "video",
                    "url": v_url,
                    "title": cls_title,
                    "topic": topic_name,
                    "batch": batch_title,
                    "filename": v_filename
                })

            # 2. PDF task(s)
            pdf_list = extract_pdf_urls(cls.get("classPdf", []))
            for idx, (p_url, p_name) in enumerate(pdf_list):
                if p_name and p_name.strip():
                    base_name = clean_filename(unquote(p_name.strip()))
                else:
                    path_name = os.path.basename(urlsplit(p_url).path)
                    base_name = clean_filename(unquote(path_name))
                    if not base_name or not base_name.lower().endswith(".pdf"):
                        base_name = clean_filename(f"{cls_title} Part {idx+1}")

                if not base_name.lower().endswith(".pdf"):
                    base_name += ".pdf"

                tasks.append({
                    "type": "pdf",
                    "url": p_url,
                    "title": cls_title,
                    "topic": topic_name,
                    "batch": batch_title,
                    "filename": base_name
                })

    return tasks

async def get_completed_items(client: Client, bot_username: str) -> tuple[set, set]:
    completed_urls = set()
    completed_filenames = set()

    print("🔄 Progress sync kar rahe hain (Saved Messages + Bot Chat)...")

    # 1. Saved Messages ("me") se sync
    try:
        async for msg in client.get_chat_history("me", limit=3000):
            if not msg.text:
                continue
            text = msg.text.strip()

            for prefix in TAG_PREFIXES:
                if text.startswith(prefix):
                    content = text[len(prefix):].strip()
                    if "|" in content:
                        parts = [p.strip() for p in content.split("|", 1)]
                        if parts[0]:
                            completed_urls.add(normalize_key(parts[0]))
                        if len(parts) > 1 and parts[1]:
                            completed_filenames.add(normalize_key(parts[1]))
                    elif content:
                        completed_urls.add(normalize_key(content))
                    break
    except Exception as e:
        print(f"⚠️ Saved Messages read error: {e}")

    # 2. Bot chat history se sync
    try:
        async for msg in client.get_chat_history(bot_username, limit=1500):
            text = msg.text or msg.caption or ""
            match = re.search(r"uploaded to channel!\s*\(`([^`]+)`\)", text, re.I)
            if match:
                f_name = match.group(1).strip()
                completed_filenames.add(normalize_key(f_name))

            if msg.video and msg.video.file_name:
                completed_filenames.add(normalize_key(msg.video.file_name))
            elif msg.document and msg.document.file_name:
                completed_filenames.add(normalize_key(msg.document.file_name))
    except Exception as e:
        print(f"⚠️ Bot chat history scan error: {e}")

    print(f"📊 Pehle se completed tracked: {len(completed_urls)} URLs | {len(completed_filenames)} Filenames")
    return completed_urls, completed_filenames

async def mark_item_completed(client: Client, url: str, filename: str):
    try:
        await client.send_message("me", f"{DEFAULT_TAG} {url} | {filename}")
    except Exception as e:
        print(f"⚠️ Saved Messages write error: {e}")

async def wait_for_bot_response(client: Client, bot_username: str, trigger_msg_id: int, timeout: int = 1800) -> bool:
    elapsed = 0
    poll_interval = 4

    while elapsed < timeout:
        await asyncio.sleep(poll_interval)
        elapsed += poll_interval

        try:
            async for msg in client.get_chat_history(bot_username, limit=5):
                if msg.id <= trigger_msg_id:
                    continue

                if msg.video or msg.document or msg.media:
                    return True

                text = (msg.text or msg.caption or "").lower()

                if any(w in text for w in [
                    "✅", "successfully uploaded", "uploaded to channel",
                    "uploaded successfully", "upload complete", "sent to channel", "done"
                ]):
                    return True

                if any(w in text for w in ["error", "failed", "cannot download", "timed out", "file too large", "invalid url", "nahi mil paayi"]):
                    print(f"   ⚠️ Bot error: {text[:100]}")
                    return False
        except Exception as e:
            print(f"   ⚠️ Poll error: {e}")

    print("   ⏳ Timeout: Bot ne timeout period me response nahi diya.")
    return False

async def main():
    if not SESSION_STRING:
        print("❌ Error: SESSION_STRING environment variable set nahi hai!")
        return

    threading.Thread(target=run_health_server, daemon=True).start()
    print(f"🌐 Health server started on port {os.environ.get('PORT', 8080)}")

    tasks = load_tasks_from_json(JSON_FILE)
    print(f"📊 Total tasks loaded: {len(tasks)}")
    if not tasks:
        print("❌ Koi task nahi mila, JSON check karein.")
        return

    app = Client("feeder_user", api_id=API_ID, api_hash=API_HASH, session_string=SESSION_STRING)

    async with app:
        me = await app.get_me()
        print(f"👤 Logged in as: {me.first_name} (@{me.username or me.id})")

        completed_urls, completed_filenames = await get_completed_items(app, BOT_USERNAME)

        # Smart duplicate skip
        pending_tasks = []
        for t in tasks:
            n_url = normalize_key(t["url"])
            n_file = normalize_key(t["filename"])

            if n_url in completed_urls or n_file in completed_filenames:
                continue

            pending_tasks.append(t)

        print(f"🚀 Pending tasks to process (Remaining): {len(pending_tasks)}")

        current_active_topic = None

        for idx, task in enumerate(pending_tasks, 1):
            # ================= NEW TOPIC SEPARATOR =================
            if task["topic"] != current_active_topic:
                current_active_topic = task["topic"]
                topic_banner = (
                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"📂 **TOPIC: {current_active_topic.upper()}**\n"
                    f"📚 Batch: {task['batch']}\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
                )
                print(f"\n📢 [NEW TOPIC STARTED]: {current_active_topic}")
                try:
                    await app.send_message(BOT_USERNAME, topic_banner)
                    await asyncio.sleep(3)
                except Exception as e:
                    print(f"⚠️ Topic header message error: {e}")

            # ================= SEND TASK =================
            tag_icon = "🎬 [VIDEO]" if task["type"] == "video" else "📄 [PDF]"
            print(f"\n[{idx}/{len(pending_tasks)}] {tag_icon} Sending: {task['filename']}")
            print(f"    Topic: {task['topic']} | Batch: {task['batch']}")
            print(f"    Encoded URL: {task['url']}")

            payload = f"{task['url']} | {task['filename']} | {task['topic']} | {task['batch']}"

            try:
                sent_msg = await app.send_message(BOT_USERNAME, payload)
            except Exception as e:
                print(f"❌ Send message failed: {e}")
                await asyncio.sleep(5)
                continue

            print("    ⏳ Waiting for uploader bot response...")
            timeout_limit = 1800 if task["type"] == "video" else 300
            success = await wait_for_bot_response(app, BOT_USERNAME, sent_msg.id, timeout=timeout_limit)

            if success:
                print("    ✅ Upload confirmed!")
                await mark_item_completed(app, task["url"], task["filename"])
                completed_urls.add(normalize_key(task["url"]))
                completed_filenames.add(normalize_key(task["filename"]))
            else:
                print("    ❌ Failed or timeout on this item. Skipping to next...")

            await asyncio.sleep(2)

        print("\n🎉 Sabhi pending video aur PDF tasks process ho gaye!")

if __name__ == "__main__":
    asyncio.run(main())