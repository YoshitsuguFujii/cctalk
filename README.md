# cctalk

[日本語はこちら](README_jp.md)

Remotely control your local Claude Code and Codex sessions from Slack. No SSH, VPN, or tunnels required.

> **Status: experimental.** This is a personal tool, published in case it is useful to someone else. It lets Slack drive an agent that can run commands on your Mac, so read [Remaining risks](#remaining-risks) before using it. There is no support commitment, and it may break when Claude Code or Codex changes.

`cctalk` is a small personal bridge for talking to Claude Code and Codex sessions running on your Mac from Slack.

- Only sessions started with the dedicated commands (`cctalk claude` / `cctalk codex`) are visible from Slack
- Each session gets its own private channel with just you and the bot, so you can tell parallel sessions apart by channel name, even on a phone
- From Slack you can do four things: send instructions (with images), read responses, answer questions, and allow or deny command execution
- It never reads the terminal screen or sends keystrokes. It uses only Claude Code's Channels and hooks, and Codex's app-server

Verified with: macOS, Python 3.11 or newer, Claude Code 2.1.335, codex-cli 0.173.0. Channels is a research preview and app-server is experimental, so an update may break cctalk.

On the Slack side, it has been checked with the iPhone and Mac apps. cctalk uses only standard Slack features (channels, buttons, mentions), so Android and the browser should work the same way.

The messages cctalk prints and posts are in Japanese. This document quotes them as they appear, with a translation.

## What it looks like in Slack

<table>
  <tr>
    <td valign="top" width="50%"><img src="docs/images/slack-question.png" alt="A question from Claude Code with option buttons in Slack on a phone"><br>Answer a question from Claude Code with a button</td>
    <td valign="top" width="50%"><img src="docs/images/slack-approval.png" alt="A Bash approval request with Allow and Deny buttons in Slack on a phone"><br>Allow or deny a command with a button</td>
  </tr>
</table>

## How it works

A bridge running on your Mac relays between Slack and each session. The bridge only connects out from your Mac to Slack, so nothing opens a way into your Mac from outside.

```mermaid
flowchart TB
    slack["Slack on your phone<br/>one private channel per session"]
    bridge["cctalk bridge<br/>on your Mac"]
    claude["Claude Code<br/>Channels + hooks"]
    codex["Codex<br/>app-server"]
    slack <-->|"Socket Mode: your Mac connects out to Slack"| bridge
    bridge <--> claude
    bridge <--> codex
```

## Setup

### 1. Create a Slack app

Use a personal workspace that holds no work information.

1. Open <https://api.slack.com/apps> and choose Create New App → From a manifest
2. Pick the workspace. In the manifest input, select the YAML tab, paste the contents of this repository's `manifest.yaml`, and create the app
3. Under Basic Information → App-Level Tokens, create a token with the `connections:write` scope (it starts with `xapp-`)
4. Under Install App, install it to the workspace and note the Bot User OAuth Token (it starts with `xoxb-`)

Look up these two IDs.

| ID | Where to find it |
|---|---|
| Workspace ID (starts with `T`) | The `T...` part of the URL `https://app.slack.com/client/T.../...` when you open Slack in a browser |
| Your user ID (starts with `U`) | Your profile → More → Copy member ID |

### 2. Install

Requires [uv](https://docs.astral.sh/uv/).

```sh
uv tool install git+https://github.com/YoshitsuguFujii/cctalk
```

To update, run `uv tool upgrade cctalk`. From a source checkout, use `uv tool install .` instead.

### 3. Create the config file

```sh
cctalk init
```

It asks for the two tokens, the two IDs, whether to also post input typed in the Claude Code terminal to Slack (off by default), and for how many seconds after an exchange with Slack to keep the Mac from sleeping (0 by default, which is off), then writes `~/.cctalk/config.toml` with mode 0600. Token input is not echoed. A value that does not look right (for example, a token without the `xoxb-` prefix) is asked for again. If the file already exists, it stops without overwriting.

To write the file by hand instead, create `~/.cctalk` (mode 0700) and `~/.cctalk/config.toml` (mode 0600) with the following content. The bridge refuses to start unless the file mode is 0600.

```toml
slack_bot_token = "xoxb-..."
slack_app_token = "xapp-..."
team_id = "T..."
user_id = "U..."
post_terminal_input = false
keep_awake_seconds = 1800
```

Set `post_terminal_input` to `true` to also post input typed in the Claude Code terminal to Slack. To change it later, edit this line (add it if it is missing) and restart the `cctalk claude` session. The bridge does not need a restart. Write the value without quotes: with `"true"`, `cctalk claude` prints how to write it at startup and does not post.

Set `keep_awake_seconds` to a number of seconds, and after each exchange between Slack and the bridge the Mac does not go into idle sleep for that many seconds. An exchange is one of your posts or button presses, or a post the bridge makes to a session channel (final responses, questions, approval requests, and so on). Each exchange restarts the count. Missing or 0 turns it off. It uses macOS's `caffeinate -i`. If `cctalk bridge` is started with the environment variable `CCTALK_KEEP_AWAKE_SECONDS` set, that value is used instead of the one in the file. After changing it, restart `cctalk bridge`. Write the value as an integer without quotes: otherwise the bridge prints how to write it and does not start.

Only idle sleep is held off:

- A Mac that is already asleep is not woken. While it sleeps, Slack posts do not reach the bridge
- Sleep from closing the lid (without an external display) and sleep chosen from the menu are not prevented
- The display turning off and the screen lock are not affected

## Usage

Keep exactly one bridge running. If you start a second one while the first is running, it prints `ブリッジはすでに動いています` ("the bridge is already running") and exits.

```sh
cctalk bridge
```

On startup it prints `cctalk: Slack につながりました。止めるには Ctrl-C を押してください` ("connected to Slack; press Ctrl-C to stop"). It also prints one line when a session connects and when it ends.

When you stop the bridge with Ctrl-C (SIGINT) or SIGTERM, it archives the channels of all running sessions before exiting. If it is killed (SIGKILL) or the Mac goes down, the channels remain. Archive them by hand in Slack. Writing in a leftover channel does nothing.

Start the sessions you want to control remotely with the dedicated commands. Arguments are passed through to `claude` / `codex`.

```sh
cctalk claude
cctalk codex
```

For example, to resume an earlier conversation (run it in the directory where that session was started, as with plain `claude`):

```sh
cctalk claude --resume <session id>
cctalk claude --continue
```

- A resumed session gets a new channel. The earlier conversation is not posted to Slack, and a channel name you set has to be set again
- When a session ends, cctalk posts `終了しました` ("ended") to its channel and archives it. After that it cannot be controlled from Slack
- Sessions started the usual way with `claude` / `codex` are not visible from Slack

Environment variables are passed through as well. cctalk runs the `claude` / `codex` on your `PATH`, not shell aliases, so if an alias only adds an environment variable, put the variable before `cctalk`. For example, to use a separate Claude Code configuration directory:

```sh
CLAUDE_CONFIG_DIR="$HOME/.claude-b" cctalk claude
```

### The warning when `cctalk claude` starts

![The "Loading development channels" warning](docs/images/development-channels-warning.png)

This is expected. Press Enter (option 1) to continue. Claude Code shows it on every start, because cctalk is loaded as a development channel rather than one from Anthropic's approved list.

## Working in Slack

Starting a session creates a private channel named like `claude-<directory name>-<4 hex characters>` and invites you (`codex-...` for Codex). The first post is `[claude] <directory name> (<id>)`. That channel is where the session lives.

| What you want | How |
|---|---|
| List sessions | Look at the channel list in Slack (there is one unarchived channel per running session) |
| Send an instruction | Write in the session's channel (writing inside a thread works the same). You can attach images |
| Read responses | The final text of each turn is posted to the channel (including responses to instructions typed on the Mac) |
| Read instructions typed on the Mac | When enabled in the config, input typed in the Claude Code terminal is posted to the channel as `端末からの入力` ("input from the terminal"). Codex is not covered |
| Answer a question | Press an option button. For free text and multi-select, write `answer <number> <answer>` |
| Allow or deny execution | Press a button on the approval message |
| Rename the channel | Type `!cctalk rename <name>` in the session's terminal. In Claude Code, `/mcp__cctalk__rename <name>` also works |

The bridge accepts only posts and button presses from the configured workspace and user, in the channel of a running session. Everything else is silently dropped.

Claude Code and Codex differ slightly in what they support.

| | Claude Code | Codex |
|---|---|---|
| Text instructions, responses, questions, approvals | Yes | Yes |
| Context usage and the automatic compaction notice | Shown | Not shown |
| Reading input typed in the terminal from Slack | Yes (when enabled in the config) | No |

### Sending instructions

- A post that does not start with `answer ` is treated as an instruction, even while a question is open
- **Timing**: send after the response arrives. Claude Code treats a post that arrives in the middle of its work as text from outside and may not carry out what it asks. If that happens, send it again after the response
- **Images**: post an image and it is delivered along with your text. You can paste a screenshot from your phone and ask "fix this screen"
  - The Slack app needs the `files:read` scope. Without it, only the text is delivered
  - PNG, JPEG, GIF, and WebP up to 10 MB are accepted. Other attachments are not
  - Text inside an image is input to Claude Code or Codex too. Send a screenshot of an untrusted screen with the same care as pasting its text
- **Skills and commands**: Slack treats a post starting with `/` as its own command, so writing `/skill-name` never reaches the channel
  - Ask for a skill in plain words, such as "use the keybindings-help skill". Claude Code invokes it by itself
  - Skills set to run only when the user types them (`disable-model-invocation`) and built-in commands (`/clear`, `/compact`, `/model`, and so on) cannot be run from Slack. Type those in the terminal

### Reading responses

- The final text of each turn is posted with its headings and tables intact. Intermediate progress is not posted
- **Working indicator**: when an instruction is received, an `:eyes:` reaction is added to your post. It is removed when the response arrives. `answer` replies do not get one
  - If you interrupt Claude Code in the terminal, the reaction stays until the next response arrives
  - For an instruction sent while a task is running, the reaction is removed when the running task's response arrives. With Codex, this can also happen to an instruction sent while a response is being posted
  - The Slack app needs the `reactions:write` scope. Without it, instructions are still delivered and only the reaction is missing. If you installed the app before, [add the scope and reinstall the app](#slack-app-permissions)
- **Context usage**: once usage reaches 40%, every response ends with a note such as `コンテキスト 53% 使用中` ("context 53% in use"). Use it to decide when to run `/compact`. The number is the one Claude Code shows in the status line, rounded down. No note is added before the first response arrives
- **Automatic compaction notice**: when Claude Code starts an automatic compaction, cctalk posts `自動要約（compact）が始まります` ("automatic compaction is starting"). A manual `/compact` is not posted

### Answering questions

- Questions appear one at a time with a number such as `Q7`. Options can be answered with buttons
- For free text and multi-select, write `answer 7 yes` or `answer 7 label1, label2`. `answer` only takes effect when the number matches the question currently shown and it is written in that session's channel
- A Claude Code question is withdrawn if left unanswered for 10 minutes. The Slack post changes to say it was withdrawn, and Claude Code asks again in its final message, with the question and its options. You can reply from Slack or from the terminal, as an ordinary instruction
  - cctalk only asks Claude Code to ask again, so it may go on without asking. The question text stays in Slack
  - While it is waiting for the 10 minutes, you cannot answer it in the terminal

### Allowing or denying execution

Approvals are one at a time. There is no "always allow".

Buttons appear only for requests whose content can be shown in full, exactly as written. For the following, cctalk only posts `端末で対応してください` ("please handle this in the terminal"), so answer on the Mac.

- Claude Code tools other than Bash (Write, Edit, MCP tools, and so on)
- Requests whose display exceeds 10000 characters, contains elisions or redactions, or contains three backticks
- Codex requests involving network permission or additional permissions, and questions asking for secret input

What is displayed can look different from the real command.

- A Claude Code Bash approval shows the command as Claude Code formats it for display. It can differ from the real command in two ways
  - Two or more consecutive spaces are collapsed into one (e.g. `echo 'a   b'` is shown as `echo 'a b'`)
  - Invisible characters such as zero-width characters are replaced with a single space
- It is shown in JSON form, together with Claude Code's own description of the command (see the screenshot at the top). Quotes inside the command appear as `\"`, and newlines and tabs as `\n` and `\t`
- If the number of spaces or invisible characters might matter in a command, check it in the terminal before answering
- A Codex approval shows the string received from Codex as is. No buttons appear for requests containing invisible characters or characters that change text direction

### Channel names and notifications

You can rename the channel from the session's terminal. In both Claude Code and Codex, type the following in the input box. The leading `!` runs a command without asking the agent.

```
!cctalk rename fishing-app
```

In Claude Code, the conversation command works too (it shows up in the suggestions once you type `/cctalk`).

```
/mcp__cctalk__rename fishing-app
```

- The channel becomes `fishing-app-<4 hex characters>`. The suffix keeps the name from colliding with archived channels
- Uppercase letters are lowercased and symbols become `-`. A space becomes `-` with `cctalk rename`; with `/mcp__cctalk__rename`, anything after a space is ignored
- The name survives a bridge restart. If the session itself restarts (including `--resume`), set it again
- Claude Code replies with a short message (the command's result enters the conversation). That reply is posted to Slack too

By default a private channel notifies you only when you are mentioned. cctalk puts a mention of you (`@you`) at the start of posts that need a reply. Push notifications reach your phone only for those posts.

- Mentioned: questions, approvals, the final text of each turn (only the first post when a long text is split), notices such as `端末で対応してください` ("please handle this in the terminal"), and the notice that a Codex session can no longer be controlled
- Not mentioned: the session title, input typed in the terminal, `終了しました` ("ended"), the automatic compaction notice, and replies to your own posts (such as "no pending question with that number")

### Notes on Codex

- Only the one thread open in the TUI can be controlled. If you switch threads in the TUI with `/new` or `/resume`, Slack shows `起動し直してください` ("please restart") and the session can no longer be controlled. Restart `cctalk codex`
- `cctalk codex` starts an app-server dedicated to the session. It does not touch Codex's shared daemon
- Images that arrive from Slack are saved to `~/.cctalk/run/<session id>/inbox/` and passed to Codex as local images. The folder is deleted when the session ends
- If your Codex config routes approvals to automatic review (such as `approvals_reviewer = "guardian_subagent"` in `~/.codex/config.toml`), approvals never reach a human and do not appear in Slack. Start sessions you want to approve from Slack with `cctalk codex -c approvals_reviewer=user`
- If `cctalk codex` is killed (SIGKILL), the app-server process may be left behind. It cannot be controlled from Slack, but stop it by hand if it bothers you

## What `cctalk claude` adds to a session

`cctalk claude` does not modify your settings files. It adds the following to the session it starts, and only to that session (passed with `claude`'s `--mcp-config` and `--settings`). Plain `claude` is unaffected.

| Added | Used for |
|---|---|
| A channel (MCP server) | Delivering Slack instructions and relaying approvals. It tells Claude that the messages are your posts. It also provides the rename command |
| Hooks (before a question, at the end of a response, before automatic compaction) | Posting questions to Slack and returning answers, posting the final text, and announcing compaction |
| Hook (when a prompt is submitted; only with `post_terminal_input = true`) | Posting input typed in the terminal |
| A status line wrapper | Receiving context usage |
| Read permission for the inbox folder only | Reading images that arrived from Slack without asking |
| The `CCTALK_SESSION` environment variable | Letting `cctalk rename`, typed inside the session, know which session's channel to rename |

- **Status line wrapper**: Claude Code passes context usage (`context_window.used_percentage`) only to the status line command. cctalk replaces the session's status line with its own command, which records the value, then passes the same input to your original command and prints its output as is
  - Your original status line is looked up in the project's `.claude/settings.local.json`, then `.claude/settings.json`, then `~/.claude/settings.json` (under `CLAUDE_CONFIG_DIR` if set). A project's status line runs only after you accept the workspace trust dialog, as usual
  - The original command runs under `sh`. If it has not finished after 10 seconds, that refresh shows nothing
  - If your organization's managed settings set the status line, the wrapper does not take effect and no usage note is added
- **Inbox folder**: images that arrive from Slack are saved to `~/.cctalk/run/<session id>/inbox/` and Claude Code is told where they are. The folder is deleted when the session ends

## Slack app permissions

`manifest.yaml` requests these five bot scopes. `files:read` is used only to receive images and `reactions:write` only for the working indicator, so cctalk works without them. To add one later, add it to Bot Token Scopes under OAuth & Permissions in the app settings, then reinstall the app to the workspace. The only events received are messages in private channels (`message.groups`) and button presses.

| Scope | Used for |
|---|---|
| `chat:write` | Posting, and rewriting approval and question messages |
| `groups:write` | Creating session channels, inviting you, renaming, and archiving |
| `groups:history` | Receiving what you write in session channels (only private channels the bot is a member of) |
| `files:read` | Fetching images posted in session channels |
| `reactions:write` | Adding and removing the `:eyes:` reaction on posts received as instructions |

## What is sent to Slack

For the sessions you enable, cctalk sends:

- The final text of each turn. If the agent quotes file contents or secrets in its response, they are sent as part of that text
- Only with `post_terminal_input = true`: input typed in the Claude Code terminal. Pasted text is sent in its expanded form. Slash commands and input starting with `!` are not filtered out: whatever Claude Code passes to its prompt hook is sent as typed. For long input, the first 15,000 characters are sent and only the length of the rest is reported
- Questions and their options
- Approval contents: commands and file-change diffs. Codex approvals also include the full working directory path, which contains your macOS user name
- The name of the working directory (in the channel name and the first post)
- Claude Code's context usage, and the fact that an automatic compaction started

It does not send the terminal screen, tool output, or files as attachments.

Do not start work sessions with `cctalk claude` / `cctalk codex`.

## Remaining risks

- **Slack account takeover**: an attacker can send instructions to enabled sessions and approve requests. While a session is enabled, commands can be run with that session's permissions. Turn on two-factor authentication in Slack and start sessions only when you need them
  - The approval buttons are the last safeguard. Do not combine cctalk with options that skip approvals (such as `--dangerously-skip-permissions`, auto mode, or Codex settings that never ask). With those, whatever is written in Slack runs without anyone confirming it
  - cctalk itself has no feature to start a session or change permission settings. But an approved command runs with your permissions, so someone who can approve commands can do those things through a command
- **Token theft**: an agent running as the same macOS user may be able to read `~/.cctalk/config.toml`. cctalk has no secret management of its own. You can narrow this with the tools' official permission controls (below)
  - A leaked bot token allows reading the private channels the bot is in (session channels, including archived ones), posting and adding or removing reactions as the bot, and creating, renaming, and archiving private channels. It does not allow instructions or approvals in your name (the bridge accepts only events Slack delivers as your own actions)
  - A leaked app token (`xapp-`) lets someone open their own connection to receive the app's events. Slack spreads events across connections, so some of your posts and button presses could be read by them and never reach the bridge. It does not let them send events to the bridge
  - If either token leaks, regenerate it in the Slack app settings
- **Dependence on experimental features**: cctalk stops working if the Channels or app-server specifications change

### Example settings to keep agents from reading the tokens

cctalk does not apply these for you.

Claude Code (`~/.claude/settings.json` and similar). This denies the Read tool and `cat`. It does not stop reads from arbitrary programs (such as `python3 -c`).

```json
{"permissions": {"deny": ["Read(//Users/<you>/.cctalk/config.toml)"]}}
```

Codex. The default sandbox does not restrict reads. Setting the path to `"none"` in a permission profile blocks reads at the OS level (check with `codex sandbox -P <name>`).

```toml
[permissions.<name>.filesystem]
":root" = "read"
"/Users/<you>/.cctalk" = "none"
```

## Development

```sh
uv sync
uv run pytest
uv run ruff check .
```

## License

[MIT](LICENSE)
