"""The examples in the author docs must parse and use real commands, so the docs
can't drift from parser.py / commands.py again."""

import ast
import re
import tomllib
from pathlib import Path

import pytest
import yaml

from chatvoice.core.commands import COMMANDS
from chatvoice.core.conversation import script_errors
from chatvoice.core.parser import parse_line

CONTENT = Path(__file__).parent.parent / "chatvoice" / "content"
DOCS = ["documentation.md", "tutorial.md"]
FENCE = re.compile(r"^```(\w+)\n(.*?)^```", re.M | re.S)


def blocks(lang):
    for doc in DOCS:
        for m in FENCE.finditer((CONTENT / doc).read_text(encoding="utf-8")):
            if m.group(1) == lang:
                yield pytest.param(m.group(2), id=f"{doc}:{m.group(2)[:30]!r}")


def check_line(line: str) -> None:
    for c in parse_line(line).commands:
        assert c.name.startswith(".") or c.name in COMMANDS, f"unknown {c.name!r}"
        if c.name == "exec" or c.name.startswith("."):
            # exec args are expressions: "{var}" is a set literal and crashes the bot
            for arg in c.args[1:] if c.name == "exec" else c.args:
                tree = ast.parse(arg, mode="eval")
                assert not any(isinstance(n, ast.Set) for n in ast.walk(tree)), line
        if c.name == "set":
            assert not set(c.args) & {"+", "-", "*", "/"}, (
                f"set doesn't do math: {line}"
            )


@pytest.mark.parametrize("src", blocks("chatvoice"))
def test_script_lines(src):
    for line in src.splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            check_line(line)


@pytest.mark.parametrize("src", blocks("yaml"))
def test_yaml_examples(src):
    data = yaml.safe_load(src)
    if isinstance(data, list):  # a fragment of script lines
        data = {"script": data}
    assert script_errors(data) == []
    if "conversations" in data:
        assert isinstance(data["conversations"], list)
    for section in ("script", "cleanup", *(data.get("strategies") or {})):
        lines = data.get(section) or (data.get("strategies") or {}).get(section) or []
        for line in lines:
            if isinstance(line, str):
                check_line(line)


@pytest.mark.parametrize("src", blocks("toml"))
def test_toml_examples(src):
    tomllib.loads(src)


@pytest.mark.parametrize("doc", DOCS)
def test_internal_links_resolve(doc):
    ids = {
        (d, i)
        for d in DOCS
        for i in re.findall(r"\{ #([\w-]+) \}", (CONTENT / d).read_text("utf-8"))
    }
    text = (CONTENT / doc).read_text("utf-8")
    for target, anchor in re.findall(r"\]\((documentation|tutorial)?#([\w-]+)\)", text):
        assert ((target or doc.removesuffix(".md")) + ".md", anchor) in ids, anchor
