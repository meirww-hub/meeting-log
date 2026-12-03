"""תמלול פגישות גנרי באמצעות Gemini API (הבנת אודיו מולטימודלית).

התמלול הוא זרם שטוח של קטעי דיבור - בלי זיהוי דוברים; רק טקסט וחותמות זמן.
"""

import difflib
import json
import logging
import math
import mimetypes
import os
import shutil
import tempfile

from google import genai
from google.genai import types
from pydantic import BaseModel

from app.config import settings
from app.models import TranscriptSegment
from app.pipeline.audio_chunks import audio_duration_seconds, extract_chunk
from app.pipeline.audio_silence import segment_is_silent
from app.pipeline._retry import call_with_retry

from app.pipeline._model import GEMINI_MAX_OUTPUT_TOKENS as _MAX_OUTPUT_TOKENS
from app.pipeline._model import GEMINI_MODEL as _MODEL

_log = logging.getLogger(__name__)


class _Segment(BaseModel):
    text: str
    start_seconds: float
    end_seconds: float


_SYSTEM_PROMPT = """\
אתה מתמלל פגישות מדויק. תמלל את קובץ האודיו המצורף במדויק. פלט חייב להיות
JSON תקני בלבד, ללא טקסט נוסף.
"""

# כלל השפה משותף לשני מסלולי התמלול (פגישה מלאה / ערוץ שיחה מבודד),
# כי הוא אותה דרישה בדיוק ואסור שהם ייפרדו בטעות.
#
# **לא להחזיר הוראה שמכתיבה שפה קבועה** ("תמלל בשפה he-IL"). כך זה היה עד
# 2026-08-11, וזה עבד רק במקרה: בבדיקה חיה על אודיו באנגלית המודל התעלם
# מההוראה ותמלל באנגלית - אבל היינו מבקשים ממנו במפורש לתרגם, וגרסת מודל
# אחרת הייתה יכולה לציית ולהחזיר פגישה באנגלית מתורגמת לעברית. התמלול הוא
# מסמך המקור של השיחה; תרגום בשלב הזה מאבד מידע שאי אפשר לשחזר.
_LANGUAGE_RULE = """\
תמלל כל קטע בשפה שבה הוא נאמר בפועל, מילה במילה, ולעולם אל תתרגם. אם
בהקלטה מדברים ביותר משפה אחת - התמלול יהיה משולב באותו אופן: מה שנאמר
בעברית ייכתב בעברית ומה שנאמר באנגלית ייכתב באנגלית ובאותיות לטיניות.

זה נכון גם בתוך משפט אחד: משפט בעברית שמשובצות בו מילים באנגלית נכתב
בדיוק כך - המילים האנגליות באותיות לטיניות, גם כשהן נאמרות במבטא ישראלי
וגם כשהן מילה בודדת באמצע משפט עברי. אסור לתעתק מילה אנגלית לאותיות
עבריות ואסור לתרגם אותה. לדוגמה:
  נכון:  "שלחתי לך את ה-invoice, תעדכן את ה-roadmap עד מחר"
  שגוי:  "שלחתי לך את האינבויס, תעדכן את המפת דרכים עד מחר"
"""

_SCHEMA_HINT = """\
החזר מערך JSON של קטעי דיבור, לפי סדר כרונולוגי, במבנה הבא בדיוק:
[
  {{"text": "...", "start_seconds": 0.0, "end_seconds": 3.2}}
]

{language_rule}"""


# כמה בקשות המשך מותר לשרשר כשהתמלול עדיין נקטע. שיחה של שעה מסתכמת בכ-30
# אלף טוקנים, כלומר סבב אחד מספיק לה בנוחות; המכסה כאן נועדה להקלטות חריגות
# ממש (כמה שעות), ובעיקר לחסום לולאה אינסופית אם המודל מפסיק להתקדם.
_MAX_CONTINUATIONS = 8

