"""מדידת אורך הקלטה וחיתוך שלה לקטעים, לתמלול בחלקים (ראה transcription.py).

ffmpeg/ffprobe כבר מותקנים באימג' (ראה Dockerfile ו-audio_silence.py).
"""

import subprocess


def audio_duration_seconds(audio_path: str) -> float | None:
    """אורך ההקלטה בשניות, או None אם אי אפשר לקרוא אותו מהקובץ.

    None הוא לא כישלון: התמלול פשוט חוזר למסלול הישן (בקשה אחת על כל
    הקובץ) - עדיף מלהפיל הקלטה רק כי ffprobe לא הצליח לקרוא כותרת.
    """
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                audio_path,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        duration = float(result.stdout.strip())
    except (OSError, subprocess.CalledProcessError, ValueError):
        return None
    return duration if duration > 0 else None


def extract_chunk(
    audio_path: str, start_seconds: float, length_seconds: float, out_path: str
) -> None:
    """כותב ל-[out_path] (m4a) את הקטע [start, start+length] מתוך ההקלטה.

    מקודד מחדש ולא מעתיק (`-c copy`): ההקלטות מגיעות במכולות שונות (m4a
    מהאפליקציה, wav משיחות מיובאות, כל פורמט שמשותף לאפליקציה), ובקידוד
    מחדש הקטע תמיד יוצא AAC תקין שמתחיל בדיוק בנקודה המבוקשת. הפרופיל זהה
    לזה שהאפליקציה מקליטה בו (מונו, 16kHz, 48kbps - ראה RecordingManager.kt),
    ונמדד כאן ב-~2 שניות מעבד לקטע של 10 דקות.
    """
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-loglevel", "error", "-y",
            "-ss", f"{max(start_seconds, 0.0):.3f}",
            "-i", audio_path,
            "-t", f"{max(length_seconds, 0.0):.3f}",
            "-vn", "-ac", "1", "-ar", "16000", "-c:a", "aac", "-b:a", "48k",
            out_path,
        ],
        capture_output=True,
        check=True,
    )
