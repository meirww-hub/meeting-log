"""פגישה ארוכה לא מתומללת רק בתחילתה.

נמצא ב-2026-12-02: פגישה של כשעה חזרה מהמודל כשלוש דקות תמלול אמיתי
ואחריהן אותו בלוק קטעים שלוש וחצי פעמים ברצף. התשובה הייתה JSON תקין
שהסתיים כרגיל, ולכן נשמרה כ"done", והסיכום כיסה רק את תחילת הפגישה.
הבדיקות כאן נועלות את שלושת התיקונים: זיהוי וחיתוך לולאת חזרה, תמלול
הקלטה ארוכה בקטעים, והשלמת חלק שהמודל דילג עליו.
"""

import json
import os
import random
import shutil
import subprocess

import pytest

from app.pipeline import transcription
from app.pipeline.audio_chunks import audio_duration_seconds

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe לא מותקנים",
)


def _segments_json(items: list[dict]) -> str:
    return json.dumps(items, ensure_ascii=False, indent=2)


class _FakeCandidate:
    def __init__(self, finish_reason):
        self.finish_reason = finish_reason


class _FakeResponse:
    def __init__(self, text, finish_reason="STOP"):
        self.text = text
        self.candidates = [_FakeCandidate(finish_reason)]


_VOCABULARY = (
    "תקציב ספק לוח זמנים מכונה איכות הזמנות מלאי משלוח לקוח חשבונית מכרז "
    "בדיקה תכנון אישור דוח שיווק גיוס הדרכה אתר מחסן רכש תחזוקה מדידה "
    "פרויקט שותף חוזה מחיר עלות תזרים"
).split()


def _sentence(i: int) -> str:
    """משפט שונה באמת מכל משפט אחר - לא תבנית עם ספרה שמתחלפת, שהייתה
    נראית כמעט-כפילות."""
    words = random.Random(i).sample(_VOCABULARY, 8)
    return " ".join(words)


def _seg(text: str, start: float, end: float) -> dict:
    return {"text": text, "start_seconds": start, "end_seconds": end}


# ---------- זיהוי לולאת חזרה ----------


def test_loop_like_the_real_meeting_is_cut_after_the_first_occurrence():
    """אותו מבנה כמו בפגישה האמיתית: תוכן ייחודי, ואז בלוק שחוזר כמה פעמים
    כשהקטע הפותח שלו חוזר בניסוח כמעט זהה ולא מדויק."""
    intro = [_seg(_sentence(i), i * 10.0, i * 10.0 + 9) for i in range(5)]
    opener = "אז אה, אז אני שם את זה על השולחן ויש פה לחץ להביא תוצאות"
    opener_again = "אז, אז אני שם את זה על השולחן ויש פה לחץ להביא תוצאות"
    body = [f"וזה המשפט החוזר מספר {i} שבתוך הבלוק" for i in range(6)]

    items = list(intro)
    t = 50.0
    for occurrence in range(4):
        first_text = opener if occurrence == 0 else opener_again
        block = [first_text] + body if occurrence < 3 else [first_text] + body[:2]
        for text in block:
            items.append(_seg(text, t, t + 9))
            t += 10

    kept, looped = transcription._cut_repetition_loop(items)

    assert looped is True
    assert kept == items[: 5 + 7], "נשאר יותר (או פחות) מהמופע הראשון של הבלוק"


def test_short_legitimate_repetition_is_not_a_loop():
    items = [_seg(t, i, i + 1) for i, t in enumerate(["כן", "כן", "כן", "כן", "כן", "כן", "כן"])]

    assert transcription._cut_repetition_loop(items) == (items, False)


def test_distinct_transcript_is_untouched():
    items = [_seg(_sentence(i), i * 10.0, i * 10.0 + 9) for i in range(40)]

    assert transcription._cut_repetition_loop(items) == (items, False)


# ---------- לולאה בתוך תמלול: בקשת המשך במקום הצלחה שקטה ----------


@pytest.fixture
def fake_gemini(monkeypatch):
    """Gemini מדומה. כל תשובה נקבעת לפי הקובץ שהועלה והפרומפט."""
    calls: list[dict] = []
    uploads: list[dict] = []
    state = {"responder": None}

    class _FakeFiles:
        def upload(self, file, **kwargs):
            # הקטע נמחק מהדיסק אחרי התמלול, ולכן האורך נמדד כבר כאן.
            uploads.append({"path": file, "duration": audio_duration_seconds(file)})
            return {"handle": len(uploads) - 1}

    class _FakeModels:
        def generate_content(self, **kwargs):
            calls.append(kwargs)
            upload = uploads[kwargs["contents"][0]["handle"]]
            return state["responder"](upload, kwargs["contents"][1], len(calls) - 1)

    class _FakeClient:
        def __init__(self, **kwargs):
            self.files = _FakeFiles()
            self.models = _FakeModels()

    monkeypatch.setattr(transcription.genai, "Client", _FakeClient)
    monkeypatch.setattr(transcription, "segment_is_silent", lambda *a: False)
    return type("Fake", (), {"calls": calls, "uploads": uploads, "state": state})()


