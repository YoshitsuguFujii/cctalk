import asyncio
import itertools
import json
import threading
from contextlib import asynccontextmanager

from websockets.asyncio.server import unix_serve
from websockets.exceptions import ConnectionClosed

from cctalk.bridge import Bridge
from cctalk.claude_side import Channel, encode_line
from cctalk.config import Config

CONFIG = Config("xoxb-dummy", "xapp-dummy", team_id="T1", user_id="U1")
MENTION = "<@U1> "
_ids = itertools.count(1)


class FakeWeb:
    """slack_sdk の WebClient のうち、ブリッジが使うメソッドだけを持つ偽物。

    failing に入れたメソッドは、Slack の API エラーの代わりに例外を出す。
    held に入れたメソッドは、release() を呼ぶまで Slack から返らない。
    """

    token = "xoxb-dummy"

    def __init__(self, failing=(), held=()) -> None:
        self.failing = set(failing)
        self.held = set(held)
        self._released = threading.Event()
        self.created: list[dict] = []
        self.invites: list[dict] = []
        self.archived: list[str] = []
        self.renames: list[dict] = []
        self.posts: list[dict] = []
        self.updates: list[dict] = []
        self.added_reactions: list[dict] = []
        self.removed_reactions: list[dict] = []

    def conversations_create(self, **kwargs):
        self._fail_if("conversations_create")
        channel = f"C{len(self.created) + 1}"
        self.created.append({**kwargs, "id": channel})
        return {"channel": {"id": channel}}

    def conversations_invite(self, **kwargs):
        self._fail_if("conversations_invite")
        self.invites.append(kwargs)
        return {"ok": True}

    def conversations_rename(self, **kwargs):
        self._fail_if("conversations_rename")
        self.renames.append(kwargs)
        return {"ok": True}

    def conversations_archive(self, channel: str):
        self.archived.append(channel)
        return {"ok": True}

    def chat_postMessage(self, **kwargs):
        ts = f"{len(self.posts) + 1}.000"
        self.posts.append({**kwargs, "ts": ts})
        self._wait_if("chat_postMessage")
        return {"ts": ts}

    def chat_update(self, **kwargs):
        self.updates.append(kwargs)
        return {"ok": True}

    def reactions_add(self, **kwargs):
        self._wait_if("reactions_add")
        self._fail_if("reactions_add")
        self.added_reactions.append(kwargs)
        return {"ok": True}

    def reactions_remove(self, **kwargs):
        self._fail_if("reactions_remove")
        # 本物の Slack は、付いていないリアクションを外す要求を断る
        if not self._has_reaction(kwargs):
            raise RuntimeError("no_reaction")
        self.removed_reactions.append(kwargs)
        return {"ok": True}

    def in_channel(self, channel: str) -> list[dict]:
        return [p for p in self.posts if p["channel"] == channel]

    def session_posts(self, channel: str) -> list[dict]:
        """セッションのチャンネルの、最初の題名より後の投稿。"""
        return self.in_channel(channel)[1:]

    def updated_text(self, ts: str) -> str | None:
        texts = [u["text"] for u in self.updates if u["ts"] == ts]
        return texts[-1] if texts else None

    def release(self) -> None:
        self._released.set()

    def _wait_if(self, method: str) -> None:
        # 期限が無いと、解放し忘れたテストがスレッドを残して終わらなくなる
        if method in self.held:
            self._released.wait(timeout=2)

    def _has_reaction(self, reaction: dict) -> bool:
        added = self.added_reactions.count(reaction)
        return added > self.removed_reactions.count(reaction)

    def _fail_if(self, method: str) -> None:
        if method in self.failing:
            raise RuntimeError(f"{method} failed")


def message(text: str, channel: str, thread_ts: str | None = None, **overrides) -> dict:
    n = next(_ids)
    event = {
        "type": "message",
        "channel": channel,
        "user": "U1",
        "text": text,
        "ts": f"900{n}.000",
    }
    if thread_ts:
        event["thread_ts"] = thread_ts
    payload = {
        "type": "event_callback",
        "team_id": "T1",
        "event_id": f"Ev{n}",
        "event": event,
    }
    for key, value in overrides.items():
        (payload if key in ("team_id", "event_id") else event)[key] = value
    return payload


def eyes(channel: str, post: dict) -> dict:
    """指示を受け取った投稿に付け外しする、目のリアクション。"""
    return {"channel": channel, "timestamp": post["event"]["ts"], "name": "eyes"}


def action(
    value: str,
    action_id: str,
    message_ts: str | None,
    channel: str,
    team="T1",
    user="U1",
) -> dict:
    return {
        "type": "block_actions",
        "team": {"id": team},
        "channel": {"id": channel},
        "user": {"id": user},
        "container": {"message_ts": message_ts},
        "actions": [{"action_id": action_id, "value": value}],
    }


def buttons(post: dict) -> dict[str, str]:
    """ボタンの action_id → value。"""
    elements = [
        e
        for b in post.get("blocks") or []
        if b["type"] == "actions"
        for e in b["elements"]
    ]
    return {e["action_id"]: e["value"] for e in elements}


def shown_text(post: dict) -> str:
    return "\n".join(
        b["text"]["text"] for b in post.get("blocks") or [] if b["type"] == "section"
    )


