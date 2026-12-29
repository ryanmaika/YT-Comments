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
from google.genai import types

try:
    from youtube_transcript_api import YouTubeTranscriptApi
except ImportError:
    YouTubeTranscriptApi = None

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


def is_live_or_upcoming(youtube, video_id):
    """Cek apakah video masih berupa Upcoming Premiere atau sedang Live."""
    try:
        res = youtube.videos().list(
            part="snippet",
            id=video_id
        ).execute()
        items = res.get("items", [])
        if not items:
            return False
        broadcast_status = items[0]["snippet"].get("liveBroadcastContent", "none")
        return broadcast_status in ("live", "upcoming")
    except Exception:
        return False


def get_video_transcript(video_id):
    """Ambil potongan transkrip + timestamp (awal & tengah video) untuk konteks nyata."""
    if YouTubeTranscriptApi is None:
        return ""

    try:
        # Kompatibel dengan youtube-transcript-api versi baru (v1+) maupun lama
        if hasattr(YouTubeTranscriptApi, "get_transcript"):
            entries = YouTubeTranscriptApi.get_transcript(
                video_id, languages=["id", "en", "ko", "ja", "es"]
            )
        else:
            api = YouTubeTranscriptApi()
            fetched = api.fetch(video_id, languages=["id", "en", "ko", "ja", "es"])
            entries = [{"start": s.start, "text": s.text} for s in fetched]

        if not entries:
            return ""

        # Ambil 15 baris pertama + 10 baris di tengah agar hemat token tapi kaya konteks
        mid = len(entries) // 2
        sample = entries[:15] + (entries[mid:mid + 10] if len(entries) > 25 else [])

        lines = []
        for item in sample:
            sec = int(item["start"])
            ts = f"{sec // 60:02d}:{sec % 60:02d}"
            text = item["text"].replace("\n", " ").strip()
            lines.append(f"[{ts}] {text}")

        return "\n".join(lines)[:1500]
    except Exception:
        return ""


def get_top_comments(youtube, video_id, max_results=5):
    """Intip 3-5 komentar teratas untuk membaca vibe dan gaya bahasa audiens channel."""
    try:
        res = youtube.commentThreads().list(
            part="snippet",
            videoId=video_id,
            order="relevance",
            maxResults=max_results,
            textFormat="plainText"
        ).execute()
        comments = []
        for item in res.get("items", []):
            text = item["snippet"]["topLevelComment"]["snippet"]["textDisplay"].strip()
            if text:
                comments.append(text[:150])
        return comments
    except Exception:
        return []


def generate_human_comment(title, summary, transcript="", top_comments=None):
    """Komentar natural berbasis konteks video, anti-klise AI, dengan gaya acak."""
    styles = [
        "Buat komentar singkat yang relatable atau dry humor yang menyentil pengalaman sehari-hari yang nyambung dengan topik video.",
        "Soroti satu detail kecil atau poin spesifik dari isi video/judul yang jarang dibahas orang lain.",
        "Ajukan satu pertanyaan pancingan singkat yang spesifik agar penonton lain ikut nimbrung menjawab.",
        "Berikan reaksi santai dan jujur seperti penonton biasa yang mengetik cepat lewat HP."
    ]

    # Jika transkrip tersedia, tambahkan peluang gaya Timestamp Reaction (paling ampuh dapat like)
    if transcript:
        styles.append(
            "Buat Timestamp Reaction: pilih SATU momen menarik/lucu/penting dari transkrip, tulis menitnya (contoh format: 01:24 ...) lalu beri reaksi singkat yang natural."
        )

    chosen_style = random.choice(styles)

    # Pengacak format fisik agar tidak punya "sidik jari" yang seragam
    use_emoji = random.random() < 0.40  # 60% tanpa emoji, 40% maksimal 1 emoji
    emoji_rule = (
        "Boleh pakai maksimal 1 emoji yang sangat relevan dan tidak lebay."
        if use_emoji
        else "JANGAN gunakan emoji sama sekali."
    )

    casual_casing = random.random() < 0.55
    casing_rule = (
        "Gunakan huruf kecil semua (lowercase) dan tanpa tanda titik di akhir kalimat seperti ketikan santai di HP."
        if casual_casing
        else "Gunakan kapitalisasi wajar dan santai, jangan terlalu baku."
    )

    length_rule = random.choice([
        "Sangat singkat (4–9 kata saja).",
        "Singkat dan pas (1 kalimat natural, 10–18 kata)."
    ])

    transcript_block = f"\nCuplikan Transkrip Video (dengan timestamp):\n{transcript}\n" if transcript else ""
    comments_block = (
        "\nContoh vibe komentar penonton lain di video ini (JANGAN menjiplak, cukup baca gaya bahasa & konteksnya):\n- "
        + "\n- ".join(top_comments) + "\n"
        if top_comments else ""
    )

    prompt = f"""
Kamu adalah penonton biasa di YouTube yang santai dan jeli (observant). Tugasmu menulis 1 komentar natural untuk video ini.

Judul Video: {title}
Deskripsi / Caption: {summary[:300]}
{transcript_block}{comments_block}
GAYA KOMENTAR YANG HARUS DIPAKAI:
{chosen_style}

ATURAN WAJIB:
1. DETEKSI BAHASA: Ikuti bahasa utama pada Judul/Transkrip/Komentar penonton lain.
   - Indonesia -> bahasa sehari-hari santai (boleh pakai singkatan wajar seperti yg, bgt, emg, dll).
   - Inggris -> casual natural English (seperti komentar asli di Reddit/YouTube).
   - Korea -> gaya santai sopan (해요체/haeyo-che) yang natural ala netizen Korea.
   - Bahasa lain -> ikuti bahasa tersebut. Jika tidak jelas -> gunakan bahasa Inggris.
2. FORMAT FISIK:
   - Panjang: {length_rule}
   - Emoji: {emoji_rule}
   - Ketikan: {casing_rule}
3. LARANGAN KERAS (ANTI-BOT):
   - DILARANG memakai kalimat klise pujian seperti "keren banget", "semangat terus", "sangat bermanfaat", "mantap bang", "great video", "thanks for sharing", "ditunggu video selanjutnya".
   - DILARANG memakai tanda seru (!) berlebihan, hashtag (#), mengulang judul mentah-mentah, atau membungkus jawaban dengan tanda kutip.
   - Langsung keluarkan teks komentarnya saja tanpa pengantar apa pun.
"""
    response = ai_client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.9)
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

        # Skip jika video masih berupa Upcoming Premiere atau sedang Live
        if is_live_or_upcoming(youtube, video_id):
            print(f"[Skip] Video {video_id} masih Live/Upcoming Premiere.")
            continue

        print(f"Video baru: {title} ({video_id})")

        # Tips #3: Jeda acak sebelum mengirim komentar (30 - 120 detik)
        delay = random.randint(30, 120)
        print(f"Menunggu {delay} detik...")
        time.sleep(delay)

        try:
            transcript = get_video_transcript(video_id)
            top_comments = get_top_comments(youtube, video_id)

            comment_text = generate_human_comment(title, summary, transcript, top_comments)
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
