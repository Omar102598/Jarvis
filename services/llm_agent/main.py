"""JARVIS LLM Agent Service.

The brain of JARVIS. Receives transcribed speech, processes it through an LLM
with tool-calling (smart home, web search, vision, etc.), and publishes the
response for TTS synthesis.

Supports hot-reload of plugins: drop a .py file into services/llm_agent/plugins/
and push its name to the Redis key jarvis:plugin:reload_queue. New tools become
active within ~3 seconds — no container rebuild needed.

Voice responses stream sentence-by-sentence to TTS so the first word plays
within seconds of the LLM starting to generate, rather than after the full
response is ready.

Model routing:
  Haiku  — simple commands, device control, quick lookups (cheap + fast)
  Sonnet — default conversational + moderate tool use
  Opus   — code, complex reasoning, long research queries (powerful)
"""

import asyncio
import functools
import json
import os
import random
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Annotated

import paho.mqtt.client as mqtt
import redis
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.graph import END, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from typing_extensions import TypedDict

from llm_factory import TIER_MODELS, build_llm
from plugin_registry import PluginRegistry
from tools.agents import get_agent_report, trigger_agent
from tools.amazon_cart import amazon_add_to_cart, amazon_search
from tools.ubereats import (
    ubereats_add_to_cart, ubereats_item_options, ubereats_menu, ubereats_remove_from_cart,
    ubereats_search, ubereats_view_cart,
)
from tools.smart_home import control_device, get_device_states, get_presence, set_scene
from tools.scenes import manage_scenes
from tools.email_drafts import get_email_drafts
from tools.focus import focus_mode
from tools.web_search import web_search
from tools.web import fetch_url
from tools.vision import get_camera_snapshot
from tools.calendar import get_calendar_events, set_reminder
from tools.weather import get_weather
from tools.notifications import send_notification
from tools.memory import forget, recall, remember, consolidate_memory
from tools.chronicle import recall_journal
from tools.finance_insights import get_spending_insights
from tools.tasks import manage_tasks
from tools.health import get_readiness
from tools.nutrition import (log_meal, edit_meal, delete_meal, get_nutrition_today,
                             get_nutrition_history)
from tools.recomp import (get_recomp_plan, update_recomp_targets, log_body_metrics,
                          get_recomp_checkin)
from tools.checkins import (schedule_recurring_checkin, list_recurring_checkins,
                            cancel_recurring_checkin)
from tools.visual_memory import log_sighting, recall_visual
from tools.capture import quick_capture
from tools.packages import get_packages
from tools.actions import get_recent_actions, undo_last_action
from tools.firecrawl import scrape_page
from tools.people import manage_people
from tools.routines import detect_routines
from tools.travel import plan_trip, get_trips, propose_booking
from tools.calls import make_call
from tools.watches import manage_watches
from tools.presence import arrive_home, leave_home, remind_when_home
from tools.approvals import manage_approvals
from tools.atlas import get_health_overview
from tools.apple_tv import apple_tv
from tools.files import list_files, read_file, write_file
from tools.shell import run_shell
from tools.comms import send_email, send_sms
from tools.dispatch import ACTIVE_ROOM, ask_subagent, spawn_task
from tools import cards as _cards
from tools.code_exec import run_python
from tools.sleep_mode import sleep_mode
from tools.spotify import spotify_control
from tools.spotify_desktop import spotify_desktop
# Read-only code inspection. Writes/builds/rebuilds are NOT core tools —
# all code modification is dispatched to the developer agent (Forge) via
# spawn_task(task, agent="developer").
from tools.self_modify import (
    jarvis_find_file, jarvis_grep_code,
    jarvis_list_files, jarvis_read_code,
)
from tools.developer import dev_list_dir, dev_read_file, dev_search_code
from tools.github_tool import github_tool
from tools.notes import manage_notes
# mac_browser_* wrappers are no longer bound — fresh-session browsing now goes
# through the Playwright MCP server (config/mcp_servers.yml). mac_chrome_* and
# mac_fresh_add stay: they drive the user's signed-in browser via mac_bridge.
from tools.mac import (
    mac_applescript,
    mac_fresh_add,
    mac_chrome_navigate, mac_chrome_read, mac_chrome_js,
    mac_clipboard, mac_notify, mac_open,
    mac_shell, mac_screenshot, mac_spotlight, mac_system_info, mac_type,
    mac_list_shortcuts, mac_run_shortcut, read_imessages,
    apple_reminder_add, apple_reminders_list,
)
from tools.plugins import (
    install_plugin, install_mcp_server, create_dashboard_widget,
    jarvis_restart_safe, list_mcp_servers, list_plugins, test_tool,
)
from tools.setup import get_setup_status, personalize_jarvis
from tools.ring import (
    check_ring_camera, list_ring_cameras, ring_live_view, ring_privacy,
    who_came_by,
)
# PetKit pet feeders + water fountains (via the PetKit HACS integration in
# Home Assistant — uses the existing HA_URL / HA_TOKEN, no extra creds in Jarvis).
from tools.petkit import (
    feed_pet, get_feeder_status, get_feeding_schedule, get_fountain_status,
    list_petkit_devices, toggle_feeding_plan,
)
from tools.profile import get_user_profile, update_user_profile
from tools.skills import load_skill
from tools.workout import (get_todays_workout, get_workout_plan, plan_workout_week,
                           skip_workout_day, set_workout_split)
from tools.grocery import (
    approve_grocery_order, get_grocery_status, get_usual_order,
    learn_fresh_cart, pin_favorite_product, remove_grocery_items, suggest_meals,
    trigger_grocery_run, add_grocery_items,
)
from tools.classpass import (
    book_class,
    get_class_suggestions,
    join_classpass_waitlist,
    manage_classpass_favorites,
    search_classpass,
    trigger_classpass_scan,
)
from mcp_loader import load_mcp_tools
import usage_meter

MQTT_HOST  = os.environ.get("MQTT_HOST", "localhost")
MQTT_PORT  = int(os.environ.get("MQTT_PORT", "1883"))
REDIS_HOST = os.environ.get("REDIS_HOST", "localhost")
USER_ID    = os.environ.get("JARVIS_USER_ID", "default")

# Rooms with a real microphone in the house, same convention as stt/tts_mac.
# A turn arriving from one of these is direct evidence that somebody is
# physically present; anything else (mobile-*, glasses-*, siri-*, satellite-*)
# could be anywhere on earth and must never count as being home.
PHYSICAL_ROOMS = {r.strip() for r in
                  os.environ.get("PHYSICAL_ROOMS",
                                 os.environ.get("ROOM_NAME", "office")).split(",")
                  if r.strip()}
# How long one physical turn vouches for presence. Long enough to cover a quiet
# evening on the couch, short enough that it cannot vouch for a whole workday.
PRESENCE_PHYSICAL_TTL_S = int(os.environ.get("PRESENCE_PHYSICAL_TTL_S", "5400"))

# System prompt: assembled from config/ files (SOUL.md, prompts/brain/core.md,
# skills/*/SKILL.md) by prompt_files -- editable without a rebuild. The static
# portion is still what gets prompt-cached.
import prompt_files

# ---------------------------------------------------------------------------
# Model routing — classify request complexity into one of three tiers
# ---------------------------------------------------------------------------

# Keywords that force escalation to Opus
_OPUS_TRIGGERS = frozenset([
    "write", "code", "script", "function", "debug", "implement", "refactor",
    "explain in detail", "explain why", "explain how", "how does", "why does",
    "compare", "difference between", "analyze", "analyse", "research",
    "plan", "design", "architect", "strategy", "outline",
    "summarize", "summarise", "essay", "report",
])

# Keywords that allow Haiku (only for short, command-style queries)
_HAIKU_TRIGGERS = frozenset([
    "turn on", "turn off", "switch on", "switch off", "toggle",
    "play", "pause", "stop music", "skip", "next track", "previous track",
    "what time", "what's the time", "what is the time",
    "set a timer", "set timer", "remind me",
    "weather", "temperature outside",
    "lights", "thermostat", "lock", "unlock",
    "volume up", "volume down", "mute",
    "open ", "close ",
    "feed the", "feed my",
])


