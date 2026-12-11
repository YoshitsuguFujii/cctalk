import asyncio
import json
import os
import re
import secrets
import signal
import sys
import traceback
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path

from cctalk.claude_side import (
    LINE_LIMIT,
    TIMED_OUT,
    answerable_from_slack,
    send_line,
)
from cctalk.codex_side import CodexConnection
from cctalk.config import (
    CONTEXT_PERCENTS,
    SESSION_ID,
    Config,
    ConfigError,
    bridge_socket,
    codex_socket,
    config_path,
    ensure_home,
    inbox_dir,
    load_config,
)
from cctalk.keep_awake import KeepAwake
from cctalk.slack import (
    IMAGE_SUFFIXES,
    SECTION_LIMIT,
    Action,
    Message,
    OwnerGate,
    Slack,
    approval_blocks,
    channel_name,
    chunks,
    decided_blocks,
    question_blocks,
    renamed_channel,
    terminal_input_blocks,
)

ANSWER = re.compile(r"answer (\d+) (.+)", re.DOTALL)
BEHAVIORS = ("allow", "deny")
CONTEXT_FROM = 40
NOT_RECEIVED = (
    "受け取れなかった添付があります。受け取れるのは 10MB までの画像（PNG・JPEG・GIF・WebP）で、"
    "Slack アプリに files:read の権限が要ります"
)
FROM_TERMINAL = "端末からの入力"
# 長い貼り付けを全文投稿すると、Slack の投稿の頻度の制限に当たり、途中の投稿が黙って欠ける
TERMINAL_INPUT_POSTS = 5
OMITTED = "端末からの入力が長いので、続きの {} 文字は省略しました"


@dataclass
class Session:
    id: str
    kind: str
    name: str
    channel: str
    writer: asyncio.StreamWriter
    task: asyncio.Task
    codex: CodexConnection | None = None
    reactions: list["Reaction"] = field(default_factory=list)

    @property
    def title(self) -> str:
        return f"[{self.kind}] {self.name} ({self.id})"


@dataclass(frozen=True)
class Reaction:
    """指示の投稿に付ける作業中の目印。adding は付ける処理で、付いたら True を返す。"""

    ts: str
    adding: asyncio.Task


@dataclass(frozen=True)
class Pending:
    key: str
    session_id: str
    channel: str
    kind: str
    message_ts: str | None
    request_id: str | int | None = None
    number: int = 0
    questions: tuple = ()
    answers: tuple = ()
    reply: asyncio.Future | None = None
    body: str = ""

    @property
    def question(self) -> dict:
        return self.questions[len(self.answers)]


class AlreadyRunning(Exception):
    pass


async def _accepts_connections(socket_path: Path) -> bool:
    try:
        _, writer = await asyncio.open_unix_connection(socket_path)
    except OSError:
        return False
    writer.close()
    return True


SLACK_REQUESTS = ("events_api", "interactive")


def bridge_main() -> None:
    try:
        config = load_config(config_path())
    except ConfigError as error:
        sys.exit(f"cctalk: {error}")
    try:
        asyncio.run(_run(config))
    except AlreadyRunning:
        sys.exit(
            "cctalk: ブリッジはすでに動いています。起動するのは1つだけにしてください"
        )


async def _run(config: Config) -> None:
    from slack_sdk import WebClient
    from slack_sdk.socket_mode import SocketModeClient

    ensure_home()
    bridge = Bridge(config, WebClient(token=config.slack_bot_token), bridge_socket())
    await bridge.start()
    client = SocketModeClient(app_token=config.slack_app_token)
    client.socket_mode_request_listeners.append(
        socket_mode_listener(bridge, asyncio.get_running_loop())
    )
    client.connect()
    _report("Slack につながりました。止めるには Ctrl-C を押してください")
    await _until_signalled()
    _report("有効なセッションのチャンネルをアーカイブして終了します")
    client.close()
    await bridge.close()


def _report(text: str) -> None:
    print(f"cctalk: {text}", flush=True)


async def _until_signalled() -> None:
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stopping.set)
    await stopping.wait()


