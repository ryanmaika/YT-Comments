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
            return json.load(f)
    return {"video_ids": [], "history": []}


def save_db(db):
    # Simpan maksimal 500 ID terakhir agar file JSON tetap ringan
    db["video_ids"] = db["video_ids"][-500:]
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
    """Tips #3: Variasi gaya bahasa agar komentar tidak terdengar seperti bot."""
    styles = [
        "Ajukan satu pertanyaan ringan dan spesifik yang berkaitan dengan isi video.",
        "Berikan reaksi singkat yang santai seperti penonton biasa.",
        "Komentari satu poin menarik yang tersirat dari judul atau deskripsi video.",
        "Tulis komentar singkat bernada penasaran atau apresiasi yang tidak klise."
    ]
    chosen_style = random.choice(styles)

    prompt = f"""
Kamu adalah penonton YouTube Indonesia yang santai dan natural.
Judul Video: {title}
Deskripsi Singkat: {summary[:350]}

Tugas: Tulis 1 komentar singkat (1-2 kalimat) dalam Bahasa Indonesia kasual.
Gaya komentar kali ini: {chosen_style}

Aturan ketat:
- Jangan gunakan kalimat pembuka klise seperti "Wah keren banget!", "Nice info", atau "Sangat bermanfaat".
- Jangan terdengar seperti AI, bot, atau terlalu formal.
- Tanpa hashtag. Maksimal 1 emoji (lebih bagus tanpa emoji jika tidak perlu).
- Langsung keluarkan teks komentarnya saja tanpa tanda kutip.
"""
    response = ai_client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt
    )
    return response.text.strip()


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
