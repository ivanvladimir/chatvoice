from chatvoice.api.v1.project_files import _content_problem
from chatvoice.core.conversation import script_errors


def test_script_errors_flags_unknown_command_and_accepts_known():
    assert script_errors({"script": ["say hola", ".plugin x", "listen r"]}) == []
    errors = script_errors({"strategies": {"s": ["sya hola"]}})
    assert len(errors) == 1 and "strategies.s" in errors[0] and "sya" in errors[0]


def test_content_problem():
    assert _content_problem("notes.md", "script: [") is None
    assert _content_problem("main.yaml", "script:\n  - say hola\n") is None
    # Bad YAML reports the 1-based line.
    bad = _content_problem("main.yaml", "script:\n  - say hola\n  bad: [1, 2\n")
    assert bad and bad["line"] == 3
    # Valid YAML with a broken script line.
    assert "sya" in _content_problem("main.yml", "script:\n  - sya hola\n")["message"]
    # YAML that isn't a bot (no script) is left alone.
    assert _content_problem("resources/messages.yaml", "hola: [mundo]\n") is None
