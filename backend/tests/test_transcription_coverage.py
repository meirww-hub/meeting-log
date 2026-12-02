"""תמלול שנעצר באמצע ההקלטה לא נשמר כאילו הוא שלם.

נמצא ב-2026-12-02: פגישה בת ~61 דקות תומללה כ-4-5 דקות אמיתיות, ואחריהן
אותו גוש טקסט עוד שלוש פעמים (לולאת חזרה של המודל), עם תשובה תקינה שהסתיימה
ב-STOP. הקוד ראה תמלול "שלם", והסיכום כיסה רק את פתיחת הפגישה.

הבדיקות כאן נועלות שלושה דברים: זיהוי והסרה של לולאת חזרה, בקשת המשך כשהתמלול
לא הגיע לסוף האודיו, וחלוקת הקלטה ארוכה לקטעים עם חותמות זמן נכונות.
"""

import json
import shutil
import subprocess

import pytest

from app.pipeline import audio_chunks, transcription


def _segments_json(items: list[dict]) -> str:
    return json.dumps(items, ensure_ascii=False, indent=2)


def _seg(text: str, start: float, end: float) -> dict:
    return {"text": text, "start_seconds": start, "end_seconds": end}


class _FakeCandidate:
    def __init__(self, finish_reason):
        self.finish_reason = finish_reason


class _FakeResponse:
    def __init__(self, text, finish_reason="STOP"):
        self.text = text
        self.candidates = [_FakeCandidate(finish_reason)]


@pytest.fixture
def fake_gemini(monkeypatch):
    calls: list[dict] = []
    uploads: list[str] = []
    responses: list[_FakeResponse] = []

    class _FakeFiles:
        def upload(self, **kwargs):
            uploads.append(kwargs["file"])
            return f"uploaded:{kwargs['file']}"

    class _FakeModels:
        def generate_content(self, **kwargs):
            calls.append(kwargs)
            return responses[len(calls) - 1]

    class _FakeClient:
        def __init__(self, **kwargs):
            self.files = _FakeFiles()
            self.models = _FakeModels()

    monkeypatch.setattr(transcription.genai, "Client", _FakeClient)
    monkeypatch.setattr(transcription, "segment_is_silent", lambda *a: False)
    return type(
        "Fake", (), {"calls": calls, "uploads": uploads, "responses": responses}
    )()


def _known_length(monkeypatch, seconds: float, *, tail_has_sound: bool = True):
    """הקלטה באורך ידוע שנכנסת בקטע אחד (בלי ffmpeg אמיתי)."""
    monkeypatch.setattr(transcription, "audio_duration_seconds", lambda _p: seconds)
    monkeypatch.setattr(transcription, "has_sound", lambda *a: tail_has_sound)


# גוש שמדמה את מה שקרה בפועל: פתיחה אמיתית, ואז אותו קטע חוזר שוב ושוב.
_OPENING = [
    "כל שנה אנחנו משתפרים קצת ונהיים קצת יותר ממוקדים בתוכניות העבודה",
    "בתוכניות העבודה יש תמיד שתי רמות, המדדים המרכזיים וסדרת הפעולות עצמה",
    "ברמת הביצוע המשימות שהוגדרו לשנה הזאת כמעט כולן הושלמו או בעיצומן",
]
_LOOPED = [
    "אז אה, אז אני שם את זה על השולחן, יש פה לחץ להביא את התוצאות וליישר קו לביצועים",
    "רק תדמיינו כמה זה משפיע על הפרויקט הגדול ועל תזרים המזומנים של החברה",
    "אבל בסך הכל האינדיקטורים טובים ואנחנו צריכים להמשיך לתת בכל הכוח",
    "מה עוד עשינו לקראת סוף השנה, הלכנו על מהלך מאוד רחב של שינוי בפוזיציות",
]
# העותקים בלולאה פותחים בגרסה מעט שונה של המשפט הראשון - בדיוק כמו בתקלה.
_LOOPED_VARIANT = [
    "אז, אז אני שם את זה על השולחן, יש פה לחץ להביא את התוצאות וליישר קו לביצועים",
    *_LOOPED[1:],
]