# חפיפה מותרת בין סבב לסבב. המודל לא חוזר לשנייה מדויקת, ובלי הסובלנות הזו
# משפט שנחתך בדיוק על הגבול היה נופל בין הכיסאות.
_RESUME_TOLERANCE_SECONDS = 1.0

_RESUME_RULE = """\

חשוב: כבר תומללו {done_seconds:.0f} השניות הראשונות של ההקלטה. תמלל **רק את
ההמשך**, החל משנייה {done_seconds:.0f} ועד סוף ההקלטה, ואל תחזור על מה שכבר
תומלל. start_seconds ו-end_seconds נמדדים כרגיל מתחילת ההקלטה כולה (כלומר
הקטע הראשון שתחזיר יתחיל בסביבות שנייה {done_seconds:.0f}).
"""

class IncompleteTranscriptError(RuntimeError):
    """התמלול נקטע ולא הצליח להשלים את ההקלטה עד סופה.

    נזרק במקום להחזיר תמלול חלקי: הקלטה שנשמרת כ"done" עם חצי מהתוכן היא
    אובדן שקט שאיש לא ישים לב אליו, בעוד כישלון גלוי מופיע בהיסטוריה ונכנס
    לניסיון חוזר אוטומטי.
    """


class HallucinatedTranscriptError(RuntimeError):
    """התמלול מכיל טקסט, אבל קטעי הדיבור הארוכים ביותר בו שקטים בפועל
    באודיו - סימן שהמודל "המציא" שיחה סבירה במקום לדווח שאין מה לתמלל
    (למשל מיקרופון שלא תפס כלום, או קובץ פגום).

    נמצא ב-2026-08-17: הקלטה אמיתית (לא בדיקה) נשמרה כ"done" עם תמלול
    פיקטיבי על רגע שקט לגמרי באודיו. בלי הבדיקה הזו אין שום סימן שהתמלול
    לא באמת קרה. כישלון גלוי כאן מגיע להיסטוריה ולניסיון חוזר, בדיוק כמו
    IncompleteTranscriptError.
    """


# כמה מהקטעים הארוכים ביותר בודקים בפועל מול האודיו - תקרה, לא רצפה. מספיק
# כדי לא להיתפס על קטע בודד שנחתך בטעות על רעש, בלי לפענח את כל ההקלטה
# בשביל הבדיקה.
_MAX_SILENCE_CHECK_SEGMENTS = 3

# קטע קצר מזה לא נבדק: RMS על פחות משנייה וחצי רועש מדי כדי להבחין בין
# שקט לדיבור קצר, ואין טעם לתפוס עליו הקלטה אמיתית.
_MIN_SILENCE_CHECK_SECONDS = 1.5


def _verify_segments_are_audible(
    segments: list[TranscriptSegment], audio_path: str
) -> None:
    """זורק HallucinatedTranscriptError אם כל הקטעים הארוכים שנבדקו שקטים
    בפועל באודיו. דורש שכולם יהיו שקטים (לא רוב) - מספיק קטע ארוך אחד עם
    אנרגיית שמע אמיתית כדי לבטוח בשאר התמלול; זה שומר את קצב הפספוסים
    השווא נמוך, גם על הקלטה אמיתית שקטה בחלקה."""
    ranked = sorted(
        (s for s in segments if s.end_seconds - s.start_seconds >= _MIN_SILENCE_CHECK_SECONDS),
        key=lambda s: s.end_seconds - s.start_seconds,
        reverse=True,
    )[:_MAX_SILENCE_CHECK_SEGMENTS]
    if not ranked:
        return
    if all(
        segment_is_silent(audio_path, s.start_seconds, s.end_seconds)
        for s in ranked
    ):
        raise HallucinatedTranscriptError(
            f"{len(ranked)} מהקטעים הארוכים ביותר בתמלול שקטים בפועל באודיו - "
            "כנראה תמלול מדומיין על הקלטה שקטה/פגומה"
        )


