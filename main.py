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
            if "channels_today" not in data:
                data["channels_today"] = {}
            return data
    return {"video_ids": [], "history": [], "channels_today": {}}


def save_db(db):
    db["video_ids"] = db["video_ids"][-500:]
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
    """Ambil potongan transkrip untuk konteks isi video (bukan penentu bahasa)."""
    if YouTubeTranscriptApi is None:
        return ""

    try:
        if hasattr(YouTubeTranscriptApi, "get_transcript"):
            entries = YouTubeTranscriptApi.get_transcript(
                video_id, languages=["en", "ko", "ja", "id", "es"]
            )
        else:
            api = YouTubeTranscriptApi()
            fetched = api.fetch(video_id, languages=["en", "ko", "ja", "id", "es"])
            entries = [{"start": s.start, "text": s.text} for s in fetched]

        if not entries:
            return ""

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
    """Intip 3-5 komentar teratas untuk membaca vibe audiens channel."""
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
    """Komentar natural yang bahasanya dikunci 100% dari gabungan Judul + Deskripsi."""
    styles = [
        "Write a short, relatable comment or dry humor tied to everyday life that connects to the video topic.",
        "Point out one specific minor detail or moment from the video/title that most people overlook.",
        "Ask one short, specific follow-up question that makes other viewers want to reply.",
        "Give a casual, honest off-the-cuff reaction like a regular viewer typing quickly on their phone."
    ]

    if transcript:
        styles.append(
            "Write a Timestamp Reaction: pick ONE interesting, funny, or notable moment from the transcript, write the timestamp (e.g., 01:24 ...) followed by a brief natural reaction."
        )

    chosen_style = random.choice(styles)

    use_emoji = random.random() < 0.40
    emoji_rule = (
        "You may use at most 1 subtle, relevant emoji."
        if use_emoji
        else "Do NOT use any emojis."
    )

    casual_casing = random.random() < 0.55
    casing_rule = (
        "If the target language uses Latin script (like English or Indonesian), use all lowercase and omit the ending period like casual phone typing. For non-Latin scripts (Korean, Japanese, etc.), use natural casual internet spacing."
        if casual_casing
        else "Use normal, relaxed capitalization without sounding formal."
    )

    length_rule = random.choice([
        "Very short (4-9 words, or equivalent brevity in non-space languages).",
        "Short and natural (1 casual sentence, around 10-18 words)."
    ])

    transcript_block = f"\nTranscript Excerpt (for topic context ONLY, do NOT use this to decide the language):\n{transcript}\n" if transcript else ""
    comments_block = (
        "\nExisting Top Comments (for vibe/topic context ONLY, do NOT copy and do NOT let them override the Title+Description language):\n- "
        + "\n- ".join(top_comments) + "\n"
        if top_comments else ""
    )

    prompt = f"""
You are a regular, observant YouTube viewer typing a quick comment on your phone.

PRIMARY LANGUAGE SOURCE (Title + Description combined):
Title: {title}
Description: {summary[:400]}
{transcript_block}{comments_block}
COMMENT STYLE TO USE:
{chosen_style}

STRICT RULES:
1. LANGUAGE LOCK (CRITICAL):
   - Determine `detected_language` STRICTLY from the combined Title and Description above. Ignore the language of the transcript or top comments if they differ.
   - Write the `comment` 100% EXCLUSIVELY in `detected_language`.
   - If Title + Description are in Korean -> write in natural Korean YouTube netizen style (casual polite 해요체, natural phrasing like 진짜, ㅋㅋ when fitting — never textbook Korean).
   - If Title + Description are in Indonesian -> write in relaxed everyday Indonesian (natural slang like yg, bgt, emg, sih, deh, wkwk is fine when natural).
   - If Title + Description are in English -> write in casual natural English (like real Reddit/YouTube comments, contractions, zero stiffness).
   - If Title + Description are in any other language -> write in that language's natural casual internet tone.
   - If Title + Description contain only numbers, names, or symbols with no clear language -> default to English.
2. FORMATTING:
   - Length: {length_rule}
   - Emoji: {emoji_rule}
   - Typing style: {casing_rule}
3. ANTI-BOT RULES:
   - FORBIDDEN generic praise/cliches in ANY language (e.g., "great video", "thanks for sharing", "keep it up", "keren banget", "semangat terus", "mantap bang", "sangat bermanfaat", "잘 봤습니다", "좋은 영상 감사합니다").
   - NO excessive exclamation marks (!), NO hashtags (#), NO repeating the video title verbatim, NO surrounding quotes.
"""

    response = ai_client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(
            temperature=0.85,
            response_mime_type="application/json",
            response_schema={
                "type": "OBJECT",
                "properties": {
                    "detected_language": {
                        "type": "STRING",
                        "description": "The primary language detected strictly from the combined Title and Description (e.g., Korean, English, Indonesian, Japanese)"
                    },
                    "comment": {
                        "type": "STRING",
                        "description": "The natural human-like YouTube comment written strictly in detected_language"
                    }
                },
                "required": ["detected_language", "comment"]
            }
        )
    )

    result = json.loads(response.text)
    detected_lang = result.get("detected_language", "Unknown")
    comment_text = result.get("comment", "").strip().strip('"').strip("'")
    return detected_lang, comment_text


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
    random.shuffle(channel_ids)

    comments_sent_this_run = 0

    for ch_id in channel_ids:
        if comments_sent_this_run >= MAX_COMMENTS_PER_RUN or not can_comment_now(db):
            print("[Limit] Batas eksekusi/jam tercapai. Berhenti.")
            break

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
            db["video_ids"].append(video_id)
            continue

        if is_live_or_upcoming(youtube, video_id):
            print(f"[Skip] Video {video_id} masih Live/Upcoming Premiere.")
            continue

        print(f"Video baru: {title} ({video_id})")

        delay = random.randint(30, 120)
        print(f"Menunggu {delay} detik...")
        time.sleep(delay)

        try:
            transcript = get_video_transcript(video_id)
            top_comments = get_top_comments(youtube, video_id)

            detected_lang, comment_text = generate_human_comment(
                title, summary, transcript, top_comments
            )
            if not comment_text:
                print(f"-> Komentar kosong untuk {video_id}, dilewati.")
                continue

            print(f"Komentar AI [{detected_lang}]: {comment_text}")

            post_comment(youtube, video_id, comment_text)
            print("-> Berhasil kirim komentar!")

            db["video_ids"].append(video_id)
            db["history"].append(datetime.now(timezone.utc).isoformat())
            db["channels_today"][ch_id] = today_str
            comments_sent_this_run += 1
            save_db(db)
        except Exception as e:
            print(f"-> Gagal komentar di {video_id}: {e}")
            if "commentsDisabled" in str(e):
                db["video_ids"].append(video_id)
                save_db(db)

    save_db(db)
    print(f"Selesai. Total komentar terkirim di run ini: {comments_sent_this_run}")


if __name__ == "__main__":
    main()
