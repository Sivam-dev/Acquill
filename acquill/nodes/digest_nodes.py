"""
Digest generation nodes for progress summaries
"""

import json
from datetime import datetime, timedelta
from langchain_core.messages import SystemMessage, HumanMessage

from acquill.schemas import DigestState
from acquill.prompts import DIGEST_SYSTEM_PROMPT
from acquill.models import llm
from acquill.config.auth import supabase, get_authenticated_user_id, AuthRequiredError


def _parse_bound(value, fallback_days_ago: int) -> datetime:
    """Parse an ISO date bound; naive values are local wall-clock (like remind)."""
    try:
        dt = datetime.fromisoformat(str(value))
    except (ValueError, TypeError):
        dt = datetime.now() - timedelta(days=fallback_days_ago)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return dt


def _parse_row_time(value):
    """Parse a stored timestamp; rows carry UTC offsets, bounds may not."""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return dt


def collect_digest_data_node(state: DigestState) -> DigestState:
    """Collect learning data for the specified time period.

    Plain table queries instead of the get_digest_data /
    get_recurring_struggles RPCs, whose declared return types no longer
    match (varchar vs text), so every digest failed and reported
    "No learning activity found".
    """

    try:
        try:
            digest_user_id = get_authenticated_user_id()
        except AuthRequiredError as e:
            return {**state, "error": str(e)}
        start_date = state.get("start_date", (datetime.now() - timedelta(days=7)).isoformat())
        end_date = state.get("end_date", datetime.now().isoformat())
        start = _parse_bound(start_date, 7)
        end = _parse_bound(end_date, 0)

        topics_resp = supabase.table("topics").select(
            "id, name, confidence_score"
        ).eq("user_id", digest_user_id).execute()
        names = {row["id"]: row.get("name") for row in (topics_resp.data or [])}
        confidence = {row["id"]: row.get("confidence_score", 0) for row in (topics_resp.data or [])}

        hist_resp = supabase.table("topic_history").select(
            "topic_id, event_type, created_at"
        ).eq("user_id", digest_user_id).order("created_at", desc=True).limit(1000).execute()

        in_range = []
        for row in hist_resp.data or []:
            ts = _parse_row_time(row.get("created_at"))
            if ts is not None and start <= ts <= end:
                in_range.append(row)

        touched_ids = {row["topic_id"] for row in in_range}
        topics_touched = len(touched_ids)
        confidence_changes = {
            names.get(tid, "unknown"): confidence.get(tid, 0) for tid in touched_ids
        }

        struggle_counts = {}
        for row in in_range:
            if row.get("event_type") == "struggled":
                name = names.get(row["topic_id"], "unknown")
                struggle_counts[name] = struggle_counts.get(name, 0) + 1
        recurring_struggles = [
            {"topic": name, "count": count}
            for name, count in sorted(
                struggle_counts.items(), key=lambda kv: kv[1], reverse=True
            )
            if count >= 2
        ]

        return {
            **state,
            "start_date": start_date,
            "end_date": end_date,
            "topics_touched": topics_touched,
            "confidence_changes": confidence_changes,
            "recurring_struggles": recurring_struggles
        }

    except Exception as e:
        return {
            **state,
            "error": f"Data collection failed: {str(e)}"
        }


def generate_digest_node(state: DigestState) -> DigestState:
    """Generate a human-readable progress digest using LLM"""
    
    if state.get("error"):
        return state
    
    topics_touched = state.get("topics_touched", 0)
    confidence_changes = state.get("confidence_changes", {})
    recurring_struggles = state.get("recurring_struggles", [])
    
    try:
        user_content = f"""Period: {state['start_date']} to {state['end_date']}

Topics touched: {topics_touched}
Confidence levels: {json.dumps(confidence_changes)}
Recurring struggles: {json.dumps(recurring_struggles)}"""
        
        response = llm.invoke([
            SystemMessage(content=DIGEST_SYSTEM_PROMPT),
            HumanMessage(content=user_content)
        ])
        
        return {
            **state,
            "digest": response.content
        }
        
    except Exception as e:
        return {
            **state,
            "error": f"Digest generation failed: {str(e)}"
        }
