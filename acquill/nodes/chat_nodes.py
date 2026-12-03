"""
Chat processing nodes for the learning graph
"""

import logging
import re
from datetime import datetime, timedelta
from langchain_core.messages import SystemMessage, HumanMessage, AIMessage

from acquill.schemas import LearningState, ExtractedEvent, DiffAnalysis
from acquill.prompts import (
    EXTRACT_SYSTEM_PROMPT_STRUCTURED,
    DIFF_ANALYSIS_PROMPT_STRUCTURED,
    REPLY_SYSTEM_PROMPT,
    QUIZ_CODING_PROMPT
)
from acquill.models import embeddings, llm
from acquill.models.dsa_map import canonical, prerequisites
from acquill.config.auth import (
    supabase,
    get_authenticated_user_id,
    AuthRequiredError,
    classify_db_error,
)
from acquill.user_identity import normalize_topic_name

logger = logging.getLogger(__name__)


def _is_unique_violation(err: Exception) -> bool:
    """True if this looks like a Postgres unique-constraint violation (23505)."""
    return classify_db_error(err) == "23505"


def _is_fk_violation(err: Exception) -> bool:
    """True for Postgres foreign-key violations (23503)."""
    return classify_db_error(err) == "23503"


def _is_not_null_violation(err: Exception) -> bool:
    """True for Postgres not-null violations (23502)."""
    return classify_db_error(err) == "23502"


def _is_check_violation(err: Exception) -> bool:
    """True for Postgres check-constraint violations (23514)."""
    return classify_db_error(err) == "23514"


def _storage_error(message: str, exc: Exception | None = None) -> str:
    """Build a meaningful storage error without leaking private content."""
    if exc is None:
        return message
    code = classify_db_error(exc)
    if code:
        return f"{message} (db {code})"
    return f"{message}: {type(exc).__name__}"


def _structured_invoke(model_cls, messages):
    """Invoke the LLM for structured output with a no-tools fallback.

    Prefers tool calling; if the model refuses the tool call (some Groq
    models 400 with "tool choice is required, but model did not call a
    tool"), retries once with plain JSON mode, which uses no tools at all.
    Always returns a validated model instance either way.
    """
    try:
        out = llm.with_structured_output(model_cls).invoke(messages)
    except Exception as first_err:
        try:
            out = llm.with_structured_output(model_cls, method="json_mode").invoke(messages)
        except Exception:
            raise first_err
    if isinstance(out, dict):
        return model_cls.model_validate(out)
    return out


def init_state_node(state: LearningState) -> LearningState:
    """Initialize state with default values"""
    return {
        **state,
        "skip_storage": False,
        "weak_prerequisites": [],
        "retrieved_docs": [],
        "error": None
    }


def extract_event_node(state: LearningState) -> LearningState:
    """Extract structured event data from user message using LLM"""
    
    if state.get("error"):
        return state
    
    user_message = state.get("user_message")
    if not user_message:
        return {
            **state,
            "error": "No user message provided"
        }
    
    try:
        response = _structured_invoke(ExtractedEvent, [
            SystemMessage(content=EXTRACT_SYSTEM_PROMPT_STRUCTURED),
            HumanMessage(content=user_message)
        ])
        
        return {
            **state,
            "topic": response.topic,
            "event_type": response.event_type,
            "detail": response.detail,
            "confidence": 1.0
        }
        
    except Exception as e:
        # Greetings / "what can you do" must never become an error —
        # the model often answers those directly instead of calling the
        # tool (Groq 400 tool_use_failed with failed_generation
        # "Hey! How can I help you today?"). Fall back to a synthetic
        # chit-chat event so the reply still comes from REPLY_SYSTEM_PROMPT
        # in Acquill's voice, never as generic ChatGPT text.
        text = (user_message or "").lower().strip()
        words = set(re.findall(r"[a-z]+", text))
        single_markers = {"hi", "hey", "hello", "yo", "acquill", "help"}
        phrase_markers = (
            "what can you do", "what can u do",
            "who are you", "what are you", "your name",
            "what do you do",
        )
        if (words & single_markers) or any(p in text for p in phrase_markers):
            return {
                **state,
                "topic": "acquill intro",
                "event_type": "asked",
                "detail": f"User chit-chat: {user_message[:200]}",
                "confidence": 1.0,
                "skip_storage": True,
            }
        return {
            **state,
            "error": f"Extraction failed: {str(e)}"
        }


