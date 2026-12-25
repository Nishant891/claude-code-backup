#!/usr/bin/env python3
import argparse
import hashlib
import http.client
import json
import os
import platform
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

API = "https://api.notion.com/v1"
VERSION = "2026-03-11"
DEVICE = re.sub(r"\.(local|lan|home)$", "", platform.node()) or "unknown device"
ROOT_TITLE = f"Claude Code Backup ({DEVICE})"
CONFIG = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
STATE = CONFIG / "claude-code-backup.json"

LANGUAGES = set(
    "abap,arduino,bash,basic,c,clojure,coffeescript,c++,c#,css,dart,diff,docker,elixir,elm,erlang,"
    "flow,fortran,f#,gherkin,glsl,go,graphql,groovy,haskell,html,java,javascript,json,julia,kotlin,"
    "latex,less,lisp,livescript,lua,makefile,markdown,markup,matlab,mermaid,nix,objective-c,ocaml,"
    "pascal,perl,php,plain text,powershell,prolog,protobuf,python,r,reason,ruby,rust,sass,scala,"
    "scheme,scss,shell,sql,swift,typescript,vb.net,verilog,vhdl,visual basic,webassembly,xml,yaml".split(",")
)
ALIASES = {
    "js": "javascript", "jsx": "javascript", "ts": "typescript", "tsx": "typescript", "py": "python",
    "sh": "shell", "zsh": "shell", "console": "shell", "yml": "yaml", "md": "markdown", "rs": "rust",
    "rb": "ruby", "cpp": "c++", "cs": "c#", "dockerfile": "docker", "jsonc": "json", "kt": "kotlin",
}
NOISE = ("<task-notification", "<local-command", "<artifact-content", "[Request interrupted", "[Image: ")
INLINE = re.compile(
    r"(?P<tick>`+)(?P<code>.+?)(?P=tick)"
    r"|\*\*(?P<bold>.+?)\*\*"
    r"|~~(?P<strike>.+?)~~"
    r"|(?<![\w*])(?P<mark>[*_])(?=[^\s*_])(?P<italic>.+?)(?<=\S)(?P=mark)(?![\w*])"
    r"|\[(?P<label>[^\]]+)\]\((?P<href>[^)\s]+)\)"
    r"|(?P<url>https?://[^\s<>()\[\]`*|\"']+[^\s<>()\[\]`*|\"'.,;:!?])",
    re.S,
)
LIST = re.compile(r"(\s*)([-*+]|\d+[.)])\s+(\[[ xX]\]\s+)?(.*)")
FENCE = re.compile(r"(\s*)(`{3,}|~{3,})\s*([^\s`]*)[^`]*$")
TABLE_RULE = re.compile(r"\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")
ARTIFACT_TOOL = re.compile(r"artifact|claude_docs", re.I)
ARTIFACT_READ = re.compile(r"__(read|list|get|guide|query|describe|db_)", re.I)
ARTIFACT_URL = re.compile(r"https://claude\.ai/(?:code/|public/)?artifacts?/[\w-]+")


class ApiError(Exception):
    def __init__(self, message, status=0):
        super().__init__(message)
        self.status = status


class Fatal(Exception):
    pass


