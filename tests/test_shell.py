"""Verify relay.shell and its Python path resolver for writes shared by the hook and digest."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from relay.python_writes import MAX_LINES
from relay.shell import PYTHON_SCRIPT, SHELL_HEREDOC, heredoc_writes


class ShellTest(unittest.TestCase):
    def test_direct_writes_in_each_form(self):
        # Exercise both redirect orders, appends, quoting and tab-stripped endings.
        cases = (
            ("cat > file.py <<'E'", "first\nsecond\nE", "file.py", 2),
            ("cat >> file.py <<E", "\nsecond\nE", "file.py", 2),
            ('cat <<"E" > "two words.py"', "first\nE", "two words.py", 1),
            ("tee file.py <<E", "first\nE", "file.py", 1),
            ("tee -a file.py <<-'E'", "\tfirst\n\tsecond\n\tE", "file.py", 2),
            ("cat>file.py<<-'E'", "\tfirst\n\tE", "file.py", 1),
        )
        for header, body, path, count in cases:
            with self.subTest(header=header):
                self.assertEqual(list(heredoc_writes(f"{header}\n{body}", "/project")),
                                 [(f"/project/{path}", count, SHELL_HEREDOC)])

    def test_assignments_home_tilde_and_working_directory(self):
        # Paths are resolved where each command occurs, including a cd after a heredoc.
        script = """BASE=~/src; NAME='one two.py'; export REL=lib
cd "$BASE" && cat > "${REL}/$NAME" <<'FIRST'
one
FIRST
cd lib; tee -a "$NAME" extra.py <<SECOND
two
three
SECOND
"""
        base = Path.home() / "src/lib"
        self.assertEqual(list(heredoc_writes(script, "/project")), [
            (str(base / "one two.py"), 1, SHELL_HEREDOC), (str(base / "one two.py"), 2, SHELL_HEREDOC),
            (str(base / "extra.py"), 2, SHELL_HEREDOC),
        ])

    def test_unresolved_self_references_and_long_expansions_are_skipped(self):
        # Repeated self-references must neither explode nor turn into a different path.
        script = '\n'.join([
            'X=seed', *['X="$X $X"'] * 35, 'A=' + 'a' * 210, 'B="$A$A"',
            'cat > "$X" <<E', 'one', 'E', 'cat > "$B" <<E', 'one', 'E',
            'cat > "$missing.py" <<E', 'one', 'E', 'cat > ok.py <<E', 'one', 'E',
        ])
        self.assertEqual(list(heredoc_writes(script, "/project")), [("/project/ok.py", 1, SHELL_HEREDOC)])

    def test_interpreter_body_is_data(self):
        # Shell-like code inside a Python string must stay part of the body.
        script = """python3 - <<'PY'
source = '''
cat > pretend.py <<EOF
one
EOF
'''
PY
cat > real.py <<EOF
one
EOF
"""
        self.assertEqual(list(heredoc_writes(script, "/project")), [("/project/real.py", 1, SHELL_HEREDOC)])

    def test_python_path_expressions_and_write_modes(self):
        # Paths can be new. Resolution of these forms needs no file on disk.
        cases = (
            ("open('src/a.py', 'w').write('body')", "/project/src/a.py"),
            ("p = 'src/a.py'; open(file=p, mode='a')", "/project/src/a.py"),
            ("base = 'src'; open(base + '/a.py', 'x')", "/project/src/a.py"),
            ("base = 'src'; open(f'{base}/a.py', 'r+')", "/project/src/a.py"),
            ("base = Path('src'); (base / 'a.py').open(mode='wb')", "/project/src/a.py"),
            ("Path('src', 'a.py').write_text('body')", "/project/src/a.py"),
            ("os.path.join('src', 'a.py'); open(os.path.join('src', 'a.py'), 'w+')", "/project/src/a.py"),
            ("open(os.path.expanduser('~/src/a.py'), 'w')", str(Path.home() / "src/a.py")),
            ("(Path.home() / 'src' / 'a.py').write_text('body')", str(Path.home() / "src/a.py")),
            ("pathlib.Path('src/a.py').open('ab')", "/project/src/a.py"),
        )
        for body, path in cases:
            with self.subTest(path=path):
                command = f"/usr/local/bin/python3.12 <<'E'\n{body}\nE"
                self.assertEqual(list(heredoc_writes(command, "/project")), [(path, 1, PYTHON_SCRIPT)])

    def test_python_inherits_shell_arguments_and_cwd(self):
        # An assignment can expand HOME and preserve spaces in one argument.
        command = '''P="$HOME/some path"; cd src && python '-' "$P" 'one.py' <<E; cd ..
import sys
base = sys.argv[1]
open(base + '/' + sys.argv[-1], 'w').write('body')
open('two.py', 'w').write('body')
E'''
        self.assertEqual(list(heredoc_writes(command, "/project")), [
            (str(Path.home() / "some path/one.py"), 1, PYTHON_SCRIPT),
            ("/project/src/two.py", 1, PYTHON_SCRIPT),
        ])

    def test_python_loop_splits_one_configurable_estimate(self):
        # Three distinct files share ceil(7/2) lines, even with repeated writes.
        command = """python3 - <<'E'
