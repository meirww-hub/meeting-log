"""חלוקת הקלטה ארוכה לקטעים קצרים לתמלול, ובדיקת "האם נשאר שם דיבור".

למה בכלל לחלק: ב-2026-12-02 פגישה בת כשעה (21.9MB, ~61 דקות) נשלחה ל-Gemini
כקובץ אחד. המודל תמלל את 4-5 הדקות הראשונות, ואז נכנס ללולאה - אותה פסקה
חזרה שלוש פעמים נוספות - וסגר JSON תקין עם STOP. מבחינת הקוד זה נראה
כמו תמלול שלם, ההקלטה נשמרה כ-"done", והסיכום (שעשה בדיוק את מה שהתבקש)
כיסה רק את פתיחת הפגישה. 55 הדקות האחרות פשוט לא היו בתמלול.

קטעים של ~10 דקות מקטינים מאוד את הסיכוי ללולאה כזו (הקשר קצר, פלט קצר),
מגבילים את הנזק כשהיא קורית לקטע אחד, ומאפשרים לבדוק לכל קטע שהתמלול
באמת הגיע לסופו (ראה transcription.py).
"""

import math
import subprocess

import numpy as np

from app.pipeline.audio_silence import _SAMPLE_RATE, _SILENCE_RMS_THRESHOLD, _read_samples

# כמה רחוק מנקודת החיתוך הנומינלית מחפשים את הרגע השקט ביותר. חיתוך באמצע
# מילה מפיל אותה משני הצדדים; בפגישה כמעט תמיד יש הפסקת נשימה בטווח הזה.
_CUT_SEARCH_RADIUS_SECONDS = 15.0
_CUT_WINDOW_SECONDS = 0.2

# חלון לבדיקת "יש קול": RMS על כל הזנב יחד היה מפספס דקה של דיבור בתוך
# תשע דקות שקט (הממוצע נמוך מהסף), ולכן בודקים חלונות קצרים בנפרד.
_SOUND_WINDOW_SECONDS = 5.0


def audio_duration_seconds(audio_path: str) -> float | None:
    """אורך הקובץ לפי ffprobe, או None אם אי אפשר לקרוא אותו."""
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                audio_path,
            ],
            capture_output=True, text=True, check=True,
        )
        duration = float(result.stdout.strip())
    except (OSError, subprocess.CalledProcessError, ValueError):
        return None
    return duration if math.isfinite(duration) and duration > 0 else None


def _quietest_point(audio_path: str, around: float, radius: float) -> float:
    """הרגע השקט ביותר בטווח ±radius סביב [around]."""
    start = max(around - radius, 0.0)
    try:
        samples = _read_samples(audio_path, start, around + radius)
    except (OSError, subprocess.CalledProcessError):
        return around
    window = int(_SAMPLE_RATE * _CUT_WINDOW_SECONDS)
    count = samples.size // window
    if count == 0:
        return around
    frames = samples[: count * window].reshape(count, window)
    rms = np.sqrt(np.mean(np.square(frames), axis=1))
    return start + (int(np.argmin(rms)) + 0.5) * _CUT_WINDOW_SECONDS


def plan_chunks(
    audio_path: str, duration: float, target_seconds: float
) -> list[tuple[float, float]]:
    """טווחי (התחלה, סוף) בשניות, באורך שווה בקירוב ולא יותר מ-target_seconds
    (פלוס מרווח החיפוש של נקודת החיתוך). הקלטה שנכנסת בקטע אחד מוחזרת כטווח
    יחיד."""
    count = max(math.ceil(duration / target_seconds), 1)
    if count == 1:
        return [(0.0, duration)]
    step = duration / count
    # רבע קטע לכל היותר, כדי שטווחי החיפוש של שתי נקודות חיתוך סמוכות לא
    # ייחפפו - אחרת שתיהן עלולות "למצוא" את אותה הפסקה.
    radius = min(_CUT_SEARCH_RADIUS_SECONDS, step / 4)
    cuts = [_quietest_point(audio_path, step * k, radius) for k in range(1, count)]
    bounds = [0.0, *cuts, duration]
    return list(zip(bounds[:-1], bounds[1:]))


def extract_clip(audio_path: str, start: float, end: float, out_path: str) -> None:
    """כותב את הטווח [start, end) ל-out_path כ-AAC מונו 16kHz.

    קידוד מחדש ולא העתקה (-c copy): כך החיתוך מדויק לדגימה, והפלט אחיד בלי
    קשר לפורמט המקור (m4a מהמיקרופון, ערוץ שיחה מ-cally). Gemini דוגם ממילא
    ל-16kHz, כך שלא הולך לאיבוד שום דבר שהמודל היה שומע.
    """
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-loglevel", "error", "-y",
            "-ss", f"{max(start, 0.0):.3f}",
            "-i", audio_path,
            "-t", f"{max(end - start, 0.0):.3f}",
            "-vn", "-ac", "1", "-ar", str(_SAMPLE_RATE),
            "-c:a", "aac", "-b:a", "48k",
            out_path,
        ],
        capture_output=True, check=True,
    )


def has_sound(audio_path: str, start: float, end: float) -> bool:
    """True אם יש בטווח לפחות חלון אחד עם אנרגיית שמע מעל סף השקט.

    כשאי אפשר לפענח את הטווח מחזיר True: "אולי יש שם דיבור" עולה לכל היותר
    בקשת המשך אחת (שהמודל עונה עליה ריק), ואילו "אין" היה מסתיר תמלול חסר.
    """
    if end <= start:
        return False
    try:
        samples = _read_samples(audio_path, start, end)
    except (OSError, subprocess.CalledProcessError):
        return True
    window = int(_SAMPLE_RATE * _SOUND_WINDOW_SECONDS)
    for offset in range(0, samples.size, window):
        frame = samples[offset : offset + window]
        if frame.size and float(np.sqrt(np.mean(np.square(frame)))) >= _SILENCE_RMS_THRESHOLD:
            return True
    return False
