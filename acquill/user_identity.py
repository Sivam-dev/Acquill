"""
Per-machine legacy identity + topic-name normalization.

Ownership of database rows uses ONLY the authenticated Supabase Auth UUID
(see acquill.config.auth.get_authenticated_user_id). The machine id below
is legacy: it must never be written to, or used to filter, user-owned
tables. It remains for backward compatibility only.

normalize_topic_name() is the shared spelling rule used before topic
lookup/creation so one user never gets two rows for one topic.
"""

import uuid
from pathlib import Path


def _identity_file() -> Path:
    """Location of the saved ID. Path.home() works on Windows, Mac and Linux."""
    return Path.home() / ".acquill" / "user_id"


def get_user_id() -> str:
    """Return this machine's legacy stable ID (NOT a database owner id).

    Legacy only: never use this for user-owned Supabase rows. Database
    ownership is the authenticated Supabase Auth UUID.
    """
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