class Notion:
    def __init__(self, token):
        self.token = token
        self.last = 0

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Notion-Version": VERSION,
            "Content-Type": "application/json",
        }
        for attempt in range(6):
            time.sleep(max(0, self.last + 0.35 - time.monotonic()))
            self.last = time.monotonic()
            backoff = 2 ** attempt
            try:
                request = urllib.request.Request(API + path, data, headers, method=method)
                with urllib.request.urlopen(request, timeout=60) as response:
                    return json.load(response)
            except urllib.error.HTTPError as error:
                try:
                    detail = json.loads(error.read())
                except (ValueError, OSError, http.client.HTTPException):
                    detail = {}
                message = detail.get("message") or f"Notion returned HTTP {error.code}"
                if error.code == 401:
                    raise Fatal("Notion rejected the token. Check it and try again.")
                if detail.get("code") == "public_api_request_blocked":
                    raise Fatal(message)
                if error.code not in (429, 529):
                    raise ApiError(message, error.code)
                wait = error.headers.get("Retry-After") or ""
                wait = max(int(wait), 1) if wait.isdigit() else backoff
                reason = "Notion is rate limiting"
            except urllib.error.URLError as error:
                if "CERTIFICATE_VERIFY_FAILED" in str(error.reason):
                    raise Fatal("Python cannot verify HTTPS certificates. On macOS run 'Install Certificates.command' from your Python folder.")
                wait, reason = backoff, f"Cannot reach Notion ({error.reason})"
            except (OSError, ValueError, http.client.HTTPException) as error:
                raise ApiError(f"Connection dropped: {error}")
            if attempt < 5:
                print(f"  {reason}, retrying in {wait}s", flush=True)
                time.sleep(wait)
        raise Fatal(f"{reason}. Run the same command later to continue.")

    def create_page(self, title, parent=None):
        parent = {"page_id": parent} if parent else {"workspace": True}
        return self.call("POST", "/pages", {"parent": parent, "properties": title_property(title)})["id"]

    def rename(self, page, title):
        self.call("PATCH", f"/pages/{page}", {"properties": title_property(title)})

    def alive(self, page):
        try:
            return not self.call("GET", f"/pages/{page}").get("in_trash")
        except ApiError as error:
            if error.status == 404:
                return False
            raise

    def trash(self, page):
        try:
            self.call("PATCH", f"/pages/{page}", {"in_trash": True})
        except ApiError as error:
            if error.status not in (400, 404):
                raise

    def append(self, page, blocks):
        for batch in batches(blocks):
            try:
                self.call("PATCH", f"/blocks/{page}/children", {"children": batch})
            except ApiError as error:
                if error.status != 400:
                    raise
                self.call("PATCH", f"/blocks/{page}/children", {"children": without_links(batch)})


def without_links(value):
    if isinstance(value, list):
        return [without_links(item) for item in value]
    if not isinstance(value, dict):
        return value
    if value.get("type") == "bookmark":
        return block("paragraph", rich_text=plain(value["bookmark"]["url"]))
    return {key: without_links(item) for key, item in value.items() if key != "link"}


def batches(blocks):
    batch, elements, size = [], 0, 0
    for item in blocks:
        text = json.dumps(item, ensure_ascii=False)
        count, length = text.count('"type": "'), len(text.encode())
        if batch and (len(batch) == 100 or elements + count > 900 or size + length > 400_000):
            yield batch
            batch, elements, size = [], 0, 0
        batch.append(item)
        elements += count
        size += length
    if batch:
        yield batch


def title_property(title):
    return {"title": {"title": plain(title[:1000])}}


def plain(text, link=None, **style):
    text = text.replace("\0", "").encode("utf-8", "replace").decode()
    result = []
    for start in range(0, len(text), 1000):
        part = {"text": {"content": text[start:start + 1000]}}
        if link:
            part["text"]["link"] = {"url": link}
        if style:
            part["annotations"] = style
        result.append(part)
    return result


def rich(text, **style):
    result, position = [], 0
    for match in INLINE.finditer(text):
        result += plain(text[position:match.start()], **style)
        position = match.end()
        group = match.groupdict()
        if group["code"]:
            result += plain(group["code"], **{**style, "code": True})
        elif group["bold"]:
            result += rich(group["bold"], **{**style, "bold": True})
        elif group["strike"]:
            result += rich(group["strike"], **{**style, "strikethrough": True})
        elif group["italic"]:
            result += rich(group["italic"], **{**style, "italic": True})
        else:
            url = group["href"] or group["url"]
            usable = re.match(r"https?://[^\s/]", url) and len(url) <= 2000
            label = (group["label"] or url).strip("`")
            result += plain(label, link=url if usable else None, **style)
    return result + plain(text[position:], **style)


def block(kind, **content):
    return {"type": kind, kind: content}


def text_blocks(kind, parts, **extra):
    return [block(kind, rich_text=parts[i:i + 100], **extra) for i in range(0, len(parts), 100)]


def code_blocks(text, language):
    language = ALIASES.get(language.lower(), language.lower())
    return text_blocks("code", plain(text), language=language if language in LANGUAGES else "plain text")


