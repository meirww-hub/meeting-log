"""מתמלל מחדש הקלטה שכבר עובדה, מהאודיו ששמור ב-Drive, ומעדכן את התמלול,
הסיכום וה-TO DO שלה במקום. נועד להקלטות שנשמרו עם תמלול חסר לפני התיקון
של 2026-12-02 (לולאת חזרה של המודל / תמלול שנעצר באמצע - ראה
pipeline/audio_chunks.py).

הרצה מהמחשב, מול backend/.env (ודורש ffmpeg ב-PATH, כמו בשרת):

    cd backend
    python scripts/retranscribe_recording.py --title "תוכניות עבודה"   # הדמיה בלבד
    python scripts/retranscribe_recording.py --title "תוכניות עבודה" --apply
    python scripts/retranscribe_recording.py --recording-id <id> --apply

בלי --title/--recording-id נבחרת ההקלטה האחרונה שהושלמה. בהדמיה מודפסים
התמלול הישן מול החדש (מספר קטעים ודקות מכוסות), הסיכום החדש והמשימות - בלי
לגעת בכלום. עם --apply:
  - מסמך התמלול ומסמך הסיכום מתעדכנים במקום (אותם קישורים).
  - גיליון ה-TO DO נבנה מחדש (גיליון חדש באותו שם, הישן עובר לפח), כי אין
    עדכון במקום לגיליון עם טאב הגאנט. הקישור החדש נשמר ב-Firestore.
  - התמלול המובנה והסיכום נשמרים ב-Firestore (לצ'אט ולאפליקציה).
"""

import argparse
import datetime
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from google import genai  # noqa: E402

from app.config import settings  # noqa: E402
from app.models import TranscriptSegment  # noqa: E402
from app.pipeline import edit  # noqa: E402
from app.pipeline.summarize import summarize_and_extract_todos  # noqa: E402
from app.pipeline.transcription import (  # noqa: E402
    transcribe_meeting,
    transcribe_single_channel,
)
from app.services import drive as drive_service  # noqa: E402
from app.services import firestore_store  # noqa: E402

_USER_ID = "primary_user"


def _find_recording(recording_id: str | None, title: str | None) -> dict:
    if recording_id:
        record = firestore_store.get_recording(recording_id)
        if record is None:
            sys.exit(f"לא נמצאה הקלטה {recording_id}")
        return {"recording_id": recording_id, **record}

    done = [
        r for r in firestore_store.list_recordings(_USER_ID) if r.get("status") == "done"
    ]
    if title:
        done = [r for r in done if title in (r.get("title") or "")]
    done.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    if not done:
        sys.exit("לא נמצאה הקלטה מתאימה")
    if title and len(done) > 1:
        print(f"נמצאו {len(done)} הקלטות מתאימות - נבחרה האחרונה:")
        for r in done:
            print(f"  {r.get('recording_id')}  {r.get('title')}")
    return done[0]


def _coverage(segments: list[TranscriptSegment]) -> str:
    end = max((s.end_seconds for s in segments), default=0.0)
    words = sum(len(s.text.split()) for s in segments)
    return f"{len(segments)} קטעים, {words} מילים, עד דקה {end / 60:.1f}"


def _transcribe(paths: list[str]) -> list[TranscriptSegment]:
    if len(paths) >= 2:  # שיחת טלפון: שני ערוצים, כמו process_call_recording
        client = genai.Client(api_key=settings.gemini_api_key)
        mine = transcribe_single_channel(paths[0], client=client)
        theirs = transcribe_single_channel(paths[1], client=client)
        return sorted(mine + theirs, key=lambda s: s.start_seconds)
    return transcribe_meeting(paths[0])


def retranscribe(recording_id: str | None, title: str | None, apply: bool) -> None:
    record = _find_recording(recording_id, title)
    rec_id = record["recording_id"]
    rec_title = record.get("title") or rec_id
    print(f"=== {rec_title} ({rec_id}) ===", flush=True)

    audio_ids = edit.audio_file_ids(record)
    if not audio_ids:
        sys.exit("אין להקלטה קובץ אודיו ב-Drive")

    with tempfile.TemporaryDirectory() as tmp_dir:
        paths = []
        for index, file_id in enumerate(audio_ids[:2]):
            path = pathlib.Path(tmp_dir) / f"channel{index}.m4a"
            path.write_bytes(drive_service.download_file(file_id))
            paths.append(str(path))
        print("מתמלל...", flush=True)
        segments = _transcribe(paths)

    old_segments = [TranscriptSegment(**s) for s in record.get("transcript") or []]
    print(f"תמלול ישן: {_coverage(old_segments)}")
    print(f"תמלול חדש: {_coverage(segments)}")

    meeting_date = record.get("date") or datetime.date.today().isoformat()
    _, summary, todos = summarize_and_extract_todos(segments, meeting_date)
    print("\n--- סיכום חדש ---")
    print(summary.strip())
    print("\n--- משימות ---")
    for todo in todos:
        print(f"  - {todo.description} | {todo.owner or '-'} | {todo.due_date or '-'}")

    if not apply:
        print("\nהדמיה בלבד - הרץ שוב עם --apply כדי לעדכן בפועל")
        return

    transcript_doc = edit._doc_id(record, "drive_transcript_doc_id", "drive_transcript_url")
    summary_doc = edit._doc_id(record, "drive_summary_doc_id", "drive_summary_url")
    old_todo = edit._doc_id(record, "drive_todo_file_id", "drive_todo_url")

    if transcript_doc:
        drive_service.update_text_doc(
            transcript_doc, drive_service._transcript_to_text(segments)
        )
    if summary_doc:
        drive_service.update_summary_doc(
            summary_doc, summary, record.get("summary_written_at")
        )

    drive = drive_service._drive_client()
    new_todo = drive_service._build_todo_spreadsheet(
        drive_service._sheets_client(),
        drive,
        drive_service._file_name(drive_service.TODO_FOLDER, rec_title),
        todos,
        datetime.date.fromisoformat(meeting_date),
        drive_service._type_folder_id(drive, drive_service.TODO_FOLDER),
    )
    # הישן עובר לפח רק אחרי שהחדש נוצר - כישלון באמצע לא משאיר בלי גיליון.
    if old_todo:
        drive_service.trash_files([old_todo])

    firestore_store.update_recording_fields(
        rec_id,
        transcript=[s.model_dump() for s in segments],
        summary=summary,
        drive_todo_url=new_todo["webViewLink"],
        drive_todo_file_id=new_todo["id"],
    )
    print("\nבוצע.")
    print(f"  סיכום: {record.get('drive_summary_url')}")
    print(f"  תמלול: {record.get('drive_transcript_url')}")
    print(f"  TO DO: {new_todo['webViewLink']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recording-id", help="מזהה ההקלטה ב-Firestore")
    parser.add_argument("--title", help="חלק מכותרת הפגישה (נבחרת האחרונה שמתאימה)")
    parser.add_argument("--apply", action="store_true", help="בצע בפועל (ברירת מחדל: הדמיה)")
    args = parser.parse_args()
    retranscribe(args.recording_id, args.title, args.apply)
