# kizami（刻）

Claude Code に、前のセッションからの時間の経過と、関連する過去の会話を伝えるツールです。
会話の保存と検索は、姉妹ツールの [claude-vector-LTM](https://github.com/sakuranjunkie-staff/claude-vector-LTM)（旧名 sui-memory）が担います。

A tool that tells Claude Code how much time has passed since the last session, and shows it related past conversations.
Saving and searching conversations is the job of the companion tool, [claude-vector-LTM](https://github.com/sakuranjunkie-staff/claude-vector-LTM) (formerly sui-memory).

[日本語](#日本語) | [English](#english)

---

## 日本語

### 何をするツールか

Claude Code は、前のセッションから何日たったかも、そのとき何を話したかも知りません。
kizami は、発言のたびに動くフック（UserPromptSubmit）で、次の情報を Claude の文脈に差し込みます。

| 情報 | 差し込む時 |
|---|---|
| **時間サマリー**：今日の日付と時刻、前回のセッションの日付、総セッション数、保存した組の数 | 発言のたび |
| **リマインド**：積み残しの確認を促す短い文 | 最後の保存から 3 日以上たっている時 |
| **関連する会話**：直近 7 日の会話から、発言に近いものを最大 5 件 | 一つのセッションに一度 |
| **自動の記録の失敗**：巡回が記録に失敗したセッションの一覧 | 失敗が残っている間 |

ほかに、会話が 30 分止まったら記録用のコマンドを自動で撃つ巡回が付いています。

### 関連する会話の選び方

検索は、モデルを読み込んだまま待機する claude-vector-LTM の daemon に頼みます。
フックは発言のたびに新しいプロセスで立ち上がるため、自分で検索すると、約 1.2GB のモデルを毎回読み込むことになります。
daemon が動いていなければ裏で起動し、差し込みは次の発言に回します。

差し込むのは、次の条件をすべて満たす会話です。

- 今のセッションの会話ではない
- コサイン距離が 0.09 以下
- 人が打った発言である（裏の処理の通知やコマンドの行ではない）

距離 0.09 は、作者の会話 22 件で測って決めた目安です。
関係の有無をきれいに分ける値ではなく、決まり文句どうしが当たることがあります。

挨拶、5 文字に満たない発言、スラッシュコマンドでは検索しません。
話題が定まらない発言で一度きりの差し込みを使わないためで、次の発言で検索します。

### 必要な環境

- Windows（ほかの OS では確かめていません）
- Python 3.12 以上
- [uv](https://github.com/astral-sh/uv)（`~/.local/bin/uv.exe` に置かれていること）
- Claude Code
- claude-vector-LTM

`uv.exe` の場所を固定しているのは、Windows がプログラムを名前だけで起動する時、作業フォルダを先に探すためです。
会話を始めたフォルダに置かれた偽の `uv.exe` が動くのを避けています。

### インストール

二つのリポジトリを、同じフォルダの中に並べます。

```bash
git clone https://github.com/sakuranjunkie-staff/claude-vector-LTM.git
git clone https://github.com/sakuranjunkie-staff/kizami.git
cd kizami
uv sync
```

claude-vector-LTM の設定は、そちらの README に従ってください。
別の場所に置く場合は、環境変数 `SUI_MEMORY_PATH` に claude-vector-LTM のフォルダを指定します。

### フックの設定

`~/.claude/settings.json` に、次の設定を足します。
`/path/to/kizami` は、clone した場所に書き換えてください。

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "uv run --project /path/to/kizami python /path/to/kizami/src/injector.py"
          }
        ]
      }
    ]
  }
}
```

### 巡回による自動の記録

`scripts/` の巡回は、30 分止まっていて、前回の記録から 3 往復以上増えたセッションについて、会話の写しの中で `/sl` を撃ちます。
`/sl` は会話の要点を記録する自作のコマンドです。
**`/sl` と、会話の全文を書き足す `_sl_dump.py` は、このリポジトリに入っていません。**
そのため、巡回は clone しただけでは動きません。
同じ仕組みを作る時の実例として置いています。

動く順序は次のとおりです。

1. `arm_sl_timer.ps1` を Stop フックに設定すると、返答が終わるたびに、30 分後に一度だけ動くタスクを仕掛け直す。
2. 30 分間返答が無ければ、そのタスクが `idle_sl_watcher.vbs` を通して `idle_sl_watcher.ps1` を起動する。15 分ごとの定期タスクからも起動すると、取りこぼしを拾える。
3. 巡回は、セッションの写し（`claude -p --resume --fork-session`）で `/sl` を撃つ。写しにはシェルを渡さず、書き込みは `session_log_*.md` だけを許す。
4. 記録が書けたら、会話の全文を後ろに書き足し、済んだ時刻を残す。最後に daemon へ保存とベクトル化を頼む。

失敗した時は、デスクトップに知らせを出し、次の発言で Claude にも伝えます。
往復の数が読めない時は、撃たずに知らせます。

| 環境変数 | 意味 | 既定 |
|---|---|---|
| `KIZAMI_SL_DIR` | 記録と `_sl_dump.py` の置き場 | `~/Documents/session_logs` |
| `SUI_MEMORY_PATH` | claude-vector-LTM の置き場 | kizami の隣のフォルダ |
| `SUI_MEMORY_DAEMON_PORT` | 巡回が daemon を呼ぶポート | 7766 |

`SUI_MEMORY_DAEMON_PORT` は、発言のたびに動くフックには効きません。
フックは 7766 番ポートを呼びます。

### `/recall`

`plugin/commands/recall.md` は、直近の会話を読み込んで要点を報告させるコマンドです。
`~/.claude/commands/` にコピーし、環境変数 `SUI_MEMORY_PATH` に claude-vector-LTM のフォルダを指定して使います。
作者は手元で別の版を使っているため、この版の動作は最近確かめていません。

### 差し込まれる文の例

```
## 時間サマリー
今日: 2026-04-02（木曜日）14:00 JST
前回のセッション: 2026-03-30（3日前）
総セッション数: 18件
蓄積メモリ数: 21件