def _looping_response(copies: int, seconds_per_segment: float = 20.0) -> list[dict]:
    texts = _OPENING + _LOOPED + _LOOPED_VARIANT * copies
    return [
        _seg(t, i * seconds_per_segment, i * seconds_per_segment + seconds_per_segment - 1)
        for i, t in enumerate(texts)
    ]


# ---------- זיהוי לולאת חזרה ----------


def test_repetition_loop_is_cut_back_to_the_real_content():
    items = _looping_response(copies=3)

    kept, looped = transcription._drop_repeated_runs(items)

    assert looped is True
    assert [i["text"] for i in kept] == _OPENING + _LOOPED


def test_overlap_at_a_continuation_boundary_keeps_what_follows():
    """המודל חוזר על שני משפטים שכבר היו ואז ממשיך - רק החפיפה נופלת."""
    texts = _OPENING + _LOOPED[:2] + _LOOPED[:2] + _LOOPED[2:]
    items = [_seg(t, i * 10.0, i * 10.0 + 9) for i, t in enumerate(texts)]

    kept, looped = transcription._drop_repeated_runs(items)

    assert looped is True
    assert [i["text"] for i in kept] == _OPENING + _LOOPED


def test_natural_short_repetitions_are_not_a_loop():
    texts = ["כן", "נכון", "מה שאמרת קודם על הלוחות זמנים", "כן", "נכון", "אוקיי", "כן"]
    items = [_seg(t, float(i), i + 0.9) for i, t in enumerate(texts)]

    kept, looped = transcription._drop_repeated_runs(items)

    assert looped is False
    assert kept == items


# ---------- כיסוי עד סוף האודיו ----------


def test_looping_answer_is_not_accepted_as_a_full_transcript(
    fake_gemini, monkeypatch, tmp_path
):
    """שחזור התקלה: תשובה תקינה עם STOP, שהעותקים שלה "מכסים" את כל
    ההקלטה - אבל התוכן האמיתי נגמר הרבה לפני."""
    audio = tmp_path / "meeting.m4a"
    audio.write_bytes(b"audio")
    looping = _looping_response(copies=3)
    _known_length(monkeypatch, seconds=looping[-1]["end_seconds"] + 5)

    fake_gemini.responses.append(_FakeResponse(_segments_json(looping)))
    real_end = (len(_OPENING) + len(_LOOPED)) * 20.0 - 1
    rest = [
        _seg("ההמשך האמיתי של הפגישה אחרי הפתיחה", real_end + 1, real_end + 20),
        _seg("והסיכום של הדיון בסוף הפגישה", real_end + 21, looping[-1]["end_seconds"]),
    ]
    fake_gemini.responses.append(_FakeResponse(_segments_json(rest)))

    segments = transcription.transcribe_meeting(str(audio))

    assert len(fake_gemini.calls) == 2, "הלולאה הייתה צריכה בקשת המשך"
    assert f"{real_end:.0f}" in fake_gemini.calls[1]["contents"][1], (
        "ההמשך צריך להתחיל מסוף התוכן האמיתי, לא מסוף העותקים"
    )
    assert [s.text for s in segments] == _OPENING + _LOOPED + [r["text"] for r in rest]


def test_answer_that_stops_early_gets_a_continuation(fake_gemini, monkeypatch, tmp_path):
    audio = tmp_path / "meeting.m4a"
    audio.write_bytes(b"audio")
    _known_length(monkeypatch, seconds=600.0)

    fake_gemini.responses.append(_FakeResponse(_segments_json([_seg("פתיחה", 0, 120)])))
    fake_gemini.responses.append(_FakeResponse(_segments_json([_seg("המשך", 121, 595)])))

    segments = transcription.transcribe_meeting(str(audio))

    assert len(fake_gemini.calls) == 2
    assert "120" in fake_gemini.calls[1]["contents"][1]
    assert [s.text for s in segments] == ["פתיחה", "המשך"]


def test_silent_tail_needs_no_continuation(fake_gemini, monkeypatch, tmp_path):
    """פגישה שנגמרה ונשארה מוקלטת עוד כמה דקות - זה לא תמלול חסר."""
    audio = tmp_path / "meeting.m4a"
    audio.write_bytes(b"audio")
    _known_length(monkeypatch, seconds=600.0, tail_has_sound=False)

    fake_gemini.responses.append(_FakeResponse(_segments_json([_seg("פתיחה", 0, 120)])))

    segments = transcription.transcribe_meeting(str(audio))

    assert len(fake_gemini.calls) == 1
    assert [s.text for s in segments] == ["פתיחה"]


