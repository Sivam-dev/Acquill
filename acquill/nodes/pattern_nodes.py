"""
Pattern analysis nodes
"""

from datetime import datetime

from langchain_core.messages import SystemMessage, HumanMessage

from acquill.models.dsa_map import canonical

from acquill.schemas import PatternState
from acquill.prompts import PATTERN_ANALYSIS_SYSTEM_PROMPT
from acquill.models import llm
from acquill.config.auth import supabase, get_authenticated_user_id, AuthRequiredError


def collect_patterns_node(state: PatternState) -> PatternState:
    """Analyze mistake patterns across all topics.

    Plain table queries instead of the get_pattern_analysis RPC,
    whose declared return type no longer matches (varchar vs text).
    Groups repeated struggles per topic as patterns.
    """

    try:
        try:
            pattern_user_id = get_authenticated_user_id()
        except AuthRequiredError as e:
            return {**state, "error": str(e), "patterns": []}
        topics_resp = supabase.table("topics").select("id, name").eq("user_id", pattern_user_id).execute()
        names = {row["id"]: row.get("name") for row in (topics_resp.data or [])}

        hist_resp = supabase.table("topic_history").select(
            "topic_id, event_type, created_at"
        ).eq("user_id", pattern_user_id).eq("event_type", "struggled").order(
            "created_at", desc=False
        ).limit(1000).execute()

        by_topic = {}
        for row in hist_resp.data or []:
            try:
                ts = datetime.fromisoformat(str(row.get("created_at")).replace("Z", "+00:00"))
            except (ValueError, TypeError):
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=datetime.now().astimezone().tzinfo)
            # Merge spelling variants ("two-pointer" vs "two pointers")
            # through the DSA map, like the dependency check does.
            raw_name = names.get(row["topic_id"], "unknown")
            key = canonical(raw_name) or raw_name
            by_topic.setdefault(key, []).append(ts)

        patterns = []
        for topic, times in by_topic.items():
            if len(times) < 2:
                continue
            times.sort()
            gaps = [(b - a).total_seconds() / 86400 for a, b in zip(times, times[1:])]
            avg_gap = round(sum(gaps) / len(gaps), 1) if gaps else None
            patterns.append({
                "pattern": f"repeated struggles with {topic}",
                "affected_topics": 1,
                "occurrences": len(times),
                "avg_days_between": avg_gap,
            })
        patterns.sort(key=lambda p: p["occurrences"], reverse=True)

        return {
            **state,
            "patterns": patterns
        }

    except Exception as e:
        return {
            **state,
            "error": f"Pattern collection failed: {str(e)}",
            "patterns": []
        }


def analyze_patterns_node(state: PatternState) -> PatternState:
    """Generate insights from recurring mistake patterns using LLM"""
    
    patterns = state.get("patterns", [])
    
    if not patterns:
        return {
            **state,
            "insights": "No significant patterns detected in recent learning activity."
        }
    
    try:
        pattern_text = "\n".join([
            f"- {p['pattern']}: {p['occurrences']} times across {p['affected_topics']} topics" +
            (f", roughly every {p['avg_days_between']} days" if p['avg_days_between'] else "")
            for p in patterns
        ])
        
        response = llm.invoke([
            SystemMessage(content=PATTERN_ANALYSIS_SYSTEM_PROMPT),
            HumanMessage(content=f"Recurring patterns:\n{pattern_text}")
        ])
        
        return {
            **state,
            "insights": response.content
        }
        
    except Exception as e:
        return {
            **state,
            "error": f"Pattern analysis failed: {str(e)}",
            "insights": "Unable to generate insights at this time."
        }