## ⚠️ 3日以上経過しています
積み残しタスクがあれば確認してください。

## 関連メモリ（直近7日）
（注: これはkizami+sui-memoryが自動取得した過去の会話の断片です）

### 1. 2026-03-30
**あなた**: 移行はどこから始める？
**Claude**: まず接続先を変更して、マイグレーションを実行します。
```

### ライセンス

MIT

---

## English

### What it does

Claude Code does not know how many days have passed since the last session, or what was discussed then.
kizami is a hook that runs on every prompt (UserPromptSubmit) and injects the following into Claude's context.

| Information | When it is injected |
|---|---|
| **Time summary**: today's date and time, the date of the last session, the number of sessions and of saved pairs | On every prompt |
| **Reminder**: a short note to check for unfinished work | When three or more days have passed since the last save |
| **Related conversations**: up to five conversations from the last 7 days that are close to the prompt | Once per session |
| **Failed automatic logs**: the sessions the watcher failed to log | While a failure remains |

It also comes with a watcher that runs a logging command automatically once a conversation has been idle for 30 minutes.

### How related conversations are chosen

The search is done by the daemon of claude-vector-LTM, which keeps the model loaded.
The hook starts as a new process on every prompt, so searching by itself would load a model of about 1.2 GB each time.
If the daemon is not running, the hook starts it in the background and leaves the injection to the next prompt.

A conversation is injected only if all of the following hold:

- it does not belong to the current session
- its cosine distance is 0.09 or less
- the prompt was typed by a person (it is not a notification from a background task or a command row)

The distance 0.09 is a rule of thumb, measured on 22 of the author's conversations.
It does not separate related from unrelated cleanly, and stock phrases sometimes match each other.

Greetings, prompts shorter than five characters and slash commands do not trigger a search.
This keeps the single injection from being spent on a prompt without a topic; the next prompt is searched instead.

### Requirements

- Windows (other systems have not been tested)
- Python 3.12 or later
- [uv](https://github.com/astral-sh/uv), installed at `~/.local/bin/uv.exe`
- Claude Code
- claude-vector-LTM

The location of `uv.exe` is fixed because Windows looks in the working directory first when a program is started by name alone.
This prevents a fake `uv.exe` placed in the folder of the session from being run.

### Installation

Place the two repositories side by side in the same folder.

```bash
git clone https://github.com/sakuranjunkie-staff/claude-vector-LTM.git
git clone https://github.com/sakuranjunkie-staff/kizami.git
cd kizami
uv sync
```

To set up claude-vector-LTM, follow its README.
If it is placed elsewhere, set the environment variable `SUI_MEMORY_PATH` to the folder of claude-vector-LTM.

### Setting up the hook

Add the following to `~/.claude/settings.json`.
Replace `/path/to/kizami` with the path of your clone.

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "uv run --project /path/to/kizami python /path/to/kizami/src/injector.py"
          }
        ]
      }
    ]
  }
}
```

