"""
injector.py - UserPromptSubmitHook エントリーポイント

時間サマリー・リマインド・関連メモリ（直近7日）を統合して
Claude Codeのシステムプロンプトに注入するためのテキストをstdoutに出力する。

関連メモリは、1セッションに一度だけ差し込む（2026-11-30）。
以前は発言のたびに差し込んでいたが、6割近くが同じセッションで既に出した物で、
差し込んだ文は会話に残り続けるため、読む量ばかり増えていた。
差し込むのは、今のセッション以外の会話で、距離が十分近い物に限る。

検索は、モデルを読み込み済みの sui-memory daemon に頼む（2026-11-23）。
このフックは発言のたびに新しいプロセスで立ち上がるため、自分で検索すると
毎回モデル（約1.2GB）を読み込み直して約9秒かかっていた。
daemon が動いていなければ裏で立ち上げ、差し込みは次の発言に回す。

また、未ベクトル化チャンクが閾値を超えた場合に daemon へ embed_pending を頼む。
"""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

# Windowsのcp932問題を回避するためstdout/stderrをUTF-8に再設定する
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# kizamiのsrc/をパスに追加してローカルモジュールをimportできるようにする
sys.path.insert(0, str(Path(__file__).parent))

# バックグラウンドembed設定
EMBED_THRESHOLD = 30                                          # この件数以上で自動起動
DB_PATH = Path.home() / ".sui-memory" / "memory.db"

# sui-memory daemon の設定
def _find_sui_memory_dir() -> Path:
    """
    claude-vector-LTM（旧 sui-memory）の置き場。環境変数 SUI_MEMORY_PATH があればそれを使い、
    無ければ kizami の隣のフォルダを探す。
    """
    env = os.environ.get("SUI_MEMORY_PATH")
    if env:
        return Path(env)
    parent = Path(__file__).resolve().parents[2]
    for name in ("claude-vector-LTM", "sui-memory"):
        if (parent / name / "src" / "daemon.py").is_file():
            return parent / name
    return parent / "claude-vector-LTM"


SUI_MEMORY_DIR = str(_find_sui_memory_dir())
# uv は場所を固定して呼ぶ。名前だけで呼ぶと、Windows はまず今いるフォルダから探す。
# このフックは会話を始めたフォルダで動くので、そこに置かれた偽の uv.exe が動きうる（2026-11-23）
UV_EXE = Path.home() / ".local" / "bin" / "uv.exe"
DAEMON_URL = "http://127.0.0.1:7766"
SEARCH_TIMEOUT_SECS = 5.0       # 検索の待ち上限。超えたら次の発言に回す
DAEMON_IDLE_TIMEOUT_SECS = 3600  # このフックが立ち上げた daemon は、1時間使われなければ自分で止まる
# 立ち上げの重複防止：daemon はモデルを読み込み終えるまで（約10秒）応答しない。
# その間に次の発言が来ても、もう一つ立ち上げないための印と、その有効時間
SPAWN_MARK = Path.home() / ".sui-memory" / "daemon_spawn.mark"
SPAWN_COOLDOWN_SECS = 120

# 関連メモリの差し込み（1セッション1回・2026-11-30）
MAX_MEMORIES = 5
# 自分のセッションや遠い物を除いた後に5件残るよう、多めに検索する
SEARCH_LIMIT = 40
# 差し込み済みの印を残す日数
MARK_KEEP_DAYS = 45
# これより遠い会話は差し込まない（コサイン距離・小さいほど近い）。
# 実際の「最初の発言」22件で測ると、距離は0.06〜0.13に固まり、0.10以上はほぼ無関係だった。
# 0.09でも「続きをやる」のような決まり文句どうしが当たることがあり、きれいには分かれない。
MAX_DISTANCE = 0.09

# 人が打っていない発言の書き出し（この発言では差し込みを使わない。検索結果に混じった
# 古い記録＝sui-memoryが落とし始める前に保存された物も、これで除く）
_SYSTEM_PREFIXES = (
    "<task-notification>",
    "[SYSTEM NOTIFICATION",
    "Another Claude session sent",
    "<agent-message",
    "<teammate-message",
    "<system-reminder>",
    "<local-command",
    "<command-name>",
    "<command-message>",
    "<bash-input>",
    "<bash-stdout>",
    "<bash-stderr>",
    "Base directory for this skill:",
    "/sl。対象=",
    "現在のセッションを session_log",
    "未処理の会話を今すぐベクトル化",
    "現在のセッションのQ&A記録を手動で",
    "sui-memoryのDBからメモリ",
    "指定されたファイルを変換して",
)

from timeline import get_timeline_summary
from reminder import get_full_reminder

# idle_sl_watcherが失敗印（*.sl_fail）を置く場所（2026-08-10 注入対象に追加）
MARKERS_DIR = Path.home() / ".claude" / "kizami_markers"