def test_looping_response_triggers_continuation_instead_of_silent_success(
    fake_gemini, tmp_path
):
    audio = tmp_path / "meeting.m4a"
    audio.write_bytes(b"not real audio")  # אורך לא ידוע - בקשה אחת על כל הקובץ

    genuine = [_seg(_sentence(i), i * 10.0, i * 10.0 + 9) for i in range(6)]
    looping = genuine + [
        _seg(item["text"], 60.0 + n * 10, 69.0 + n * 10)
        for n, item in enumerate(genuine[2:] * 3)
    ]
    rest = [_seg(_sentence(i), i * 10.0, i * 10.0 + 9) for i in range(6, 12)]

    def respond(upload, prompt, index):
        return _FakeResponse(_segments_json(looping if index == 0 else rest))

    fake_gemini.state["responder"] = respond

    segments = transcription.transcribe_meeting(str(audio))

    assert len(fake_gemini.calls) == 2, "לולאה הייתה צריכה בקשת המשך"
    # ההמשך מבוקש מסוף התוכן האמיתי (שנייה 59), לא מסוף הלולאה.
    assert "59" in fake_gemini.calls[1]["contents"][1]
    assert [s.text for s in segments] == [_sentence(i) for i in range(12)]


def test_continuation_that_only_repeats_old_audio_fails_loudly(fake_gemini, tmp_path):
    """המשך שחוזר על מה שכבר תומלל, תחת חותמות זמן חדשות, הוא לולאה - לא
    התקדמות - ואסור שייראה כהצלחה."""
    audio = tmp_path / "meeting.m4a"
    audio.write_bytes(b"not real audio")

    first = [_seg(_sentence(i), i * 10.0, i * 10.0 + 9) for i in range(5)]
    repeated = [_seg(item["text"], 50.0 + n * 10, 59.0 + n * 10) for n, item in enumerate(first)]

    def respond(upload, prompt, index):
        if index == 0:
            return _FakeResponse(_segments_json(first), finish_reason="MAX_TOKENS")
        return _FakeResponse(_segments_json(repeated))

    fake_gemini.state["responder"] = respond

    with pytest.raises(transcription.IncompleteTranscriptError):
        transcription.transcribe_meeting(str(audio))


# ---------- הקלטה ארוכה מתומללת בקטעים ----------
#
# הבדיקות כאן מקטינות את כל קבועי החיתוך פי 10 (קטע של דקה במקום עשר),
# כדי לרוץ על אודיו אמיתי של דקה-שתיים ולא של חצי שעה - אותו היגיון בדיוק.


@pytest.fixture
def small_chunks(monkeypatch):
    monkeypatch.setattr(transcription, "_CHUNK_SECONDS", 60.0)
    monkeypatch.setattr(transcription, "_SINGLE_PASS_MAX_SECONDS", 72.0)
    monkeypatch.setattr(transcription, "_TAIL_SLACK_SECONDS", 5.0)
    monkeypatch.setattr(transcription, "_TAIL_PROBE_SECONDS", 10.0)


def _noise_audio(path, seconds: float, silent_from: float | None = None) -> str:
    """אודיו אמיתי (m4a) עם רעש - "שמע" לבדיקת השקט. [silent_from] משתיק
    מהנקודה הזו ועד הסוף."""
    volume = "" if silent_from is None else f",volume=enable='gte(t,{silent_from})':volume=0"
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"anoisesrc=d={seconds}:c=pink:r=16000:a=0.1",
            "-af", f"anull{volume}",
            "-ac", "1", "-ar", "16000", "-c:a", "aac", "-b:a", "48k", str(path),
        ],
        check=True,
        capture_output=True,
    )
    return str(path)


def _fill(length: float, step: float = 5.0, tag: str = "") -> list[dict]:
    """קטעים שמכסים את כל [0, length], בחותמות זמן יחסיות לקובץ."""
    items, t = [], 0.0
    while t < length - 1:
        items.append(_seg(f"{tag} דיבור בשנייה {t:.0f} של הקטע", t, min(t + step, length - 1)))
        t += step
    return items


def _real_silence_check(monkeypatch):
    from app.pipeline import audio_silence

    monkeypatch.setattr(
        transcription, "segment_is_silent", audio_silence.segment_is_silent
    )


