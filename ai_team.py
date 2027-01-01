"""AI Team: four Claude agents that hold a morning stand-up about the trading bot.

Roles
-----
- Email Agent  - triages the bot's "inbox": webhook signals, order results, errors, logins.
- Researcher   - searches the web for market news on the symbols you hold (and BTC/ETH).
- Strategist   - reads positions, balance and the two reports, and gives risk-focused ideas.
- Editor       - writes the final briefing you read in the morning.

Email Agent and Researcher run in parallel, then Strategist, then Editor.
None of the agents can place trades; they only read data and write text.
"""

import asyncio
import json
import os
from datetime import datetime
from typing import Awaitable, Callable, Optional
from zoneinfo import ZoneInfo

import anthropic

MODEL = os.getenv("AI_TEAM_MODEL", "claude-opus-5-5")
TIMEZONE = ZoneInfo(os.getenv("AI_TEAM_TIMEZONE", "America/Chicago"))
DAILY_TIME = os.getenv("AI_TEAM_DAILY_TIME", "08:10")  # HH:MM in TIMEZONE; empty disables
BRIEFING_FILE = ".ai_team_briefing.json"
FALLBACK_BETA = "server-side-fallback-2026-07-01"

AGENTS = {
    "email": {
        "name": "Email Agent",
        "system": (
            "You are the Email Agent on a small team that reports to the owner of an automated "
            "crypto trading bot (TradingView webhooks -> Bybit futures). You read the bot's activity "
            "log the way an assistant reads an inbox. Report: what signals came in, which orders "
            "filled or failed and why, any security events (failed logins, bad webhook passwords), "
            "and anything that needs the owner's attention today. Be brief and concrete: at most 8 "
            "bullets, most important first. If the log is empty, say so in one line."
        ),
        "effort": "low",
    },
    "researcher": {
        "name": "Researcher",
        "system": (
            "You are the Researcher on a small team that reports to the owner of an automated crypto "
            "trading bot. Use web search to find the most relevant news from the last 24-48 hours for "
            "the symbols you are given, plus overall crypto market conditions (BTC, ETH, macro events "
            "scheduled today). Report 4-8 bullets, each with the source name. Separate facts from "
            "speculation. Do not give trade instructions."
        ),
        "effort": "medium",
    },
    "strategist": {
        "name": "Strategist",
        "system": (
            "You are the Strategist on a small team that reports to the owner of an automated crypto "
            "trading bot. You get the account balance, open positions, and the Email Agent's and "
            "Researcher's reports. Give a short risk-first assessment: exposure and leverage, "
            "unrealized PnL, positions that conflict with today's news, and 2-4 options the owner "
            "could consider (e.g. tighten a stop, reduce size, pause a strategy). Present options "
            "and their trade-offs; the owner decides. You never place trades. This is not "
            "financial advice."
        ),
        "effort": "medium",
    },
    "editor": {
        "name": "Editor",
        "system": (
            "You are the Editor. Turn your team's reports into the owner's morning briefing. Format "
            "in Markdown: a one-line headline, then '## Top 3 today', then one short section per "
            "teammate (Email Agent, Researcher, Strategist) keeping their key facts, then "
            "'## Decisions for you' listing anything that needs the owner's call. Under 350 words. "
            "Keep facts exactly as reported; do not add new claims."
        ),
        "effort": "low",
    },
}

_client: Optional[anthropic.AsyncAnthropic] = None
_lock = asyncio.Lock()
state: dict = {"running": False, "current": None, "briefing": None, "error": None}


def is_configured() -> bool:
    return bool(os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN"))


def _get_client() -> anthropic.AsyncAnthropic:
    global _client
    if _client is None:
        _client = anthropic.AsyncAnthropic()
    return _client


def load_saved_briefing() -> None:
    if os.path.exists(BRIEFING_FILE):
        try:
            with open(BRIEFING_FILE) as f:
                state["briefing"] = json.load(f)
        except (OSError, json.JSONDecodeError):
            pass


def _save_briefing(briefing: dict) -> None:
    try:
        with open(BRIEFING_FILE, "w") as f:
            json.dump(briefing, f)
    except OSError:
        pass


def _text_of(message) -> str:
    return "\n".join(b.text for b in message.content if b.type == "text").strip()


async def _ask(agent_key: str, prompt: str, tools: Optional[list] = None) -> str:
    agent = AGENTS[agent_key]
    client = _get_client()
    messages = [{"role": "user", "content": prompt}]
    kwargs = {"tools": tools} if tools else {}

    # Server tools (web search) can pause a long turn; resume it a few times.
    for _ in range(4):
        response = await client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            system=agent["system"],
            output_config={"effort": agent["effort"]},
            betas=[FALLBACK_BETA],
            fallbacks="default",
            messages=messages,
            **kwargs,
        )
        if response.stop_reason == "refusal":
            return f"_{agent['name']} declined to answer this one._"
        if response.stop_reason != "pause_turn":
            return _text_of(response) or f"_{agent['name']} had nothing to report._"
        messages.append({"role": "assistant", "content": response.content})
    return _text_of(response) or f"_{agent['name']} ran out of time._"