def _classify_tier(text: str) -> str:
    """Return 'haiku', 'sonnet', or 'opus' based on query complexity."""
    lower  = text.lower().strip()
    words  = lower.split()
    n      = len(words)

    # Long queries or explicit reasoning/code keywords → Opus
    if n > 30 or any(t in lower for t in _OPUS_TRIGGERS):
        return "opus"

    # Apple TV / TV control → sonnet, never haiku: haiku hallucinated "Done,
    # sir — Netflix is open" with ZERO tool calls (verified via the tool-event
    # feed). The multi-step wake→launch→verify flow needs the bigger tier.
    if "apple tv" in lower or "appletv" in lower or re.search(r"\btv\b", lower):
        return "sonnet"

    # "All the lights"-style commands need enumeration across many entities —
    # multi-step tool use haiku fumbles (a "turn off all the lights" left the
    # bedroom lamp burning with no turn_off tool calls on record).
    if ("light" in lower or "lamp" in lower) and \
            ("all" in words or "every" in lower or "everything" in lower):
        return "sonnet"

    # Short command-style queries → Haiku
    if n <= 14 and any(lower.startswith(t) or t in lower for t in _HAIKU_TRIGGERS):
        return "haiku"

    return "sonnet"


# ---------------------------------------------------------------------------
# Thinking words — shown in dashboard while processing
# ---------------------------------------------------------------------------

_THINKING_WORDS = [
    "Analyzing", "Triangulating", "Computing", "Correlating", "Deducing",
    "Synthesizing", "Cross-referencing", "Extrapolating", "Calibrating",
    "Interfacing", "Scanning", "Sequencing", "Parsing", "Evaluating",
    "Interpolating", "Resolving", "Mapping", "Inferring", "Modelling",
    "Sifting", "Probing", "Querying", "Auditing", "Reconstructing",
    "Assessing", "Determining", "Verifying", "Indexing", "Tracing",
    "Classifying", "Profiling", "Decoding", "Translating", "Compiling",
    "Vectorizing", "Tokenizing", "Hashing", "Routing", "Optimizing",
]


def _start_thinking_rotation(stop_event: threading.Event) -> None:
    """Rotate through thinking words every ~2.5s while processing."""
    words = random.sample(_THINKING_WORDS, len(_THINKING_WORDS))
    idx = 0
    while not stop_event.is_set():
        r.set("jarvis:thinking:word", words[idx % len(words)], ex=10)
        idx += 1
        stop_event.wait(timeout=2.5)
    r.delete("jarvis:thinking:word")


# ---------------------------------------------------------------------------
# Core tools — always available
# ---------------------------------------------------------------------------

_core_tools = [
    # Smart home + manual presence (geofence fallback) + Apple TV
    control_device, get_device_states, set_scene, get_presence, manage_scenes,
    arrive_home, leave_home, remind_when_home, apple_tv,
    # Bedtime routine. Must be listed HERE, not just exported from tools/
    # __init__: _core_tools is the explicit bind list, and importing a tool
    # without adding it leaves the model unable to call it. "sleep mode" then
    # gets improvised from control_device -- on 2026-10-23 that turned every
    # lamp OFF (including the bedroom one it should have dimmed ON), played no
    # music, never touched the thermostat, and still answered "Sleep mode is
    # on, sir."
    sleep_mode,
    # PetKit pet feeders + water fountains (via Home Assistant)
    feed_pet, get_feeder_status, get_feeding_schedule, toggle_feeding_plan,
    get_fountain_status, list_petkit_devices,
    # Information
    web_search, fetch_url, scrape_page, get_camera_snapshot, get_weather, get_calendar_events,
    # Ring cameras (via ring-mqtt bridge)
    check_ring_camera, list_ring_cameras, ring_privacy,
    ring_live_view, who_came_by, get_packages,
    # Memory
    remember, recall, forget, recall_journal, consolidate_memory,
    # Files & system
    read_file, write_file, list_files, run_shell, run_python,
    # Communication
    send_notification, send_email, send_sms, set_reminder, get_email_drafts,
    # Deep-work Focus mode (holds non-urgent notifications)
    focus_mode,
    # Background agents & dispatch
    get_agent_report, trigger_agent, spawn_task, ask_subagent,
    # Approval Inbox ("what's waiting on me?" / "approve that")
    manage_approvals,
    # Integrations
    spotify_control, spotify_desktop, github_tool, manage_notes,
    # Amazon RETAIL cart staging (groceries go through the grocery agent —
    # Fresh/Whole Foods use separate carts this cannot reach)
    amazon_add_to_cart, amazon_search,
    # Relationship memory (CRM-lite) + routine detection from history
    manage_people, detect_routines,
    # Travel (Miles: plan in-chat, assisted booking via Approval Inbox) + calls
    plan_trip, get_trips, propose_booking, make_call, manage_watches,
    # Task loop (GTD: inbox / next-actions / projects) + action journal/undo
    manage_tasks, get_recent_actions, undo_last_action,
    # macOS laptop control
    mac_screenshot, mac_clipboard, mac_system_info, mac_shell, mac_applescript,
    mac_open, mac_spotlight, mac_type, mac_notify,
    # Chrome control (user's signed-in browser) + Amazon Fresh add
    mac_chrome_navigate, mac_chrome_read, mac_chrome_js, mac_fresh_add,
    # Siri ecosystem (macOS Shortcuts) + iMessage reading + Apple Reminders
    mac_list_shortcuts, mac_run_shortcut, read_imessages,
    apple_reminder_add, apple_reminders_list,
    # Code inspection, read-only (writes go through Forge via spawn_task)
    jarvis_find_file, jarvis_grep_code, jarvis_list_files, jarvis_read_code,
    dev_list_dir, dev_read_file, dev_search_code,
    # Plugin management & personalization
    install_plugin, install_mcp_server, create_dashboard_widget,
    jarvis_restart_safe, list_mcp_servers, list_plugins, test_tool,
    get_user_profile, update_user_profile,
    get_setup_status, personalize_jarvis,
    # Finance — unified spending insights (Spend Guardian + budgets)
    get_spending_insights,
    # Grocery agent control
    get_grocery_status, approve_grocery_order, trigger_grocery_run, suggest_meals,
    remove_grocery_items, add_grocery_items,
    learn_fresh_cart, get_usual_order, pin_favorite_product,
    # Uber Eats (Remy's signed-in browser; builds carts, never checks out)
    ubereats_search, ubereats_menu, ubereats_item_options, ubereats_add_to_cart,
    ubereats_view_cart, ubereats_remove_from_cart,
    # Workout coach (Apollo) + fused readiness score + Atlas health overview
    load_skill,
    get_todays_workout, get_workout_plan, plan_workout_week, skip_workout_day, set_workout_split, get_readiness,
    get_health_overview,
    # Nutrition (Sage), visual memory (glasses), hands-free capture
    log_meal, edit_meal, delete_meal, get_nutrition_today, get_nutrition_history,
    # Recomp plan (targets, body metrics, weekly check-in) + recurring check-ins
    get_recomp_plan, update_recomp_targets, log_body_metrics, get_recomp_checkin,
    schedule_recurring_checkin, list_recurring_checkins, cancel_recurring_checkin,
    log_sighting, recall_visual, quick_capture,
    trigger_classpass_scan, get_class_suggestions, book_class, manage_classpass_favorites,
    search_classpass, join_classpass_waitlist,
]

# ---------------------------------------------------------------------------
# Dynamic plugin registry
# ---------------------------------------------------------------------------

_registry  = PluginRegistry()
_graph_lock = threading.RLock()

# One compiled agent per model tier + a reference to the default for compat
_agents: dict[str, object] = {}
llm        = None
tool_node  = None
agent      = None


def _strip_thinking_blocks(msg):
    """Drop thinking/redacted_thinking blocks from an AIMessage's content.

    Sonnet-5 emits thinking blocks by default. When the graph is streamed
    (stream_mode="messages"), langchain-anthropic's chunk aggregation can mangle
    them (block present but its 'thinking' text missing) — and when the tool
    loop replays that message, the API 400s with
    "messages.N.content.0.thinking.thinking: Field required", forcing every
    sonnet reply into the slow non-streaming fallback. We never request
    extended thinking explicitly, so replaying without the blocks is valid —
    strip them before the message enters graph state. (Still on latest
    langchain-anthropic 1.4.8, which hasn't fixed the aggregation.)
    """
    content = getattr(msg, "content", None)
    if isinstance(content, list):
        cleaned = [b for b in content
                   if not (isinstance(b, dict)
                           and b.get("type") in ("thinking", "redacted_thinking"))]
        if len(cleaned) != len(content):
            msg = msg.model_copy(update={"content": cleaned})
    return msg


def _call_model(llm_ref, state):
    """Agent node: closed over the llm instance it was built with."""
    response = llm_ref.invoke(state["messages"])
    usage_meter.record_response(response)   # cost widget + daily budget alert
    return {"messages": [_strip_thinking_blocks(response)]}