def table_blocks(lines):
    rows = []
    for line in lines:
        line = re.sub(r"^\||(?<!\\)\|$", "", line.strip())
        rows.append([cell.strip().replace("\\|", "|") for cell in re.split(r"(?<!\\)\|", line)])
    width = min(max(map(len, rows)), 100)
    rows = [block("table_row", cells=[rich(cell)[:100] for cell in (row + [""] * width)[:width]]) for row in rows]
    header, body = rows[0], rows[1:]
    return [
        block("table", table_width=width, has_column_header=True, children=[header] + body[i:i + 99])
        for i in range(0, max(len(body), 1), 99)
    ]


def markdown(text):
    lines, blocks, stack, paragraph = text.expandtabs(4).split("\n"), [], [], []

    def add(items, indent):
        while stack and stack[-1][0] >= indent:
            stack.pop()
        del stack[2:]
        for item in items:
            while stack and len(stack[-1][1].get("children", [])) >= 100:
                stack.pop()
            (stack[-1][1].setdefault("children", []) if stack else blocks).append(item)

    def flush():
        if paragraph:
            indent = len(paragraph[0]) - len(paragraph[0].lstrip())
            add(text_blocks("paragraph", rich("\n".join(line.strip() for line in paragraph))), indent)
            paragraph.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        indent = len(line) - len(line.lstrip())
        fence, item = FENCE.match(line), LIST.match(line)
        heading = re.match(r"\s{0,3}(#{1,6})\s+(.+?)\s*#*$", line)
        i += 1
        if fence:
            flush()
            body = []
            while i < len(lines) and not re.match(rf"\s*{re.escape(fence[2])}[`~]*\s*$", lines[i]):
                body.append(re.sub(rf"^ {{0,{indent}}}", "", lines[i]))
                i += 1
            i += 1
            add(code_blocks("\n".join(body), fence[3]), indent)
        elif not line.strip():
            flush()
        elif heading:
            flush()
            stack.clear()
            blocks += text_blocks(f"heading_{min(len(heading[1]), 3)}", rich(heading[2]))
        elif re.match(r"\s*([-*_])(\s*\1){2,}\s*$", line):
            flush()
            stack.clear()
            blocks.append(block("divider"))
        elif "|" in line and i < len(lines) and "|" in lines[i] and TABLE_RULE.match(lines[i]):
            flush()
            stack.clear()
            rows = [line]
            i += 1
            while i < len(lines) and "|" in lines[i]:
                rows.append(lines[i])
                i += 1
            blocks += table_blocks(rows)
        elif line.lstrip().startswith(">"):
            flush()
            quote = [line]
            while i < len(lines) and lines[i].lstrip().startswith(">"):
                quote.append(lines[i])
                i += 1
            add(text_blocks("quote", rich("\n".join(re.sub(r"^\s*>\s?", "", q) for q in quote))), indent)
        elif item:
            flush()
            while i < len(lines) and lines[i].strip() and not (LIST.match(lines[i]) or FENCE.match(lines[i])) and lines[i].startswith(" " * (indent + 1)):
                item_text = lines[i].strip()
                line += "\n" + item_text
                i += 1
            content = re.sub(r"^\s*([-*+]|\d+[.)])\s+(\[[ xX]\]\s+)?", "", line)
            if item[3]:
                items = text_blocks("to_do", rich(content), checked="x" in item[3].lower())
            else:
                kind = "numbered_list_item" if item[2][0].isdigit() else "bulleted_list_item"
                continues = any(level == indent and "number" in previous for level, _, previous in stack)
                if kind == "numbered_list_item" and int(item[2][:-1]) > 1 and not continues:
                    kind, content = "paragraph", f"{item[2]} {content}"
                items = text_blocks(kind, rich(content))
            add(items, indent)
            if items:
                stack.append((indent, items[-1][items[-1]["type"]], items[-1]["type"]))
        else:
            paragraph.append(line)
    flush()
    return blocks


def bubble(text):
    icon = {"type": "icon", "icon": {"name": "user", "color": "gray"}}
    return [
        block("column_list", children=[
            block("column", width_ratio=0.1, children=[block("paragraph", rich_text=[])]),
            block("column", width_ratio=0.9, children=[message]),
        ])
        for message in text_blocks("callout", plain(text), color="gray_background", icon=icon)
    ]


