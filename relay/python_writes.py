"""Resolve Python heredoc writes statically for the Bash parser in relay.shell."""

import ast
import os
import re
import warnings
from pathlib import PurePath


MAX_LINES = 5_000
MAX_VALUE_LENGTH = 4_096
MAX_LOOP_ITERATIONS = 1_000
MAX_FALLBACK_CANDIDATES = 20
PATH_SUFFIX = re.compile(r"\.[a-zA-Z0-9][a-zA-Z0-9_-]*\Z")


def dotted(node, name):
    # Match spelled-out Python names without importing or loading attributes.
    head, _, tail = name.rpartition(".")
    if head:
        return isinstance(node, ast.Attribute) and node.attr == tail and dotted(node.value, head)
    return isinstance(node, ast.Name) and node.id == tail


def argument(call, index, keyword):
    # Builtin open and Path.open allow either positional or keyword modes.
    if index < len(call.args):
        return call.args[index]
    return next((item.value for item in call.keywords if item.arg == keyword), None)


def destination(value, cwd):
    # Keep filename reporting to one line and never resolve against relay's cwd.
    if not isinstance(value, (str, PurePath)):
        return None
    path = str(value)
    if not path or any(char in path for char in "\x00\r\n") or not (cwd or os.path.isabs(path)):
        return None
    return os.path.normpath(os.path.join(cwd or "", path))