def _symbols_from_positions(positions: dict) -> list:
    rows = (positions or {}).get("result", {}).get("list", []) or []
    return sorted({p.get("symbol") for p in rows if p.get("symbol") and float(p.get("size") or 0) > 0})


async def run_standup(
    get_balance: Callable[[], Awaitable[dict]],
    get_positions: Callable[[], Awaitable[dict]],
    logs: list,
    trigger: str = "manual",
) -> dict:
    """Run the four agents and store the result. Only one stand-up runs at a time."""
    if _lock.locked():
        raise RuntimeError("A stand-up is already running")
    async with _lock:
        state.update(running=True, error=None, current="Gathering account data")
        try:
            balance, positions = await asyncio.gather(get_balance(), get_positions())
            symbols = _symbols_from_positions(positions)
            now = datetime.now(TIMEZONE).strftime("%A %B %d, %Y %I:%M %p %Z")

            state["current"] = "Email Agent and Researcher are working"
            email_task = _ask(
                "email",
                f"Today is {now}. Bot activity log, newest first (JSON):\n{json.dumps(logs[:50], indent=1)}",
            )
            research_task = _ask(
                "researcher",
                f"Today is {now}. Open position symbols: {', '.join(symbols) or 'none'}. "
                "Research news for these and the overall crypto market.",
                tools=[{"type": "web_search_20260318", "name": "web_search", "max_uses": 6}],
            )
            email_report, research_report = await asyncio.gather(email_task, research_task)

            state["current"] = "Strategist is reviewing positions"
            strategy_report = await _ask(
                "strategist",
                f"Today is {now}.\n\nWallet balance (Bybit API JSON):\n{json.dumps(balance)[:6000]}\n\n"
                f"Open positions (Bybit API JSON):\n{json.dumps(positions)[:12000]}\n\n"
                f"Email Agent report:\n{email_report}\n\nResearcher report:\n{research_report}",
            )

            state["current"] = "Editor is writing the briefing"
            summary = await _ask(
                "editor",
                f"Today is {now}.\n\n### Email Agent\n{email_report}\n\n### Researcher\n{research_report}"
                f"\n\n### Strategist\n{strategy_report}",
            )

            briefing = {
                "created_at": datetime.now(TIMEZONE).isoformat(),
                "trigger": trigger,
                "summary": summary,
                "reports": [
                    {"agent": "Email Agent", "text": email_report},
                    {"agent": "Researcher", "text": research_report},
                    {"agent": "Strategist", "text": strategy_report},
                    {"agent": "Editor", "text": summary},
                ],
            }
            state["briefing"] = briefing
            _save_briefing(briefing)
            return briefing
        except anthropic.AuthenticationError:
            state["error"] = "Anthropic API key is invalid. Check ANTHROPIC_API_KEY in your secrets."
            raise
        except anthropic.RateLimitError:
            state["error"] = "Rate limited by the Anthropic API. Try again in a few minutes."
            raise
        except anthropic.APIStatusError as e:
            state["error"] = f"Anthropic API error ({e.status_code}): {e.message}"
            raise
        except anthropic.APIConnectionError:
            state["error"] = "Could not reach the Anthropic API."
            raise
        except Exception as e:  # keep the dashboard informative on anything else
            state["error"] = f"Stand-up failed: {e}"
            raise
        finally:
            state.update(running=False, current=None)


async def daily_scheduler(run: Callable[[], Awaitable[dict]]) -> None:
    """Run the stand-up once a day at DAILY_TIME (in TIMEZONE) while the app is up."""
    if not DAILY_TIME:
        return
    hour, minute = (int(x) for x in DAILY_TIME.split(":"))
    saved = (state.get("briefing") or {}).get("created_at")
    last_run_date = datetime.fromisoformat(saved).date() if saved else None
    while True:
        now = datetime.now(TIMEZONE)
        if (
            is_configured()
            and (now.hour, now.minute) >= (hour, minute)
            and now.date() != last_run_date
            and now.hour == hour  # only fire within the scheduled hour, not on a late restart
        ):
            last_run_date = now.date()
            try:
                await run()
            except Exception:
                pass  # error is recorded in state for the dashboard
        await asyncio.sleep(30)