def clean_prompt(text):
    text = re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.S).strip()
    if text.startswith(NOISE):
        return ""
    command = re.search(r"<command-name>(.*?)</command-name>", text, re.S)
    if command and text.startswith("<command-"):
        args = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
        rest = text[max(command.end(), args.end() if args else 0):]
        rest = re.sub(r"<command-message>.*?</command-message>", "", rest, flags=re.S)
        return f"{command[1].strip()} {args[1].strip() if args else ''}\n{rest.strip()}".strip()
    shell = re.match(r"<bash-input>(.*?)</bash-input>", text, re.S)
    if shell:
        return f"! {shell[1].strip()}"
    return re.sub(r"</?pasted_content[^>]*>\n?", "", text).strip()


def user_text(content):
    if isinstance(content, str):
        return clean_prompt(content)
    parts = []
    for part in content or []:
        if part.get("type") == "text":
            parts.append(clean_prompt(part["text"]))
        elif part.get("type") in ("image", "document"):
            parts.append(f"[{part['type']}]")
    return "\n".join(filter(None, parts))


def describe(tool):
    data = tool.get("input") or {}
    keys = ("description", "file_path", "command", "query", "pattern", "url", "skill", "title")
    detail = next((data[key] for key in keys if isinstance(data.get(key), str)), "")
    return f"{tool['name'].split('__')[-1]}  {' '.join(detail.split())[:200]}".strip()


def artifact_title(tool):
    data = tool.get("input") or {}
    container = data.get("container")
    create = container.get("create") if isinstance(container, dict) else None
    name = create.get("name") if isinstance(create, dict) else None
    title = data.get("title") or name
    return title if isinstance(title, str) else "Artifact"


def read_rows(path):
    with open(path, encoding="utf-8", errors="replace") as file:
        for line in file:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def read_chat(path):
    titles, first, cwd = {}, "", ""
    blocks, steps, tools, links = [], [], {}, set()

    def flush():
        if steps:
            label = f"Ran {len(steps)} step{'s' if len(steps) > 1 else ''}"
            blocks.append(block("toggle", rich_text=plain(label, color="gray"), children=code_blocks("\n".join(steps), "")))
            steps.clear()

    def say(text):
        nonlocal first
        if text:
            flush()
            first = first or text
            blocks.extend(bubble(text))

    for row in read_rows(path):
        kind = row.get("type")
        cwd = cwd or row.get("cwd") or ""
        if kind in ("custom-title", "ai-title"):
            titles[kind] = row.get("customTitle") or row.get("aiTitle")
        if any(row.get(flag) for flag in ("isMeta", "isSidechain", "isCompactSummary", "isVisibleInTranscriptOnly", "isApiErrorMessage")):
            continue
        attachment = row.get("attachment") or {}
        if kind == "attachment" and attachment.get("type") == "queued_command":
            if (attachment.get("origin") or {}).get("kind") == "human":
                say(user_text(attachment.get("prompt")))
            continue
        content = (row.get("message") or {}).get("content")
        if kind == "assistant":
            for part in [{"type": "text", "text": content}] if isinstance(content, str) else content or []:
                if part.get("type") == "text" and part["text"].strip():
                    flush()
                    blocks.extend(markdown(part["text"]))
                elif part.get("type") == "tool_use":
                    tools[part["id"]] = part
                    steps.append(describe(part))
        elif kind == "user":
            for part in content if isinstance(content, list) else []:
                tool = tools.get(part.get("tool_use_id"))
                if not tool or not ARTIFACT_TOOL.search(tool["name"]) or ARTIFACT_READ.search(tool["name"]):
                    continue
                link = ARTIFACT_URL.search(json.dumps(part.get("content")))
                if link and link[0] not in links:
                    links.add(link[0])
                    flush()
                    blocks.append(block("bookmark", url=link[0], caption=plain(artifact_title(tool))))
            result = row.get("toolUseResult")
            answers = result.get("answers") if isinstance(result, dict) else None
            if isinstance(answers, dict):
                say("\n\n".join(f"{question}\n→ {answer}" for question, answer in answers.items()))
            if (row.get("origin") or {}).get("kind", "human") == "human":
                say(user_text(content))
    flush()
    title = titles.get("custom-title") or titles.get("ai-title") or first[:80] or path.stem
    return " ".join(title.split()), cwd, blocks