def _mime_type_for(audio_path: str) -> str:
    guessed, _ = mimetypes.guess_type(audio_path)
    return guessed or "audio/mp4"


def _hit_output_ceiling(response) -> bool:
    """true כשהמודל הפסיק לכתוב כי נגמר לו תקציב הפלט, ולא כי סיים."""
    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        return False
    return "MAX_TOKENS" in str(getattr(candidates[0], "finish_reason", ""))


def _decode_items(text: str) -> tuple[list[dict], bool]:
    """מפרק את תשובת המודל למערך פריטים, ומחזיר גם אם היא הגיעה קטועה.

    `json.loads` על תשובה שנקטעה באמצע זורק, ואיתו יורדים לטמיון גם מאות
    הקטעים **השלמים** שכן הספיקו להגיע - כך אבדה שיחה שלמה בגלל שהקטע
    האחרון בה נחתך באמצע מילה. לכן כישלון פירוק לא מסיים כאן את העבודה אלא
    נסוג אחורה אל הסוגר המסולסל האחרון שסוגר פריט שלם, ומחזיר את הרישא
    התקינה - הזנב החסר מושלם אחר כך בבקשת המשך.
    """
    if not text.strip():
        return [], True
    try:
        return json.loads(text), False
    except json.JSONDecodeError:
        pass

    # נסיגה אחורה על פני סוגרי פריטים, מהאחרון לראשון: הסוגר האחרון הוא
    # בדרך כלל הנכון, אבל '}' יכול להופיע גם בתוך טקסט מדובר.
    for cut in range(len(text) - 1, -1, -1):
        if text[cut] != "}":
            continue
        try:
            items = json.loads(f"{text[: cut + 1]}]")
        except json.JSONDecodeError:
            continue
        if isinstance(items, list):
            return items, True
    return [], True