class Writes(ast.NodeVisitor):
    def __init__(self, cwd, argv):
        # Preserve discovery order so integer shares can be assigned consistently.
        self.cwd, self.argv = cwd, argv
        self.bindings = {}
        self.paths = {}
        self.unresolved = False
        self.iterations = MAX_LOOP_ITERATIONS

    def value(self, node):
        # Bound intermediate strings so repeated concatenation cannot grow without limit.
        value = self.expression(node)
        if isinstance(value, (str, PurePath)) and len(str(value)) > MAX_VALUE_LENGTH:
            return None
        return value

    def expression(self, node):
        # Use only literal values and the path operations recognized by this estimator.
        if isinstance(node, ast.Constant) and type(node.value) in (str, int):
            return node.value
        if isinstance(node, ast.Name):
            return self.bindings.get(node.id)
        if isinstance(node, (ast.List, ast.Tuple)):
            return tuple(self.value(item) for item in node.elts)
        if isinstance(node, ast.Subscript) and dotted(node.value, "sys.argv"):
            index = self.value(node.slice)
            if isinstance(index, int) and -len(self.argv) <= index < len(self.argv):
                return self.argv[index]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            operand = self.value(node.operand)
            if isinstance(operand, int):
                return -operand
        if isinstance(node, ast.BinOp):
            left, right = self.value(node.left), self.value(node.right)
            if isinstance(node.op, ast.Add) and isinstance(left, str) and isinstance(right, str):
                return left + right
            if (isinstance(node.op, ast.Div) and isinstance(left, (str, PurePath))
                    and isinstance(right, (str, PurePath))
                    and (isinstance(left, PurePath) or isinstance(right, PurePath))):
                return PurePath(left) / right
        if isinstance(node, ast.JoinedStr):
            # Interpolate known values with the default format and bound the result.
            pieces = []
            length = 0
            for part in node.values:
                piece = self.value(part)
                if piece is None:
                    return None
                length += len(piece)
                if length > MAX_VALUE_LENGTH:
                    return None
                pieces.append(piece)
            return "".join(pieces)
        if isinstance(node, ast.FormattedValue) and node.format_spec is None:
            value = self.value(node.value)
            if isinstance(value, (str, PurePath, int)):
                convert = {ord("r"): repr, ord("a"): ascii}.get(node.conversion, str)
                return convert(value)
        if isinstance(node, ast.Call):
            return self.path_call(node)
        return None

    def path_call(self, call):
        # Accept positional path components for the supported constructors and helpers.
        if call.keywords:
            return None
        func = call.func
        if not call.args and (dotted(func, "Path.home") or dotted(func, "pathlib.Path.home")):
            return PurePath(os.path.expanduser("~"))
        if not (dotted(func, "Path") or dotted(func, "pathlib.Path")
                or dotted(func, "os.path.join") or dotted(func, "os.path.expanduser")):
            return None
        parts = [self.value(arg) for arg in call.args]
        if (any(not isinstance(part, (str, PurePath)) for part in parts)
                or sum(len(str(part)) + 1 for part in parts) > MAX_VALUE_LENGTH):
            return None
        if dotted(func, "os.path.expanduser") and len(parts) == 1:
            return os.path.expanduser(parts[0])
        if dotted(func, "os.path.join") and parts:
            return os.path.join(*parts)
        if dotted(func, "Path") or dotted(func, "pathlib.Path"):
            return PurePath(*parts)
        return None

    def bind(self, target, value):
        # Keep simple assignments and unpacking, shadowing any older value.
        if isinstance(target, ast.Name):
            self.bindings[target.id] = value
        elif isinstance(target, (ast.Tuple, ast.List)):
            values = value if isinstance(value, tuple) and len(value) == len(target.elts) else (None,) * len(target.elts)
            for item, part in zip(target.elts, values):
                self.bind(item, part)

    def visit_Assign(self, node):
        # Look for calls on the right-hand side before replacing any bindings.
        self.generic_visit(node)
        value = self.value(node.value)
        for target in node.targets:
            self.bind(target, value)

    def visit_AnnAssign(self, node):
        # An annotation can accompany a literal binding just like an assignment.
        self.generic_visit(node)
        self.bind(node.target, self.value(node.value))

    def visit_AugAssign(self, node):
        # Invalidate a path after an update we do not model.
        self.generic_visit(node)
        self.bind(node.target, None)

    def visit_For(self, node):
        # Visit each constant iteration within a shared budget for nested loops.
        self.visit(node.iter)
        values = self.value(node.iter)
        if not isinstance(values, tuple):
            values = (None,)
        for value in values:
            exhausted = self.iterations == 0
            if not exhausted:
                self.iterations -= 1
            self.bind(node.target, None if exhausted else value)
            for item in node.body:
                self.visit(item)
            if exhausted:
                break
        for item in node.orelse:
            self.visit(item)

    def visit_If(self, node):
        # Scan both branches and carry forward only values that agree.
        self.visit(node.test)
        incoming = self.bindings.copy()
        for item in node.body:
            self.visit(item)
        then = self.bindings
        self.bindings = incoming
        for item in node.orelse:
            self.visit(item)
        self.bindings = {name: value for name, value in then.items() if self.bindings.get(name) == value}

    def visit_FunctionDef(self, node):
        # Keep local bindings separate. Unresolved parameters can still use
        # the literal path fallback when a helper opens its argument for writing.
        outer, self.bindings = self.bindings, {}
        self.generic_visit(node)
        self.bindings = outer
        self.bindings[node.name] = None

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef

    def visit_Call(self, node):
        # A named write mode is required for open. A read never triggers fallback.
        func = node.func
        target, mode = None, None
        if dotted(func, "open"):
            target = argument(node, 0, "file")
            mode = self.value(argument(node, 1, "mode"))
        elif isinstance(func, ast.Attribute):
            target = func.value
            if func.attr == "write_text":
                mode = "w"
            elif func.attr == "open":
                mode = self.value(argument(node, 0, "mode"))
        if isinstance(mode, str) and (mode.startswith(("w", "a", "x")) or "+" in mode):
            value = self.value(target)
            path = destination(value, self.cwd)
            if path:
                self.paths[path] = None
            elif not isinstance(value, int):
                # Integer arguments to open are descriptors, so they supply no filename.
                self.unresolved = True
        self.generic_visit(node)

    def add_fallback(self, tree):
        # An unresolved write can name its destination at the call site of a helper.
        # Check a bounded set of distinct literal paths for files that exist today.
        candidates = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            name = node.value
            if not (0 < len(name) < 400 and name == name.strip() and "://" not in name
                    and PATH_SUFFIX.search(os.path.basename(name))):
                continue
            path = destination(name, self.cwd)
            if not path or path in candidates or path in self.paths:
                continue
            candidates.add(path)
            if os.path.isfile(path):
                self.paths[path] = None
            if len(candidates) == MAX_FALLBACK_CANDIDATES:
                break


def paths_written(body, cwd, argv):
    # The compiler can quote the script in a warning. Keep parser output silent
    # on both older Pythons (DeprecationWarning) and newer ones (SyntaxWarning).
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(body)
        writes = Writes(cwd, argv)
        writes.visit(tree)
        if writes.unresolved:
            writes.add_fallback(tree)
    except (ValueError, SyntaxError, RecursionError):
        return ()
    return tuple(writes.paths)
