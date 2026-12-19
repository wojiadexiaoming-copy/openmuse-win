import os
import sys
import tempfile
import pytest

from tools.shell_exec import validate_command, _run, _clean_token

def test_clean_token():
    assert _clean_token('"hello"') == "hello"
    assert _clean_token("'world'") == "world"
    assert _clean_token('"C:\\path\\file.py"') == "C:\\path\\file.py"
    assert _clean_token('plain') == "plain"

def test_validate_command_builtin_copy_move():
    assert validate_command('copy "a.txt" "b.txt"') is None
    assert validate_command('move "a.txt" "b.txt"') is None
    assert validate_command('"python" "test.py"') is None
    assert validate_command('"dir"') is None
    assert validate_command('py -c "print(1)"') is None

def test_run_python_script_with_quotes():
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
        f.write('print("SHELL_EXEC_SUCCESS")\n')
        script_path = f.name
    try:
        quoted_cmd = f'python "{script_path}"'
        res = _run({"command": quoted_cmd})
        assert "SHELL_EXEC_SUCCESS" in res
        assert "exit=0" in res
    finally:
        if os.path.exists(script_path):
            os.remove(script_path)