# ---------------------------------------------------------------------------
# Anthropic server tools (run on Anthropic's infrastructure, not ours)
# ---------------------------------------------------------------------------
# Versions matter: web_fetch_20260209 and later add dynamic filtering, where
# Claude writes code to filter a fetched page before it enters context. That is
# the whole cost argument for preferring these over our own fetchers.
#
# max_content_tokens caps what a single fetch can drag in -- a large doc is
# ~25k tokens and a PDF can be 125k, which would dwarf a voice turn.
_SERVER_TOOLS: list[dict] = [
    {
        "type": "web_fetch_20260318",
        "name": "web_fetch",
        "max_uses": int(os.environ.get("WEB_FETCH_MAX_USES", "5")),
        "max_content_tokens": int(os.environ.get("WEB_FETCH_MAX_TOKENS", "20000")),
        "citations": {"enabled": True},
    },
    {
        "type": "web_search_20260209",
        "name": "web_search",
        "max_uses": int(os.environ.get("WEB_SEARCH_MAX_USES", "5")),
    },
]
if os.environ.get("ANTHROPIC_SERVER_TOOLS", "1").strip().lower() in ("0", "false", "no"):
    _SERVER_TOOLS = []

# ---------------------------------------------------------------------------
# Tool search — load tool definitions on demand instead of all 180 up front
# ---------------------------------------------------------------------------
# Every request carried ~180 tool definitions. That hurt twice: it is a large
# prompt prefix to cache and re-write (a 1h cache write costs 2x base, so a
# rebuilt cache has to be read more than ~1.1 times just to break even), and
# Anthropic documents tool-selection accuracy degrading past 30-50 tools. The
# Gmail-MCP incident fits that: the brain had a working email path and picked a
# broken one out of a crowded field.
#
# With tool search, only the search tool plus the hot list below enter context;
# everything else is found on demand. Deferred definitions are excluded from the
# system-prompt PREFIX, so the cached portion stays small and stable --
# discovered tools are appended inline instead of invalidating the cache.
#
# The hot list is measured, not guessed: these are the most-called tools in
# jarvis:tool_events over the last week.
#     get_device_states 28 | control_device 20 | get_weather 13 | recall 12
_TOOL_SEARCH_TOOL: dict = {
    "type": "tool_search_tool_regex_20251119",
    "name": "tool_search_tool_regex",
}
_HOT_TOOLS: set[str] = {
    n.strip() for n in os.environ.get(
        "TOOL_SEARCH_HOT",
        "get_device_states,control_device,get_weather,recall,sleep_mode,load_skill",
    ).split(",") if n.strip()
}
TOOL_SEARCH_ENABLED = os.environ.get(
    "TOOL_SEARCH", "1").strip().lower() not in ("0", "false", "no")


def _apply_defer_loading(tools: list) -> int:
    """Mark everything outside the hot list as deferred. Returns the count.

    langchain_anthropic forwards a BaseTool's ``extras`` dict for the fields in
    its _ANTHROPIC_EXTRA_FIELDS set, which includes defer_loading -- verified
    against the installed version rather than assumed. Server tools and the
    search tool itself are never deferred: the API rejects a request where
    every tool is deferred, and a deferred tool may not carry cache_control.
    """
    deferred = 0
    for t in tools:
        name = getattr(t, "name", None)
        if not name or name in _HOT_TOOLS:
            continue
        try:
            extras = dict(getattr(t, "extras", None) or {})
            extras["defer_loading"] = True
            t.extras = extras
            deferred += 1
        except Exception:
            # A tool that refuses extras simply stays eagerly loaded; that is a
            # cost regression, never a broken request.
            pass
    return deferred


def _tool_error_message(e: Exception) -> str:
    """Turn a tool's exception into a result the model can talk about.

    LangGraph's default only handles bad arguments and re-raises the rest, so
    one tool timing out (the Mac asleep, Home Assistant or the Mac browser
    unreachable) killed the whole turn with an empty "Error:" and the user got
    nothing. Now the model sees what failed and answers with what it has.
    Interrupts (approvals) never reach here: ToolNode re-raises them first.
    """
    kind = type(e).__name__
    detail = str(e).strip() or ("timed out" if "Timeout" in kind else "no details")
    print(f"[LLM] Tool error handled ({kind}): {detail[:200]}")
    return (f"This tool failed ({kind}: {detail[:300]}). Don't retry it this turn. "
            "Tell the user in one short clause what you couldn't reach, then "
            "answer the rest of the request with what you do have.")


def _rebuild_graph() -> None:
    """Recompile one LangGraph agent per model tier sharing the same tool set."""
    global _agents, llm, tool_node, agent

    mcp_tools = load_mcp_tools()
    all_tools = _core_tools + _registry.get_all_tools() + mcp_tools

    # Anthropic SERVER tools run on Anthropic's side: they are declared in the
    # request and resolved before the response comes back, so they belong in
    # bind_tools but NOT in ToolNode -- our executor never dispatches them and
    # should_continue never sees them as pending tool_calls.
    #
    # They go first because they are the better default: web_fetch costs only
    # the tokens of what it returns (no Firecrawl subscription), and its dynamic
    # filtering writes code to trim a page BEFORE it reaches context. Our own
    # fetch_url pulls the whole page and then pays an LLM call to read it.
    # firecrawl.scrape_page stays as the fallback for what web_fetch explicitly
    # cannot do -- JavaScript-rendered pages -- and fetch_url is the last resort.
    new_tool_node = ToolNode(all_tools, handle_tool_errors=_tool_error_message)

    # Our Tavily tool is also called "web_search". Two tools with one name is a
    # 400 from the API, so when the server tools are on, the server version wins
    # and ours is dropped from what the model can see. ToolNode still holds it,
    # which costs nothing and keeps the import honest.
    _server_names = {t["name"] for t in _SERVER_TOOLS}
    _kept, _dropped = [], []
    for t in all_tools:
        name = getattr(t, "name", None) or (t.get("name") if isinstance(t, dict) else None)
        (_dropped if name in _server_names else _kept).append(name or "?")
    bound_tools = _SERVER_TOOLS + [
        t for t in all_tools
        if (getattr(t, "name", None) or (t.get("name") if isinstance(t, dict) else None))
        not in _server_names
    ]
    if _dropped:
        print(f"[LLM] Server tools take precedence over: {', '.join(_dropped)}",
              flush=True)

    # Tool search goes at the FRONT and is never deferred -- the API rejects a
    # request in which every tool is deferred, and it is the entry point for
    # finding everything else.
    if TOOL_SEARCH_ENABLED:
        n_deferred = _apply_defer_loading(bound_tools)
        bound_tools = [_TOOL_SEARCH_TOOL] + bound_tools
        eager = len(bound_tools) - n_deferred
        print(f"[LLM] Tool search on — {n_deferred} deferred, {eager} loaded up "
              f"front ({', '.join(sorted(_HOT_TOOLS))} + search + server tools)",
              flush=True)

    new_agents: dict[str, object] = {}

    for tier in ("haiku", "sonnet", "opus"):
        new_llm  = build_llm(model=tier, temperature=0.3).bind_tools(bound_tools)
        new_call = functools.partial(_call_model, new_llm)

        workflow = StateGraph(AgentState)
        workflow.add_node("agent", new_call)
        workflow.add_node("tools", new_tool_node)
        workflow.set_entry_point("agent")
        workflow.add_conditional_edges("agent", should_continue, {"tools": "tools", END: END})
        workflow.add_edge("tools", "agent")
        new_agents[tier] = workflow.compile()

    with _graph_lock:
        _agents   = new_agents
        agent     = new_agents["sonnet"]   # backward-compat global
        tool_node = new_tool_node

    print(f"[LLM] Graph rebuilt — {len(all_tools)} tools "
          f"({len(_core_tools)} core + {len(_registry.get_all_tools())} plugins "
          f"+ {len(mcp_tools)} MCP), "
          f"3 model tiers: {', '.join(TIER_MODELS.values())}")


# ---------------------------------------------------------------------------
# LangGraph state
# ---------------------------------------------------------------------------

r = redis.Redis(host=REDIS_HOST, decode_responses=True)


