"""
test_injector.py - 関連メモリの差し込み（1セッション1回）のテスト（2026-11-30）

印の置き場・daemon・時間サマリーを全部差し替えるので、本物の記憶やdaemonには触れない。
"""

import io
import json
import os
import sys
import time
from pathlib import Path

import pytest

SRC = str(Path(__file__).parent.parent / "src")
sys.path.insert(0, SRC)

# injector は読み込み時に stdout の文字コードを設定し直すので、pytest の捕捉と衝突しないよう差し替える
if not hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure = lambda **kw: None  # type: ignore[attr-defined]
if not hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure = lambda **kw: None  # type: ignore[attr-defined]
import injector as inj

NEAR = {"session_id": "other", "distance": 0.05, "user_text": "近い別の会話",
        "assistant_text": "返答", "timestamp": "2026-11-28T00:00:00Z"}


class Env:
    """差し替えた環境。calls に呼ばれた物、result に daemon の返事を持つ。"""

    def __init__(self, tmp_path, monkeypatch, capsys):
        self.posts, self.spawns = [], 0
        self.result = {"memories": [NEAR]}
        self.markers = tmp_path / "markers"
        self.capsys = capsys
        self.mp = monkeypatch
        monkeypatch.setattr(inj, "MARKERS_DIR", self.markers)
        monkeypatch.setattr(inj, "_spawn_daemon", self._spawn)
        monkeypatch.setattr(inj, "_post_daemon", self._post)
        monkeypatch.setattr(inj, "maybe_trigger_embed", lambda: None)
        monkeypatch.setattr(inj, "get_timeline_summary", lambda: "## 時間サマリー")
        monkeypatch.setattr(inj, "get_full_reminder", lambda: "")

    def _spawn(self):
        self.spawns += 1

    def _post(self, path, payload, timeout):
        self.posts.append(payload)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def run(self, data):
        class Stdin:
            buffer = io.BytesIO(json.dumps(data).encode("utf-8"))
        self.mp.setattr(sys, "stdin", Stdin())
        inj.main()
        return self.capsys.readouterr().out

    def marks(self):
        return sorted(p.name for p in self.markers.glob("*.mem_injected")) if self.markers.is_dir() else []


@pytest.fixture
def env(tmp_path, monkeypatch, capsys):
    return Env(tmp_path, monkeypatch, capsys)


def test_injected_once_per_session(env):
    out = env.run({"session_id": "S1", "prompt": "前の話の続きをやる"})
    assert "近い別の会話" in out and env.marks() == ["S1.mem_injected"]
    out = env.run({"session_id": "S1", "prompt": "次の話をしよう"})
    assert "時間サマリー" in out and "関連メモリ" not in out and len(env.posts) == 1


@pytest.mark.parametrize("prompt", [
    "おはよう", "おはようございます。", "こんばんは！", "お疲れ様です", "よろしくお願いします。",
    "お願いします。", "ありがとうございます！", "続きをやる", "前の続きだ", "再開する。", "thank you",
    "/recall", "/sl", "/recall あああ いいい", "うん", "続けろ", "", "   ",
    "<task-notification>done</task-notification>",
])
def test_greeting_and_command_do_not_burn_the_mark(env, prompt):
    """挨拶・短い一言・コマンドの発言では検索せず、印も焼かない。次の本題で差し込む"""
    out = env.run({"session_id": "S1", "prompt": prompt})
    assert "時間サマリー" in out and env.posts == [] and env.marks() == []
    assert "近い別の会話" in env.run({"session_id": "S1", "prompt": "あいうえおかき"})


@pytest.mark.parametrize("prompt", ["おはよう。昨日の続きをやる", "/c/sui の中を見てくれ", "あいうえおか"])
def test_topic_after_greeting_is_searched(env, prompt):
    env.run({"session_id": "S1", "prompt": prompt})
    assert len(env.posts) == 1


def test_daemon_down_then_up(env):
    env.result = ConnectionRefusedError()
    assert "関連メモリ" not in env.run({"session_id": "S1", "prompt": "前の話の続きをやる"})
    assert env.spawns == 1 and env.marks() == []
    env.result = {"memories": [NEAR]}
    assert "近い別の会話" in env.run({"session_id": "S1", "prompt": "それで続きだが"})


@pytest.mark.parametrize("result", [{"memories": "x"}, [], "x", {"memories": None}])
def test_odd_response_is_ignored(env, result):
    env.result = result
    out = env.run({"session_id": "S1", "prompt": "前の話の続きをやる"})
    assert "時間サマリー" in out and "関連メモリ" not in out and env.marks() == []


