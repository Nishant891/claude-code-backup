# Claude Code Backup

Backs up your Claude Code chats to Notion.

## What it does

- Creates a `Claude Code Backup (device name)` page in Notion, with one page per chat inside it.
- Run it again any time. Only new and changed chats are uploaded.
- A changed chat's page is replaced, so don't keep notes in it.
- Tool output, Claude's thinking and images are not copied.

## What you need

- Linux or macOS
- Python 3.9 or newer
- A Notion personal access token

## Run it

```sh
python3 claude_code_backup.py run -p YOUR_NOTION_TOKEN
```