def _segment_end(item: dict) -> float:
    try:
        return float(item.get("end_seconds") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _segment_start(item: dict) -> float:
    try:
        return float(item.get("start_seconds") or 0.0)
    except (TypeError, ValueError):
        return 0.0


# זיהוי לולאת חזרה: כמה קטעים רצופים חייבים לחזור מילה במילה, וכמה טקסט
# לפחות יש בהם. שלושה קטעים של 40+ תווים שחוזרים ברצף, באותו סדר, הם לא
# דיבור אמיתי ("כן, כן, כן" קצר מדי ולא ייתפס).
_LOOP_WINDOW = 3
_LOOP_MIN_CHARS = 40
# הקטע שפותח את הלולאה חוזר לפעמים בניסוח כמעט זהה ולא מדויק ("אז אה, אז
# אני..." מול "אז, אז אני...") - דמיון מעל הסף הזה נחשב חלק מהלולאה.
_LOOP_NEAR_DUPLICATE_RATIO = 0.8


def _normalized_text(item: dict) -> str:
    return " ".join(str(item.get("text", "")).split())


def _cut_repetition_loop(items: list[dict]) -> tuple[list[dict], bool]:
    """חותך את התמלול בתחילת לולאת חזרה, ומחזיר גם אם נמצאה כזו.

    נמצא ב-2026-12-02: פגישה של כשעה חזרה מהמודל כשלוש דקות תמלול אמיתי,
    ואחריהן אותו בלוק של כ-20 קטעים שלוש וחצי פעמים ברצף - וזהו. התשובה
    הייתה JSON תקין שהסתיים כרגיל, ולכן נשמרה כהצלחה, והסיכום כיסה רק את
    תחילת הפגישה. לולאה כזו היא סימן שהמודל איבד את מקומו באודיו: כל מה
    שאחריה אינו תמלול, ומה שחסר צריך להיות מושלם בבקשת המשך.
    """
    texts = [_normalized_text(item) for item in items]
    first_seen: dict[tuple[str, ...], int] = {}
    for repeat in range(len(texts) - _LOOP_WINDOW + 1):
        window = tuple(texts[repeat : repeat + _LOOP_WINDOW])
        first = first_seen.setdefault(window, repeat)
        if first + _LOOP_WINDOW > repeat or sum(map(len, window)) < _LOOP_MIN_CHARS:
            continue
        # צעד אחד אחורה לכל היותר, לקטע הפותח של הלולאה. לא יותר: גם שני
        # משפטים אמיתיים שונים בספרה אחת ("סעיף 3..." / "סעיף 4...") דומים
        # מעל הסף. צעד שגוי עולה רק בכך שבקשת ההמשך מתחילה קטע אחד מוקדם יותר.
        if first > 0 and difflib.SequenceMatcher(
            None, texts[repeat - 1], texts[first - 1]
        ).ratio() >= _LOOP_NEAR_DUPLICATE_RATIO:
            repeat -= 1
        return items[:repeat], True
    return items, False


def _transcribe_in_full(
    *,
    audio_path: str,
    system_prompt: str,
    schema_hint: str,
    response_schema,
    client: genai.Client | None = None,
) -> list[dict]:
    """מתמלל קובץ שלם, גם כשהתשובה לא נכנסת לבקשה אחת.

    כל עוד המודל נקטע באמצע, נשלחת בקשת המשך שמתחילה מהשנייה שאליה הגיע
    התמלול עד כה - במקום להיכשל ולאבד את ההקלטה, או להחזיר אותה חתוכה בשקט.
    הקובץ מועלה פעם אחת בלבד ומשמש את כל הסבבים.

    [client] מאפשר לקרוא לפונקציה הזו כמה פעמים על אותו לקוח קיים במקום
    ליצור חדש בכל קריאה - ראה transcribe_single_channel: שיחת טלפון קוראת
    לה פעמיים ברצף (ערוץ שלי, ערוץ שני), ושני client-ים חיים בו-זמנית בתוך
    אותה בקשה (ל-genai.Client אין close() ציבורי, אז ה-httpx client שמתחתיו
    לא משתחרר עד שה-GC מגיע אליו) הוא בדיוק מה שחרג ממכסת הזיכרון של
    Cloud Run והפיל הקלטה שלמה ב-2026-08-16 (מכסה 512MiB, שימוש בפועל
    671MiB, 47 שניות אחרי תחילת התמלול).
    """
    client = client or genai.Client(api_key=settings.gemini_api_key)
    uploaded_file = client.files.upload(
        file=audio_path,
        config=types.UploadFileConfig(mime_type=_mime_type_for(audio_path)),
    )

    collected: list[dict] = []
    covered_seconds = 0.0
    complete = False

    for round_index in range(_MAX_CONTINUATIONS):
        prompt = schema_hint
        if round_index > 0:
            prompt += _RESUME_RULE.format(done_seconds=covered_seconds)

        response = call_with_retry(
            client.models.generate_content,
            model=_MODEL,
            contents=[uploaded_file, prompt],
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                response_mime_type="application/json",
                response_schema=response_schema,
                max_output_tokens=_MAX_OUTPUT_TOKENS,
            ),
        )

        items, salvaged = _decode_items(response.text or "")
        # לולאת חזרה היא קטיעה לכל דבר: מה שאחריה אינו תמלול, וההמשך חסר.
        items, looped = _cut_repetition_loop(items)
        truncated = salvaged or looped or _hit_output_ceiling(response)

        # בסבב המשך המודל עלול לפתוח מעט לפני הנקודה שביקשנו; הקטעים
        # שכבר בידינו נשמטים כדי שהתמלול לא יכפיל משפטים.
        floor = covered_seconds - _RESUME_TOLERANCE_SECONDS if round_index else -1.0
        fresh = [item for item in items if _segment_start(item) > floor]

        if fresh:
            # סבב המשך שמתמלל שוב אודיו שכבר בידינו, תחת חותמות זמן חדשות,
            # הוא אותה לולאה בדיוק - רק מפוצלת בין שתי תשובות.
            merged, looped_across = _cut_repetition_loop(collected + fresh)
            truncated = truncated or looped_across
            progressed = len(merged) > len(collected)
            if progressed:
                added = merged[len(collected) :]
                collected = merged
                covered_seconds = max(covered_seconds, max(_segment_end(i) for i in added))
        else:
            # אף קטע חדש. או שהמודל התעלם מבקשת ההמשך והתחיל לתמלל מחדש
            # מההתחלה - ואז התשובה הזו היא ניסיון שלם יותר, ומחליפה את מה
            # שבידינו - או שהוא נתקע ומחזיר את אותו זנב, ואז אין טעם בעוד סבב.
            restart_coverage = max((_segment_end(i) for i in items), default=0.0)
            progressed = restart_coverage > covered_seconds
            if progressed:
                collected = list(items)
                covered_seconds = restart_coverage

        if not progressed:
            # סוף תקין רק כשזו התשובה הראשונה והיא לא נקטעה: המודל קבע שאין
            # בקטע הזה דיבור (למשל הפסקה באמצע פגישה ארוכה, ראה
            # _transcribe_in_pieces). בכל מקרה אחר המודל נתקע.
            complete = round_index == 0 and not truncated
            break

        if not truncated:
            complete = True
            break

    if not complete:
        # תמלול חלקי **אסור** שייראה כהצלחה: הקלטה שנשמרה כ"done" עם חצי
        # תוכן היא בדיוק סוג האובדן השקט שהמנגנון הזה נועד למנוע, ורק כאן
        # ידוע שזה מה שקרה. כישלון גלוי מגיע להיסטוריה ולניסיון חוזר
        # (ראה main.py ו-_run_recording_pipeline).
        raise IncompleteTranscriptError(
            f"התמלול נקטע ולא הושלם גם אחרי {_MAX_CONTINUATIONS} בקשות המשך - "
            f"הושלמו {covered_seconds / 60:.1f} דקות ב-{len(collected)} קטעים"
        )

    return collected


