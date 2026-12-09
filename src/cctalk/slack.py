import asyncio
import secrets
import sys
import urllib.request
from collections import deque
from collections.abc import Callable, Container
from dataclasses import dataclass
from urllib.parse import urlsplit

from cctalk.config import Config

POST_CHUNK = 3500
SECTION_LIMIT = 3000
BUTTON_TEXT_LIMIT = 75
SEEN_EVENTS = 500
# リンクのプレビューを取りに行かせると、本文に書かれた URL へ利用者の操作なしでアクセスが飛ぶ
NO_PREVIEW = {"unfurl_links": False, "unfurl_media": False}
CHANNEL_NAME_LIMIT = 80
# 利用者が書いた投稿の subtype。添付のある投稿は file_share で届く
POSTS = (None, "file_share")
IMAGE_SUFFIXES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
IMAGE_LIMIT = 10 * 1024 * 1024
FILE_HOST = "files.slack.com"
FETCH_TIMEOUT_SECONDS = 30
WORKING_REACTION = "eyes"


@dataclass(frozen=True)
class Message:
    text: str
    channel: str
    ts: str
    files: tuple = ()


@dataclass(frozen=True)
class Action:
    key: str
    choice: str
    channel: str
    message_ts: str | None


class OwnerGate:
    def __init__(self, config: Config) -> None:
        self._owner = (config.team_id, config.user_id)
        self._seen: deque[str] = deque(maxlen=SEEN_EVENTS)

    def admit(
        self, payload: dict, active_channels: Container[str]
    ) -> Message | Action | None:
        if payload.get("type") == "block_actions":
            return self._action(payload, active_channels)
        return self._message(payload, active_channels)

    def _message(
        self, payload: dict, active_channels: Container[str]
    ) -> Message | None:
        event = payload.get("event") or {}
        owner = (payload.get("team_id"), event.get("user"))
        if owner != self._owner or event.get("channel") not in active_channels:
            return None
        edited_or_bot = event.get("subtype") not in POSTS or event.get("bot_id")
        if event.get("type") != "message" or edited_or_bot:
            return None
        event_id = payload.get("event_id")
        if not event_id or event_id in self._seen:
            return None
        self._seen.append(event_id)
        files = tuple(event.get("files") or ())
        text = unescape(event.get("text", ""))
        return Message(text, event["channel"], event["ts"], files)

    def _action(self, payload: dict, active_channels: Container[str]) -> Action | None:
        team, channel, user = (
            (payload.get(name) or {}).get("id") for name in ("team", "channel", "user")
        )
        actions = payload.get("actions") or []
        if (
            (team, user) != self._owner
            or channel not in active_channels
            or len(actions) != 1
        ):
            return None
        message_ts = (payload.get("container") or {}).get("message_ts")
        return Action(
            actions[0].get("value", ""),
            actions[0].get("action_id", ""),
            channel,
            message_ts,
        )


def _is_slack_file(text: str) -> bool:
    """bot のトークンを添えて取りに行ってよい場所か。"""
    try:
        url = urlsplit(text)
        plain = url.username is None and url.port is None
    except ValueError:
        return False
    return plain and (url.scheme, url.hostname) == ("https", FILE_HOST)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """権限が無いと Slack はログインの画面へ転送する。転送先へトークンを送らないよう、転送には従わない。"""

    def redirect_request(self, *args):
        return None


def fetch_image(url: str, token: str) -> bytes | None:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
            if response.headers.get_content_type() not in IMAGE_SUFFIXES:
                return None
            data = response.read(IMAGE_LIMIT + 1)
    except OSError:
        return None
    return data if len(data) <= IMAGE_LIMIT else None


def channel_name(kind: str, directory: str) -> str:
    return _unique_name(f"{kind}-{directory}")


def renamed_channel(name: str) -> str | None:
    return _unique_name(name.strip()) if name.strip() else None


def _unique_name(text: str) -> str:
    # 乱数を付けるのは、アーカイブ済みのチャンネルとも名前が重なると作成も変更も失敗するから
    # - 既存のチャンネルを名前で探して使い回すには、権限が1つ増える
    slug = "".join(c if c.isalnum() else "-" for c in text.lower())
    suffix = secrets.token_hex(2)
    return f"{slug[: CHANNEL_NAME_LIMIT - len(suffix) - 1]}-{suffix}"


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def unescape(text: str) -> str:
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def chunks(text: str, size: int = POST_CHUNK) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


