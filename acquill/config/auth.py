import os
import json
import logging
from pathlib import Path
import typer
from supabase import create_client, Client

logger = logging.getLogger(__name__)

_supabase_client = None
SUPABASE_URL = None
SUPABASE_KEY = None

def _ensure_supabase():
    """Ensure Supabase client is initialized (lazy loading)"""
    global _supabase_client, SUPABASE_URL, SUPABASE_KEY
    
    if _supabase_client is not None:
        return _supabase_client
    
    try:
        from .settings import get_config
        config = get_config()
        SUPABASE_URL = config["database"]["supabase_url"]
        SUPABASE_KEY = config["database"]["supabase_key"]
    except Exception:
        from dotenv import load_dotenv
        from .settings import SHARED_SUPABASE_URL, SHARED_SUPABASE_ANON_KEY
        load_dotenv()
        SUPABASE_URL = os.getenv("SUPABASE_URL") or SHARED_SUPABASE_URL
        SUPABASE_KEY = os.getenv("SUPABASE_KEY") or SHARED_SUPABASE_ANON_KEY
    
    _supabase_client = create_client(SUPABASE_URL, SUPABASE_KEY)
    return _supabase_client

@property
def supabase():
    return _ensure_supabase()

class _SupabaseProxy:
    def __getattr__(self, name):
        return getattr(_ensure_supabase(), name)

supabase: Client = _SupabaseProxy()

SESSION_FILE = Path(typer.get_app_dir("acquill")) / "session.json"


def save_session(session):
    """Save access + refresh tokens to the OS config folder for persistence"""
    try:
        SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(SESSION_FILE, 'w') as f:
            json.dump({
                'access_token': session.access_token,
                'refresh_token': session.refresh_token,
            }, f)
    except Exception as e:
        print(f"Warning: Could not save session: {e}")


def restore_session() -> bool:
    """Restore the saved session into the in-memory supabase client.

    Returns False if no session file exists or restoring fails
    (corrupted file, expired/invalid refresh token) - never raises.
    """
    try:
        if not SESSION_FILE.exists():
            return False
        with open(SESSION_FILE, 'r') as f:
            data = json.load(f)
        result = supabase.auth.set_session(
            data['access_token'], data['refresh_token']
        )
        if result.session:
            save_session(result.session)
            return True
        return False
    except Exception:
        return False


def clear_session():
    """Delete saved session file"""
    try:
        if SESSION_FILE.exists():
            SESSION_FILE.unlink()
    except Exception:
        pass


def signup(email: str, password: str):
    result = supabase.auth.sign_up({"email": email, "password": password})
    if result.session:
        save_session(result.session)
    return result


def signin(email: str, password: str):
    result = supabase.auth.sign_in_with_password({"email": email, "password": password})
    if result.session:
        save_session(result.session)
    return result


def signout():
    result = supabase.auth.sign_out()
    clear_session()
    return result


def get_current_user():
    user = supabase.auth.get_user()
    return user


class AuthRequiredError(RuntimeError):
    """Raised when no authenticated Supabase user is available."""


def get_authenticated_user_id() -> str:
    """Return the authenticated Supabase user id (Auth UUID, as a string).

    Single identity for all per-user data. Never trusts a client-supplied
    user_id. The id must be a valid UUID; anything else raises
    AuthRequiredError. Raises AuthRequiredError with a meaningful message
    when the session is missing, invalid, or expired (never returns None).
    """
    import uuid as _uuid

    try:
        result = supabase.auth.get_user()
    except Exception as e:
        text = str(e).lower()
        logger.warning("auth get_user failed: %s", type(e).__name__)
        if "expired" in text or "invalid" in text or "jwt" in text or "session" in text:
            raise AuthRequiredError(
                "Session expired: please run 'acquill login' again"
            )
        raise AuthRequiredError(f"Not logged in: cannot resolve user ({type(e).__name__})")

    user = getattr(result, "user", None)
    if isinstance(result, dict):
        user = result.get("user", user)
    user_id = getattr(user, "id", None)
    if isinstance(user, dict):
        user_id = user.get("id", user_id)
    if not user_id:
        raise AuthRequiredError("Not logged in: cannot save learning event")
    user_id = str(user_id)
    try:
        _uuid.UUID(user_id)
    except ValueError:
        logger.error("auth returned non-UUID user id")
        raise AuthRequiredError("Invalid user identity format")
    return user_id


def classify_db_error(err: Exception) -> str | None:
    """Map a DB driver error to its SQLSTATE code, if recognizable."""
    code = getattr(err, "code", None)
    if code in ("23505", "23503", "23502", "23514"):
        return code
    text = str(err).lower()
    if "23505" in text or "duplicate key" in text or "already exists" in text:
        return "23505"
    if "23503" in text or "foreign key" in text or "violates foreign" in text:
        return "23503"
    if "23502" in text or "null value" in text or "not-null" in text:
        return "23502"
    if "23514" in text or "check constraint" in text or "violates check" in text:
        return "23514"
    return None