def socket_mode_listener(bridge: "Bridge", loop: asyncio.AbstractEventLoop):
    def on_request(client, request) -> None:
        client.send_socket_mode_response({"envelope_id": request.envelope_id})
        if request.type in SLACK_REQUESTS:
            # slack_sdk は別スレッドから呼ぶ。ブリッジの状態はイベントループの中だけで触る
            asyncio.run_coroutine_threadsafe(bridge.handle_slack(request.payload), loop)

    return on_request


class Bridge:
    def __init__(self, config: Config, web, socket_path: Path) -> None:
        self._gate = OwnerGate(config)
        self._keep_awake = KeepAwake(config.keep_awake_seconds)
        self._slack = Slack(web, config.user_id, self._keep_awake.extend)
        self._socket = socket_path
        self._server: asyncio.Server | None = None
        self._sessions: dict[str, Session] = {}
        self._pending: dict[str, Pending] = {}
        self._question_number = 0
        self._refused: set[str] = set()

    async def start(self) -> None:
        # 動いているブリッジのソケットを消すと、そのブリッジに hook がつながらなくなり、本文と質問が届かなくなる
        if await _accepts_connections(self._socket):
            raise AlreadyRunning
        self._socket.unlink(missing_ok=True)
        self._server = await asyncio.start_unix_server(
            self._on_connection, self._socket, limit=LINE_LIMIT
        )
        os.chmod(self._socket, 0o600)
        if self._keep_awake.cannot_launch():
            _report("caffeinate が見つからないので、Mac のスリープを止められません")

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        sessions = list(self._sessions.values())
        for session in sessions:
            session.writer.close()
        await asyncio.gather(*(s.task for s in sessions), return_exceptions=True)
        # セッションの終わりの投稿でも延ばすので、それが済んでから止める
        self._keep_awake.close()

    async def handle_slack(self, payload: dict) -> None:
        try:
            channels = {s.channel: s for s in self._sessions.values()}
            incoming = self._gate.admit(payload, channels)
            if incoming is not None:
                self._keep_awake.extend()
            if isinstance(incoming, Message):
                await self._on_message(channels[incoming.channel], incoming)
            elif isinstance(incoming, Action):
                await self._on_action(incoming)
        except Exception:  # noqa: BLE001 1件の処理の失敗でブリッジを止めない
            traceback.print_exc(file=sys.stderr)

    async def _on_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            first = json.loads(await reader.readline() or b"{}")
            handler = {
                "register": self._serve_session,
                "question": self._serve_question,
                "stop": self._on_stop,
                "compact": self._on_compact,
                "prompt": self._on_prompt,
                "rename": self._on_rename,
            }
            if first.get("type") in handler:
                await handler[first["type"]](first, reader, writer)
        except Exception:  # noqa: BLE001 1件の処理の失敗でブリッジを止めない
            traceback.print_exc(file=sys.stderr)
        finally:
            writer.close()

    async def _serve_session(
        self, register: dict, reader: asyncio.StreamReader, writer
    ) -> None:
        session = await self._open_session(register, writer)
        if session is None:
            return
        self._sessions[session.id] = session
        await self._slack.post(session.channel, session.title)
        try:
            if session.codex is None:
                await self._serve_claude(session, reader)
            else:
                await self._serve_codex(session, reader)
        finally:
            await self._end_session(session)

    async def _open_session(self, register: dict, writer) -> Session | None:
        kind, session_id = register.get("kind"), str(register.get("id"))
        if kind not in ("claude", "codex") or not SESSION_ID.fullmatch(session_id):
            return None
        app_socket = codex_socket(session_id)
        # 登録で渡されたパスへそのままつなぐと、共有 daemon など cctalk codex のものでない app-server を操作できてしまう
        if kind == "codex" and Path(register.get("socket", "")) != app_socket:
            return None
        # つなぎ直しのたびに作り直すと、失敗が続く間チャンネルを作り続けてしまう
        if session_id in self._refused or session_id in self._sessions:
            return None
        name = Path(register["cwd"]).name
        slack_name = renamed_channel(str(register.get("name") or "")) or channel_name(
            kind, name
        )
        channel = await self._slack.open_channel(slack_name)
        if channel is None:
            self._refused.add(session_id)
            return None
        session = Session(
            session_id, kind, name, channel, writer, asyncio.current_task()
        )
        if kind == "codex":
            session.codex = CodexConnection(
                app_socket, partial(self._on_codex_event, session)
            )
        _report(f"{session.title} がつながりました（#{slack_name}）")
        return session

    async def _serve_claude(
        self, session: Session, reader: asyncio.StreamReader
    ) -> None:
        async for line in reader:
            message = json.loads(line)
            if message.get("type") == "permission_request":
                await self._on_permission_request(session, message)
            elif message.get("type") == "rename":
                await self._rename(session, str(message.get("name") or ""))

    async def _on_rename(self, request: dict, reader, writer) -> None:
        session = self._sessions.get(request.get("id"))
        if session is not None:
            await self._rename(session, str(request.get("name") or ""))

    async def _rename(self, session: Session, wanted: str) -> None:
        name = renamed_channel(wanted)
        # 成功したときは Slack が名前の変更をチャンネルに表示するので、ここでは投稿しない
        if name is not None and await self._slack.rename(session.channel, name):
            _report(f"{session.title} のチャンネル名を #{name} に変えました")
        else:
            await self._slack.post(
                session.channel, "チャンネル名を変えられませんでした"
            )

    async def _serve_codex(
        self, session: Session, reader: asyncio.StreamReader
    ) -> None:
        """app-server とつなぐのは、cctalk codex の登録の接続がある間だけ。"""
        relay = asyncio.create_task(self._relay_codex(session.codex))
        try:
            await reader.read()
        finally:
            relay.cancel()
            await asyncio.gather(relay, return_exceptions=True)

    async def _relay_codex(self, codex: CodexConnection) -> None:
        try:
            await codex.run()
        except Exception:  # noqa: BLE001 app-server の失敗でブリッジを止めない
            traceback.print_exc(file=sys.stderr)

    async def _on_codex_event(self, session: Session, event: dict) -> None:
        kind, request_id = event["type"], event.get("request_id")
        if kind == "detached":
            await self._expire_session(session.id)
            await self._end_turn(session)
        if kind == "text":
            await self._slack.post_final(session.channel, event["text"])
        elif kind == "notice":
            await self._slack.post(session.channel, event["text"])
        elif kind in ("terminal", "detached"):
            await self._slack.post(session.channel, event["text"], mention=True)
        elif kind == "approval":
            await self._post_approval(
                session, event["title"], event["body"], request_id
            )
        elif kind == "question":
            questions = tuple(event["questions"])
            await self._show_question(
                Pending(
                    "",
                    session.id,
                    session.channel,
                    "question",
                    None,
                    request_id,
                    questions=questions,
                )
            )
        elif kind == "resolved":
            await self._expire(
                lambda p: p.session_id == session.id and p.request_id == request_id,
                "回答済み",
            )
        elif kind == "turn_ended":
            await self._end_turn(session)

    async def _end_session(self, session: Session) -> None:
        if self._sessions.get(session.id) is session:
            del self._sessions[session.id]
        await self._expire_session(session.id)
        _report(f"{session.title} が終了しました")
        await self._slack.post(session.channel, "終了しました")
        await self._slack.archive(session.channel)

    async def _on_permission_request(self, session: Session, request: dict) -> None:
        tool, preview = (
            request.get("tool_name") or "",
            request.get("input_preview") or "",
        )
        if not answerable_from_slack(tool, preview):
            await self._slack.post(
                session.channel, f"{tool} の承認は端末で対応してください", mention=True
            )
            return
        await self._post_approval(
            session, f"{tool} の実行を許可しますか", preview, request.get("request_id")
        )

    async def _post_approval(
        self, session: Session, title: str, body: str, request_id: str | int
    ) -> None:
        key = secrets.token_hex(16)
        blocks = approval_blocks(title, body, key)
        ts = await self._slack.post(session.channel, title, blocks, mention=True)
        self._pending[key] = Pending(
            key,
            session.id,
            session.channel,
            "approval",
            ts,
            request_id=request_id,
            body=body,
        )

    async def _serve_question(
        self, request: dict, reader: asyncio.StreamReader, writer
    ) -> None:
        session = self._sessions.get(request.get("id"))
        questions = tuple(request.get("questions") or ())
        if session is None or not questions:
            return
        reply = asyncio.get_running_loop().create_future()
        await self._show_question(
            Pending(
                "",
                session.id,
                session.channel,
                "question",
                None,
                questions=questions,
                reply=reply,
            )
        )
        next_line = asyncio.ensure_future(reader.readline())
        await asyncio.wait({reply, next_line}, return_when=asyncio.FIRST_COMPLETED)
        next_line.cancel()
        if reply.done() and not reply.cancelled():
            await send_line(writer, {"type": "answers", "answers": reply.result()})
        elif _timed_out(next_line):
            await self._withdraw(reply)
        else:
            await self._expire(lambda p: p.reply is reply)

    async def _on_stop(self, request: dict, reader, writer) -> None:
        session = self._sessions.get(request.get("id"))
        if session is None:
            return
        # 投稿のあとで取り出すと、投稿している間に届いた次の指示の目印まで外す
        reactions = _take_reactions(session)
        await self._expire_session(session.id)
        if request.get("text"):
            note = _context_note(request.get("context"))
            await self._slack.post_final(session.channel, request["text"], note)
        await self._remove_reactions(session.channel, reactions)

    async def _on_compact(self, request: dict, reader, writer) -> None:
        session = self._sessions.get(request.get("id"))
        if session is not None:
            await self._slack.post(session.channel, "自動要約（compact）が始まります")

    async def _on_prompt(self, request: dict, reader, writer) -> None:
        session = self._sessions.get(request.get("id"))
        text = request.get("text") or ""
        if session is None or not text.strip():
            return
        # 引用のブロックに入る長さの上限は公開されていないので、section の上限で分ける
        # 前後の空行だけを落とす。strip() だと、貼ったコードの1行目のインデントまで消える
        pieces = chunks(text.strip("\n"), SECTION_LIMIT)
        for piece in pieces[:TERMINAL_INPUT_POSTS]:
            blocks = terminal_input_blocks(FROM_TERMINAL, piece)
            await self._slack.post(session.channel, f"{FROM_TERMINAL}\n{piece}", blocks)
        omitted = sum(map(len, pieces[TERMINAL_INPUT_POSTS:]))
        if omitted:
            await self._slack.post(session.channel, OMITTED.format(omitted))

    async def _on_message(self, session: Session, message: Message) -> None:
        if message.text.startswith("answer "):
            await self._on_answer(session, message.text)
            return
        if not await self._deliver(session, message):
            return
        # 付いたのを待ってから一覧に入れると、その間に届いたターンの終わりで外し損ねる
        adding = asyncio.create_task(
            self._slack.add_reaction(session.channel, message.ts)
        )
        session.reactions.append(Reaction(message.ts, adding))
        await adding

    async def _deliver(self, session: Session, message: Message) -> bool:
        text = message.text
        images = await self._save_images(session, message.files)
        if not (text or images):
            return False
        if session.codex is not None:
            return await session.codex.start_turn(text, images)
        line = {"type": "message", "text": text, "images": images}
        await send_line(session.writer, line)
        return True

    async def _end_turn(self, session: Session) -> None:
        reactions = _take_reactions(session)
        await self._remove_reactions(session.channel, reactions)

    async def _remove_reactions(self, channel: str, reactions: list[Reaction]) -> None:
        for reaction in reactions:
            if await reaction.adding:
                await self._slack.remove_reaction(channel, reaction.ts)

    async def _save_images(self, session: Session, files: tuple) -> list[str]:
        saved = []
        for file in files:
            data = await self._slack.download(file)
            if data is None:
                continue
            suffix = IMAGE_SUFFIXES[file["mimetype"]]
            path = inbox_dir(session.id) / f"{secrets.token_hex(8)}{suffix}"
            try:
                path.write_bytes(data)
            except OSError:
                continue
            saved.append(str(path))
        if len(saved) < len(files):
            await self._slack.post(session.channel, NOT_RECEIVED)
        return saved

    async def _on_answer(self, session: Session, text: str) -> None:
        match = ANSWER.fullmatch(text)
        number = int(match[1]) if match else None
        pending = next(
            (
                p
                for p in self._pending.values()
                if p.kind == "question" and p.number == number
            ),
            None,
        )
        if pending is None or pending.session_id != session.id:
            await self._slack.post(
                session.channel, "その番号の質問は保留中ではありません"
            )
            return
        await self._answer(pending, match[2].strip())

    async def _on_action(self, action: Action) -> None:
        pending = self._pending.get(action.key)
        if pending is None:
            await self._slack.update(action.channel, action.message_ts, "失効しました")
        elif (pending.channel, pending.message_ts) != (
            action.channel,
            action.message_ts,
        ):
            return
        elif pending.kind == "approval" and action.choice in BEHAVIORS:
            await self._decide(pending, action.choice)
        elif pending.kind == "question":
            label = _option_label(pending.question, action.choice)
            if label is not None:
                await self._answer(pending, label)

    async def _decide(self, pending: Pending, behavior: str) -> None:
        del self._pending[pending.key]
        session = self._sessions[pending.session_id]
        if session.codex is not None:
            await session.codex.decide(pending.request_id, behavior)
        else:
            await send_line(
                session.writer,
                {
                    "type": "permission",
                    "request_id": pending.request_id,
                    "behavior": behavior,
                },
            )
        result = "許可しました" if behavior == "allow" else "拒否しました"
        await self._slack.update(
            pending.channel,
            pending.message_ts,
            result,
            decided_blocks(result, pending.body),
        )

    async def _answer(self, pending: Pending, answer: str) -> None:
        del self._pending[pending.key]
        await self._slack.update(
            pending.channel, pending.message_ts, f"Q{pending.number} 回答: {answer}"
        )
        answered = replace(pending, answers=(*pending.answers, answer))
        if len(answered.answers) < len(answered.questions):
            await self._show_question(answered)
        else:
            await self._reply(answered)

    async def _reply(self, pending: Pending) -> None:
        session = self._sessions[pending.session_id]
        if session.codex is not None:
            await session.codex.answer(
                pending.request_id, pending.questions, pending.answers
            )
            return
        texts = [question["question"] for question in pending.questions]
        pending.reply.set_result(dict(zip(texts, pending.answers, strict=True)))

    async def _show_question(self, pending: Pending) -> None:
        self._question_number += 1
        key = secrets.token_hex(16)
        number = self._question_number
        text = _question_title(number, pending.question)
        blocks = question_blocks(number, pending.question, key)
        ts = await self._slack.post(pending.channel, text, blocks, mention=True)
        self._pending[key] = replace(pending, key=key, number=number, message_ts=ts)

    async def _expire_session(self, session_id: str) -> None:
        await self._expire(lambda p: p.session_id == session_id)

    async def _withdraw(self, reply: asyncio.Future) -> None:
        pending = next((p for p in self._pending.values() if p.reply is reply), None)
        if pending is not None:
            title = _question_title(pending.number, pending.question)
            await self._expire(
                lambda p: p is pending,
                f"{title}\n答えがなかったので取り下げました。応答の本文で聞き直します",
            )

    async def _expire(self, condition, text: str = "失効しました") -> None:
        for pending in [p for p in self._pending.values() if condition(p)]:
            del self._pending[pending.key]
            if pending.reply is not None:
                pending.reply.cancel()
            await self._slack.update(pending.channel, pending.message_ts, text)


def _question_title(number: int, question: dict) -> str:
    return f"Q{number} {question.get('question', '')}"


def _timed_out(next_line: asyncio.Future) -> bool:
    """hook が時間切れを知らせたか。ほかの行や読み取りの失敗は、接続の切断として扱う。"""
    done = next_line.done() and not next_line.cancelled()
    if not done or next_line.exception() is not None:
        return False
    try:
        line = json.loads(next_line.result())
    except (ValueError, RecursionError):
        return False
    return isinstance(line, dict) and line.get("type") == TIMED_OUT["type"]


def _take_reactions(session: Session) -> list[Reaction]:
    reactions, session.reactions = session.reactions, []
    return reactions


def _context_note(used) -> str | None:
    if not isinstance(used, int) or used not in CONTEXT_PERCENTS:
        return None
    return f"コンテキスト {used}% 使用中" if used >= CONTEXT_FROM else None


def _option_label(question: dict, choice: str) -> str | None:
    options = question.get("options") or []
    index = choice.removeprefix("option_")
    if question.get("multiSelect") or not index.isdigit() or int(index) >= len(options):
        return None
    return options[int(index)].get("label")