def get_sl_failures() -> str:
    """未処理のオート/sl失敗印を注入用テキストにする。無ければ空文字。

    印は idle_sl_watcher.ps1 が蒸留失敗時に焼き、後続の成功時に自動で消す。
    デスクトップ通知を見ていなくても、セッション内のClaudeが失敗に
    気づいてユーザーに報告できるようにするのが目的。
    """
    try:
        fails = sorted(MARKERS_DIR.glob("*.sl_fail"))
        if not fails:
            return ""
        lines = [
            "## ⚠ オート/sl失敗（未処理）",
            "（注: idle_sl_watcherの蒸留失敗印。ユーザーに報告せよ。対処されるか後続の自動/slが成功すると消える）",
        ]
        for f in fails:
            try:
                detail = f.read_text(encoding="utf-8").strip().splitlines()[0]
            except Exception:
                detail = "(詳細読み取り不能)"
            lines.append(f"- セッション {f.stem[:8]}…: {detail}／詳細=~\\.claude\\kizami_markers\\watcher.log")
        return "\n".join(lines)
    except Exception:
        return ""


def get_pending_count() -> int:
    """embedding=NULLのチャンク数を返す。DBアクセス失敗時は0を返す。"""
    try:
        import sqlite3
        con = sqlite3.connect(str(DB_PATH), timeout=1.0)
        count = con.execute("SELECT COUNT(*) FROM memories WHERE embedding IS NULL").fetchone()[0]
        con.close()
        return count
    except Exception:
        return 0


def _post_daemon(path: str, payload: dict, timeout: float):
    """daemon に JSON を POST して、返ってきた JSON を dict で返す。
    つながらない・時間切れ・エラーのときは例外をそのまま投げる（呼び出し側で判断する）。"""
    import urllib.request
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        DAEMON_URL + path,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _is_human(text: str) -> bool:
    """人が打った文かどうかを、書き出しで判定する。"""
    return bool(text.strip()) and not text.lstrip().startswith(_SYSTEM_PREFIXES)


# 挨拶だけの発言（この発言では検索しない。印も焼かず、次の発言に回す）
_GREETING_RE = re.compile(
    r"(?:おはよう(?:ございます)?|こんにち[はわ]|こんばん[はわ]|お疲れ(?:様|さま)?(?:です)?|ただいま|"
    r"よろしく(?:お願いします|頼む)?|お願い(?:します|いたします)|頼む(?:ぞ|よ)?|ありがとう(?:ございます)?|"
    r"(?:前の|昨日の|さっきの)?続き(?:を(?:やる|やろう|やれ|頼む|始める))?(?:だ|から)?|再開(?:する|だ)?|始める(?:ぞ|か)?|"
    r"hello|hi|hey|thanks|thank you|continue)[\s。、！!？?〜～ー…]*",
    re.I,
)
# これより短い発言は、検索しても話題が定まらない
MIN_QUERY_LEN = 5


def _is_searchable(text: str) -> bool:
    """関連メモリを探す手がかりになる発言か。挨拶・短い一言・スラッシュコマンドは除く。"""
    body = text.strip()
    if body.startswith("/") and re.match(r"/[A-Za-z0-9_:\-]+(?:\s|$)", body):
        # 引数つきのコマンドは、コマンドの方が自分で探すので差し込みは要らない
        return False
    return _is_human(body) and len(body) >= MIN_QUERY_LEN and not _GREETING_RE.fullmatch(body)


def _try_daemon_search(query: str, session_id: str) -> list[dict] | None:
    """daemon に直近7日の会話を検索してもらい、差し込んでよい物だけを返す。

    daemon が使えなければ None を返す。使えたが近い会話が無ければ空リストを返す。
    """
    try:
        res = _post_daemon("/search_recent", {"query": query, "limit": SEARCH_LIMIT}, timeout=SEARCH_TIMEOUT_SECS)
    except Exception:
        return None
    # 返事の形を確かめてから使う。同じ口で別のプログラムが待ち受けていた場合に、
    # 想定外の形や件数のものを注入に流さない（2026-11-23）
    mems = res.get("memories") if isinstance(res, dict) else None
    if not isinstance(mems, list):
        return None
    cleaned: list[dict] = []
    seen: set[str] = set()
    for m in mems[:SEARCH_LIMIT]:
        if not isinstance(m, dict):
            continue
        # 今のセッションの会話は、もう文脈に入っているので差し込まない
        if str(m.get("session_id", "")) == session_id:
            continue
        # 距離の無い物（キーワードだけで当たった物）と遠い物は差し込まない
        dist = m.get("distance")
        if not isinstance(dist, (int, float)) or dist > MAX_DISTANCE:
            continue
        user_text = str(m.get("user_text", ""))
        if not _is_human(user_text) or user_text in seen:
            continue
        seen.add(user_text)
        # 注入に使う3項目だけを文字列として持つ（長さは format_memories が切る）
        cleaned.append({
            "timestamp": str(m.get("timestamp", "")),
            "user_text": user_text,
            "assistant_text": str(m.get("assistant_text", "")),
        })
        if len(cleaned) >= MAX_MEMORIES:
            break
    return cleaned