async def eventually(predicate, timeout: float = 2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not (result := predicate()):
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("時間内に期待した状態になりませんでした")
        await asyncio.sleep(0.01)
    return result


class ClaudeSession:
    """本物の Channel を動かし、Claude Code へ送るはずの JSON-RPC を rpc に溜める。"""

    def __init__(self, session_id: str, cwd: str, socket_path) -> None:
        self.id = session_id
        self.rpc: list[dict] = []
        self.channel = Channel(session_id, cwd, socket_path, self.rpc.append)
        self._task = asyncio.create_task(self.channel.run_bridge())

    def notifications(self, method: str) -> list[dict]:
        return [m["params"] for m in self.rpc if m.get("method") == method]

    def request_permission(self, request_id: str, tool_name: str, preview: str) -> None:
        params = {
            "request_id": request_id,
            "tool_name": tool_name,
            "description": "d",
            "input_preview": preview,
        }
        self.channel.on_rpc(
            {
                "jsonrpc": "2.0",
                "method": "notifications/claude/channel/permission_request",
                "params": params,
            }
        )

    def rename_channel(self, name: str) -> dict:
        """/mcp__cctalk__rename <名前> を打ったときに Claude Code が送る要求を流し、応答を返す。"""
        params = {"name": "rename", "arguments": {"name": name}}
        self.channel.on_rpc(
            {"jsonrpc": "2.0", "id": 99, "method": "prompts/get", "params": params}
        )
        return self.rpc[-1]

    async def stop(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


@asynccontextmanager
async def running_bridge(socket_path, web: FakeWeb):
    bridge = Bridge(CONFIG, web, socket_path)
    await bridge.start()
    try:
        yield bridge
    finally:
        await bridge.close()


async def session_channel(web: FakeWeb, session_id: str) -> str:
    """セッションの題名が投稿されたチャンネル。"""
    title = await eventually(
        lambda: next((p for p in web.posts if f"({session_id})" in p["text"]), None)
    )
    return title["channel"]


async def connect_claude(
    web: FakeWeb, socket_path, session_id="ab12cd34", cwd="/work/demo"
):
    """セッションを登録し、そのセッションのチャンネルを返す。"""
    session = ClaudeSession(session_id, cwd, socket_path)
    return session, await session_channel(web, session_id)


class FakeAppServer:
    """codex app-server の代わりに、Unix ソケット上の WebSocket で JSON-RPC を話す偽物。

    受け取ったメッセージを received に溜め、ブリッジが呼ぶメソッドにだけ応答する。
    """

    def __init__(self, path, threads=(), loaded=None) -> None:
        self.path = path
        self.threads = {t["id"]: t for t in threads}
        self.loaded = list(self.threads) if loaded is None else loaded
        self.received: list[dict] = []
        self.resume_failures = 0
        self.turn_error: str | None = None
        self.disconnected = asyncio.Event()
        self._connections = []

    async def __aenter__(self):
        self._server = await unix_serve(self._serve, str(self.path))
        return self

    async def __aexit__(self, *exc) -> None:
        self._server.close()
        await self._server.wait_closed()

    def requests(self, method: str) -> list[dict]:
        return [m["params"] for m in self.received if m.get("method") == method]

    def responses(self) -> list[dict]:
        """サーバーからの要求に、ブリッジが返した応答。"""
        return [m for m in self.received if "method" not in m]

    async def send(self, method: str, params: dict, request_id=None) -> None:
        message = {"method": method, "params": params}
        if request_id is not None:
            message["id"] = request_id
        await self._connections[-1].send(json.dumps(message, ensure_ascii=False))

    async def _serve(self, ws) -> None:
        self._connections.append(ws)
        try:
            async for raw in ws:
                message = json.loads(raw)
                self.received.append(message)
                if "method" in message and "id" in message:
                    await ws.send(json.dumps(self._reply(message), ensure_ascii=False))
        except ConnectionClosed:
            pass
        finally:
            self.disconnected.set()

    def _reply(self, request: dict) -> dict:
        method, params = request["method"], request.get("params") or {}
        if method == "thread/resume" and self.resume_failures:
            self.resume_failures -= 1
            return _error(
                request, f"no rollout found for thread id {params['threadId']}"
            )
        if method == "turn/start" and self.turn_error:
            return _error(request, self.turn_error)
        if method == "thread/loaded/list":
            return {
                "id": request["id"],
                "result": {"data": self.loaded, "nextCursor": None},
            }
        if method == "thread/read":
            return {
                "id": request["id"],
                "result": {"thread": self.threads[params["threadId"]]},
            }
        return {"id": request["id"], "result": {}}


def _error(request: dict, text: str) -> dict:
    return {"id": request["id"], "error": {"code": -32600, "message": text}}


async def register_codex(
    web: FakeWeb, socket_path, app_socket, session_id="cd34ef56", cwd="/work/cx"
):
    """cctalk codex の代わりに登録の接続を開き、その writer とセッションのチャンネルを返す。"""
    _, writer = await asyncio.open_unix_connection(socket_path)
    register = {
        "type": "register",
        "kind": "codex",
        "id": session_id,
        "cwd": cwd,
        "socket": str(app_socket),
    }
    writer.write(encode_line(register))
    await writer.drain()
    return writer, await session_channel(web, session_id)


PNG = {
    "mimetype": "image/png",
    "size": 4,
    "url_private_download": "https://files.slack.com/files-pri/T1-F1/download/a.png",
}


def image_post(text: str, channel: str, *files: dict) -> dict:
    """画像を添えた投稿。Slack は subtype を file_share にして届ける。"""
    return message(text, channel, subtype="file_share", files=list(files or (PNG,)))
