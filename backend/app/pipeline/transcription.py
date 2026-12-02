"""תמלול פגישות גנרי באמצעות Gemini API (הבנת אודיו מולטימודלית).

התמלול הוא זרם שטוח של קטעי דיבור - בלי זיהוי דוברים; רק טקסט וחותמות זמן.
"""

import difflib
import json
import logging
import mimetypes
import os
import re
import tempfile

from google import genai
from google.genai import types
from pydantic import BaseModel

from app.config import settings
from app.models import TranscriptSegment
from app.pipeline.audio_chunks import (
    audio_duration_seconds,
    extract_clip,
    has_sound,
    plan_chunks,
)
from app.pipeline.audio_silence import segment_is_silent
from app.pipeline._retry import call_with_retry

from app.pipeline._model import GEMINI_MAX_OUTPUT_TOKENS as _MAX_OUTPUT_TOKENS
from app.pipeline._model import GEMINI_MODEL as _MODEL

log = logging.getLogger(__name__)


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


def _covered_until(items: list[dict]) -> float:
    return max((_segment_end(i) for i in items), default=0.0)


# ---------- לולאת חזרה ----------
#
# מודל שפה שמתמלל אודיו ארוך עלול "להיתקע" ולחזור שוב ושוב על אותו גוש
# טקסט, ואז לסגור JSON תקין כאילו סיים. זה מה שקרה ב-2026-12-02 (ראה
# audio_chunks.py): 4-5 דקות אמיתיות, ואחריהן אותו גוש עוד שלוש פעמים, עם
# חותמות זמן שהמשיכו לעלות. בלי זיהוי, העותקים גם נספרים ככיסוי של ההקלטה
# וגם מסתירים שהתמלול בעצם נעצר.
#
# קטע נחשב חזרה כשהטקסט שלו כבר הופיע מילה במילה, והוא חלק מרצף של לפחות
# _REPEAT_MIN_SEGMENTS קטעים כאלה שיחד מכילים לפחות _REPEAT_MIN_WORDS מילים.
# דיבור אמיתי חוזר על "כן", "נכון", "אוקיי" - לא על עשרים מילים ברצף, מילה
# במילה, בכמה משפטים צמודים.
_REPEAT_MIN_SEGMENTS = 2
_REPEAT_MIN_WORDS = 20
# העותק הראשון בלולאה לפעמים שונה מעט מהמקור ("אז אה, אז" מול "אז, אז").
# קטע שצמוד לפני רצף חזרה ודומה לקטע המקביל במקור ברמה הזו - נופל גם הוא.
_REPEAT_FUZZY_RATIO = 0.85

_PUNCTUATION_RE = re.compile(r"[^\w\s]")


def _normalize(text: str) -> str:
    return " ".join(_PUNCTUATION_RE.sub(" ", text).lower().split())


def _similar(a: str, b: str) -> bool:
    return bool(a and b) and (
        difflib.SequenceMatcher(None, a, b).ratio() >= _REPEAT_FUZZY_RATIO
    )


def _drop_repeated_runs(items: list[dict]) -> tuple[list[dict], bool]:
    """מסיר רצפים שהם עותק של טקסט שכבר תומלל. מחזיר (הקטעים, האם הוסר משהו).

    משמש גם לחפיפה בגבול של בקשת המשך (המודל חוזר על משפט או שניים שכבר
    היו, בחותמת זמן מאוחרת מעט) - אותו טיפול בדיוק: המקור נשאר, העותק נופל,
    ומה שבא אחריו נשמר.
    """
    norms = [_normalize(str(item.get("text", ""))) for item in items]
    first_seen: dict[str, int] = {}
    source: list[int | None] = [None] * len(items)
    for index, norm in enumerate(norms):
        if not norm:
            continue
        if norm in first_seen:
            source[index] = first_seen[norm]
        else:
            first_seen[norm] = index

    drop: set[int] = set()
    index = 0
    while index < len(items):
        if source[index] is None:
            index += 1
            continue
        end = index
        while end < len(items) and source[end] is not None:
            end += 1
        words = sum(len(norms[k].split()) for k in range(index, end))
        if end - index >= _REPEAT_MIN_SEGMENTS and words >= _REPEAT_MIN_WORDS:
            drop.update(range(index, end))
            before, mirror = index - 1, source[index] - 1
            while 0 <= mirror < before and before not in drop and _similar(
                norms[before], norms[mirror]
            ):
                drop.add(before)
                before, mirror = before - 1, mirror - 1
        index = end

    if not drop:
        return items, False
    return [item for k, item in enumerate(items) if k not in drop], True


