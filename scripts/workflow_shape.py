"""Enough of a workflow's structure to tell a gate from a file that names one.

Standard library only, on purpose. The watchdog must answer when dependency
installation is exactly what has broken, so it cannot import PyYAML, and
`tests/test_python_runtime_policy.py` enforces that. This module is therefore
not a YAML parser; it answers a small fixed set of structural questions about
a GitHub workflow, and says so rather than pretending to more.

Why it exists at all: round six authenticated the publication-hold gate by
searching the file's text for the job name, the step name and the word
``schedule:``. The sixth independent review satisfied all three without a gate
existing. It replaced the decision command with ``echo disconnected`` -- every
label still present, nothing deciding anything -- and separately supplied a
workflow whose only occurrence of all three strings was one ``#`` comment.

A comment is not wiring, and a label is not an invocation. So the questions
here are about blocks the runner would act on: which jobs exist, what each is
named, which steps each declares, and what each step actually runs.
"""

from __future__ import annotations

__all__ = ["strip_comment", "top_level", "block", "jobs", "steps", "scalar"]


def strip_comment(line: str) -> str:
    """`line` without a trailing YAML comment.

    A ``#`` opens a comment only at the start of a line or after whitespace,
    and never inside a quoted scalar. Workflow files are full of ``${{ }}``
    expressions and shell bodies that contain ``#``, so neither a plain split
    nor a regex over the whole file is safe.
    """
    quote = None
    for index, char in enumerate(line):
        if quote:
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == "#" and (index == 0 or line[index - 1] in " \t"):
            return line[:index]
    return line


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _significant(text: str):
    """(indent, content) for each line that carries structure."""
    out = []
    for raw in text.splitlines():
        if "\t" in raw[:_indent(raw) + 1]:
            # A tab cannot indent YAML; treating it as structure would invent
            # a shape the runner would reject outright.
            continue
        stripped = strip_comment(raw)
        if not stripped.strip():
            continue
        out.append((_indent(stripped), stripped.strip()))
    return out


def _split_key(content: str):
    """(key, inline value) for a mapping line, or None."""
    if content.startswith("- "):
        return None
    quote = None
    for index, char in enumerate(content):
        if quote:
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == ":" and (index + 1 == len(content)
                              or content[index + 1] in " \t"):
            return content[:index].strip(), content[index + 1:].strip()
    return None


def scalar(value: str) -> str:
    """A scalar with surrounding quotes removed."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def top_level(text: str) -> dict:
    """Top-level keys to their inline values.

    ``on:`` is returned under that spelling. YAML 1.1 reads a bare ``on`` as
    the boolean true, which is why a real parser hands it back as ``True``;
    here the key is whatever the file wrote, which is what the runner reads.
    """
    found = {}
    for level, content in _significant(text):
        if level:
            continue
        pair = _split_key(content)
        if pair:
            found[scalar(pair[0])] = pair[1]
    return found


def block(text: str, *path) -> list:
    """The ``(indent, content)`` lines nested under `path`, or []."""
    lines = _significant(text)
    depth, start, outer = 0, 0, -1
    for name in path:
        found = None
        for index in range(start, len(lines)):
            level, content = lines[index]
            if level <= outer and index > start:
                break
            pair = _split_key(content)
            if pair and scalar(pair[0]) == name and level == (
                    depth if found is None else level):
                found = index
                break
        if found is None:
            return []
        outer = lines[found][0]
        start = found + 1
        depth = None
        for index in range(start, len(lines)):
            if lines[index][0] > outer:
                depth = lines[index][0]
                break
            return []
        if depth is None:
            return []
    out = []
    for index in range(start, len(lines)):
        level, content = lines[index]
        if level <= outer:
            break
        out.append((level, content))
    return out


def jobs(text: str) -> dict:
    """Job id -> its declared ``name``, for every job the file declares."""
    found = {}
    body = block(text, "jobs")
    if not body:
        return found
    top = min(level for level, _ in body)
    current = None
    child = None
    for level, content in body:
        pair = _split_key(content)
        if level == top and pair:
            current, child = scalar(pair[0]), None
            found[current] = None
            continue
        if current is None or not pair:
            continue
        if child is None:
            child = level
        # The job's own keys only: a `name:` deeper than that belongs to a
        # step, a service or a matrix entry, not to the job.
        if level == child and scalar(pair[0]) == "name":
            found[current] = scalar(pair[1])
    return found


def steps(text: str, job_id: str) -> list:
    """Each step of `job_id` as a dict of its scalar keys.

    Only what this module is asked about: a step's ``name`` and whether its
    ``run`` body invokes something. A ``run: |`` block is returned joined by
    newlines, with its own comment lines removed, because a command commented
    out inside a shell body has not run either.
    """
    body = block(text, "jobs", job_id, "steps")
    out: list = []
    pending_key = None
    # A step begins at the indent of the FIRST list item. A nested `- ` under
    # a step's own `with:`, `env:` or a shell body is not another step, and
    # treating it as one invented empty steps the runner never sees.
    item_indent = next((level for level, content in body
                        if content.startswith("- ")), None)
    for level, content in body:
        if content.startswith("- ") and level == item_indent:
            out.append({})
            content = content[2:].strip()
            pending_key = None
            if not content:
                continue
        if not out:
            continue
        pair = _split_key(content)
        if pair:
            key, value = scalar(pair[0]), pair[1]
            if value in ("|", ">", "|-", ">-", "|+", ">+"):
                pending_key = (key, level)
                out[-1][key] = []
            else:
                pending_key = None
                out[-1][key] = scalar(value)
        elif pending_key and level > pending_key[1]:
            out[-1][pending_key[0]].append(content)
    for step in out:
        for key, value in list(step.items()):
            if isinstance(value, list):
                step[key] = "\n".join(value)
    return out