def analyze_diff_node(state: LearningState) -> LearningState:
    """Analyze git diff to extract learning event"""
    
    if state.get("error"):
        return state
    
    diff = state.get("diff")
    filepath = state.get("filepath", "unknown")
    
    if not diff:
        return {
            **state,
            "error": "No diff provided"
        }
    
    try:
        user_content = f"File: {filepath}\n\nDiff:\n{diff}"
        
        response = _structured_invoke(DiffAnalysis, [
            SystemMessage(content=DIFF_ANALYSIS_PROMPT_STRUCTURED),
            HumanMessage(content=user_content)
        ])
        
        skip_storage = response.confidence < 0.7 or response.event_type == "neutral"
        
        return {
            **state,
            "topic": response.topic,
            "event_type": response.event_type if not skip_storage else "neutral",
            "detail": response.detail,
            "confidence": response.confidence,
            "skip_storage": skip_storage
        }
        
    except Exception as e:
        return {
            **state,
            "error": f"Diff analysis failed: {str(e)}",
            "skip_storage": True
        }


def _dependency_status(events):
    """Classify a prerequisite from its event history."""
    struggles = [e["created_at"] for e in events if e["event_type"] == "struggled"]
    solves = [e["created_at"] for e in events if e["event_type"] == "solved"]

    if struggles and (not solves or max(struggles) > max(solves)):
        return "unresolved"
    if solves:
        return "resolved"
    if events:
        return "seen"
    return "new"


def _has_solved(events):
    return any(e["event_type"] == "solved" for e in events)


def check_dependencies_node(state: LearningState) -> LearningState:
    """Warn about weak prerequisites when the user starts a new topic."""
    
    if state.get("error") or state.get("skip_storage"):
        return state
    
    topic = canonical(state.get("topic"))
    if not topic:
        return {**state, "weak_prerequisites": []}
    
    deps = prerequisites(topic, depth=1)
    if not deps:
        return {**state, "weak_prerequisites": []}
    
    try:
        try:
            dep_user_id = get_authenticated_user_id()
        except AuthRequiredError:
            logger.warning("dependency check skipped: not logged in")
            return {**state, "weak_prerequisites": []}

        topics = supabase.table("topics").select(
            "id, name, confidence_score, next_review_at"
        ).eq("user_id", dep_user_id).execute().data or []
        
        by_name = {}
        for row in topics:
            key = canonical(row.get("name"))
            if key and key not in by_name:
                by_name[key] = row
        
        dep_rows = {d: by_name[d] for d in deps if d in by_name}
        if not dep_rows:
            return {**state, "weak_prerequisites": []}
        
        current = by_name.get(topic)
        ids = [row["id"] for row in dep_rows.values()]
        if current:
            ids.append(current["id"])
        
        events = supabase.table("topic_history").select(
            "topic_id, event_type, created_at"
        ).eq("user_id", dep_user_id).in_("topic_id", ids).order("created_at", desc=True).limit(500).execute().data or []
        
        by_topic = {}
        for event in events:
            by_topic.setdefault(event["topic_id"], []).append(event)
        
        current_events = by_topic.get(current["id"], []) if current else []
        if current and (len(current_events) > 1 or _has_solved(current_events)):
            return {**state, "weak_prerequisites": []}
        
        weak = []
        for name, row in dep_rows.items():
            status = _dependency_status(by_topic.get(row["id"], []))
            if status in ("unresolved", "seen"):
                weak.append({
                    "name": name,
                    "status": status,
                    "confidence": row["confidence_score"],
                    "next_review_at": row.get("next_review_at")
                })
        
        return {**state, "weak_prerequisites": weak}
        
    except Exception:
        logger.warning("dependency check failed", exc_info=True)
        return {**state, "weak_prerequisites": []}


