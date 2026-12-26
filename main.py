import os
import json
import time
import random
import feedparser
from datetime import datetime, timedelta, timezone
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from google import genai

# Konfigurasi
DB_FILE = "commented_videos.json"
MAX_COMMENTS_PER_RUN = 2        # Maksimal komentar per 1x eksekusi GitHub Actions
MAX_COMMENTS_PER_HOUR = 5       # Rate limit per jam
MAX_VIDEO_AGE_HOURS = 12        # Hanya komentari video yang upload dalam 12 jam terakhir

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
YT_TOKEN_JSON = os.getenv("YT_TOKEN_JSON")

ai_client = genai.Client(api_key=GEMINI_API_KEY)


def get_today_str():
    """Mengembalikan string tanggal hari ini dalam UTC (YYYY-MM-DD)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def get_youtube_service():
    if not YT_TOKEN_JSON:
        raise ValueError("Secret YT_TOKEN_JSON tidak ditemukan!")

    token_info = json.loads(YT_TOKEN_JSON)
    creds = Credentials.from_authorized_user_info(token_info)

    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())

    return build("youtube", "v3", credentials=creds)


def load_db():
    if os.path.exists(DB_FILE):
        with open(DB_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            # Pastikan key baru selalu ada (kompatibel dengan file JSON lama)
            if "channels_today" not in data:
                data["channels_today"] = {}
            return data
    return {"video_ids": [], "history": [], "channels_today": {}}


def save_db(db):
    # Simpan maksimal 500 ID terakhir agar file JSON tetap ringan
    db["video_ids"] = db["video_ids"][-500:]
    
    # Bersihkan riwayat channel dari hari-hari sebelumnya agar tidak menumpuk
    today = get_today_str()
    db["channels_today"] = {
        ch_id: date_str
        for ch_id, date_str in db.get("channels_today", {}).items()
        if date_str == today
    }

    with open(DB_FILE, "w", encoding="utf-8") as f:
        json.dump(db, f, indent=2)


def can_comment_now(db):
    one_hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)
    recent = [
        t for t in db["history"]
        if datetime.fromisoformat(t) > one_hour_ago
    ]
    db["history"] = recent
    return len(recent) < MAX_COMMENTS_PER_HOUR


def get_all_subscriptions(youtube):
    """Mengambil seluruh Channel ID yang di-subscribe akun."""
    channel_ids = []
    next_page_token = None

    while True:
        req = youtube.subscriptions().list(
            part="snippet",
            mine=True,
            maxResults=50,
            pageToken=next_page_token
        )
        res = req.execute()

        for item in res.get("items", []):
            ch_id = item["snippet"]["resourceId"]["channelId"]
            channel_ids.append(ch_id)

        next_page_token = res.get("nextPageToken")
        if not next_page_token:
            break

    print(f"Total subscription ditemukan: {len(channel_ids)} channel.")
    return channel_ids


def is_recent_video(entry):
    """Cek apakah video baru diupload dalam batas MAX_VIDEO_AGE_HOURS."""
    if not hasattr(entry, "published_parsed"):
        return False
    pub_time = datetime(*entry.published_parsed[:6], tzinfo=timezone.utc)
    age = datetime.now(timezone.utc) - pub_time
    return age <= timedelta(hours=MAX_VIDEO_AGE_HOURS)


def generate_human_comment(title, summary):
    """Komentar bahasa Inggris natural, relate dengan caption, panjang pas, bervariasi, & pakai emoji."""
    styles = [
        "Ask one casual, genuine question that connects directly to a detail in the title or caption. Make sure to end the question with a question mark (?).",
        "Share a relaxed, relatable thought reacting to the main point mentioned in the caption.",
        "Point out one specific detail from the title or caption that caught your attention.",
        "Leave a warm, low-key reaction that sounds like a regular viewer typing on their phone.",
        "Agree with or playfully react to the vibe of the caption without sounding overly hyped."
    ]
    chosen_style = random.choice(styles)

    prompt = f"""
Kamu adalah penonton YouTube yang ramah dan aktif. Tugasmu menulis 1 komentar singkat (1 kalimat natural, maksimal 15 kata) untuk video/Shorts ini.