def test_short_tail_is_not_checked_at_all(fake_gemini, monkeypatch, tmp_path):
    audio = tmp_path / "meeting.m4a"
    audio.write_bytes(b"audio")
    _known_length(monkeypatch, seconds=130.0)

    fake_gemini.responses.append(_FakeResponse(_segments_json([_seg("פתיחה", 0, 120)])))

    transcription.transcribe_meeting(str(audio))

    assert len(fake_gemini.calls) == 1


def test_clean_empty_continuation_means_nothing_left_to_transcribe(
    fake_gemini, monkeypatch, tmp_path
):
    """הזנב "נשמע" (רעש רקע), אבל המודל מאשר שאין בו דיבור - לא נכשלים."""
    audio = tmp_path / "meeting.m4a"
    audio.write_bytes(b"audio")
    _known_length(monkeypatch, seconds=600.0)

    fake_gemini.responses.append(_FakeResponse(_segments_json([_seg("פתיחה", 0, 120)])))
    fake_gemini.responses.append(_FakeResponse("[]"))

    segments = transcription.transcribe_meeting(str(audio))

    assert len(fake_gemini.calls) == 2
    assert [s.text for s in segments] == ["פתיחה"]


def test_model_that_only_loops_again_fails_loudly(fake_gemini, monkeypatch, tmp_path):
    """אם גם בקשת ההמשך רק חוזרת על הלולאה - כישלון גלוי (וניסיון חוזר
    אוטומטי), לא תמלול חלקי שנשמר כהצלחה."""
    audio = tmp_path / "meeting.m4a"
    audio.write_bytes(b"audio")
    looping = _looping_response(copies=3)
    _known_length(monkeypatch, seconds=looping[-1]["end_seconds"] + 5)

    fake_gemini.responses.append(_FakeResponse(_segments_json(looping)))
    real_end = (len(_OPENING) + len(_LOOPED)) * 20.0
    again = [
        _seg(t, real_end + i * 20.0, real_end + i * 20.0 + 19)
        for i, t in enumerate(_LOOPED_VARIANT * 2)
    ]
    fake_gemini.responses.append(_FakeResponse(_segments_json(again)))

    with pytest.raises(transcription.IncompleteTranscriptError):
        transcription.transcribe_meeting(str(audio))

    assert len(fake_gemini.calls) == 2


def test_recording_with_no_speech_at_all_still_fails(fake_gemini, monkeypatch, tmp_path):
    audio = tmp_path / "meeting.m4a"
    audio.write_bytes(b"audio")
    _known_length(monkeypatch, seconds=60.0, tail_has_sound=False)

    fake_gemini.responses.append(_FakeResponse("[]"))

    with pytest.raises(transcription.IncompleteTranscriptError):
        transcription.transcribe_meeting(str(audio))


# ---------- חלוקה לקטעים (ffmpeg אמיתי) ----------

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="דורש ffmpeg/ffprobe",
)


def _make_audio(path, pattern: list[tuple[str, float]]) -> None:
    """בונה קובץ m4a מרצף של ("tone"|"silence", שניות)."""
    inputs, labels = [], []
    for index, (kind, seconds) in enumerate(pattern):
        source = (
            f"sine=frequency=440:sample_rate=16000:duration={seconds}"
            if kind == "tone"
            else f"anullsrc=r=16000:cl=mono:d={seconds}"
        )
        inputs += ["-f", "lavfi", "-i", source]
        labels.append(f"[{index}:a]")
    graph = "".join(labels) + f"concat=n={len(pattern)}:v=0:a=1[out]"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", *inputs,
         "-filter_complex", graph, "-map", "[out]", "-ac", "1",
         "-c:a", "aac", str(path)],
        check=True,
    )


@needs_ffmpeg
def test_chunk_boundary_lands_in_a_pause(tmp_path):
    audio = tmp_path / "meeting.m4a"
    _make_audio(audio, [("tone", 9.0), ("silence", 2.0), ("tone", 9.0)])
    duration = audio_chunks.audio_duration_seconds(str(audio))

    spans = audio_chunks.plan_chunks(str(audio), duration, target_seconds=10)

    assert len(spans) == 2
    cut = spans[0][1]
    assert 9.0 <= cut <= 11.0, f"החיתוך ({cut}) לא נפל בשקט"
    assert spans[0][0] == 0.0 and spans[1] == (cut, duration)