names = ['src/a.ts', 'src/b.ts', 'src/c.ts']
for p in names:
    source = open(p).read()
    open(p, 'w').write(source)
    open(p, 'a').close()

# end
E"""
        self.assertEqual(list(heredoc_writes(command, "/project")), [
            ("/project/src/a.ts", 2, PYTHON_SCRIPT), ("/project/src/b.ts", 1, PYTHON_SCRIPT),
            ("/project/src/c.ts", 1, PYTHON_SCRIPT),
        ])
        self.assertEqual(list(heredoc_writes(command, "/project", 0.25)), [
            ("/project/src/a.ts", 1, PYTHON_SCRIPT), ("/project/src/b.ts", 1, PYTHON_SCRIPT),
        ])

    def test_python_helper_falls_back_to_existing_literal_paths(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "solve.ts"
            path.touch()
            command = """python3 - <<'E'
def sub(path, pairs):
    t = open(path).read()
    for a, b in pairs: t = t.replace(a, b)
    open(path, 'w').write(t)
sub('solve.ts', [('old', 'new')])
sub('missing.ts', [('old', 'new')])
E"""
            self.assertEqual(list(heredoc_writes(command, folder)), [(str(path), 3, PYTHON_SCRIPT)])

    def test_fallback_limits_disk_checks(self):
        # Long, repeated and non-path strings do not use the 20-check budget.
        literals = ["a" * 397 + ".py", "no extension", "dir/a.py", "./dir/a.py"]
        literals.extend(f"file-{index}.py" for index in range(30))
        command = f"python3 - <<E\nopen(unresolved, 'w')\n{literals!r}\nE"
        with patch("relay.python_writes.os.path.isfile", return_value=False) as exists:
            self.assertEqual(list(heredoc_writes(command, "/project")), [])
        checks = [call.args[0] for call in exists.call_args_list]
        self.assertEqual(checks, ["/project/dir/a.py", *(f"/project/file-{index}.py" for index in range(19))])

    def test_read_only_scripts_and_other_interpreter_uses_count_nothing(self):
        cases = (
            ("python3 -", "open('live.py').read(); Path('live.py').open('rb')"),
            ("python3 -", "def read(path):\n    open(path, 'r')\nread('live.py')"),
            ("python3 -", "open('live.py').read(); open(1, 'w')"),
            ("python3 -c 'pass'", "open('live.py', 'w')"),
            ("python3 other.py", "open('live.py', 'w')"),
            ("node -", "open('live.py', 'w')"),
        )
        with patch("relay.python_writes.os.path.isfile", return_value=True) as exists:
            for header, body in cases:
                self.assertEqual(list(heredoc_writes(f"{header} <<E\n{body}\nE", "/project")), [])
        exists.assert_not_called()

    def test_unparseable_and_overlong_python_bodies_are_skipped(self):
        write = "open('live.py', 'w')\n"
        for body in (write + "invalid(\n", write + "# rest\n" * MAX_LINES):
            command = f"python3 - <<E\n{body}E\ncat > after.py <<END\nx\nEND"
            self.assertEqual(list(heredoc_writes(command, "/project")), [("/project/after.py", 1, SHELL_HEREDOC)])
        body = write + "# rest\n" * (MAX_LINES - 1)
        self.assertEqual(list(heredoc_writes(f"python3 - <<E\n{body}E", "/project")),
                         [("/project/live.py", 2500, PYTHON_SCRIPT)])
