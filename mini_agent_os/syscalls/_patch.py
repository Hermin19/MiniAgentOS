"""Strict single-file unified diffs. The caller selects the file, never the headers."""
import re

_HEADER = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?")
_NO_NEWLINE = r"\ No newline at end of file"


class PatchError(ValueError):
    pass


def apply_diff(original: str, patch: str) -> tuple[str, int]:
    lines = original.splitlines(keepends=True)
    newline = "\r\n" if "\r\n" in original else "\n"
    diff = patch.replace("\r\n", "\n").splitlines()
    i = 0
    if diff and diff[0].startswith("diff --git "):
        i += 1
    if i < len(diff) and diff[i].startswith("index "):
        i += 1
    if i + 1 < len(diff) and diff[i].startswith("--- ") and diff[i + 1].startswith("+++ "):
        i += 2

    result = []
    cursor = hunks = 0
    while i < len(diff):
        header = _HEADER.fullmatch(diff[i])
        if not header:
            raise PatchError("INVALID_PATCH")
        old, removed, new, added = (int(n) if n is not None else 1 for n in header.groups())
        # A zero-length range denotes the position *after* the given line.
        start = old - int(removed > 0)
        if not cursor <= start <= len(lines):
            raise PatchError("PATCH_MISMATCH")
        result.extend(lines[cursor:start])
        if len(result) != new - int(added > 0):
            raise PatchError("INVALID_PATCH")
        cursor = start
        i += 1
        hunks += 1
        if not (removed or added):
            raise PatchError("INVALID_PATCH")
        while removed or added:
            if i >= len(diff) or not diff[i] or diff[i][0] not in " +-":
                raise PatchError("INVALID_PATCH")
            kind, text = diff[i][0], diff[i][1:]
            i += 1
            final = i < len(diff) and diff[i] == _NO_NEWLINE
            if final:
                i += 1
            if kind != "+":
                if not removed or cursor >= len(lines):
                    raise PatchError("INVALID_PATCH")
                line = lines[cursor]
                if line.rstrip("\r\n") != text or line.endswith("\n") == final:
                    raise PatchError("PATCH_MISMATCH")
                cursor += 1
                removed -= 1
            if kind != "-":
                if not added:
                    raise PatchError("INVALID_PATCH")
                result.append(line if kind == " " else text + ("" if final else newline))
                added -= 1
    if not hunks:
        raise PatchError("INVALID_PATCH")
    result.extend(lines[cursor:])
    if any(not line.endswith("\n") for line in result[:-1]):
        raise PatchError("INVALID_PATCH")
    return "".join(result), hunks