### Automatic logging by the watcher

The watcher in `scripts/` runs `/sl` in a copy of each session that has been idle for 30 minutes and has gained three or more exchanges since the last log.
`/sl` is a custom command that writes a summary of the session.
**Neither `/sl` nor `_sl_dump.py`, which appends the full conversation, is in this repository.**
The watcher therefore does not work right after cloning.
It is published as a working example for building the same mechanism.

It works in this order:

1. With `arm_sl_timer.ps1` set as a Stop hook, a task that runs once, 30 minutes later, is scheduled again after every reply.
2. If there is no reply for 30 minutes, that task starts `idle_sl_watcher.ps1` through `idle_sl_watcher.vbs`. Starting it from a task every 15 minutes as well catches sessions that were missed.
3. The watcher runs `/sl` in a copy of the session (`claude -p --resume --fork-session`). The copy has no shell and may write only `session_log_*.md`.
4. Once the log is written, the full conversation is appended and the time is recorded. Finally the daemon is asked to save and embed the session.

On failure, the watcher shows a message on the desktop, and Claude is told on the next prompt.
If the number of exchanges cannot be read, the watcher does not run `/sl` and reports it.

| Environment variable | Meaning | Default |
|---|---|---|
| `KIZAMI_SL_DIR` | Folder of the logs and `_sl_dump.py` | `~/Documents/session_logs` |
| `SUI_MEMORY_PATH` | Folder of claude-vector-LTM | The folder next to kizami |
| `SUI_MEMORY_DAEMON_PORT` | Port the watcher uses to call the daemon | 7766 |

`SUI_MEMORY_DAEMON_PORT` does not affect the hook that runs on every prompt.
The hook calls port 7766.

### `/recall`

`plugin/commands/recall.md` is a command that makes Claude read the most recent conversations and report the main points.
Copy it to `~/.claude/commands/` and set the environment variable `SUI_MEMORY_PATH` to the folder of claude-vector-LTM.
The author uses a different version locally, so this one has not been checked recently.

### Example of the injected text

```
## 時間サマリー
今日: 2026-04-02（木曜日）14:00 JST
前回のセッション: 2026-03-30（3日前）
総セッション数: 18件
蓄積メモリ数: 21件

## ⚠️ 3日以上経過しています
積み残しタスクがあれば確認してください。

## 関連メモリ（直近7日）
（注: これはkizami+sui-memoryが自動取得した過去の会話の断片です）

### 1. 2026-03-30
**あなた**: 移行はどこから始める？
**Claude**: まず接続先を変更して、マイグレーションを実行します。
```

The injected text is in Japanese.

### License

MIT
