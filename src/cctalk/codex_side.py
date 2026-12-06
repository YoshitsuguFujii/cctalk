import asyncio
import itertools
import json
import sys
import traceback
from collections.abc import Awaitable, Callable
from importlib.metadata import version
from pathlib import Path

from websockets.asyncio.client import unix_connect
from websockets.exceptions import ConnectionClosed

from cctalk.claude_side import shows_as_written

COMMAND_APPROVAL = "item/commandExecution/requestApproval"
APPROVALS = {
    COMMAND_APPROVAL: "コマンド実行",
    "item/fileChange/requestApproval": "ファイル変更",
}
QUESTION = "item/tool/requestUserInput"
REQUEST_KEYS = frozenset({"threadId", "turnId", "itemId", "startedAtMs", "reason"})
COMMAND_KEYS = REQUEST_KEYS | {
    "environmentId",
    "kind",
    "command",
    "cwd",
    "commandActions",
    "availableDecisions",
    "proposedExecpolicyAmendment",
}
FILE_CHANGE_KEYS = REQUEST_KEYS | {"grantRoot"}
CHANGE_KEYS = frozenset({"path", "kind", "diff"})
CHANGE_KIND_KEYS = frozenset({"type", "move_path"})
DECISIONS = {"allow": "accept", "deny": "decline"}
RESTART = "`cctalk codex` を起動し直してください"
SWITCHED = f"TUI でスレッドが切り替わりました。{RESTART}"
NO_TARGET = "操作対象のスレッドがないため、指示を送れません"


class CodexError(Exception):
    pass


def is_user_thread(thread: dict) -> bool:
    return (
        thread.get("ephemeral") is False
        and thread.get("parentThreadId") is None
        and thread.get("threadSource") == "user"
    )


def final_text(item: dict) -> str | None:
    if item.get("type") == "agentMessage" and item.get("phase") == "final_answer":
        return item.get("text") or None
    return None


def command_body(params: dict) -> str | None:
    # 知らない項目（ネットワークの許可や追加の権限など）がある要求は、command と cwd を見せても何を許可するのかが分からない
    if _has_unknown(params, COMMAND_KEYS) or not params.get("command"):
        return None
    if params.get("kind", "command") != "command":
        return None
    if "accept" not in params.get("availableDecisions", ["accept"]):
        return None
    lines = [f"cwd: {params['cwd']}"] if params.get("cwd") else []
    return _displayable("\n".join([*lines, params["command"]]))


def file_change_body(params: dict, changes: list | None) -> str | None:
    # grantRoot はセッションの間ずっと書き込みを許す要求で、「今後も許可」にあたる
    if _has_unknown(params, FILE_CHANGE_KEYS) or params.get("grantRoot") or not changes:
        return None
    for change in changes:
        kind = change.get("kind") or {}
        if _has_unknown(change, CHANGE_KEYS) or _has_unknown(kind, CHANGE_KIND_KEYS):
            return None
        # 差分の無い変更にボタンを出すと、中身を見ないまま許可することになる（空のファイルの追加は、空文字の差分で届く）
        if not isinstance(change.get("diff"), str):
            return None
    return _displayable("\n".join(_change_text(change) for change in changes))


def codex_answers(questions: tuple | list, answers: tuple | list) -> dict:
    return {
        question["id"]: {"answers": [answer]}
        for question, answer in zip(questions, answers, strict=True)
    }


def _change_text(change: dict) -> str:
    kind = change.get("kind") or {}
    head = f"{kind.get('type')} {change.get('path')}"
    if kind.get("move_path"):
        head += f" -> {kind['move_path']}"
    return f"{head}\n{change['diff']}"


def _has_unknown(values: dict, known: frozenset) -> bool:
    return any(value is not None for key, value in values.items() if key not in known)


def _displayable(text: str) -> str | None:
    return text if shows_as_written(text) else None


