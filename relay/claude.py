"""Read Claude session logs for relay.digest, relay.plans and relay.jobs, and classify writes for relay.gate."""

import json
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

from .common import instant, read_jsonl
from .shell import PYTHON_SCRIPT, SHELL_HEREDOC, heredoc_writes


USAGE_FIELDS = (
    "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens",
)
# A cloud session's logs stay on its machine. The agent runs this script there and
# ends its report with the line it prints. relay.jobs puts the text in the prompt.
USAGE_LINE = "Relay-Usage:"
USAGE_SCRIPT = f"""\
import json
from pathlib import Path

FIELDS = {USAGE_FIELDS}
seen, totals = {{}}, {{}}
for path in Path.home().glob(".claude/projects/**/*.jsonl"):
    try:
        with path.open(encoding="utf-8", errors="replace") as log:
            for line in log:
                try:
                    row = json.loads(line)
                    message = row["message"]
                    counts = [int(message["usage"].get(name) or 0) for name in FIELDS]
                    key, model = message["id"], message["model"]
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
                if row.get("type") == "assistant":
                    # One message can fill several lines. Keep its largest counts.
                    old = seen.get(key, (model, [0] * 4))[1]
                    seen[key] = model, [max(pair) for pair in zip(old, counts)]
    except OSError:
        continue
for model, counts in seen.values():
    totals[model] = [sum(pair) for pair in zip(totals.get(model, [0] * 4), counts)]
print("{USAGE_LINE}", json.dumps(totals) if totals else "unknown")
"""
WRITE_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}
TRACKED_TOOLS = WRITE_TOOLS | {"Bash"}
EDIT_TOOL = "edit tools"
WRITE_ROUTES = (EDIT_TOOL, SHELL_HEREDOC, PYTHON_SCRIPT)
VISUAL = "visual (UI and design pieces)"
TEMP_ROOTS = ("/tmp", "/private/tmp", "/var/folders", "/private/var/folders")
HANDOFF_MENTION = re.compile(r"\b(codex|relay)\b", re.IGNORECASE)
# Claude writes first messages that open this way on behalf of another session.
# Session-starting tools label the brief "Background" or "Task" (seen 2026-12-17).
SESSION_BRIEF = re.compile(r"\A\s*(?:(?:Background|Task)\s*)?\(from the session that started this one\)", re.IGNORECASE)
ANSWER_PREFIXES = ("The user answered:", "Your questions have been answered:")
SYSTEM_NOTIFICATION = re.compile(r"^\[SYSTEM NOTIFICATION[^\n]*(?:\n|$)", re.MULTILINE)
SECRET_VALUE = re.compile(
    r"\b(?:sk-[\w-]{12,}|gh[pousr]_[\w]{12,}|github_pat_[\w]{12,}|"
    r"xox[a-z]-[\w-]{12,}|AKIA[A-Z0-9]{16}|ya29\.[\w.-]{12,}|"
    r"eyJ[\w-]{8,}\.[\w-]+\.[\w-]+)\b"
)
SECRET_ASSIGNMENT = re.compile(
    r"""(?ix)
    (\b[\w-]*(?:api[_ -]?key|secret|password|passwd|token|connection[_ -]?string|cookie)["']?\s*[:=]\s*
    |\b(?:authorization["']?\s*[:=]\s*["']?)?bearer\s+)
    (?:"[^"\n]+"|'[^'\n]+'|[^\s,;]+)
    """
)
PRIVATE_KEY = re.compile(r"-----BEGIN [^-\n]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-\n]*PRIVATE KEY-----|\Z)")


