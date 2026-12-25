"""Find direct and Python heredoc writes in Bash commands for relay.claude."""

import math
import os
import re
import shlex

from .python_writes import MAX_LINES, paths_written


VALUE_LIMIT = 400
SHELL_HEREDOC = "shell heredocs"
PYTHON_SCRIPT = "inline Python scripts"
PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?")
ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z_0-9]*)=(.*)")
VARIABLE = r"\$(?:\{([A-Za-z_][A-Za-z_0-9]*)\}|([A-Za-z_][A-Za-z_0-9]*))"
REFERENCES = re.compile(VARIABLE)
QUOTED_REFERENCES = re.compile(r'(\\[$"`\\])|' + VARIABLE)
WORD_PART = r"""'[^']*'|"(?:\\.|[^"\\])*"|\\.|[^\s;&|()<>'"\\]+"""
PARTS = re.compile(WORD_PART)
TOKENS = re.compile(rf"(?P<comment>\#.*)|(?P<op><<<|<<-|<<|>>|>&|<&|<>|>\||&&|\|\||[;&|()<>])|(?:{WORD_PART})+")
SEPARATORS = {";", "&&", "||", "|", "&", "(", ")"}
REDIRECTS = {"<<", "<<-", ">", ">>", "<", "<<<", ">&", "<&", "<>", ">|"}


def expand(word, variables, assigning=None):
    # Read each reference once. Leave self-references unresolved and discard
    # overlong values instead of turning their prefixes into different paths.
    chunks = []
    length = 0
    for match in PARTS.finditer(word):
        part = match[0]
        if part.startswith("'"):
            pieces = (part[1:-1],)
        elif part.startswith("\\"):
            pieces = (part[1:],)
        else:
            quoted = part.startswith('"')
            value = part[1:-1] if quoted else part
            if "`" in value or not quoted and any(char in value for char in "*?["):
                return None
            if match.start() == 0 and not quoted and (value == "~" or value.startswith("~/")):
                value = os.path.expanduser(value)
            pieces = substitute(value, variables, assigning, quoted)
        for piece in pieces:
            length += len(piece)
            if length > VALUE_LIMIT:
                return None
            chunks.append(piece)
    return "".join(chunks)


def substitute(value, variables, assigning, quoted):
    # Yield each expanded reference separately so the cap also bounds intermediate values.
    pattern = QUOTED_REFERENCES if quoted else REFERENCES
    end = 0
    for match in pattern.finditer(value):
        if match.start() > end:
            yield value[end:match.start()]
        if quoted:
            escaped, braced, bare = match.groups()
        else:
            escaped, (braced, bare) = None, match.groups()
        name = braced or bare
        if escaped:
            yield escaped[1:]
        else:
            yield variables.get(name, match[0]) if name != assigning else match[0]
        end = match.end()
    if end < len(value):
        yield value[end:]


def shell_path(word, cwd, variables):
    value = expand(word, variables)
    if not value or "$" in value or cwd is None and not os.path.isabs(value):
        return None
    return os.path.normpath(os.path.join(cwd or "", value))


def commands(header):
    # Preserve quotes until expansion so a quoted operator stays an argument.
    words = []
    end = 0
    for token in TOKENS.finditer(header):
        if header[end:token.start()].strip() or token.group("comment"):
            break
        end = token.end()
        if token.group("op") in SEPARATORS:
            if words:
                yield words
                words = []
        else:
            words.append(token[0])
    if words:
        yield words


def redirects(words):
    # Keep input redirects in shell order so interpreter bodies are skipped too.
    args, inputs, outputs, other = [], [], [], False
    tokens = iter(words)
    for token in tokens:
        if token not in REDIRECTS:
            args.append(token)
            continue
        target = next(tokens, "")
        if token in ("<<", "<<-") and target:
            delimiter = shlex.split(target)
            if delimiter:
                inputs.append((delimiter[0], token == "<<-"))
        elif token in (">", ">>") and target:
            outputs.append(target)
        else:
            other = True
    return args, inputs, outputs, other


def destinations(args, outputs):
    # Only direct writes are counted. A cat with file operands can ignore stdin.
    if args in (["cat"], ["cat", "-"]) and outputs:
        return outputs[-1:]
    if args[:1] == ["tee"] and not outputs:
        names = args[1:]
        # Append and interrupt handling leave the number of input lines intact.
        while names and names[0] in ("-a", "--append", "-i", "--ignore-interrupts"):
            names = names[1:]
        if names[:1] == ["--"]:
            return names[1:]
        if all(not name.startswith("-") for name in names):
            return names
    return []


def python_argv(args, variables):
    # Python reads stdin when given no arguments or an explicit dash. A file
    # argument, -c, and -m give it another source of code.
    if not args:
        return None
    name = expand(args[0], variables)
    if not name or not PYTHON.fullmatch(os.path.basename(name)):
        return None
    if len(args) == 1:
        return ("",)
    if expand(args[1], variables) == "-":
        # Keep positions for arguments whose values the shell parser cannot recover.
        values = (expand(word, variables) for word in args[2:])
        return ("-", *(value if value is not None and "$" not in value else None for value in values))
    return None


def heredoc_writes(command, cwd, script_line_share=0.5):
    # Consume bodies as data. In particular, shell syntax inside a Python
    # heredoc must never be counted as another Bash command.
    if "<<" not in command:
        return
    variables = {"HOME": os.path.expanduser("~")}
    lines = iter(command.split("\n"))
    for header in lines:
        pending = []
        for words in commands(header):
            assignments = words[1:] if words[0] == "export" else words
            if assignments and all(ASSIGNMENT.fullmatch(word) for word in assignments):
                for word in assignments:
                    name, raw = ASSIGNMENT.fullmatch(word).groups()
                    value = expand(raw, variables, assigning=name)
                    if value is None:
                        variables.pop(name, None)
                    else:
                        variables[name] = value
                continue
            args, inputs, outputs, other = redirects(words)
            if args[:1] == ["cd"] and len(args) == 2 and not inputs and not outputs and not other:
                cwd = shell_path(args[1], cwd, variables)
                # An unresolved cd leaves us able to count absolute paths only.
                continue
            paths, argv = [], None
            if inputs and not other:
                paths = [path for word in destinations(args, outputs) if (path := shell_path(word, cwd, variables))]
                argv = python_argv(args, variables)
            # Only the final input redirect supplies stdin. Save the cwd at
            # this command, since another command on the header can change it.
            for index, (delimiter, strip_tabs) in enumerate(inputs):
                last = index == len(inputs) - 1
                pending.append((delimiter, strip_tabs, paths if last else [], argv if last else None, cwd))
        for delimiter, strip_tabs, paths, argv, script_cwd in pending:
            count = 0
            body = []
            for line in lines:
                line = line.lstrip("\t") if strip_tabs else line
                if line == delimiter:
                    if count:
                        yield from ((path, count, SHELL_HEREDOC) for path in paths)
                    if argv is not None and 0 < count <= MAX_LINES:
                        written = paths_written("\n".join(body) + "\n", script_cwd, argv)
                        if written:
                            # Charge a script once. Assign any remainder in discovery
                            # order, then let the shared classifier exclude paths.
                            share, rest = divmod(math.ceil(count * script_line_share), len(written))
                            for index, path in enumerate(written):
                                estimate = share + (index < rest)
                                if estimate > 0:
                                    yield path, estimate, PYTHON_SCRIPT
                    break
                if argv is not None and count < MAX_LINES:
                    body.append(line)
                count += 1
