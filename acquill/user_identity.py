"""
Per-machine user identity for per-user data separation.

Acquill is installed per computer, not per account, so "which user"
means "which machine": a random ID saved once in a small file in the
user's home folder (~/.acquill/user_id). The same computer always gets
the same ID; different computers get different IDs, so their rows in
the shared database never mix.
"""

import uuid
from pathlib import Path


def _identity_file() -> Path:
    """Location of the saved ID. Path.home() works on Windows, Mac and Linux."""
    return Path.home() / ".acquill" / "user_id"


def get_user_id() -> str:
    """Return this machine's stable user ID, creating and saving it on first run."""
    path = _identity_file()
    try:
        saved = path.read_text(encoding="utf-8").strip()
        if saved:
            return saved
    except OSError:
        # Missing or unreadable file: mint a fresh ID below.
        pass
    new_id = str(uuid.uuid4())
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(new_id + "\n", encoding="utf-8")
    except OSError:
        # Home folder not writable: still return the new ID so this
        # session keeps working; it just won't persist.
        pass
    return new_id


def normalize_topic_name(name) -> str:
    """One shared spelling for a topic: trimmed and lowercase.

    "  Recursion " and "recursion" become the same topic "recursion",
    so one user never gets two rows for one topic.
    """
    return (name or "").strip().lower()