@needs_ffmpeg
def test_has_sound_tells_silence_from_tone(tmp_path):
    audio = tmp_path / "meeting.m4a"
    _make_audio(audio, [("tone", 5.0), ("silence", 10.0)])

    assert audio_chunks.has_sound(str(audio), 0.0, 5.0) is True
    assert audio_chunks.has_sound(str(audio), 5.5, 15.0) is False


def test_duration_of_unreadable_file_is_unknown(tmp_path):
    junk = tmp_path / "junk.m4a"
    junk.write_bytes(b"not audio")

    assert audio_chunks.audio_duration_seconds(str(junk)) is None


@needs_ffmpeg
def test_long_recording_is_transcribed_in_chunks_with_absolute_times(
    fake_gemini, monkeypatch, tmp_path
):
    audio = tmp_path / "meeting.m4a"
    _make_audio(audio, [("tone", 9.5), ("silence", 1.0)] * 3)
    monkeypatch.setattr(transcription.settings, "transcription_chunk_seconds", 12)

    # כל קטע מתומלל בנפרד, עם זמנים יחסיים לתחילת הקטע.
    for index in range(3):
        fake_gemini.responses.append(
            _FakeResponse(_segments_json([_seg(f"קטע {index}", 0.5, 9.0)]))
        )

    segments = transcription.transcribe_meeting(str(audio))

    assert len(fake_gemini.uploads) == 3, "כל קטע צריך העלאה משלו"
    assert all(path != str(audio) for path in fake_gemini.uploads)
    assert [s.text for s in segments] == ["קטע 0", "קטע 1", "קטע 2"]
    starts = [s.start_seconds for s in segments]
    assert starts == sorted(starts)
    # הזמנים מוסטים לתחילת כל קטע בהקלטה המלאה.
    assert starts[0] == pytest.approx(0.5)
    assert 10.0 < starts[1] < 12.5
    assert 20.5 < starts[2] < 23.0


@needs_ffmpeg
def test_failed_chunk_names_where_in_the_recording_it_failed(
    fake_gemini, monkeypatch, tmp_path
):
    audio = tmp_path / "meeting.m4a"
    _make_audio(audio, [("tone", 9.5), ("silence", 1.0)] * 2)
    monkeypatch.setattr(transcription.settings, "transcription_chunk_seconds", 12)

    fake_gemini.responses.append(_FakeResponse(_segments_json([_seg("קטע 0", 0.5, 9.0)])))
    for _ in range(transcription._MAX_CONTINUATIONS + 1):
        fake_gemini.responses.append(
            _FakeResponse(_segments_json([_seg("תקוע", 0.5, 2.0)]), finish_reason="MAX_TOKENS")
        )

    with pytest.raises(transcription.IncompleteTranscriptError, match="קטע 2 מתוך 2"):
        transcription.transcribe_meeting(str(audio))


def test_restart_from_zero_with_a_loop_keeps_only_the_real_new_content(
    fake_gemini, monkeypatch, tmp_path
):
    """אחרי קטיעה, המודל מתעלם מבקשת ההמשך, מתחיל מאפס - ונכנס ללולאה.
    הקטע האמיתי שחסר (זה שנקטע) נלקח מהתשובה, והעותקים של הלולאה לא."""
    audio = tmp_path / "meeting.m4a"
    audio.write_bytes(b"audio")
    _known_length(monkeypatch, seconds=590.0, tail_has_sound=False)

    first = [_seg(t, i * 20.0, i * 20.0 + 19) for i, t in enumerate(_OPENING + _LOOPED)]
    fake_gemini.responses.append(
        _FakeResponse(_segments_json(first)[:-3], finish_reason="MAX_TOKENS")
    )
    fake_gemini.responses.append(_FakeResponse(_segments_json(_looping_response(copies=3))))

    segments = transcription.transcribe_meeting(str(audio))

    assert len(fake_gemini.calls) == 2
    assert [s.text for s in segments] == _OPENING + _LOOPED