class CodexConnection:
    """1つの app-server と JSON-RPC で話し、TUI が開いているスレッドのものだけを中継する。"""

    def __init__(
        self, socket_path: Path, on_event: Callable[[dict], Awaitable[None]]
    ) -> None:
        self._socket = socket_path
        self._on_event = on_event
        self._ws = None
        self._ids = itertools.count(1)
        self._calls: dict[int, asyncio.Future] = {}
        self._known: set[str] = set()
        self._target: str | None = None
        self._resumed = False
        self._stopped = False
        self._changes: dict[str, list] = {}

    async def run(self) -> None:
        async with unix_connect(str(self._socket), max_size=None) as ws:
            self._ws = ws
            queue: asyncio.Queue[dict | None] = asyncio.Queue()
            reader = asyncio.create_task(self._read(ws, queue))
            try:
                await self._start()
                while (message := await queue.get()) is not None:
                    await self._dispatch(message)
            finally:
                reader.cancel()

    async def start_turn(self, text: str, images: list[str]) -> bool:
        if self._target is None:
            await self._notice(NO_TARGET)
            return False
        items = [{"type": "text", "text": text}] if text else []
        items += [{"type": "localImage", "path": path} for path in images]
        params = {"threadId": self._target, "input": items}
        try:
            await self._call("turn/start", params)
        except CodexError as error:
            await self._notice(f"指示を送れませんでした: {error}")
            return False
        return True

    async def decide(self, request_id, behavior: str) -> None:
        await self._respond(request_id, {"decision": DECISIONS[behavior]})

    async def answer(self, request_id, questions: tuple, answers: tuple) -> None:
        await self._respond(request_id, {"answers": codex_answers(questions, answers)})

    # --- 接続と操作対象 ---

    async def _start(self) -> None:
        client = {"name": "cctalk", "version": version("cctalk")}
        capabilities = {"experimentalApi": True}
        await self._call(
            "initialize", {"clientInfo": client, "capabilities": capabilities}
        )
        await self._send({"method": "initialized"})
        loaded = (await self._call("thread/loaded/list", {})).get("data") or []
        self._known.update(loaded)
        threads = [await self._read_thread(thread_id) for thread_id in loaded]
        users = [thread["id"] for thread in threads if is_user_thread(thread)]
        if len(users) == 1:
            await self._attach(users[0])
        elif users:
            await self._stop(RESTART)

    async def _learn(self, thread: dict) -> None:
        thread_id = thread.get("id")
        if thread_id in self._known:
            return
        self._known.add(thread_id)
        if not is_user_thread(thread):
            return
        if self._target is None:
            await self._attach(thread_id)
        else:
            await self._stop(SWITCHED)

    async def _attach(self, thread_id: str) -> None:
        self._target = thread_id
        await self._resume()

    async def _resume(self) -> None:
        params = {"threadId": self._target, "excludeTurns": True}
        try:
            await self._call("thread/resume", params)
            self._resumed = True
        except CodexError:
            self._resumed = False

    async def _stop(self, text: str) -> None:
        self._target = None
        self._stopped = True
        self._changes.clear()
        await self._on_event({"type": "detached", "text": text})

    def _on_target(self, params: dict) -> bool:
        return self._target is not None and params.get("threadId") == self._target

    # --- app-server からのメッセージ ---

    async def _dispatch(self, message: dict) -> None:
        if self._stopped:
            return
        method, params = message["method"], message.get("params") or {}
        try:
            if "id" in message:
                await self._on_request(message["id"], method, params)
            else:
                await self._on_notification(method, params)
        except Exception:  # noqa: BLE001 1件の処理の失敗で中継を止めない
            traceback.print_exc(file=sys.stderr)

    async def _on_notification(self, method: str, params: dict) -> None:
        item = params.get("item") or {}
        if method == "thread/started":
            await self._learn(params.get("thread") or {})
        elif method == "thread/status/changed":
            await self._on_status(params)
        elif method == "serverRequest/resolved":
            await self._on_event(
                {"type": "resolved", "request_id": params["requestId"]}
            )
        elif not self._on_target(params):
            return
        elif method == "item/started" and item.get("type") == "fileChange":
            self._changes[item.get("id")] = item.get("changes") or []
        elif method == "item/completed":
            self._changes.pop(item.get("id"), None)
            if text := final_text(item):
                await self._on_event({"type": "text", "text": text})
        elif method == "turn/completed":
            await self._on_event({"type": "turn_ended"})

    async def _on_status(self, params: dict) -> None:
        thread_id = params.get("threadId")
        active = (params.get("status") or {}).get("type") == "active"
        if thread_id not in self._known:
            await self._learn(await self._read_thread(thread_id))
        elif thread_id == self._target and not self._resumed and active:
            await self._resume()

    async def _on_request(self, request_id, method: str, params: dict) -> None:
        if method in APPROVALS:
            await self._on_approval(request_id, method, params)
        elif method == QUESTION:
            await self._on_question(request_id, params)
        else:
            await self._to_terminal(f"{method} の要求は端末で対応してください")

    async def _on_approval(self, request_id, method: str, params: dict) -> None:
        body = self._approval_body(method, params) if self._on_target(params) else None
        if body is None:
            await self._to_terminal(
                f"{APPROVALS[method]}の承認は端末で対応してください"
            )
            return
        title = f"{APPROVALS[method]}を許可しますか"
        await self._on_event(
            {"type": "approval", "request_id": request_id, "title": title, "body": body}
        )

    def _approval_body(self, method: str, params: dict) -> str | None:
        if method == COMMAND_APPROVAL:
            return command_body(params)
        return file_change_body(params, self._changes.get(params.get("itemId")))

    async def _on_question(self, request_id, params: dict) -> None:
        if not self._on_target(params):
            return
        questions = params.get("questions") or []
        if not questions or any(q.get("isSecret") for q in questions):
            await self._to_terminal("質問は端末で答えてください")
            return
        await self._on_event(
            {"type": "question", "request_id": request_id, "questions": questions}
        )

    async def _notice(self, text: str) -> None:
        await self._on_event({"type": "notice", "text": text})

    async def _to_terminal(self, text: str) -> None:
        await self._on_event({"type": "terminal", "text": text})

    # --- JSON-RPC ---

    async def _read(self, ws, queue: asyncio.Queue) -> None:
        try:
            async for raw in ws:
                message = json.loads(raw)
                if "method" in message:
                    queue.put_nowait(message)
                else:
                    self._settle(message)
        except ConnectionClosed:
            pass
        finally:
            for reply in self._calls.values():
                if not reply.done():
                    reply.set_exception(CodexError("app-server との接続が切れました"))
            queue.put_nowait(None)

    def _settle(self, message: dict) -> None:
        reply = self._calls.get(message.get("id"))
        if reply is None or reply.done():
            return
        if "error" in message:
            reply.set_exception(CodexError((message["error"] or {}).get("message")))
        else:
            reply.set_result(message.get("result") or {})

    async def _read_thread(self, thread_id: str) -> dict:
        params = {"threadId": thread_id, "includeTurns": False}
        return (await self._call("thread/read", params))["thread"]

    async def _call(self, method: str, params: dict) -> dict:
        request_id = next(self._ids)
        reply = asyncio.get_running_loop().create_future()
        self._calls[request_id] = reply
        try:
            await self._send({"id": request_id, "method": method, "params": params})
            return await reply
        finally:
            del self._calls[request_id]

    async def _respond(self, request_id, result: dict) -> None:
        await self._send({"id": request_id, "result": result})

    async def _send(self, message: dict) -> None:
        try:
            await self._ws.send(json.dumps(message, ensure_ascii=False))
        except ConnectionClosed as error:
            raise CodexError("app-server との接続が切れました") from error
