"""JSON decoding that refuses to discard a value it was given.

`json.loads` keeps the last of two entries sharing a key. That is the
documented behaviour and it is fine for configuration; it is not fine for
evidence. The sixth independent review supplied one object carrying both
`"dmi": 99` and the real score under a second `"dmi"`, and the comparison
reported agreement about the value the decoder had thrown away -- before any
validation could see that two had been offered. The same shape in a ledger
line let a record carry two `"id"` fields, and verify, due and replay all
credited the archive on the surviving one.

A duplicate key is never a recoverable reading. Both values were written, only
one can be meant, and guessing is exactly the silent repair the custody log
exists to prevent. So decoding refuses, at whatever depth it occurs, and names
the key.
"""

import json

__all__ = ["DuplicateKey", "loads", "load_bytes"]


class DuplicateKey(ValueError):
    """Two entries of one object shared a key.

    Carries the `key`, so a caller can name the field. The location comes
    from the caller, which knows it; see `loads`.
    """

    def __init__(self, key):
        self.key = key
        super().__init__(
            f"an object gives {key!r} twice. Two values were supplied for one "
            "field and only one can be meant; a decoder that keeps the last "
            "silently discards evidence that was offered to it."
        )


def loads(text):
    """Decode `text`, raising DuplicateKey if any object repeats a key.

    `object_pairs_hook` fires once per object, innermost first, so the hook
    sees each object's own pairs but not where in the document it sits. The
    key is therefore exact and the location is not, which is why callers
    supply the location: a ledger reader names the line, an expected-results
    reader names the file. Reporting a path this function cannot actually
    determine would be a guess dressed as evidence.
    """

    def hook(pairs):
        seen = {}
        for key, value in pairs:
            if key in seen:
                raise DuplicateKey(key)
            seen[key] = value
        return seen

    return json.loads(text, object_pairs_hook=hook)


def load_bytes(payload):
    """Decode UTF-8 bytes strictly, so an encoding fault is a ValueError.

    Callers read evidence files as bytes to hash them, and a bad byte must
    arrive as the same kind of failure as bad syntax rather than as a
    UnicodeDecodeError escaping from under them.
    """
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(
            f"the bytes are not valid UTF-8: {exc}. A record that cannot be "
            "decoded cannot be read, and decoding it with replacements would "
            "invent characters nobody wrote."
        ) from exc
    return loads(text)