Judul Video: {title}
Deskripsi / Caption: {summary[:300]}

ATURAN WAJIB:
1. DETEKSI BAHASA: Deteksi bahasa utama yang digunakan pada Judul dan Deskripsi/Caption video di atas.
  - Jika bahasa Indonesia -> balas dalam bahasa Indonesia yang santai dan natural.
  - Jika bahasa Inggris -> balas dalam bahasa Inggris yang santai dan natural.
  - Jika bahasa lain (Spanyol, Jepang, Korea, dll.) -> balas mengikuti bahasa tersebut.
  - Jika judul/caption hanya berisi emoji atau tidak jelas bahasanya -> gunakan bahasa Inggris.
  - Jika bahasa Korea -> gunakan gaya sopan dan santai (해요체/haeyo-che) yang natural seperti netizen Korea asli (contoh: "노래 진짜 좋아요! 계속 듣게 되네요 🔥", "너무 재밌어요 😂").
2. EMOJI: Sertakan 1–2 emoji yang relevan dan natural.
3. GAYA: Terdengar seperti komentar manusia asli, bukan robot/AI. Jangan gunakan hashtag (#), jangan mengulang judul video mentah-mentah, dan jangan tambahkan tanda kutip di awal/akhir komentar.
"""
    response = ai_client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt
    )
    return response.text.strip().strip('"').strip("'")


def post_comment(youtube, video_id, comment_text):
    youtube.commentThreads().insert(
        part="snippet",
        body={
            "snippet": {
                "videoId": video_id,
                "topLevelComment": {
                    "snippet": {"textOriginal": comment_text}
                }
            }
        }
    ).execute()


def main():
    db = load_db()
    youtube = get_youtube_service()
    today_str = get_today_str()

    if not can_comment_now(db):
        print("[Rate Limit] Batas komentar per jam sudah penuh. Selesai.")
        return

    channel_ids = get_all_subscriptions(youtube)
    random.shuffle(channel_ids)  # Acak urutan pengecekan tiap run

    comments_sent_this_run = 0

    for ch_id in channel_ids:
        if comments_sent_this_run >= MAX_COMMENTS_PER_RUN or not can_comment_now(db):
            print("[Limit] Batas eksekusi/jam tercapai. Berhenti.")
            break

        # Batasi 1 komentar per channel per hari
        if db["channels_today"].get(ch_id) == today_str:
            print(f"[Skip] Channel {ch_id} sudah dikomentari hari ini ({today_str}).")
            continue

        rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={ch_id}"
        feed = feedparser.parse(rss_url)

        if not feed.entries:
            continue

        latest = feed.entries[0]
        video_id = latest.yt_videoid
        title = latest.title
        summary = latest.get("summary", "")

        if video_id in db["video_ids"]:
            continue

        if not is_recent_video(latest):
            # Tandai video lama sebagai sudah lewat agar tidak dicek terus
            db["video_ids"].append(video_id)
            continue

        print(f"Video baru: {title} ({video_id})")

        # Tips #3: Jeda acak sebelum mengirim komentar (30 - 120 detik)
        delay = random.randint(30, 120)
        print(f"Menunggu {delay} detik...")
        time.sleep(delay)

        try:
            comment_text = generate_human_comment(title, summary)
            print(f"Komentar AI: {comment_text}")

            post_comment(youtube, video_id, comment_text)
            print("-> Berhasil kirim komentar!")

            db["video_ids"].append(video_id)
            db["history"].append(datetime.now(timezone.utc).isoformat())
            db["channels_today"][ch_id] = today_str  # Catat channel sudah dikomentari hari ini
            comments_sent_this_run += 1
            save_db(db)
        except Exception as e:
            print(f"-> Gagal komentar di {video_id}: {e}")
            # Tetap tandai jika komentar video dinonaktifkan agar tidak mengulang terus
            if "commentsDisabled" in str(e):
                db["video_ids"].append(video_id)
                save_db(db)

    save_db(db)
    print(f"Selesai. Total komentar terkirim di run ini: {comments_sent_this_run}")


if __name__ == "__main__":
    main()
