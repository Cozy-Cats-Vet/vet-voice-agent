import os
import time
from datetime import datetime, timedelta, timezone

from vetagent.calllog.store import CallLogStore
from vetagent.retention import call_stem, forget_read_marks, parse_hhmm, prune, seconds_until
from vetagent.web.store import ReadState


def _stem(days_ago: float, number: str = "4105550142", tag: str = "ab12cd") -> str:
    t = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return f"{t.strftime('%Y%m%dT%H%M%S')}_{number}_{tag}"


def test_prune_removes_only_old_call_files(tmp_path):
    old, new, other = tmp_path / "a.json", tmp_path / "b_msg1.wav", tmp_path / "notes.txt"
    for f in (old, new, other):
        f.write_text("x")
    long_ago = time.time() - 40 * 86400
    os.utime(old, (long_ago, long_ago))
    os.utime(other, (long_ago, long_ago))
    assert prune(tmp_path, 0) == 0 and old.exists()  # 0 keeps everything
    assert prune(tmp_path, 30) == 1
    assert not old.exists() and new.exists() and other.exists()
    assert prune(tmp_path / "missing", 30) == 0


def test_prune_removes_every_file_of_an_old_call_by_its_start_time(tmp_path):
    old, recent = _stem(40), _stem(5, tag="ef34ab")
    names = [f"{old}.json", f"{old}.wav", f"{old}.mp3", f"{old}.ogg", f"{old}_msg1.wav", f"{old}_msg2.wav",
             f"{old}.json.tmp", f"{recent}.json", f"{recent}.mp3", f"{recent}_msg1.wav"]
    for n in names:
        (tmp_path / n).write_text("x")  # all modified just now: a correction saved today doesn't keep an old call
    assert prune(tmp_path, 30) == 7
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(n for n in names if n.startswith(recent))


def test_call_stem():
    assert call_stem("20261217T100000_4105550142_ab12cd_msg3.wav") == "20261217T100000_4105550142_ab12cd"
    assert call_stem("20261217T100000_4105550142_ab12cd.json.tmp") == "20261217T100000_4105550142_ab12cd"
    assert call_stem("20261217T100000_unknown.json") == "20261217T100000_unknown"


def test_read_marks_of_deleted_calls_are_dropped(tmp_path):
    old, recent = _stem(40), _stem(5, tag="ef34ab")
    for s in (old, recent):
        (tmp_path / f"{s}.json").write_text("{}")
    db = tmp_path / "inbox.sqlite"
    state = ReadState(db)
    state.mark([f"{old}-0", f"{old}-1", f"{recent}-0"], True)
    assert prune(tmp_path, 30, inbox_db=db) == 1
    assert set(state.all()) == {f"{recent}-0"}
    assert forget_read_marks(tmp_path, tmp_path / "missing.sqlite") == 0


def test_nightly_schedule():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("America/New_York")
    at = parse_hhmm("03:00")
    assert seconds_until(at, datetime(2026, 12, 20, 2, 59, tzinfo=tz)) == 60
    assert seconds_until(at, datetime(2026, 12, 20, 3, 0, tzinfo=tz)) == 86400  # just ran: tomorrow
    assert seconds_until(at, datetime(2026, 12, 20, 14, 0, tzinfo=tz)) == 13 * 3600
    # The night clocks go forward (March 14, 2027): 3 AM is still 3 AM on the wall, one hour sooner
    assert seconds_until(at, datetime(2027, 3, 13, 14, 0, tzinfo=tz)) == 12 * 3600


def test_staff_call_database_overwrites_deleted_text(tmp_path):
    store = CallLogStore(tmp_path / "calllog.sqlite")
    try:
        assert store.conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
    finally:
        store.close()