def store_event_node(state: LearningState) -> LearningState:
    """Store event in database"""
    
    if state.get("error"):
        return state
    
    if state.get("skip_storage"):
        return {
            **state,
            "topic_id": None
        }
    
    topic_name = normalize_topic_name(state.get("topic"))
    # Greetings / capability questions are answered from the system prompt
    # but never stored — avoids junk "acquill intro" rows.
    if not topic_name or topic_name in ("acquill intro", "general", "smalltalk"):
        return {**state, "topic_id": None, "skip_storage": True}
    event_type = state.get("event_type")
    detail = state.get("detail")
    if not event_type or detail is None:
        return {**state, "error": "Storage failed: missing event data (not-null)"}

    try:
        user_id = get_authenticated_user_id()
    except AuthRequiredError as e:
        logger.warning("store skipped: not logged in")
        return {**state, "error": str(e)}

    try:
        # Atomic get-or-create scoped to this user. ignore_duplicates=True
        # makes the upsert non-destructive: an existing (user_id, name) row
        # keeps its confidence/history instead of being reset to 0.0.
        # Concurrent same-user creates merge instead of raising 23505.
        up = supabase.table('topics').upsert({
            'name': topic_name,
            'user_id': user_id,
            'confidence_score': 0.0,
            'review_interval_days': 1
        }, on_conflict="user_id,name", ignore_duplicates=True).execute()
        row = (up.data or [None])[0]
        if row is None:
            # Upsert reported no row (concurrent writer won the race):
            # re-read OUR row only — never by name alone.
            again = supabase.table('topics').select(
                'id, user_id, confidence_score, review_interval_days'
            ).eq('name', topic_name).eq('user_id', user_id).execute()
            if not again.data:
                logger.error("store failed: topic missing after upsert")
                return {**state, "error": "Storage failed: topic row missing after upsert"}
            row = again.data[0]
        if row.get('user_id') != user_id:
            logger.error("store blocked: topic ownership mismatch")
            return {**state, "error": "Storage failed: cannot use another user's topic"}
        topic_id = row['id']
        current_confidence = row.get('confidence_score', 0.0)
        review_interval = row.get('review_interval_days', 1)
        # Legacy rows may predate these columns: NULL would crash the
        # confidence math below, so fall back to fresh-topic defaults.
        if current_confidence is None:
            current_confidence = 0.0
        if review_interval is None:
            review_interval = 1

        try:
            supabase.table('topic_history').insert({
                'topic_id': topic_id,
                'user_id': user_id,
                'event_type': event_type,
                'details': detail
            }).execute()
        except Exception as hist_err:
            code = classify_db_error(hist_err)
            logger.warning("history insert failed db=%s", code or type(hist_err).__name__)
            if code == "23503":
                return {**state, "error": "Storage failed: invalid topic reference (foreign-key)"}
            if code == "23502":
                return {**state, "error": "Storage failed: missing required field (not-null)"}
            if code == "23514":
                return {**state, "error": "Storage failed: invalid value (check-constraint)"}
            raise
        
        if event_type == "solved":
            new_confidence = min(100.0, current_confidence + 10.0)
            new_interval = min(30, review_interval * 2)
            next_review = (datetime.now() + timedelta(days=new_interval)).isoformat()
            
            supabase.table('topics').update({
                'confidence_score': new_confidence,
                'last_touched_at': datetime.now().isoformat(),
                'next_review_at': next_review,
                'review_interval_days': new_interval
            }).eq('id', topic_id).eq('user_id', user_id).execute()
            
        elif event_type == "struggled":
            new_confidence = max(0.0, current_confidence - 5.0)
            next_review = (datetime.now() + timedelta(days=1)).isoformat()
            
            supabase.table('topics').update({
                'confidence_score': new_confidence,
                'last_touched_at': datetime.now().isoformat(),
                'next_review_at': next_review,
                'review_interval_days': 1
            }).eq('id', topic_id).eq('user_id', user_id).execute()
            
        else:
            supabase.table('topics').update({
                'last_touched_at': datetime.now().isoformat()
            }).eq('id', topic_id).eq('user_id', user_id).execute()
        
        try:
            embedding_vector = embeddings.embed_query(detail)
        except Exception as emb_err:
            logger.warning("embedding failed: %s", type(emb_err).__name__)
            return {
                **state,
                "topic_id": str(topic_id),
                "error": f"Storage failed: embedding error ({type(emb_err).__name__})"
            }

        try:
            supabase.table('documents').insert({
                'topic_id': topic_id,
                'user_id': user_id,
                'content': detail,
                'embedding': embedding_vector
            }).execute()
        except Exception as doc_err:
            code = classify_db_error(doc_err)
            logger.warning("documents insert failed db=%s", code or type(doc_err).__name__)
            if code == "23503":
                return {**state, "topic_id": str(topic_id),
                        "error": "Storage failed: invalid topic reference (foreign-key)"}
            if code == "23502":
                return {**state, "topic_id": str(topic_id),
                        "error": "Storage failed: missing required field (not-null)"}
            if code == "23514":
                return {**state, "topic_id": str(topic_id),
                        "error": "Storage failed: invalid value (check-constraint)"}
            raise
        
        return {
            **state,
            "topic_id": str(topic_id)
        }
                
    except AuthRequiredError as e:
        logger.warning("store skipped: not logged in")
        return {**state, "error": str(e)}
    except Exception as e:
        code = classify_db_error(e)
        if code == "23505":
            logger.warning("store duplicate db=23505")
            return {**state, "error": "Storage failed: duplicate topic (concurrent write) - please retry"}
        if code == "23503":
            logger.warning("store fk db=23503")
            return {**state, "error": "Storage failed: invalid topic reference (foreign-key)"}
        if code == "23502":
            logger.warning("store not-null db=23502")
            return {**state, "error": "Storage failed: missing required field (not-null)"}
        if code == "23514":
            logger.warning("store check db=23514")
            return {**state, "error": "Storage failed: invalid value (check-constraint)"}
        text = str(e).lower()
        if "expired" in text or ("auth" in text and "session" in text):
            return {**state, "error": "Session expired: please run 'acquill login' again"}
        logger.warning("store failed: %s", type(e).__name__)
        return {**state, "error": _storage_error("Storage failed", e)}