def test_filters(env):
    """自分の会話・遠い物・距離の無い物・人が打っていない物・重複は差し込まない"""
    env.result = {"memories": [
        {**NEAR, "session_id": "S1", "user_text": "自分の会話"},
        {**NEAR, "distance": 0.2, "user_text": "遠い物"},
        {**NEAR, "distance": None, "user_text": "距離の無い物"},
        {**NEAR, "user_text": "<task-notification>通知"},
        "x", NEAR, NEAR,
    ]}
    out = env.run({"session_id": "S1", "prompt": "前の話の続きをやる"})
    assert out.count("### ") == 1 and "近い別の会話" in out


def test_unwritable_mark_keeps_the_timeline(env, tmp_path, monkeypatch):
    """印が書けなくても時間サマリーは出る。差し込みはしない（発言のたびに繰り返すため）"""
    blocked = tmp_path / "blocked"
    blocked.write_text("x")
    monkeypatch.setattr(inj, "MARKERS_DIR", blocked)
    out = env.run({"session_id": "S1", "prompt": "前の話の続きをやる"})
    assert "時間サマリー" in out and "関連メモリ" not in out


def test_old_marks_are_removed(env):
    env.markers.mkdir()
    old, new, other = (env.markers / n for n in ("old.mem_injected", "new.mem_injected", "old.sl_time"))
    for p in (old, new, other):
        p.touch()
    past = time.time() - 60 * 86400
    os.utime(old, (past, past))
    os.utime(other, (past, past))
    env.run({"session_id": "S1", "prompt": "前の話の続きをやる"})
    assert not old.exists() and new.exists() and other.exists()


@pytest.mark.parametrize("data", [[], "x", None, 5, {"prompt": 123}, {"prompt": None}, {"session_id": 5}, {}])
def test_odd_input_still_prints_the_timeline(env, data):
    assert "時間サマリー" in env.run(data)


@pytest.mark.parametrize("sid", ["..\\..\\x", "a/b", "", "a_b", None, 5, ["x"], {}])
def test_odd_session_id_is_not_used_as_a_file_name(env, sid):
    out = env.run({"session_id": sid, "prompt": "前の話の続きをやる"})
    assert env.marks() == [] and "時間サマリー" in out


@pytest.mark.parametrize("name", ["get_timeline_summary", "get_full_reminder"])
def test_one_failure_does_not_hide_the_rest(env, monkeypatch, name):
    """時間サマリーかリマインドの片方が失敗しても、残りは出る"""
    def boom():
        raise ValueError("x")
    monkeypatch.setattr(inj, name, boom)
    assert "近い別の会話" in env.run({"session_id": "S1", "prompt": "前の話の続きをやる"})


def test_sui_memory_dir(tmp_path, monkeypatch):
    """本体の置き場：環境変数が先。無ければ隣のフォルダを、新しい名前・旧い名前の順に探す"""
    monkeypatch.setattr(inj, "__file__", str(tmp_path / "kizami" / "src" / "injector.py"))
    monkeypatch.setenv("SUI_MEMORY_PATH", "D:/x")
    assert inj._find_sui_memory_dir() == Path("D:/x")
    monkeypatch.delenv("SUI_MEMORY_PATH")
    assert inj._find_sui_memory_dir() == tmp_path / "claude-vector-LTM"
    for name in ("sui-memory", "claude-vector-LTM"):
        (tmp_path / name / "src").mkdir(parents=True)
        (tmp_path / name / "src" / "daemon.py").touch()
        assert inj._find_sui_memory_dir() == tmp_path / name


@pytest.mark.parametrize("prompt", [123, None, ["前の話の続き"], {"a": 1}])
def test_prompt_of_another_shape_does_not_break_the_hook(env, prompt):
    """発言が文字列でない時も、時間サマリーは出て、検索はしない"""
    assert "時間サマリー" in env.run({"session_id": "S1", "prompt": prompt})
    assert env.posts == []


@pytest.mark.parametrize("value", ["x", "2026-13-45T00:00:00", "2026-11-30T99:00:00Z", 1e20, -1e20, "", b"\xff"])
def test_unreadable_date_is_treated_as_missing(tmp_path, value):
    """DBの日時が壊れていても、時間サマリーとリマインドは例外を出さない"""
    import sqlite3
    import reminder
    import timeline
    db = tmp_path / "m.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE memories (session_id TEXT, created_at)")
    conn.execute("INSERT INTO memories VALUES ('s', ?)", (value,))
    conn.commit()
    conn.close()
    assert timeline.get_timeline_summary(db) == ""
    assert reminder.get_full_reminder(db) == ""