# אורך קטע התמלול. נמצא ב-2026-12-02 שעל פגישה של שעה בבקשה אחת המודל
# מאבד את מקומו אחרי דקות ספורות (ראה _cut_repetition_loop). בקטע של עשר
# דקות אין לו מה לאבד, והתקלה, אם קורית, מוגבלת לקטע אחד. המחיר: בקשה
# לכל עשר דקות במקום בקשה אחת - שש בקשות לפגישה של שעה (ראה _model.py
# לגבי המכסה).
_CHUNK_SECONDS = 600.0

# הקלטה עד האורך הזה נשלחת כמו שהיא, בלי חיתוך: אין טעם לפצל 11 דקות
# לשני קטעים של 5.5.
_SINGLE_PASS_MAX_SECONDS = 720.0

# כמה שניות בסוף קטע מותר להשאיר בלי תמלול בלי לבדוק אותן: חותמות הזמן של
# המודל לא מדויקות לשנייה, וסוף שקט הוא טבעי.
_TAIL_SLACK_SECONDS = 20.0

# בדיקת השמע בזנב מתחילה כמה שניות אחרי סוף הקטע האחרון: חותמות הזמן של
# המודל מקדימות לפעמים בשנייה-שתיים, וסוף המשפט האחרון שדולף לחלון הראשון
# היה נראה כמו "עוד דיבור" ושולח בקשה מיותרת. הקטע שנשלח שוב עדיין מתחיל
# בדיוק בסוף התמלול, כך שהמרווח לא משמיט כלום.
_TAIL_MARGIN_SECONDS = 2.0