def retrieve_similar_node(state: LearningState) -> LearningState:
    """Retrieve similar past experiences using vector search"""
    
    if state.get("error"):
        return state
    
    if state["event_type"] == "solved":
        return {
            **state,
            "retrieved_docs": []
        }

    # Chit-chat / skipped storage has nothing to retrieve — stay silent,
    # don't call the RPC with topic_id=None and don't raise.
    if state.get("skip_storage") or not state.get("topic_id"):
        return {**state, "retrieved_docs": []}
    
    topic_id = state["topic_id"]
    detail = state["detail"]

    try:
        try:
            ret_user_id = get_authenticated_user_id()
        except AuthRequiredError as e:
            return {**state, "error": str(e), "retrieved_docs": []}
        # Ownership check: never run the RPC against another user's topic.
        try:
            own = supabase.table("topics").select("id").eq("id", topic_id).eq(
                "user_id", ret_user_id).execute()
        except Exception as own_err:
            logger.warning("retrieve ownership check failed: %s", type(own_err).__name__)
            return {**state, "error": "Retrieval failed: ownership check error",
                    "retrieved_docs": []}
        if not own.data:
            logger.warning("retrieve blocked: topic ownership mismatch")
            return {**state, "error": "Retrieval failed: cannot use another user's topic",
                    "retrieved_docs": []}

        query_embedding = embeddings.embed_query(detail)

        result = supabase.rpc('match_documents', {
            'query_embedding': query_embedding,
            'match_topic_id': topic_id,
            'match_count': 3
        }).execute()
        
        retrieved_docs = [
            {"content": row['content'], "similarity": row['similarity']} 
            for row in result.data
        ]
        
        return {
            **state,
            "retrieved_docs": retrieved_docs
        }
                
    except Exception as e:
        return {
            **state,
            "error": f"Retrieval failed: {str(e)}",
            "retrieved_docs": []
        }