# Action audit — what Jarvis actually DID, as opposed to what it looked at.
#
# This was an allowlist of nine hand-written tool names. That is the same
# opt-in problem the approval inbox has: a tool is audited only if someone
# remembered to add it, so every new sending/spending tool ships unaudited by
# default and nobody finds out until they go looking for a record that was
# never written. Of 132 registered tools, 9 were listed.
#
# So the default is inverted. Everything is audited unless it is recognisably a
# read, which means a new tool is covered the day it is added and the failure
# mode becomes a harmless extra row rather than a silent gap. Reads are the
# overwhelming majority of calls and are what would make the log unreadable,
# so they are filtered by name — the one thing every tool reliably has.
# Classification is by VERB TOKEN, not prefix. Prefix matching misreads the
# dev_*/jarvis_* families — dev_read_file and jarvis_grep_code are plainly
# reads but start with a namespace, so a prefix rule audits them and buries the
# real actions in noise. Splitting on "_" and looking for a verb anywhere in
# the name handles both naming styles with one rule.
_READ_VERBS = {
    "get", "list", "search", "find", "read", "check", "fetch", "lookup",
    "query", "show", "view", "describe", "summarize", "grep", "recall",
    "status", "report", "today", "history",
}
# An action verb anywhere overrides a read verb: get_and_send_report sends.
_ACTION_VERBS = {
    "send", "write", "delete", "remove", "run", "exec", "shell", "install",
    "buy", "order", "book", "approve", "add", "set", "create", "update",
    "modify", "control", "launch", "stop", "post", "publish", "pay",
    "cancel", "clear", "forget", "spawn", "click", "fill", "press",
    "navigate", "js", "arrive", "depart",
}

# Money, messages, code execution, or anything touching a logged-in session.
# Named explicitly because the consequences justify not relying on a heuristic.
_HIGH_RISK = {
    "send_email", "send_sms", "make_call", "run_shell", "run_python",
    "mac_shell", "mac_applescript", "self_modify", "approve_grocery_order",
    "amazon_add_to_cart", "book_class", "dev_shell", "dev_write_file",
    "install_mcp_server", "install_plugin",
    # Self-modification: Jarvis editing and restarting its own code is the
    # highest-consequence category here, so it is never merely "normal".
    "jarvis_write_code", "jarvis_rebuild", "jarvis_restart_safe",
}
_HIGH_RISK_PREFIXES = (
    "uber_eats", "doordash", "resy", "opentable", "browser_click",
    "browser_fill", "browser_press", "browser_js", "browser_navigate",
)


def _classify_action(tool: str) -> tuple[bool, str]:
    """(should_audit, risk) for a tool name. risk is "high", "normal" or "read".

    Unknown names are audited. An unrecognised tool is exactly the one worth a
    record, and a spurious row is cheap next to a missing one.
    """
    name = (tool or "").strip()
    lower = name.lower()
    if name in _HIGH_RISK or lower.startswith(_HIGH_RISK_PREFIXES):
        return True, "high"

    tokens = set(re.split(r"[_\-]+", lower))
    if tokens & _ACTION_VERBS:
        return True, "normal"
    if tokens & _READ_VERBS:
        return False, "read"
    return True, "normal"


def _audit_tool_call(tool: str, args_preview: str) -> None:
    """Mirror a consequential tool call onto the bus for the durable audit trail.

    Published to jarvis/audit/tool, which synapse persists under the "audit"
    domain — a replayable record of what Jarvis sent, spent, or executed.
    Best-effort: losing an audit row must never fail the action itself.
    """
    should_audit, risk = _classify_action(tool)
    if not should_audit:
        return
    try:
        import paho.mqtt.publish as _mqtt_pub
        _mqtt_pub.single("jarvis/audit/tool", json.dumps({
            "tool": tool,
            "risk": risk,
            "args_preview": args_preview[:300],
            "ts": datetime.now(timezone.utc).isoformat(),
        }), hostname=os.environ.get("MQTT_HOST", "localhost"),
            port=int(os.environ.get("MQTT_PORT", "1883")))
    except Exception:
        pass