# הזנב שלא תומלל נבדק לשקט בחלונות בגודל הזה, ולא בבת אחת: כך גם הפסקה
# ארוכה שאחריה ממשיכים לדבר מתגלה, והזיכרון לא גדל עם אורך הזנב.
_TAIL_PROBE_SECONDS = 60.0

# כמה פעמים מותר לשלוח מחדש את הזנב של אותו קטע. מספיק לתקלה חד-פעמית;
# מודל שמפסיק שוב ושוב באמצע לא יתקדם מעוד ניסיונות.
_MAX_TAIL_RETRIES = 2


def _chunk_plan(duration: float) -> list[tuple[float, float]]:
    """(התחלה, אורך) לכל קטע. הקטעים שווים באורכם - בלי זנב זעיר בסוף."""
    if duration <= _SINGLE_PASS_MAX_SECONDS:
        return [(0.0, duration)]
    count = math.ceil(duration / _CHUNK_SECONDS)
    length = duration / count
    return [(index * length, length) for index in range(count)]


def _has_sound(audio_path: str, start: float, end: float) -> bool:
    """האם יש אנרגיית שמע כלשהי בטווח - כלומר אולי דיבור שלא תומלל."""
    while start < end:
        probe_end = min(start + _TAIL_PROBE_SECONDS, end)
        try:
            if not segment_is_silent(audio_path, start, probe_end):
                return True
        except Exception:
            # אי אפשר לבדוק - עדיף בקשה מיותרת מאשר להשמיט דיבור.
            return True
        start = probe_end
    return False


def _shifted(items: list[dict], offset: float) -> list[dict]:
    return [
        {
            **item,
            "start_seconds": _segment_start(item) + offset,
            "end_seconds": _segment_end(item) + offset,
        }
        for item in items
    ]


def _transcribe_in_pieces(audio_path: str, duration: float, transcribe) -> list[dict]:
    """מתמלל הקלטה ארוכה בקטעים, ומשלים כל חלק שהמודל דילג עליו.

    כל קטע נחתך לקובץ משלו ומתומלל בנפרד, וחותמות הזמן מוזזות חזרה לציר
    של ההקלטה המלאה. אם תשובה הסתיימה לפני סוף הקטע ויש עדיין שמע אחריה,
    החלק החסר נחתך לקובץ חדש ונשלח שוב - חיתוך באודיו עצמו, ולא בקשה
    מהמודל "להמשיך משנייה X", כי זה בדיוק מה שהמודל לא עושה באמינות.
    """
    collected: list[dict] = []
    work_dir = tempfile.mkdtemp(prefix="transcribe-")
    try:
        for chunk_start, chunk_length in _chunk_plan(duration):
            start = chunk_start
            end = min(chunk_start + chunk_length, duration)
            tail_retries = 0
            while True:
                length = end - start
                if start <= 0 and end >= duration:
                    piece = audio_path  # הקלטה קצרה - אין מה לחתוך
                else:
                    piece = os.path.join(work_dir, f"piece-{start:.0f}.m4a")
                    extract_chunk(audio_path, start, length, piece)
                try:
                    items = transcribe(audio_path=piece)
                    covered = max((_segment_end(i) for i in items), default=0.0)
                    missing = length - covered > _TAIL_SLACK_SECONDS and _has_sound(
                        piece, covered + _TAIL_MARGIN_SECONDS, length
                    )
                finally:
                    if piece != audio_path:
                        os.remove(piece)

                collected.extend(_shifted(items, start))
                if not missing:
                    break
                if covered <= 0 or tail_retries >= _MAX_TAIL_RETRIES:
                    # המודל לא מוצא דיבור בשמע שנשאר (רעש רקע, מוזיקה), או
                    # שכבר ניסינו מספיק. לא מפילים בגלל זה פגישה שלמה.
                    _log.warning(
                        "transcription left %.0fs-%.0fs of %s uncovered",
                        start + covered, end, os.path.basename(audio_path),
                    )
                    break
                tail_retries += 1
                start += covered
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
    return collected