def load_state():
    try:
        return json.loads(STATE.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise Fatal(f"Cannot read {STATE}: {error}. Fix or delete it to start a new backup.")


def save_state(state):
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=1))
    os.replace(temporary, STATE)


def backup_chat(notion, state, path):
    size = path.stat().st_size
    chat = state["chats"].setdefault(path.stem, {})
    if chat.get("draft"):
        notion.trash(chat["draft"])
        chat["draft"] = None
        save_state(state)
    if chat.get("page") and chat.get("size") == size:
        return "unchanged", None
    title, cwd, blocks = read_chat(path)
    if not blocks:
        return "empty", title
    directory = re.sub(rf"^{re.escape(str(Path.home()))}(?=/|$)", "~", cwd) or path.parent.name
    blocks.insert(0, block("paragraph", rich_text=plain(f"Directory: {directory}", color="gray")))
    digest = hashlib.sha256(json.dumps([title, blocks]).encode()).hexdigest()
    if chat.get("page") and chat.get("digest") == digest:
        chat["size"] = size
        save_state(state)
        return "unchanged", title

    chat["draft"] = notion.create_page(title, state["root"])
    save_state(state)
    notion.append(chat["draft"], blocks)
    previous = chat.get("page")
    chat.update(page=chat["draft"], size=size, digest=digest, draft=previous)
    save_state(state)
    if previous:
        notion.trash(previous)
        chat["draft"] = None
        save_state(state)
    return "updated" if previous else "saved", title


def run(token):
    paths = sorted((CONFIG / "projects").glob("*/*.jsonl"), key=lambda path: path.stat().st_mtime)
    if not paths:
        raise Fatal(f"No Claude Code chats found in {CONFIG / 'projects'}")
    notion, state = Notion(token), load_state()
    if not state.get("root") or not notion.alive(state["root"]):
        try:
            root = notion.create_page(ROOT_TITLE)
        except ApiError as error:
            raise Fatal(f"Could not create the '{ROOT_TITLE}' page: {error}\nUse a Notion personal access token. Internal integration tokens cannot create top-level pages.")
        state = {"root": root, "title": ROOT_TITLE, "chats": {}}
        save_state(state)
    elif not state.get("title"):
        notion.rename(state["root"], ROOT_TITLE)
        state["title"] = ROOT_TITLE
        save_state(state)

    counts = {}
    for number, path in enumerate(paths, 1):
        for attempt in range(2):
            try:
                status, title = backup_chat(notion, state, path)
                break
            except (ApiError, OSError, KeyError, TypeError, ValueError, AttributeError) as error:
                status, title = "failed", f"{path.stem}: {error}"
                if not isinstance(error, ApiError) or error.status == 400:
                    break
        counts[status] = counts.get(status, 0) + 1
        if status != "unchanged":
            print(f"[{number}/{len(paths)}] {status}: {title}", flush=True)
    print(", ".join(f"{count} {status}" for status, count in counts.items()))
    print(f"https://www.notion.so/{state['root'].replace('-', '')}")
    return 1 if counts.get("failed") else 0


def main():
    parser = argparse.ArgumentParser(prog="claude-code-backup", description="Back up Claude Code chats to Notion.")
    command = parser.add_subparsers(dest="command", required=True).add_parser("run", help="back up new and changed chats")
    command.add_argument("-p", "--token", default=os.environ.get("NOTION_TOKEN"), help="Notion personal access token (or set NOTION_TOKEN)")
    token = (parser.parse_args().token or "").strip()
    if not token:
        parser.error("pass a Notion token with -p or set NOTION_TOKEN")
    if not token.isascii() or not token.isprintable() or " " in token:
        parser.error("that does not look like a Notion token")
    try:
        return run(token)
    except (Fatal, ApiError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped. Run the same command to continue.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