def _coding_question(topic_name):
    """Generate one short coding question for a weak prerequisite."""
    try:
        response = llm.invoke([
            SystemMessage(content=QUIZ_CODING_PROMPT.format(topic=topic_name)),
            HumanMessage(content=f"Give me one coding question about {topic_name}.")
        ])
        return response.content.strip()
    except Exception:
        logger.warning("warm-up question generation failed", exc_info=True)
        return None


def generate_reply_node(state: LearningState) -> LearningState:
    """Generate empathetic reply based on event type and context"""
    
    if state.get("error"):
        # Never leak raw plumbing errors (e.g. Groq 400 with
        # failed_generation "Hey! How can I help you today?") to the user.
        # Answer in Acquill's voice from the system prompt instead.
        logger.warning("chat reply fallback, error hidden from user: %s", state.get("error"))
        try:
            fallback = llm.invoke([
                SystemMessage(content=REPLY_SYSTEM_PROMPT),
                HumanMessage(content=state.get("user_message") or "Say hello as Acquill."),
            ])
            return {**state, "error": None, "reply": fallback.content.strip()}
        except Exception:
            return {
                **state,
                "error": None,
                "reply": (
                    "Hey, I'm Acquill — your DSA placement buddy. I track your "
                    "struggles, solves, touched topics and code changes to quiz, "
                    "remind, spot patterns and write digests. What are you learning, "
                    "struggling with, or recently solved?"
                ),
            }
    
    if state.get("skip_storage"):
        # Diff path (no user_message): neutral change → stay silent.
        # Chat path (has user_message, e.g. greeting): still reply in
        # Acquill's voice, just without stored context.
        if not state.get("user_message"):
            return {
                **state,
                "reply": None
            }
    
    topic = state["topic"]
    event_type = state["event_type"]
    detail = state["detail"]
    weak_prerequisites = state.get("weak_prerequisites", [])
    retrieved_docs = state.get("retrieved_docs", [])
    
    try:
        context_parts = [f"Topic: {topic}", f"Event: {event_type}", f"Detail: {detail}"]
        
        if weak_prerequisites:
            prereq_text = "\n".join([
                f"- {p['name']} ({p.get('status', 'weak')}, confidence: {p.get('confidence', 0)})"
                for p in weak_prerequisites
            ])
            context_parts.append(f"\nWeak prerequisites:\n{prereq_text}")
        
        if retrieved_docs:
            similar_text = "\n".join([
                f"- {doc['content']} (similarity: {doc['similarity']:.2f})"
                for doc in retrieved_docs
            ])
            context_parts.append(f"\nSimilar past experiences:\n{similar_text}")
        
        context = "\n\n".join(context_parts)
        
        history = state.get("messages") or []
        response = llm.invoke([
            SystemMessage(content=REPLY_SYSTEM_PROMPT),
            *history,
            HumanMessage(content=context)
        ])
        
        reply_text = response.content
        # Only force a warm-up question when the user asks for practice.
        # Otherwise the reply stays a live-partner nudge (the prompt
        # already covers offering vs forcing). This stops the bot from
        # jumping straight to Kadane-style questions on plain updates
        # like "i will be starting from array".
        user_text = (state.get("user_message") or "").lower()
        wants_practice = any(
            key in user_text
            for key in (
                "practice", "warm-up", "warmup", "quiz", "question",
                "problem", "test me", "give me", "drill",
            )
        )
        if weak_prerequisites and wants_practice and state.get("user_message"):
            warmup = weak_prerequisites[0]
            question = _coding_question(warmup["name"])
            if question:
                reply_text = (
                    f"{reply_text}\n\n"
                    f"📝 **Quick warm-up ({warmup['name']}):**\n{question}"
                )
        
        update = {
            **state,
            "reply": reply_text
        }
        if state.get("user_message"):
            update["messages"] = [
                HumanMessage(content=state["user_message"]),
                AIMessage(content=reply_text)
            ]
        return update
        
    except Exception as e:
        return {
            **state,
            "reply": "I'm here with you, but I'm having trouble forming a response right now."
        }