def _push_tool_event(tool: str, args_preview: str, status: str, result_preview: str,
                     *, call_id: str = "", turn_id: str = "") -> None:
    """Record one tool-call lifecycle event and publish it live.

    ``call_id`` is the model's own tool-call id, which pairs the "calling" event
    with the "done" event that answers it. Previously each event got a fresh
    random id, so a call and its result were unrelated rows and no client could
    match them up — the id was available at emission and thrown away.

    ``turn_id`` ties the event to the request that caused it, so a surface can
    render tool calls inline under the message that triggered them instead of
    as one flat global list shared by every room and device.

    Redis keeps the history (for late joiners and reload); MQTT carries it live
    to anything watching now.
    """
    event = {
        "id": str(uuid.uuid4())[:8],
        "call_id": call_id,
        "turn_id": turn_id,
        "tool": tool,
        "args_preview": args_preview,
        "status": status,
        "result_preview": result_preview,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    try:
        r.lpush("jarvis:tool_events", json.dumps(event))
        r.ltrim("jarvis:tool_events", 0, 99)
    except Exception:
        pass
    try:
        import paho.mqtt.publish as _mqtt_pub
        _mqtt_pub.single("jarvis/tools/event", json.dumps(event),
                         hostname=os.environ.get("MQTT_HOST", "localhost"),
                         port=int(os.environ.get("MQTT_PORT", "1883")))
    except Exception:
        pass  # live view is best-effort; Redis already has the durable copy
    if status == "calling":
        _audit_tool_call(tool, args_preview)


class AgentState(TypedDict):
    messages: Annotated[list, add_messages]


def should_continue(state: AgentState):
    last = state["messages"][-1]
    if hasattr(last, "tool_calls") and last.tool_calls:
        return "tools"
    return END


# Initial build
_registry.register_on_change(_rebuild_graph)
_registry.load_all()
_rebuild_graph()


# ---------------------------------------------------------------------------
# Plugin hot-reload watcher
# ---------------------------------------------------------------------------

def _plugin_reload_watcher() -> None:
    watcher_r = redis.Redis(host=REDIS_HOST, decode_responses=True, socket_timeout=10)
    while True:
        try:
            item = watcher_r.blpop("jarvis:plugin:reload_queue", timeout=5)
            if item:
                plugin_name = item[1]
                print(f"[LLM] Hot-reload requested for plugin '{plugin_name}'")
                _registry.reload(plugin_name if plugin_name != "__all__" else None)
        except Exception as e:
            print(f"[LLM] Plugin watcher error: {e}")
            time.sleep(2)


threading.Thread(target=_plugin_reload_watcher, daemon=True).start()


# ---------------------------------------------------------------------------
# Memory-reflection drain — Chronicle's nightly pass queues durable facts on
# memory:reflect:queue (agent_runner has no Chroma/embedding deps); this
# thread stores them into long-term memory with a near-duplicate check, so
# episodic days compound into semantic memory every agent benefits from.
# ---------------------------------------------------------------------------

def _reflection_drain() -> None:
    from tools.memory import store_fact, consolidate_memory
    drain_r = redis.Redis(host=REDIS_HOST, decode_responses=True, socket_timeout=15)
    while True:
        try:
            item = drain_r.blpop("memory:reflect:queue", timeout=10)
            if not item:
                continue
            body = json.loads(item[1])
            fact = str(body.get("fact", "")).strip()
            if not fact:
                continue
            stored = store_fact(fact, source=body.get("source", "reflection"),
                                dedupe=True)
            print(f"[Memory] reflection fact "
                  f"{'stored' if stored else 'skipped (near-dup)'}: {fact[:80]}")
            # Weekly hygiene: after reflection writes, merge exact duplicates
            # across the whole store (the near-dup check above only guards
            # reflection's own inserts, not user-added facts).
            if stored and drain_r.set("jarvis:memory:consolidated", "1",
                                      nx=True, ex=7 * 24 * 3600):
                print(f"[Memory] weekly consolidation: {consolidate_memory.func()}")
        except Exception as e:
            print(f"[LLM] Reflection drain error: {e}")
            time.sleep(5)


threading.Thread(target=_reflection_drain, daemon=True).start()


# ---------------------------------------------------------------------------
# Sentence streaming helpers
# ---------------------------------------------------------------------------

_SENT_END = re.compile(r'(?<=[.!?…])\s+')

# Camera/video-frame markers embedded by the mobile_gateway (/ask/image, /ask/video)
_IMG_MARKER = re.compile(r"\[GLASSES_CAMERA_IMAGE:\s*(data:image/[^\]]+)\]")
# Images arrive by REFERENCE now: the gateway parks the data URI in Redis and
# sends only this key, because multi-MB payloads on the MQTT bus were rejected
# by the broker as oversize packets. The inline form above is still accepted so
# an older gateway keeps working.
_IMG_REF_MARKER = re.compile(r"\[GLASSES_CAMERA_IMAGE_REF:\s*([^\]]+)\]")


def _resolve_image_refs(text: str) -> str:
    """Swap image-reference markers back into inline data URIs.

    A reference that has expired or vanished is dropped rather than left as a
    stray marker — the model would otherwise be told an image is present and
    then be unable to see it, and would confabulate about it.
    """
    if "[GLASSES_CAMERA_IMAGE_REF:" not in text:
        return text

    def _swap(match: "re.Match") -> str:
        key = match.group(1).strip()
        try:
            data_uri = r.get(key)
        except Exception as exc:
            print(f"[LLM] image ref lookup failed for {key}: {exc}")
            return ""
        if not data_uri:
            print(f"[LLM] image ref {key} missing or expired")
            return ""
        return f"[GLASSES_CAMERA_IMAGE: {data_uri}]"

    return _IMG_REF_MARKER.sub(_swap, text)


def _split_sentences(buf: str) -> tuple[list[str], str]:
    parts = _SENT_END.split(buf)
    if len(parts) == 1:
        return [], buf
    return [p.strip() for p in parts[:-1] if p.strip()], parts[-1]


# ---------------------------------------------------------------------------
# Request processing
# ---------------------------------------------------------------------------

def _build_system_prompt(room: str) -> list[dict]:
    """Return a list of Anthropic content blocks for the system message.

    Block 0 — the large static base prompt — is marked for prompt caching.
    Block 1 — the small dynamic suffix (time, room, verbosity) — is not cached
              because it changes every request.
    """
    profile_raw = r.get("user:profile") or "{}"
    try:
        profile = json.loads(profile_raw)
    except Exception:
        profile = {}
    prefs          = profile.get("preferences", {})
    active_plugins = ", ".join(profile.get("enabled_plugins", [])) or "none"
    verbosity      = prefs.get("response_verbosity", "balanced")
    personas       = r.get("agents:personas") or ""

    is_voice = not room.startswith(("mobile-", "glasses-", "app-"))
    # Per-surface style lives in config/prompts/surfaces/*.md. The glasses HUD
    # format used to sit in the cached base prompt for every turn; only glasses
    # and mobile turns need it.
    surface = ("app" if room.startswith("app-")
               else "car" if room.startswith("car-")
               else "glasses" if room.startswith(("glasses-", "mobile-"))
               else "voice" if is_voice else "")
    note = prompt_files.surface_note(surface) if surface else ""
    voice_note = f"\n{note}" if note else ""

    persona_note = (
        f"\nYour reasoning-agent team (refer to them by name when handing off a task, "
        f"e.g. 'I'll pass that to Brad'): {personas}"
        if personas else ""
    )

    dynamic = (
        f"Current time: {_user_local_now()} (user's local time; "
        f"{datetime.now(timezone.utc).strftime('%H:%M UTC')})\n"
        f"User location: {room}\n"
        f"Active plugins: {active_plugins}\n"
        f"Response style: {verbosity}"
        f"{persona_note}"
        f"{voice_note}"
    )

    return [
        # Static portion — eligible for Anthropic prompt caching (>= 1024 tokens
        # for Sonnet/Opus). Explicitly a ONE HOUR ttl, not the 5-minute default.
        #
        # Measured: 37% of the brain's daily input tokens were cache WRITES
        # (209,793 of 573,725 on 2026-09-12, near-identical the day before), and
        # writes bill at a premium while reads bill at 10%. The prefix carries
        # ~260 tool schemas, so each rewrite is expensive, and a 5-minute window
        # means any gap longer than a coffee break starts the next turn with a
        # full miss. Usage here is sporadic rather than continuous — roughly 20
        # rewrites a day — which is close to the worst case that default serves.
        #
        # A 1h write costs more per write (2x base input vs 1.25x), so this is a
        # bet on far fewer of them, not a free upgrade. Watch brain:cache_write
        # against brain:cache_read after this lands: if writes do not fall by
        # more than the multiplier rises, revert it.
        {"type": "text", "text": prompt_files.base_prompt(),
         "cache_control": {"type": "ephemeral", "ttl": "1h"}},
        # Dynamic portion — changes every request, not cached
        {"type": "text", "text": dynamic},
    ]


def _annotate(content, ts_iso: str, tools: list | None):
    """Prefix a user message with when it was sent and what the reply did.

    History reached the model as bare text, so it could not tell an old answer
    from a new one. Asked "what time is it?" at 9:10 PM with "It's 7:43" two
    turns up, it apologised for having been wrong -- the 7:43 answer was right
    at 7:43. And with the tool calls gone from history, "The bedroom lamp is
    on" looked unbacked, so it "re-sent" the command. The note rides on the
    USER message (not the reply) so the model never learns to write it itself.
    """
    from zoneinfo import ZoneInfo
    stamp = ""
    try:
        when = datetime.fromisoformat(ts_iso).astimezone(
            ZoneInfo(os.environ.get("USER_TZ", "America/Chicago")))
        stamp = when.strftime("%a %b %-d, %-I:%M %p")
    except Exception:
        pass
    if not stamp:
        return content
    note = f"[Sent {stamp}"
    if tools:
        note += ". Your reply ran: " + "; ".join(str(t) for t in tools[:8])
    elif tools is not None:
        note += ". Your reply ran no tools"
    note += "]\n"
    if isinstance(content, str):
        return note + content
    if isinstance(content, list):
        out = [dict(b) if isinstance(b, dict) else b for b in content]
        for b in out:
            if isinstance(b, dict) and b.get("type") == "text":
                b["text"] = note + b.get("text", "")
                return out
        return [{"type": "text", "text": note.strip()}] + out
    return content


def _user_local_now() -> str:
    """The user's wall-clock time. Giving the model only UTC made it do the
    conversion itself -- and a brief once announced 3 AM in the afternoon."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(os.environ.get("USER_TZ", "America/Chicago"))
                            ).strftime("%A %Y-%m-%d %I:%M %p %Z")
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


async def _process_async(text: str, room: str, tier: str = "sonnet", on_sentence=None,
                         fresh: bool = False) -> str:
    """Stream response sentence-by-sentence via on_sentence callback.

    Selects the agent compiled for the given model tier.
    Always returns the full accumulated response for history storage.

    ``fresh`` (proactive dispatches like the morning brief) skips LOADING prior
    history -- the brief was reading yesterday's test briefs and opening with
    "not the 3 AM I told you earlier". The turn is still STORED, so a follow-up
    ("tell me more about the commute") has the brief as context.
    """
    ACTIVE_ROOM["room"] = room
    # Stamped on every tool event this turn emits so a surface can group them
    # under the message that caused them.
    #
    # The room IS the turn id: the gateway already mints a unique
    # "{source}-{request_id}" per request and passes it here, and it knows that
    # value before the request starts. Reusing it means the caller can match
    # events to its own request deterministically instead of inferring from
    # timing. Minting a fresh id here would have been a second, private
    # identifier nobody else could see.
    #
    # But only gateway rooms are per-request. Voice/satellite/proactive turns
    # arrive with a FIXED room ("office"), so every one of them shared the
    # turn id "office" and the dashboard drew every recent office tool call
    # under each office reply -- a thermostat request showed the morning
    # brief's lights/weather/camera calls. Those get a fresh id.
    if room and re.fullmatch(r"[a-z]+-[0-9a-f]{12}", room):
        turn_id = room
    else:
        turn_id = f"{room or 'turn'}-{uuid.uuid4().hex[:12]}"

    with _graph_lock:
        current_agent = _agents.get(tier, _agents.get("sonnet"))

    system_blocks = _build_system_prompt(room)
    system        = SystemMessage(content=system_blocks)

    history_key = f"conversation:{USER_ID}"
    history_raw = [] if fresh else r.lrange(history_key, -20, -1)
    history = []
    parsed = [json.loads(h) for h in history_raw]
    # Replies saved before "tools" was recorded: recover what they ran from the
    # tool-event log (last 100 events, keyed by turn). Without this the model
    # read a missing note as "ran nothing" and disowned real actions.
    _backfill: dict[str, list[str]] = {}
    if any(m.get("role") == "assistant" and "tools" not in m for m in parsed):
        try:
            for raw_ev in reversed(r.lrange("jarvis:tool_events", 0, 99)):
                ev = json.loads(raw_ev)
                if ev.get("status") == "done" and ev.get("turn_id"):
                    _backfill.setdefault(ev["turn_id"], []).append(
                        f"{ev.get('tool')} → {' '.join(str(ev.get('result_preview') or '').split())[:100]}")
        except Exception:
            pass
    for i, msg in enumerate(parsed):
        content = msg["content"]
        if isinstance(content, list):
            has_tool_use = any(
                isinstance(item, dict) and item.get("type") in ("tool_use", "tool_result")
                for item in content
            )
            if has_tool_use:
                continue
            content = [
                item for item in content
                if not (isinstance(item, dict) and item.get("type") in
                        ("image", "thinking", "redacted_thinking"))
            ]
            if not content:
                continue
        elif isinstance(content, str) and "[GLASSES_CAMERA_IMAGE:" in content:
            content = re.sub(r"\[GLASSES_CAMERA_IMAGE:[^\]]*\]\n?", "", content).strip()
            if not content:
                continue
        if msg["role"] == "user":
            reply = parsed[i + 1] if i + 1 < len(parsed) else {}
            if reply.get("role") != "assistant" or reply.get("turn_id") != msg.get("turn_id"):
                reply = {}
            tools = reply.get("tools")
            if tools is None and reply:
                tools = _backfill.get(reply.get("turn_id", ""))   # None = unknown
            history.append(HumanMessage(content=_annotate(content, msg.get("ts", ""), tools)))
        elif msg["role"] == "assistant":
            history.append(AIMessage(content=content))

    # Convert camera-image markers into REAL multimodal content blocks. The
    # gateway embeds photos/video-frames as [GLASSES_CAMERA_IMAGE: data:...]
    # text markers; without this conversion Claude receives megabytes of
    # base64 AS TEXT and cannot see the image at all.
    text = _resolve_image_refs(text)
    _img_uris = _IMG_MARKER.findall(text)
    if _img_uris:
        _cleaned = _IMG_MARKER.sub("", text).strip() or "What am I looking at?"
        user_content: list | str = (
            [{"type": "text", "text": _cleaned}]
            + [{"type": "image_url", "image_url": {"url": u}} for u in _img_uris[:8]]
        )
    else:
        user_content = text
    user_content = _annotate(user_content, datetime.now(timezone.utc).isoformat(), None)
    messages = [system] + history + [HumanMessage(content=user_content)]

    full_response = ""
    sentence_buf  = ""
    _emitted_tc_ids: set = set()
    turn_tools: list[str] = []   # stored with the reply; see _annotate_history
    turn_cards: list[dict] = []
    _tool_ran_since_text = False

    try:
        async for chunk, metadata in current_agent.astream(
            {"messages": messages}, stream_mode="messages"
        ):
            node = metadata.get("langgraph_node")

            # Capture tool results from the tools node
            if node == "tools":
                if hasattr(chunk, "name") and chunk.name:
                    _tool_ran_since_text = True
                    turn_cards.extend(_cards.take(str(chunk.content or "")))
                    result = _cards.strip(str(chunk.content))[:200] if chunk.content else ""
                    turn_tools.append(f"{chunk.name} → {' '.join(result.split())[:100]}")
                    # ToolMessage.tool_call_id is the other half of the pair
                    _push_tool_event(chunk.name, "", "done", result,
                                     call_id=getattr(chunk, "tool_call_id", "") or "",
                                     turn_id=turn_id)
                continue

            if node != "agent":
                continue

            # Capture new tool calls announced in agent AIMessage chunks
            if hasattr(chunk, "tool_calls") and chunk.tool_calls:
                for tc in chunk.tool_calls:
                    tc_id = tc.get("id") or ""
                    if tc_id and tc_id not in _emitted_tc_ids:
                        _emitted_tc_ids.add(tc_id)
                        args = tc.get("args", {})
                        args_preview = json.dumps(args, ensure_ascii=False)[:120] if args else ""
                        _push_tool_event(tc.get("name", "unknown"), args_preview,
                                         "calling", "", call_id=tc_id, turn_id=turn_id)

            if not hasattr(chunk, "content") or not chunk.content:
                continue

            # content can be a plain str (streaming text delta) or a list of
            # Anthropic content blocks ({"type":"text","text":"..."}) which is
            # what the API returns after a tool-use turn completes.
            # NOTE: must not reuse the `text` parameter here — it's the user's
            # message and is stored to conversation history after the loop.
            raw_content = chunk.content
            if isinstance(raw_content, str):
                chunk_text = raw_content
            elif isinstance(raw_content, list):
                chunk_text = "".join(
                    item.get("text", "") if isinstance(item, dict) else ""
                    for item in raw_content
                    if isinstance(item, dict) and item.get("type") == "text"
                )
            else:
                chunk_text = str(raw_content)

            if not chunk_text:
                continue

            # Text before and after a tool call arrives as separate runs with
            # nothing between them ("checking again.Breakfast is logged").
            if _tool_ran_since_text and full_response and not full_response[-1].isspace():
                chunk_text = "\n\n" + chunk_text.lstrip()
            _tool_ran_since_text = False

            sentence_buf  += chunk_text
            full_response += chunk_text

            sentences, sentence_buf = _split_sentences(sentence_buf)
            for s in sentences:
                if on_sentence:
                    on_sentence(s)

        remainder = sentence_buf.strip()
        if remainder:
            if on_sentence:
                on_sentence(remainder)

    except Exception as exc:
        print(f"[LLM] Streaming error ({exc}), falling back to ainvoke")
        result = await current_agent.ainvoke({"messages": messages})
        turn_cards = []
        for _m in result["messages"][len(messages):]:
            if getattr(_m, "type", "") == "tool":
                turn_cards.extend(_cards.take(str(_m.content or "")))
        raw    = result["messages"][-1].content
        if isinstance(raw, list):
            full_response = " ".join(
                item.get("text", "") if isinstance(item, dict) else str(item)
                for item in raw
                if isinstance(item, dict) and item.get("type") == "text"
            ).strip() or "(no text response)"
        else:
            full_response = str(raw)
        if on_sentence:
            on_sentence(full_response)

    if not full_response:
        full_response = "(no text response)"

    if isinstance(full_response, list):
        full_response = " ".join(
            item.get("text", "") if isinstance(item, dict) else str(item)
            for item in full_response
            if isinstance(item, dict) and item.get("type") == "text"
        ).strip() or "(no text response)"

    stored_text = re.sub(r"\[GLASSES_CAMERA_IMAGE(?:_REF)?:[^\]]*\]", "[camera image]", text)
    # turn_id travels with the stored turn so any surface reading history can
    # join it to that turn's tool events and show the work inline, instead of
    # keeping a separate, unrelatable list of tool calls.
    _now_iso = datetime.now(timezone.utc).isoformat()
    r.rpush(history_key, json.dumps({"role": "user", "content": stored_text,
                                     "turn_id": turn_id, "ts": _now_iso}))
    full_response = _cards.strip(full_response) if isinstance(full_response, str) else full_response
    # ts lets the app interleave turns with proactive pushes by time; without
    # it every refresh put ALL pushes after ALL history, burying the newest turn.
    assistant_entry = {"role": "assistant", "content": full_response, "turn_id": turn_id,
                       "ts": _now_iso}
    # Always present on new replies, so "ran nothing" is stated, not inferred.
    assistant_entry["tools"] = turn_tools[:12]
    if turn_cards:
        # One card per kind+title, the LAST one wins: checking today's log and
        # then logging a meal produced an empty tracker AND the updated one.
        _seen: dict = {}
        for _c in turn_cards:
            _seen.pop((_c.get("type"), _c.get("title")), None)
            _seen[(_c.get("type"), _c.get("title"))] = _c
        turn_cards = list(_seen.values())
        # Cards ride with the turn: /history restores them, and the gateway
        # reads jarvis:turn_cards:{turn} to return them with the live reply.
        assistant_entry["cards"] = turn_cards
        try:
            r.set(f"jarvis:turn_cards:{turn_id}", json.dumps(turn_cards), ex=7 * 86400)
        except Exception:
            pass
    r.rpush(history_key, json.dumps(assistant_entry))
    r.ltrim(history_key, -40, -1)

    return full_response


def process_request(text: str, room: str) -> str:
    return asyncio.run(_process_async(text, room))


# ---------------------------------------------------------------------------
# MQTT handler
# ---------------------------------------------------------------------------

def _fanout_to_active_surfaces(
    client, response: str, source_room: str = "", title: str = "Jarvis",
    always_persist: bool = False, cards: list | None = None,
) -> None:
    """Push a message to every active surface that didn't originate the request.

    Used both after a user-initiated reply and (via on_agent_report) when a
    background agent completes, so proactive results reach the iPhone / glasses
    HUD instead of only being spoken in one room.

    ``always_persist``: for PROACTIVE content (morning brief, agent reports),
    publish to the iPhone push topic even when no iPhone surface is currently
    active — the gateway persists every push to surface:pushes, so it's waiting
    in the app's feed when opened. Without this, a 6 AM brief spoken to an empty
    room (app not connected) vanishes with no trace — exactly the bug seen.
    """
    source_is_mobile = source_room.startswith(("mobile-", "glasses-", "siri-", "satellite-", "app-"))
    try:
        pushed_iphone = False
        active = r.smembers("jarvis:active_surfaces")
        for surface_id in active:
            meta_raw = r.get(f"jarvis:surface:{surface_id}:meta")
            if not meta_raw:
                continue
            meta         = json.loads(meta_raw)
            surface_type = meta.get("type", "")
            if surface_type == "iphone":
                if source_is_mobile:
                    continue
                client.publish(
                    "jarvis/surfaces/iphone/push",
                    json.dumps({"text": response, "title": title, "cards": cards or []}),
                )
                pushed_iphone = True
            elif surface_type == "mac":
                pass  # Mac already hears the spoken response
        # Proactive content: guarantee it reaches the phone feed even if the app
        # wasn't connected (the gateway persists it for later fetch).
        if always_persist and not pushed_iphone and not source_is_mobile:
            client.publish(
                "jarvis/surfaces/iphone/push",
                json.dumps({"text": response, "title": title, "cards": cards or []}),
            )
    except Exception as e:
        print(f"[LLM] Surface fanout error: {e}")


# ---------------------------------------------------------------------------
# Self-echo suppression — the follow-up mic window catches Jarvis's own TTS
# playback and re-submits it as a "command", creating a feedback loop that
# derails conversations and burns tokens. We remember what Jarvis just said and
# drop incoming voice text that matches it (targeted — real user speech, even a
# follow-up, won't match Jarvis's own words).
# ---------------------------------------------------------------------------
import collections as _collections
import difflib as _difflib
import re as _re
import time as _time

_recent_replies: "_collections.deque" = _collections.deque(maxlen=16)
_recent_replies_lock = threading.Lock()
_ECHO_WINDOW_S = 60.0


def _norm_echo(t: str) -> str:
    return _re.sub(r"[^a-z0-9 ]", "", (t or "").lower()).strip()


_stream_rooms: dict[str, float] = {}   # room -> when a turn claimed it
_stream_rooms_lock = threading.Lock()
_STREAM_CLAIM_TTL = 180   # a turn that crashed mid-way can't block a room forever


def _claim_stream_room(room: str) -> bool:
    """True if this turn may stream speech into `room` (no other turn is)."""
    now = _time.time()
    with _stream_rooms_lock:
        if now - _stream_rooms.get(room, 0) < _STREAM_CLAIM_TTL:
            return False
        _stream_rooms[room] = now
        return True


def _release_stream_room(room: str) -> None:
    with _stream_rooms_lock:
        _stream_rooms.pop(room, None)


def _record_reply(text: str) -> None:
    n = _norm_echo(text)
    if len(n) >= 4:
        with _recent_replies_lock:
            _recent_replies.append((_time.time(), n))


def _is_self_echo(text: str) -> bool:
    n = _norm_echo(text)
    if len(n) < 4:
        return False
    now = _time.time()
    with _recent_replies_lock:
        recents = [rt for ts, rt in _recent_replies if now - ts < _ECHO_WINDOW_S]
    words = set(n.split())
    for rt in recents:
        if n in rt or rt in n:
            return True
        if _difflib.SequenceMatcher(None, n, rt).ratio() > 0.80:
            return True
        rt_words = set(rt.split())
        if words and len(words & rt_words) / len(words) > 0.70:
            return True
    return False


# ---------------------------------------------------------------------------
# Conversation-end reasoning — decide when a spoken exchange is naturally over so
# the STT doesn't keep the follow-up mic open. A closing turn ("thanks", "ok that's
# all", "goodbye") still gets a warm reply, but we signal the STT to stop listening
# (via jarvis:voice:end_turn:{room}) instead of re-opening the window.
# ---------------------------------------------------------------------------
_CLOSER_PHRASES = {
    "thanks", "thank you", "thanks a lot", "thanks so much", "thank you so much",
    "thx", "ty", "ok", "okay", "cool", "got it", "great", "perfect", "awesome",
    "nice", "sounds good", "nevermind", "never mind", "thats all", "that's all",
    "thats it", "that's it", "no thats it", "no that's it", "thats everything",
    "that's everything", "goodbye", "bye", "good night", "goodnight", "night",
    "nope", "no thanks", "no thank you", "all good", "appreciate it", "stop",
    "that will be all", "that'll be all", "we're good", "were good", "im good",
    "i'm good", "you're the best", "youre the best",
}


def _is_conversation_closer(text: str) -> bool:
    """True if the user's turn is a closing/acknowledgment with no new request."""
    if "?" in text:
        return False   # a question always expects an answer
    t = _re.sub(r"[^a-z' ]", " ", text.lower())
    t = " ".join(t.split())
    if not t:
        return False
    if t in _CLOSER_PHRASES:
        return True
    words = t.split()
    if len(words) <= 4:
        for c in _CLOSER_PHRASES:
            if t == c or t.startswith(c + " ") or t.endswith(" " + c):
                return True
    return False


def _handle_request(client, data):
    text = data["text"]
    room = data["room"]

    # Household multi-user foundation: record the verified speaker (from
    # speaker_verify) so JARVIS can address people by name and future per-user
    # logic can key off it. Full per-user profile isolation needs each voice
    # enrolled; this is the non-breaking hook that makes it possible.
    speaker = data.get("speaker")
    if speaker:
        try:
            r.set("jarvis:current_speaker", str(speaker), ex=1800)
        except Exception:
            pass

    # Presence heartbeat. The iPhone geofence was the only presence signal and
    # it fails silently: a missed 'arrived' left away-mode set for hours, and
    # Sentry duly reported the resident on his own couch as an intruder three
    # times. Someone speaking to JARVIS through a mic that is bolted to the
    # house is better evidence of presence than a GPS event that never came.
    if room in PHYSICAL_ROOMS:
        try:
            r.set("presence:physical:ts",
                  str(datetime.now(timezone.utc).timestamp()),
                  ex=PRESENCE_PHYSICAL_TTL_S)
        except Exception:
            pass

    # Drop Jarvis's own voice echoed back through the follow-up mic window.
    if _is_self_echo(text):
        print(f"[LLM] Dropped self-echo (not processing): '{text[:60]}'")
        try:
            r.set(f"jarvis:voice:state:{room}", "ready")
        except Exception:
            pass
        return

    tier = _classify_tier(text)
    print(f"[LLM] Processing (tier={tier}): '{text}' (from {room})")

    # Mark state + start rotating thinking words
    try:
        r.set(f"jarvis:voice:state:{room}", "thinking", ex=120)
    except Exception:
        pass

    _stop_thinking = threading.Event()
    threading.Thread(
        target=_start_thinking_rotation, args=(_stop_thinking,), daemon=True
    ).start()

    _sentence_queue: list[str] = []
    # Speak each sentence as soon as it's ready instead of after the whole
    # turn (a 14s tool turn used to be 14s of silence). Physical rooms only:
    # the app/gateway collects until is_final anyway. One streaming turn per
    # room at a time: a concurrent turn (a check-in landing mid-answer) falls
    # back to the old send-at-the-end path, so sentences never interleave and
    # its /done can't reopen the mic under the other turn.
    _streamed: list[str] = []
    _stream = room in PHYSICAL_ROOMS and _claim_stream_room(room)

    def _speak_now(sentence: str) -> None:
        if not _streamed:
            try:
                r.set(f"jarvis:voice:state:{room}", "speaking", ex=300)
            except Exception:
                pass
        _record_reply(sentence)   # remember it so the echo doesn't loop back
        client.publish(f"jarvis/tts/{room}/speak",
                       json.dumps({"text": sentence, "room": room, "is_final": False}))
        _streamed.append(sentence)

    def on_sentence(sentence: str) -> None:
        if not _stream:
            _sentence_queue.append(sentence)
            return
        # The non-streaming fallback hands over the whole reply as one block,
        # including sentences already spoken: speak only the new ones.
        parts, rest = _split_sentences(sentence + "\n")
        parts = parts + ([rest.strip()] if rest.strip() else [])
        if len(parts) > 1 and _streamed:
            said = set(_streamed)
            parts = [x for x in parts if x not in said]
        else:
            parts = [sentence]
        for x in parts:
            _sentence_queue.append(x)
            _speak_now(x)

    response = ""
    try:
        response = asyncio.run(_process_async(text, room, tier=tier, on_sentence=on_sentence,
                                              fresh=bool(data.get("proactive"))))
    except Exception as e:
        err_str = str(e)
        print(f"[LLM] Error: {err_str}")
        # Transient Anthropic overload (529) — retry once after a short pause
        # instead of apologizing ("turn on my apple tv" died to a momentary 529).
        # Not once part of the answer has been spoken: a retry regenerates
        # the whole reply and the user would hear the first half twice.
        if ("529" in err_str or "overloaded" in err_str.lower()) and not _streamed:
            try:
                time.sleep(3)
                print("[LLM] 529/overloaded — retrying once")
                response = asyncio.run(
                    _process_async(text, room, tier=tier, on_sentence=on_sentence,
                                   fresh=bool(data.get("proactive"))))
                err_str = ""
            except Exception as e2:
                err_str = str(e2)
                print(f"[LLM] retry failed: {err_str}")
        if err_str:
            # Only wipe history for genuine history-corruption errors (dangling
            # tool_use/tool_result pairs). A bare "400" match once deleted the
            # user's whole conversation over an unrelated temperature-param error.
            if "tool_use_id" in err_str or "tool_result" in err_str:
                try:
                    r.delete(f"conversation:{USER_ID}")
                    print(f"[LLM] Cleared corrupted history for user {USER_ID}")
                except Exception:
                    pass
            response = ("Sorry, I lost my train of thought there." if _streamed
                        else "I'm sorry, I encountered an error processing that request.")
            _sentence_queue.append(response)
            if _stream:
                _speak_now(response)
    finally:
        _stop_thinking.set()

    # Ensure we always have at least one sentence to publish (and a done signal fires)
    if not _sentence_queue:
        _sentence_queue.append(response or "(no response)")

    # Set state to "speaking" — will be cleared when tts_mac publishes /done
    try:
        r.set(f"jarvis:voice:state:{room}", "speaking", ex=300)
    except Exception:
        pass

    if _stream:
        if not _streamed:   # nothing was said (empty reply): say the fallback
            _speak_now(_sentence_queue[0])
        # Everything is already spoken. An empty final message carries the
        # whole reply and makes tts_mac publish /done (which opens the
        # follow-up mic) only after the last sentence has played.
        client.publish(f"jarvis/tts/{room}/speak", json.dumps({
            "text": "", "room": room, "is_final": True,
            "full_text": response or " ".join(_sentence_queue)}))
        _release_stream_room(room)
    else:
        for i, sentence in enumerate(_sentence_queue):
            is_final = (i == len(_sentence_queue) - 1)
            _record_reply(sentence)   # remember it so the echo doesn't loop back
            msg = {"text": sentence, "room": room, "is_final": is_final}
            if is_final:
                # The whole reply, newlines intact, for callers that show text (the
                # mobile gateway) rather than speak it sentence by sentence.
                msg["full_text"] = response or " ".join(_sentence_queue)
            client.publish(f"jarvis/tts/{room}/speak", json.dumps(msg))

    print(f"[LLM] Tier={tier}, {len(_sentence_queue)} sentence(s): '{response[:80]}...'")

    # Conversation-end reasoning: if the user's turn was a closer, still let the
    # reply play, but tell the STT to STOP listening instead of re-opening the
    # follow-up mic. Skipped for non-voice surfaces (mobile/glasses/siri).
    if not room.startswith(("mobile-", "glasses-", "siri-", "satellite-", "app-")) and _is_conversation_closer(text):
        try:
            r.set(f"jarvis:voice:end_turn:{room}", "1", ex=30)
            print(f"[LLM] Conversation closer detected ('{text[:30]}') — ending turn.")
        except Exception:
            pass

    # Proactive dispatches (e.g. the morning brief) always land in the phone feed.
    try:
        _turn_cards = json.loads(r.get(f"jarvis:turn_cards:{room}") or "[]")
    except Exception:
        _turn_cards = []
    _fanout_to_active_surfaces(client, response, source_room=room,
                               always_persist=bool(data.get("proactive")),
                               cards=_turn_cards)


def on_llm_request(client, userdata, msg):
    data = json.loads(msg.payload)
    threading.Thread(target=_handle_request, args=(client, data), daemon=True).start()


def on_tts_done(client, userdata, msg):
    """TTS has finished playing the final sentence — reset voice state to ready."""
    try:
        data = json.loads(msg.payload)
        room = data.get("room", "office")
        r.set(f"jarvis:voice:state:{room}", "ready")
        print(f"[LLM] TTS done in '{room}' → state=ready")
    except Exception as e:
        print(f"[LLM] on_tts_done error: {e}")


# Background agents whose reports are NOT auto-pushed to surfaces here:
#   - newsletter/job_monitor/web_monitor/price_monitor: noisy/large — read in dashboard
#   - grocery: pushes its own richer report (with cart links) to surfaces directly
#   - classpass: pushes its own favorite-opened / auto-booked alerts directly
#   - ambient: fans its own alerts out directly
# Which agents may push their run report into the CHAT feed.
#
# This was a blocklist, which was the wrong default: every new agent started
# out spamming chat until someone noticed and added it here. It also meant
# agents that already notify the user themselves pushed TWICE for real events
# and once for non-events — Sentry filled the feed with "Living Room: motion
# assessed as not notable … No alert.", which is a log line, not a message.
#
# Chat is for things addressed to the user. Everything else is still recorded:
# store_report() keeps every report, and the app's Agents tab reads them all
# through /agents/feed. Nothing is lost by staying off this list — it only
# controls whether a run interrupts you.
#
# On this list = the agent has no self-notify path, so fanout IS its delivery.
# Off it = the agent calls route_notification/_notify for what actually matters
# (Sentry alerts, Miles price drops, Vega regressions, Forge failures), and its
# routine result is a log.
#
# Forge is the subtle one: its only route_notification is the golden-task
# FAILURE alert, so a successful run reaches the user through fanout alone.
# Dropping it here would silently swallow every successful coding result.
_FANOUT_AGENT_ALLOWLIST = {
    "email", "research", "task", "workout", "habits", "atlas",
    "developer",
}


def on_agent_report(client, userdata, msg):
    """A background agent finished — fan a short summary out to active surfaces.

    This makes background-agent completions proactively visible on the iPhone /
    glasses HUD (Month 4b), not just stored in Redis for the dashboard.
    """
    try:
        data   = json.loads(msg.payload)
        name   = data.get("agent", "agent")
        report = (data.get("report") or "").strip()
        if not report or name not in _FANOUT_AGENT_ALLOWLIST:
            return
        summary = report if len(report) <= 240 else report[:237] + "…"
        _fanout_to_active_surfaces(client, summary, title=name.replace("_", " ").title(),
                                   always_persist=True)
        print(f"[LLM] Fanned out '{name}' report to surfaces.")
    except Exception as e:
        print(f"[LLM] on_agent_report error: {e}")


def _on_mqtt_connect(client, userdata, flags, rc):
    """(Re)subscribe on every successful connect.

    Subscriptions used to be made once, inline, right after connect().
    loop_forever() reconnects automatically after a broker restart or a network
    blip, but a reconnect starts a FRESH session — the broker remembers no
    subscriptions. So the brain would come back connected and silently deaf:
    requests published to jarvis/llm/request went nowhere, every caller waited
    out its timeout, and the only symptom was "JARVIS did not respond in time"
    on everything. Nothing logged an error, because nothing had failed.

    Doing it here means the subscriptions are restored every time, including
    the first connect. Every other MQTT service already does it this way; the
    brain was the sole exception, and the one where it mattered most.
    """
    if rc != 0:
        print(f"[LLM] MQTT connection failed (rc={rc})")
        return
    client.subscribe("jarvis/llm/request")
    # TTS done so we can reset voice state precisely
    client.subscribe("jarvis/tts/+/done")
    # Proactive fanout: surface background-agent completions to active devices
    client.subscribe("jarvis/agents/+/report")
    print("[LLM] MQTT connected — subscriptions active")


def main():
    mqtt_client = mqtt.Client()

    # Callbacks are registered before connecting so a reconnect that races
    # startup still routes correctly.
    mqtt_client.on_connect = _on_mqtt_connect
    mqtt_client.message_callback_add("jarvis/llm/request", on_llm_request)
    mqtt_client.message_callback_add("jarvis/tts/+/done", on_tts_done)
    mqtt_client.message_callback_add("jarvis/agents/+/report", on_agent_report)

    mqtt_client.connect(MQTT_HOST, MQTT_PORT)

    print("[LLM] Agent ready, waiting for requests…")
    mqtt_client.loop_forever()


if __name__ == "__main__":
    main()