class Slack:
    def __init__(
        self, web, user_id: str, on_post: Callable[[], None] = lambda: None
    ) -> None:
        self._web = web
        self._user = user_id
        self._on_post = on_post

    async def open_channel(self, name: str) -> str | None:
        created = await self._call(
            self._web.conversations_create, name=name, is_private=True
        )
        if created is None:
            return None
        channel = created["channel"]["id"]
        invited = await self._call(
            self._web.conversations_invite, channel=channel, users=self._user
        )
        if invited is None:
            # 利用者が入っていないチャンネルは、利用者からは見えず手でアーカイブもできない
            await self.archive(channel)
            return None
        return channel

    async def rename(self, channel: str, name: str) -> bool:
        renamed = await self._call(
            self._web.conversations_rename, channel=channel, name=name
        )
        return renamed is not None

    async def download(self, file: dict) -> bytes | None:
        url = str(file.get("url_private_download") or "")
        if file.get("mimetype") not in IMAGE_SUFFIXES or not _is_slack_file(url):
            return None
        size = file.get("size")
        if not isinstance(size, int) or size > IMAGE_LIMIT:
            return None
        return await asyncio.to_thread(fetch_image, url, self._web.token)

    async def add_reaction(self, channel: str, ts: str) -> bool:
        added = await self._call(
            self._web.reactions_add,
            channel=channel,
            timestamp=ts,
            name=WORKING_REACTION,
        )
        return added is not None

    async def remove_reaction(self, channel: str, ts: str) -> None:
        await self._call(
            self._web.reactions_remove,
            channel=channel,
            timestamp=ts,
            name=WORKING_REACTION,
        )

    async def archive(self, channel: str) -> None:
        await self._call(self._web.conversations_archive, channel=channel)

    async def post(
        self,
        channel: str,
        text: str,
        blocks: list | None = None,
        mention: bool = False,
    ) -> str | None:
        # チャンネルの既定の通知はメンションだけなので、返事が要る投稿にはメンションを付ける
        prefix = f"<@{self._user}> " if mention else ""
        kwargs = {"channel": channel, "text": prefix + escape(text), **NO_PREVIEW}
        if blocks is not None:
            kwargs["blocks"] = _prefixed(blocks, prefix) if mention else blocks
        response = await self._post_message(**kwargs)
        return response["ts"] if response else None

    async def post_final(
        self, channel: str, text: str, note: str | None = None
    ) -> None:
        pieces = chunks(text)
        for index, piece in enumerate(pieces):
            # mrkdwn では見出し・太字・表が記号のまま出るので、Markdown を表示できるブロックに入れる
            blocks = [{"type": "markdown", "text": piece}]
            mention = f"<@{self._user}>" if index == 0 else ""
            fallback = f"{mention} {escape(piece)}".strip()
            if mention:
                blocks.insert(0, _section(mention))
            if note and index == len(pieces) - 1:
                blocks.append(_context(escape(note)))
                fallback += f"\n{escape(note)}"
            await self._post_message(
                channel=channel, text=fallback, blocks=blocks, **NO_PREVIEW
            )

    async def update(
        self, channel: str, ts: str | None, text: str, blocks: list | None = None
    ) -> None:
        if ts:
            await self._call(
                self._web.chat_update,
                channel=channel,
                ts=ts,
                text=escape(text),
                blocks=blocks or [],
            )

    async def _post_message(self, **kwargs):
        self._on_post()
        return await self._call(self._web.chat_postMessage, **kwargs)

    async def _call(self, method, **kwargs):
        try:
            return await asyncio.to_thread(method, **kwargs)
        except Exception as error:  # noqa: BLE001 Slack の失敗でブリッジを止めない。再送もしない
            print(f"cctalk: Slack への要求に失敗しました: {error}", file=sys.stderr)
            return None


def approval_blocks(title: str, body: str, key: str) -> list[dict]:
    buttons = [
        _button("許可", "allow", key, "primary"),
        _button("拒否", "deny", key, "danger"),
    ]
    return [
        _section(escape(title)),
        *_code_sections(body),
        {"type": "actions", "elements": buttons},
    ]


def decided_blocks(result: str, body: str) -> list[dict]:
    return [_section(escape(result)), *_code_sections(body)]


def terminal_input_blocks(label: str, text: str) -> list[dict]:
    """引用の中の文字は mrkdwn として解釈されないので、打ったとおりに見える。"""
    quote = {"type": "rich_text_quote", "elements": [{"type": "text", "text": text}]}
    return [_context(escape(label)), {"type": "rich_text", "elements": [quote]}]


def question_blocks(number: int, question: dict, key: str) -> list[dict]:
    options = question.get("options") or []
    lines = [f"Q{number} [{question.get('header', '')}] {question.get('question', '')}"]
    lines += [f"- {o.get('label', '')}: {o.get('description', '')}" for o in options]
    if question.get("multiSelect"):
        lines.append(f"`answer {number} ラベル1, ラベル2` の形で返信してください")
        return [_section(escape("\n".join(lines)))]
    lines.append(f"自由記述は `answer {number} <回答>` の形で返信してください")
    buttons = [
        _button(o.get("label", "")[:BUTTON_TEXT_LIMIT], f"option_{i}", key)
        for i, o in enumerate(options)
    ]
    blocks = [_section(escape("\n".join(lines)))]
    return blocks + [{"type": "actions", "elements": buttons}] if buttons else blocks


def _prefixed(blocks: list[dict], prefix: str) -> list[dict]:
    first, *rest = blocks
    return [_section(prefix + first["text"]["text"]), *rest]


def _context(mrkdwn: str) -> dict:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": mrkdwn}]}


def _section(mrkdwn: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": mrkdwn}}


def _code_sections(text: str) -> list[dict]:
    """mrkdwn の装飾（* や _）で操作の内容が変わって見えないよう、コードブロックに入れる。"""
    fence = "```"
    limit = SECTION_LIMIT - 2 * len(fence)
    pieces, current = [], ""
    for char in text:
        escaped = escape(char)
        if len(current) + len(escaped) > limit:
            pieces.append(current)
            current = ""
        current += escaped
    pieces.append(current)
    return [_section(f"{fence}{piece}{fence}") for piece in pieces]


def _button(text: str, action_id: str, key: str, style: str | None = None) -> dict:
    button = {
        "type": "button",
        "text": {"type": "plain_text", "text": text},
        "action_id": action_id,
        "value": key,
    }
    if style:
        button["style"] = style
    return button
