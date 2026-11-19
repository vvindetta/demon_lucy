from __future__ import annotations

import re
from dataclasses import dataclass

from demon_lucy.lib.command_blocks import literal_line_numbers
from demon_lucy.lib.text_file import detect_newline


@dataclass(frozen=True)
class Question:
    line: int  # Zero-based index in the original snapshot.
    text: str


def pending_questions(text: str) -> list[Question]:
    lines = text.splitlines(keepends=True)
    protected = literal_line_numbers(lines)
    questions = []
    for index, line in enumerate(lines):
        if index + 1 in protected:
            continue
        match = re.match(r"^-([ \t]+)(\S.*)$", line.rstrip("\r\n"))
        if match is None:
            continue
        question = match[2].strip()
        if re.match(r"^\[[ xX]\](?:\s|$)", question):
            continue
        # Spaced Markdown horizontal rules are not questions.
        if re.fullmatch(r"[-\s]+", question):
            continue
        questions.append(Question(index, question))
    return questions


def insert_answer(text: str, line: int, answer: str) -> str:
    lines = text.splitlines(keepends=True)
    original = lines[line]
    body = original.rstrip("\r\n")
    ending = original[len(body) :]
    newline = ending or detect_newline(text)
    lines[line] = "+" + body[1:] + newline + "  " + answer + ending
    return "".join(lines)