def _injected_mark(session_id: str) -> Path | None:
    """このセッションで差し込み済みかを示す印の場所。会話IDが無ければ None。"""
    # 会話IDはファイル名に使うので、英数字とハイフンだけの物に限る
    if not session_id or not all(c.isalnum() or c == "-" for c in session_id):
        return None
    return MARKERS_DIR / f"{session_id}.mem_injected"


def _burn_mark(mark: Path) -> bool:
    """差し込み済みの印を焼く。焼けなければ False（差し込むと発言のたびに繰り返すので、差し込まない）。"""
    try:
        MARKERS_DIR.mkdir(parents=True, exist_ok=True)
        mark.touch()
    except OSError as e:
        print(f"[kizami] 印が書けないので差し込まない: {e}", file=sys.stderr)
        return False
    # 古い印を片づける（会話の記録は30日で消えるので、それより長く持つ意味が無い）
    limit = time.time() - MARK_KEEP_DAYS * 86400
    for old in MARKERS_DIR.glob("*.mem_injected"):
        try:
            if old.stat().st_mtime < limit:
                old.unlink()
        except OSError:
            pass
    return True


def _spawn_daemon() -> None:
    """daemon を裏で立ち上げる（画面は出さない・待たない）。

    直近 SPAWN_COOLDOWN_SECS 以内に立ち上げていれば何もしない。daemon はモデルを
    読み込み終えるまで応答しないので、その間の発言でもう一つ立ち上げると、
    モデルの読み込みが二重に走る（二つ目はポートが取れずに終わるが、読み込みは無駄になる）。
    """
    try:
        if SPAWN_MARK.exists() and time.time() - SPAWN_MARK.stat().st_mtime < SPAWN_COOLDOWN_SECS:
            return
        if not UV_EXE.is_file():
            print(f"[kizami] uv が見つからないので daemon を立ち上げない: {UV_EXE}", file=sys.stderr)
            return
        SPAWN_MARK.parent.mkdir(parents=True, exist_ok=True)
        SPAWN_MARK.touch()
        env = dict(os.environ)
        env["SUI_MEMORY_IDLE_TIMEOUT"] = str(DAEMON_IDLE_TIMEOUT_SECS)
        subprocess.Popen(
            [str(UV_EXE), "run", "--directory", SUI_MEMORY_DIR, "python", "-m", "src.daemon"],
            cwd=SUI_MEMORY_DIR,  # 作業フォルダも固定する（会話を始めたフォルダで動かさない）
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        print("[kizami] daemon が動いていないので裏で立ち上げた", file=sys.stderr)
    except Exception as e:
        print(f"[kizami] daemon の立ち上げに失敗: {e}", file=sys.stderr)


def maybe_trigger_embed() -> None:
    """
    未ベクトル化チャンクが閾値以上なら、daemon に embed_pending を頼む。

    返事は待たない（時間切れを短くして、頼んだらすぐ戻る）。daemon は接続が切れても
    受けた処理を最後まで続ける。以前は最大30秒待っていて、そのぶん発言が待たされていた。
    daemon が動いていなければ何もしない（検索側が立ち上げるので、次の発言で頼める）。
    以前の「daemon が無ければ別プロセスでモデルを読み込んでベクトル化」は、daemon の
    立ち上げとモデルの読み込みが重なるので廃止した（2026-11-23）。
    """
    count = get_pending_count()
    if count < EMBED_THRESHOLD:
        return
    try:
        _post_daemon("/embed_pending", {"batch_size": 50}, timeout=1.0)
    except TimeoutError:
        # 頼んだ後の時間切れ＝daemon は処理を続けている
        print(f"[kizami] 未ベクトル化{count}件 → daemon に依頼した", file=sys.stderr)
    except Exception:
        # つながらない（daemon が止まっている）等。次の発言で頼む
        pass


def format_memories(memories: list[dict]) -> str:
    """
    検索結果のメモリリストを仕様フォーマットに整形する。
    0件の場合は「なし」と表示する。

    Args:
        memories: search_recent()が返すdictのリスト

    Returns:
        Markdownフォーマットの整形済みテキスト
    """
    if not memories:
        return "## 関連メモリ\nなし"

    lines = [
        "## 関連メモリ（直近7日）",
        "（注: これはkizami+sui-memoryが自動取得した過去の会話の断片です）",
        "",
    ]

    for i, mem in enumerate(memories, start=1):
        # timestampから日付部分だけ取り出す（例: "2026-03-23T12:34:56" → "2026-03-23"）
        timestamp = mem.get("timestamp", "")
        date_str = timestamp[:10] if timestamp else "不明"

        # アシスタントの返答は最大200文字で切る
        assistant_text = mem.get("assistant_text", "")
        if len(assistant_text) > 200:
            assistant_text = assistant_text[:200] + "…"

        # ユーザー発言も上限を設ける（assistant側と対称化）。
        # user_textを無制限で注入すると、巨大な貼り付け（スキルダンプ・
        # デバッグ依頼プロンプト等）が丸ごとシステムプロンプトに流れ込み、
        # 注入ブロックだけで数千トークンを食ってコンテキストを劣化させる。
        # 閾値500字はDB実測（全7324件）から決めた: user_text長はp90=379字で
        # 「まともな質問」が頭打ちになり、500字に余白を取ると本物の質問はほぼ
        # 無傷（切られるのは6.6%＝巨大貼り付け/デバッグ依頼クラスだけ）。
        # 5件×500字で注入は有界。主題は冒頭に出るのでassistant(200)より長めでよい。
        user_text = mem.get("user_text", "")
        if len(user_text) > 500:
            user_text = user_text[:500] + "…"

        lines.append(f"### {i}. {date_str}")
        lines.append(f"**あなた**: {user_text}")
        lines.append(f"**Claude**: {assistant_text}")
        lines.append("")

    return "\n".join(lines).rstrip()


def _safely(func) -> str:
    """func の結果を返す。失敗したら、知らせて空文字を返す。"""
    try:
        return func()
    except Exception as e:
        print(f"[kizami] {func.__name__} に失敗: {e}", file=sys.stderr)
        return ""


def main() -> None:
    """
    UserPromptSubmitHookのメインエントリーポイント。

    stdinからJSONを読み込み、以下を統合してstdoutに出力する:
    1. 時間サマリー（今日の日付・前回セッション・統計）
    2. リマインド（経過日数に応じて表示、不要なら省略）
    3. 関連メモリ（直近7日・最大5件・1セッションに一度だけ）

    例外が発生しても sys.exit(0) で正常終了する。
    """
    # stdinからJSONを読み込む（バイト読みしてUTF-8デコードすることでサロゲート問題を回避）
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
    except Exception as e:
        # JSON解析エラーは無視して終了（フックが壊れないようにする）
        print(f"[kizami] stdin解析エラー: {e}", file=sys.stderr)
        sys.exit(0)

    # promptフィールドを取得する（なくても時間サマリーは出力する）
    # Claude CodeのUserPromptSubmitHookはpromptフィールドでユーザーの入力を渡す
    if not isinstance(data, dict):
        data = {}
    query = data.get("prompt", "")
    if not isinstance(query, str):
        query = ""

    try:
        # 時間サマリーとリマインド（空文字なら出力しない）。
        # 片方の失敗で、もう片方や関連メモリまで出なくならないようにする
        timeline = _safely(get_timeline_summary)
        reminder = _safely(get_full_reminder)

        # 関連メモリを検索する（1セッションに一度だけ・直近7日が対象）
        memories: list[dict] = []
        searched = False  # この回に検索が済んだか
        session_id = data.get("session_id")
        if not isinstance(session_id, str):
            session_id = ""  # 会話IDが無い・形が違う時は、印を焼けないので差し込まない
        mark = _injected_mark(session_id)
        if mark is not None and not mark.exists() and _is_searchable(query):
            found = _try_daemon_search(query, session_id)
            if found is None:
                # daemon が使えない：裏で立ち上げ、差し込みは次の発言に回す
                _spawn_daemon()
            elif _burn_mark(mark):
                memories = found
                searched = True

        # 出力ブロックを組み立てる
        blocks: list[str] = []

        # 時間サマリー（常に表示）
        if timeline:
            blocks.append(timeline)

        # リマインド（空文字なら省略）
        if reminder:
            blocks.append(reminder)

        # オート/sl失敗の未処理印（あれば警告として注入する）
        sl_fail = get_sl_failures()
        if sl_fail:
            blocks.append(sl_fail)

        # 関連メモリ（検索した回だけ出す）
        if searched:
            blocks.append(format_memories(memories))

        # ブロックを空行区切りで結合してstdoutに出力する
        print("\n\n".join(blocks))

        # 未ベクトル化チャンクが閾値を超えていればバックグラウンドでembed_pendingを起動する
        maybe_trigger_embed()

    except Exception as e:
        # 検索・整形エラーは無視して終了（フックが壊れないようにする）
        print(f"[kizami] エラー: {e}", file=sys.stderr)
        sys.exit(0)

    # 件数をstderrにログ出力する
    print(f"[kizami] メモリ注入: {len(memories)}件", file=sys.stderr)


if __name__ == "__main__":
    main()