def _transcribe_audio(
    *,
    audio_path: str,
    system_prompt: str,
    schema_hint: str,
    response_schema,
    client: genai.Client | None = None,
) -> list[dict]:
    """נקודת הכניסה לתמלול קובץ: בקטעים כשאורכו ידוע, אחרת בבקשה אחת."""
    client = client or genai.Client(api_key=settings.gemini_api_key)

    def transcribe(audio_path: str) -> list[dict]:
        return _transcribe_in_full(
            audio_path=audio_path,
            system_prompt=system_prompt,
            schema_hint=schema_hint,
            response_schema=response_schema,
            client=client,
        )

    duration = audio_duration_seconds(audio_path)
    if duration is None:
        items = transcribe(audio_path)
    else:
        items = _transcribe_in_pieces(audio_path, duration, transcribe)

    if not items:
        # קטע שקט באמצע פגישה הוא תקין, אבל הקלטה שלמה בלי אף מילה היא
        # כישלון גלוי, כמו קודם - לא סיכום של כלום.
        raise IncompleteTranscriptError("לא תומלל אף קטע דיבור בהקלטה")
    return items


def transcribe_meeting(
    audio_path: str, client: genai.Client | None = None
) -> list[TranscriptSegment]:
    items = _transcribe_audio(
        audio_path=audio_path,
        system_prompt=_SYSTEM_PROMPT,
        schema_hint=_SCHEMA_HINT.format(language_rule=_LANGUAGE_RULE),
        response_schema=list[_Segment],
        client=client,
    )

    segments = [
        TranscriptSegment(
            text=item["text"],
            start_seconds=item["start_seconds"],
            end_seconds=item["end_seconds"],
        )
        for item in items
        if str(item.get("text", "")).strip()
    ]
    _verify_segments_are_audible(segments, audio_path)
    return segments


_SINGLE_CHANNEL_SYSTEM_PROMPT = """\
אתה מתמלל שיחות טלפון מדויק. בקובץ שלפניך נשמע דובר אחד בלבד - זהו ערוץ
מבודד של צד אחד בשיחה. תמלל רק את הדיבור שנשמע בו, והתעלם מרעשי רקע או
מדליפה חלשה של הצד השני. פלט חייב להיות JSON תקני בלבד, ללא טקסט נוסף.
"""

_SINGLE_CHANNEL_SCHEMA_HINT = """\
החזר מערך JSON של קטעי דיבור, לפי סדר כרונולוגי, במבנה הבא בדיוק:
[
  {{"text": "...", "start_seconds": 0.0, "end_seconds": 3.2}}
]

{language_rule}"""


def transcribe_single_channel(
    audio_path: str,
    client: genai.Client | None = None,
) -> list[TranscriptSegment]:
    """תמלול ערוץ מבודד של צד אחד בשיחת טלפון.

    [client] - ראה _transcribe_in_full: שיחת טלפון קוראת לפונקציה הזו
    פעמיים ברצף (ערוץ שלי, ערוץ שני), ו-process_call_recording מעביר לשתי
    הקריאות את אותו לקוח כדי שרק חיבור HTTP אחד יהיה חי בו-זמנית.
    """
    items = _transcribe_audio(
        audio_path=audio_path,
        system_prompt=_SINGLE_CHANNEL_SYSTEM_PROMPT,
        schema_hint=_SINGLE_CHANNEL_SCHEMA_HINT.format(language_rule=_LANGUAGE_RULE),
        response_schema=list[_Segment],
        client=client,
    )

    segments = [
        TranscriptSegment(
            text=item["text"],
            start_seconds=item["start_seconds"],
            end_seconds=item["end_seconds"],
        )
        for item in items
        if str(item.get("text", "")).strip()
    ]
    _verify_segments_are_audible(segments, audio_path)
    return segments