def excerpt(text, limit, around=None):
    # Clean likely credential strings before applying the character budget.
    text = PRIVATE_KEY.sub("[redacted]", text)
    text = SECRET_ASSIGNMENT.sub(r"\1[redacted]", text)
    text = SECRET_VALUE.sub("[redacted]", text)
    text = text.strip()
    if around is not None:
        # Find the visible match after redaction so a cropped secret cannot leak.
        match = around.search(text)
        if not match:
            return "[redacted]"
        start = max(0, min((match.start() + match.end() - limit) // 2, len(text) - limit))
        return text[start:start + limit]
    return text[:limit]


def parts(content, kind):
    if isinstance(content, list):
        return (item for item in content if isinstance(item, dict) and item.get("type") == kind)
    return iter(())


def content_text(content):
    return content if isinstance(content, str) else "\n".join(
        item.get("text", "") for item in parts(content, "text")
    )


def harness_pattern(tags):
    if not tags:
        return None
    # Quoted attributes may contain angle brackets. Match innermost blocks
    # when a tag wraps another block with the same name.
    names = "|".join(re.escape(tag) for tag in tags)
    attributes = r"""(?:\s+(?:[^<>'"]|"[^"]*"|'[^']*')*?)?"""
    return re.compile(
        rf"<(?P<tag>{names}){attributes}(?:/>|>(?:(?!<(?P=tag)(?=[\s/>])).)*?</(?P=tag)\s*>)",
        re.DOTALL,
    )


def without_harness(text, wrappers):
    # Remove complete blocks before testing whether the user supplied any text.
    if wrappers:
        text, removed = wrappers.subn("", text)
        while removed:
            text, removed = wrappers.subn("", text)
    return SYSTEM_NOTIFICATION.sub("", text).strip()


def typed(row, content, wrappers):
    # A tool result can carry a text block alongside its machine output.
    if row.get("toolUseResult") or row.get("sourceToolAssistantUUID"):
        return ""
    if next(parts(content, "tool_result"), None) is not None:
        return ""
    return without_harness(content_text(content), wrappers)


def answer_text(result, metadata):
    # Current logs preserve free-form text and multi-select values separately
    # from the card's questions and the harness instructions.
    answers = metadata.get("answers") if isinstance(metadata, dict) else None
    if isinstance(answers, dict):
        values = []
        for value in answers.values():
            if isinstance(value, list):
                value = ", ".join(choice for choice in value if isinstance(choice, str))
            if isinstance(value, str):
                values.append(value)
        return "\n".join(values)

    # Older records may have only the displayed result. In the quoted form,
    # extract the values and leave out the questions and trailing instructions.
    text = result.partition(":")[2].strip()
    if text.startswith('"') and '"="' in text:
        pairs = text[:text.rfind('"') + 1]
        return "\n".join(re.findall(r'"="(.*?)"(?=, "|$)', pairs, flags=re.DOTALL))
    return text


def card_answers(row, content, card_ids):
    # Only successful results linked to a question card can represent answers.
    results = [
        text for block in parts(content, "tool_result")
        if block.get("tool_use_id") in card_ids and not block.get("is_error")
        if (text := content_text(block.get("content")).strip()).startswith(ANSWER_PREFIXES)
    ]
    metadata = row.get("toolUseResult") if len(results) == 1 else None
    return (answer_text(result, metadata) for result in results)


def model_weight(model, config):
    multipliers = config["model_multipliers"]
    if model == "<synthetic>":
        return 0
    return next((multipliers[name] for name in ("opus", "sonnet", "haiku") if name in model.lower()),
                multipliers["default"])


def weighted(model, counts, config):
    return sum(count * weight for count, weight in zip(counts, config["claude_token_weights"])) * model_weight(model, config)


def wrote_nothing(name, block):
    # A failed edit leaves the file alone. A failed shell command may have
    # written first, so discount it only when the gate stopped it from running.
    return block.get("is_error") and (name in WRITE_TOOLS or "relay gate: " in content_text(block.get("content")))


def written_lines(tool):
    # These are lines supplied to a tool. A replacement may include context
    # lines, and replace_all still reports the text submitted in this call.
    name, data = tool.get("name"), tool.get("input") or {}
    if name == "MultiEdit":
        texts = [edit.get("new_string", "") for edit in data.get("edits", [])]
    else:
        key = {"Edit": "new_string", "Write": "content", "NotebookEdit": "new_source"}[name]
        source = data.get(key, "")
        texts = source if isinstance(source, list) else [source]
    return sum(len(text.splitlines()) for text in texts if isinstance(text, str))


def edit_path(tool, cwd):
    data = tool.get("input") or {}
    name = data.get("file_path") or data.get("notebook_path")
    if not isinstance(name, str) or not name:
        return None
    return write_path(os.path.join(cwd or "", os.path.expanduser(name)))


def write_path(path):
    # Apply the same exclusions to edit tools and shell destinations.
    path = os.path.normpath(path)
    skips = (*TEMP_ROOTS, str(Path.home() / ".claude"))
    if "scratchpad" in Path(path).parts or any(path == skip or path.startswith(skip + "/") for skip in skips):
        return None
    return path


def visual_path_globs(config):
    return tuple(os.path.expanduser(pattern) for pattern in config["visual_path_globs"])


def repo_path(path):
    # A worktree holds the same files as its repo, so classify both alike.
    # Claude Code keeps worktrees in REPO/.claude/worktrees/NAME, and relay in
    # worktrees/REPO-DATE-TIME-TITLE.
    path = re.sub(r"/\.claude/worktrees/[^/]+(?=/)", "", path)
    return re.sub(r"(?<=/)worktrees/([^/]+?)-\d{8}-\d{4}-[^/]+(?=/)", r"\1", path)


def write_kind(path, config, visual_globs):
    # Visual paths take precedence over extension-based classification.
    # A leading **/ can cover zero directories in a relative tool path.
    path = repo_path(path)
    if any(fnmatchcase(path, pattern) or (pattern.startswith("**/") and fnmatchcase(path, pattern[3:]))
           for pattern in visual_globs):
        return VISUAL
    ext = Path(path).suffix.lower()
    if ext in config["ui_extensions"]:
        return VISUAL
    return "docs" if ext in config["docs_extensions"] else "other code"


def tool_writes(tool, cwd, config, visual_globs):
    # Both consumers get counts and categories from the same tool inputs.
    if tool.get("name") == "Bash":
        command = (tool.get("input") or {}).get("command")
        if isinstance(command, str):
            for path, count, route in heredoc_writes(command, cwd, config.get("script_line_share", 0.5)):
                if path := write_path(path):
                    yield path, count, write_kind(path, config, visual_globs), route
    elif tool.get("name") in WRITE_TOOLS:
        path = edit_path(tool, cwd)
        if path and (count := written_lines(tool)):
            yield path, count, write_kind(path, config, visual_globs), EDIT_TOOL


@dataclass
class Session:
    session_id: str
    project: str
    title: str
    steward: bool = False
    # Times stay separate so a report can select any window without reparsing logs.
    usage: list = field(default_factory=list)
    writes: list = field(default_factory=list)
    messages: list = field(default_factory=list)
    # Card answers appear in the digest without changing brief attribution.
    answers: list = field(default_factory=list)
    # Keep one bounded excerpt even when the mention predates the report window.
    first_mention: tuple = None
    # Show a brief's mention to the steward without counting it as a direct request.
    brief_mention: str = ""


def session_title(transcript, limit):
    title = transcript.with_suffix("") / "custom-title.json"
    try:
        value = json.loads(title.read_bytes()).get("customTitle")
    except (OSError, ValueError, AttributeError):
        value = None
    return excerpt(value, limit) if isinstance(value, str) else ""


def interesting(line):
    # Default logs are compact JSON. Match spaced JSON too for imported logs.
    return any(part in line for part in (
        b'"type":"assistant"', b'"type": "assistant"', b'"type":"user"', b'"type": "user"',
    ))


def scan_file(path, session, config, earliest, linked, seen_usage, seen_tools, visual_globs, wrappers, main):
    assistant = ""
    first_user = True
    project_known = False
    card_ids = set()
    # Each call's writes wait here for its result, which arrives in a later row.
    writes = {}
    for row in read_jsonl(path, interesting):
        kind, raw_time = row.get("type"), row.get("timestamp")
        message = row.get("message") or {}
        if kind not in ("assistant", "user") or not isinstance(raw_time, str) or not isinstance(message, dict):
            continue
        try:
            ts = instant(raw_time)
        except ValueError:
            continue
        content = message.get("content")
        recent = ts >= earliest or linked
        cwd = row.get("cwd") or ""
        if main and not project_known and cwd:
            session.project = excerpt(Path(cwd).name or session.project, config["assistant_excerpt_chars"])
            project_known = True
        if kind == "user":
            for block in parts(content, "tool_result"):
                name, _ = writes.get(block.get("tool_use_id"), (None, None))
                if name and wrote_nothing(name, block):
                    del writes[block["tool_use_id"]]
            # Ignore automated turns and subagent prompts even when they have
            # text; card results have their own check against the tool call.
            if not main or any(row.get(key) for key in ("isMeta", "isSidechain", "isCompactSummary")):
                continue
            text = typed(row, content, wrappers)
            limit = config["user_excerpt_chars"]
            if text:
                from_session = first_user and SESSION_BRIEF.match(text)
                if first_user:
                    session.steward = config["steward_marker"] in text
                    session.title = session.title or excerpt(text, 60)
                    first_user = False
                if recent:
                    session.messages.append((ts, assistant, excerpt(text, limit)))
                if from_session:
                    if HANDOFF_MENTION.search(text):
                        session.brief_mention = excerpt(text, 160, around=HANDOFF_MENTION)
                elif (session.first_mention is None or ts < session.first_mention[0]) and HANDOFF_MENTION.search(text):
                    session.first_mention = (ts, excerpt(text, 160, around=HANDOFF_MENTION))
                assistant = ""
            elif recent:
                answers = [excerpt(clean, limit) for value in card_answers(row, content, card_ids)
                           if (clean := without_harness(value, wrappers))]
                if answers:
                    session.answers.extend((ts, assistant, answer) for answer in answers)
                    assistant = ""
            continue

        if main and not row.get("isSidechain"):
            # Track cards before the time filter. A card can be answered in a
            # later reporting window than the one in which it was asked.
            card_ids.update(tool["id"] for tool in parts(content, "tool_use")
                            if tool.get("name") == "AskUserQuestion" and tool.get("id"))
            text = content_text(content)
            if text.strip():
                # Join text chunks for one reply, retaining only the displayed bounded prefix.
                prefix = (assistant + "\n" if assistant else "") + text
                assistant = excerpt(prefix, config["assistant_excerpt_chars"])
        if not recent:
            continue
        usage = message.get("usage")
        message_id = message.get("id")
        model = message.get("model") or "unknown"
        if usage and (not message_id or message_id not in seen_usage):
            if message_id:
                seen_usage.add(message_id)
            if model != "<synthetic>":
                counts = tuple(usage.get(key) or 0 for key in USAGE_FIELDS)
                session.usage.append((ts, model, counts, weighted(model, counts, config)))
        for tool in parts(content, "tool_use"):
            if tool.get("name") not in TRACKED_TOOLS:
                continue
            tool_id = tool.get("id")
            if tool_id and tool_id in seen_tools:
                continue
            if tool_id:
                seen_tools.add(tool_id)
            # A call without an ID can't be matched to a result, so it always counts.
            made = [(ts, *write) for write in tool_writes(tool, cwd, config, visual_globs)]
            if tool_id:
                writes[tool_id] = (tool["name"], made)
            else:
                session.writes.extend(made)
    for _, made in writes.values():
        session.writes.extend(made)


def scan_sessions(projects, config, earliest, linked_ids):
    # A copied or forked transcript can contain another session's API message.
    # Read older sessions first so that usage stays with its original session.
    def created(path):
        timestamps = path.stat()
        return getattr(timestamps, "st_birthtime", timestamps.st_mtime), path

    seen_usage = set()
    # Compile the tag filter and expand home paths once for the whole scan.
    wrappers = harness_pattern(config["harness_tags"])
    visual_globs = visual_path_globs(config)
    transcripts = sorted(projects.glob("*/*.jsonl"), key=created)
    for transcript in transcripts:
        agents = sorted(transcript.with_suffix("").glob("subagents/*.jsonl"))
        linked = transcript.stem in linked_ids
        # Use modification times to skip inactive runs. The main log supplies
        # the title and steward marker even when only its subagent was active.
        if not linked:
            agents = [path for path in agents if path.stat().st_mtime >= earliest.timestamp()]
            if not agents and transcript.stat().st_mtime < earliest.timestamp():
                continue
        limit = config["assistant_excerpt_chars"]
        session = Session(transcript.stem, excerpt(transcript.parent.name, limit), session_title(transcript, limit))
        seen_tools = set()
        scan_file(transcript, session, config, earliest, linked, seen_usage, seen_tools, visual_globs, wrappers, main=True)
        # The first real prompt may predate the digest window. If the main
        # transcript has no title or prompt, use the session ID.
        session.title = session.title or session.session_id
        for agent in agents:
            scan_file(agent, session, config, earliest, linked, seen_usage, seen_tools, visual_globs, wrappers, main=False)
        yield session


def job_transcripts(projects, config, job, since):
    # A job's agent is told to read jobs/ID/prompt.md, so the first real message
    # in its transcript names the job. The lookahead keeps ID from matching ID-2.
    name = re.compile(re.escape(job) + r"(?![\w-])")
    wrappers = harness_pattern(config["harness_tags"])
    matches = []
    for path in projects.rglob("*.jsonl"):
        try:
            if path.stat().st_mtime < since.timestamp():
                continue
        except FileNotFoundError:
            continue
        for row in read_jsonl(path, interesting):
            message = row.get("message")
            if row.get("type") != "user" or row.get("isMeta") or not isinstance(message, dict):
                continue
            text = typed(row, message.get("content"), wrappers)
            if text:
                if name.search(text):
                    matches.append(path)
                break
    return matches


def replies(paths):
    # Each content block of a reply is its own line with the same message id and
    # usage. Skip messages the harness wrote itself, such as limit notices.
    for path in paths:
        for row in read_jsonl(path, interesting):
            message = row.get("message")
            if row.get("type") == "assistant" and isinstance(message, dict) and message.get("model") != "<synthetic>":
                yield message


def token_totals(counted, config):
    # Sum pairs of a model and its counts into the shape the ledger keeps.
    totals, weight = [0] * len(USAGE_FIELDS), 0
    for model, counts in counted:
        totals = [total + count for total, count in zip(totals, counts)]
        weight += weighted(model, counts, config)
    return dict(zip(("input", "cache_write", "cache_read", "output"), totals), weighted=round(weight, 1))


def job_tokens(paths, config):
    # Sum what a job's agent used, counting each API message once. Its first line
    # can hold a placeholder for the output, so keep the largest count of each field.
    if not paths:
        return None
    counted = {}
    for message in replies(paths):
        usage = message.get("usage")
        if not usage:
            continue
        # A message without an ID stands alone.
        key = message.get("id") or len(counted)
        counts = [usage.get(field) or 0 for field in USAGE_FIELDS]
        old = counted.get(key, (None, counts))[1]
        counted[key] = message.get("model") or "unknown", [max(pair) for pair in zip(old, counts)]
    return token_totals(counted.values(), config)


def take_usage(report):
    # Split a cloud report into its text and what follows the last Relay-Usage.
    # Lines can follow it, because Claude Code may sign the commit message.
    lines = report.split("\n")
    found = [index for index, line in enumerate(lines) if line.startswith(USAGE_LINE)]
    usage = lines.pop(found[-1])[len(USAGE_LINE):].strip() if found else None
    return "\n".join(lines).rstrip("\n") + "\n", usage


def reported_tokens(usage, config):
    # The same totals as job_tokens, from the counts a cloud session printed.
    # The text comes from another machine, so anything unexpected means unknown.
    try:
        models = json.loads(usage)
        counted = [(model, counts) for model, counts in models.items() if model != "<synthetic>"]
        valid = counted and all(len(counts) == len(USAGE_FIELDS) and all(type(n) is int and 0 <= n < 10**15 for n in counts)
                                for _, counts in counted)
    except (ValueError, TypeError, AttributeError, RecursionError):
        return None
    return token_totals(counted, config) if valid else None


def last_reply(paths):
    # Claude may send the report as assistant text or as a handback tool call.
    # Walk the blocks in log order, keeping multiple text blocks in one row.
    last = ""
    for message in replies(paths):
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            last = content
        if not isinstance(content, list):
            continue
        text = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                text.append(block["text"])
            if block.get("type") == "tool_use" and block.get("name") == "SubagentHandback":
                payload = block.get("input")
                handback = payload.get("message") if isinstance(payload, dict) else None
                if isinstance(handback, str) and handback.strip():
                    last, text = handback, []
        joined = "\n".join(text)
        if joined.strip():
            last = joined
    return last


def write_counts(session, since, until, kind):
    # File totals combine every route for decision scoring and the top-file list.
    counts = Counter()
    for ts, path, count, category, _ in session.writes:
        if since <= ts < until and category == kind:
            counts[path] += count
    return counts