# ---------- כיסוי עד סוף האודיו ----------

# זנב לא מתומלל קצר מזה לא נבדק בכלל: המשפט האחרון מסתיים בדרך כלל כמה
# שניות לפני שלוחצים "עצור".
_TAIL_GRACE_SECONDS = 20.0


def _reached_end(
    audio_path: str, covered_seconds: float, expected_seconds: float | None
) -> bool:
    """האם התמלול הגיע לסוף האודיו - או שמה שנשאר אחריו הוא שקט.

    עד 2026-12-02 תשובה שהסתיימה ב-STOP נחשבה תמיד לתמלול שלם. זה בדיוק
    החור שדרכו פגישה בת שעה נשמרה עם תמלול של 5 דקות.
    """
    if expected_seconds is None:
        return True  # אין אורך ידוע (ffprobe נכשל) - אין מול מה לבדוק
    if expected_seconds - covered_seconds <= _TAIL_GRACE_SECONDS:
        return True
    return not has_sound(audio_path, covered_seconds, expected_seconds)


def _transcribe_in_full(
    *,
    audio_path: str,
    system_prompt: str,
    schema_hint: str,
    response_schema,
    client: genai.Client | None = None,
    expected_seconds: float | None = None,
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

    [expected_seconds] הוא אורך הקובץ. כשהוא ידוע, תשובה שהסתיימה כרגיל
    (STOP) אבל לא הגיעה לסוף האודיו - בזמן שנשאר שם קול - נחשבת לתמלול
    שנעצר מוקדם ומקבלת בקשת המשך, בדיוק כמו תשובה קטועה.
    """
    client = client or genai.Client(api_key=settings.gemini_api_key)
    uploaded_file = client.files.upload(
        file=audio_path,
        config=types.UploadFileConfig(mime_type=_mime_type_for(audio_path)),
    )

    collected: list[dict] = []
    covered_seconds = 0.0
    complete = False
    # למה נשלחה בקשת ההמשך הנוכחית: "truncated" (התשובה הקודמת נקטעה) או
    # "coverage" (הקודמת הסתיימה כרגיל אבל לא הגיעה לסוף האודיו).
    pending: str | None = None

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
        truncated = salvaged or _hit_output_ceiling(response)

        # בסבב המשך המודל עלול לפתוח מעט לפני הנקודה שביקשנו; הקטעים
        # שכבר בידינו נשמטים כדי שהתמלול לא יכפיל משפטים.
        floor = covered_seconds - _RESUME_TOLERANCE_SECONDS if round_index else -1.0
        fresh = [item for item in items if _segment_start(item) > floor]

        if fresh:
            candidate = collected + fresh
        else:
            # המודל התעלם מבקשת ההמשך והתחיל לתמלל מחדש מההתחלה. אם הפעם
            # הוא הגיע רחוק יותר - בלי לספור עותקים של לולאה - זה ניסיון שלם
            # יותר, והוא מחליף את מה שבידינו.
            restarted, _ = _drop_repeated_runs(list(items))
            candidate = (
                restarted if _covered_until(restarted) > covered_seconds else collected
            )

        candidate, looped = _drop_repeated_runs(candidate)
        if looped:
            log.warning(
                "transcription round %d repeated earlier text; dropped the copies "
                "(real coverage %.0fs)", round_index, _covered_until(candidate),
            )
        new_covered = _covered_until(candidate)
        progressed = new_covered > covered_seconds
        collected, covered_seconds = candidate, new_covered

        if pending is not None and not progressed:
            # בקשת ההמשך לא הוסיפה כלום. אחרי קטיעה, או כשהמודל רק חזר על
            # עצמו - הוא תקוע, ואין טעם בעוד סבב. אבל אחרי תשובה שלמה שפשוט
            # לא הגיעה לסוף, תשובה נקייה בלי שום דבר חדש היא המודל שאומר
            # שאין שם עוד דיבור (רעש רקע, מוזיקה) - וזה תמלול שלם.
            complete = pending == "coverage" and not truncated and not looped
            break

        if truncated:
            pending = "truncated"
            continue

        if _reached_end(audio_path, covered_seconds, expected_seconds):
            complete = True
            break

        log.warning(
            "transcription stopped at %.0fs of %.0fs while audio continues; "
            "requesting continuation", covered_seconds, expected_seconds,
        )
        pending = "coverage"

    if not complete:
        # תמלול חלקי **אסור** שייראה כהצלחה: הקלטה שנשמרה כ"done" עם חצי
        # תוכן היא בדיוק סוג האובדן השקט שהמנגנון הזה נועד למנוע, ורק כאן
        # ידוע שזה מה שקרה. כישלון גלוי מגיע להיסטוריה ולניסיון חוזר
        # (ראה main.py ו-_run_recording_pipeline).
        raise IncompleteTranscriptError(
            f"התמלול לא הגיע לסוף האודיו גם אחרי {round_index + 1} בקשות - "
            f"הושלמו {covered_seconds / 60:.1f} דקות ב-{len(collected)} קטעים"
        )

    return collected


def _transcribe_audio(
    *,
    audio_path: str,
    system_prompt: str,
    schema_hint: str,
    response_schema,
    client: genai.Client | None = None,
) -> list[dict]:
    """מתמלל הקלטה בכל אורך: קצרה בבקשה אחת, ארוכה בקטעים (ראה
    audio_chunks.py). חותמות הזמן בפלט נמדדות תמיד מתחילת ההקלטה כולה."""
    client = client or genai.Client(api_key=settings.gemini_api_key)
    request = dict(
        system_prompt=system_prompt,
        schema_hint=schema_hint,
        response_schema=response_schema,
        client=client,
    )

    duration = audio_duration_seconds(audio_path)
    spans = (
        plan_chunks(audio_path, duration, settings.transcription_chunk_seconds)
        if duration
        else []
    )

    if len(spans) <= 1:
        items = _transcribe_in_full(
            audio_path=audio_path, expected_seconds=duration, **request
        )
    else:
        items = []
        with tempfile.TemporaryDirectory(prefix="meetingscribe_chunks_") as tmp_dir:
            for index, (start, end) in enumerate(spans):
                chunk_path = os.path.join(tmp_dir, f"chunk_{index}.m4a")
                extract_clip(audio_path, start, end, chunk_path)
                try:
                    chunk_items = _transcribe_in_full(
                        audio_path=chunk_path, expected_seconds=end - start, **request
                    )
                except IncompleteTranscriptError as e:
                    raise IncompleteTranscriptError(
                        f"קטע {index + 1} מתוך {len(spans)} "
                        f"(דקות {start / 60:.1f}-{end / 60:.1f}): {e}"
                    ) from e
                items.extend(
                    {
                        **item,
                        "start_seconds": start + _segment_start(item),
                        "end_seconds": start + _segment_end(item),
                    }
                    for item in chunk_items
                )
                os.remove(chunk_path)

    if not any(str(item.get("text", "")).strip() for item in items):
        # הקלטה שלמה בלי אף מילה נכשלה גם קודם (כתמלול "תקוע"); נשמר במפורש,
        # כי קטע שקט בודד באמצע פגישה כן מותר שיחזור ריק.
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
