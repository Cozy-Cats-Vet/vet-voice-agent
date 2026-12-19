import os
import time

from vetagent.retention import prune, prune_now_and_then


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


def test_prune_now_and_then_runs_at_most_hourly(tmp_path):
    f = tmp_path / "a.json"
    f.write_text("x")
    os.utime(f, (0, 0))
    assert prune_now_and_then(tmp_path, 1) == 1
    g = tmp_path / "b.json"
    g.write_text("x")
    os.utime(g, (0, 0))
    assert prune_now_and_then(tmp_path, 1) == 0 and g.exists()