@needs_ffmpeg
def test_long_meeting_is_transcribed_in_chunks_on_one_timeline(
    fake_gemini, small_chunks, tmp_path, monkeypatch
):
    _real_silence_check(monkeypatch)
    audio = _noise_audio(tmp_path / "meeting.m4a", 150)
    fake_gemini.state["responder"] = lambda upload, prompt, i: _FakeResponse(
        _segments_json(_fill(upload["duration"], tag=f"קטע{i}"))
    )

    segments = transcription.transcribe_meeting(audio)

    # 150 שניות בקטעים של עד 60 -> 3 קטעים שווים של 50, כל אחד קובץ נפרד.
    assert len(fake_gemini.uploads) == 3
    for upload in fake_gemini.uploads:
        assert upload["duration"] == pytest.approx(50, abs=0.5)
        assert upload["path"] != audio
    # ציר זמן אחד, רציף, שמגיע עד סוף ההקלטה.
    starts = [s.start_seconds for s in segments]
    assert starts == sorted(starts)
    assert segments[-1].end_seconds > 140
    assert [s.start_seconds for s in segments if s.text.startswith("קטע1")][0] == pytest.approx(50)
    assert [s.start_seconds for s in segments if s.text.startswith("קטע2")][0] == pytest.approx(100)
    # קובצי הקטעים נמחקו.
    assert not any(os.path.exists(u["path"]) for u in fake_gemini.uploads)


@needs_ffmpeg
def test_short_recording_is_sent_whole(fake_gemini, small_chunks, tmp_path):
    audio = _noise_audio(tmp_path / "short.m4a", 70)
    fake_gemini.state["responder"] = lambda upload, prompt, i: _FakeResponse(
        _segments_json(_fill(upload["duration"]))
    )

    transcription.transcribe_meeting(audio)

    assert [u["path"] for u in fake_gemini.uploads] == [audio]


@needs_ffmpeg
def test_part_the_model_skipped_is_cut_out_and_sent_again(
    fake_gemini, small_chunks, tmp_path, monkeypatch
):
    """המודל עצר אחרי רבע מהאודיו, ב-STOP רגיל ובלי שום סימן לקטיעה. השאר
    נחתך מהאודיו ונשלח כקובץ חדש."""
    _real_silence_check(monkeypatch)
    audio = _noise_audio(tmp_path / "meeting.m4a", 60)

    def respond(upload, prompt, index):
        if index == 0:
            return _FakeResponse(_segments_json(_fill(15, tag="התחלה")))
        return _FakeResponse(_segments_json(_fill(upload["duration"], tag="המשך")))

    fake_gemini.state["responder"] = respond

    segments = transcription.transcribe_meeting(audio)

    assert len(fake_gemini.uploads) == 2
    assert fake_gemini.uploads[1]["duration"] == pytest.approx(60 - 14, abs=0.5)
    tail = [s for s in segments if s.text.startswith("המשך")]
    assert tail and tail[0].start_seconds == pytest.approx(14)
    assert segments[-1].end_seconds > 55


@needs_ffmpeg
def test_silent_tail_is_not_sent_again(fake_gemini, small_chunks, tmp_path, monkeypatch):
    _real_silence_check(monkeypatch)
    audio = _noise_audio(tmp_path / "meeting.m4a", 60, silent_from=15)
    fake_gemini.state["responder"] = lambda upload, prompt, i: _FakeResponse(
        _segments_json(_fill(15))
    )

    transcription.transcribe_meeting(audio)

    assert len(fake_gemini.uploads) == 1


@needs_ffmpeg
def test_silent_chunk_in_the_middle_does_not_fail_the_meeting(
    fake_gemini, small_chunks, tmp_path
):
    """הפסקה באמצע פגישה: קטע בלי אף מילה הוא תקין."""
    audio = _noise_audio(tmp_path / "meeting.m4a", 150)

    def respond(upload, prompt, index):
        if index == 1:
            return _FakeResponse("[]")
        return _FakeResponse(_segments_json(_fill(upload["duration"])))

    fake_gemini.state["responder"] = respond

    segments = transcription.transcribe_meeting(audio)

    assert segments[0].start_seconds < 5
    assert segments[-1].end_seconds > 140
    assert not any(52 < s.start_seconds < 98 for s in segments)


@needs_ffmpeg
def test_recording_with_no_speech_at_all_still_fails_loudly(
    fake_gemini, small_chunks, tmp_path
):
    audio = _noise_audio(tmp_path / "meeting.m4a", 30)
    fake_gemini.state["responder"] = lambda upload, prompt, i: _FakeResponse("[]")

    with pytest.raises(transcription.IncompleteTranscriptError):
        transcription.transcribe_meeting(audio)
