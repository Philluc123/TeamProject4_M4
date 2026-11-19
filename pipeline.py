"""
SignalBrief M3 pipeline logic: tool budget, ReAct trace, handoffs, verdicts.
============================================================================
Everything here is plain Python (no model calls), so it is unit-tested
offline in tests/run_tests.py. signalbrief_agent.py wires it to the agents.

Per topic:
  Scout (ReAct, MCP tools) --HANDOFF 1: ResearchPacket--> Editor
  Editor (writes bullets)   --HANDOFF 2: FactCheckRequest--> Fact-checker
  Fact-checker verdicts --> apply_verdicts() --> citations.verify_and_link()

Both handoff payloads are BUILT BY CODE from records the MCP tools actually
returned. The models only choose (Scout picks ref ids, Editor writes text,
Fact-checker judges); they never get to inject a source of their own.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from dataclasses import dataclass, field
from typing import Callable, Literal

from pydantic import BaseModel, Field

from citations import BULLET_PATTERN, REF_PATTERN, REF_GROUP_PATTERN

SOURCE_TOOLS = {"search_news", "search_research_papers", "get_artist_releases"}
MEMORY_TOOLS = {"recall_coverage"}
# M4: source tools each topic kind may use. The Scout prompt states this rule, but in
# the M4 baseline gpt-oss broke it on 5 of 29 non-artist topic runs (E3, E9), so the
# tool filter now enforces it.
KIND_TOOLS = {
    "news": {"search_news"},
    "artist": {"get_artist_releases", "search_news"},
    "research": {"search_research_papers", "search_news"},
}


# ---------------------------------------------------------------- tool budget
@dataclass
class ToolBudget:
    """Per-topic tool budget, enforced in code (M2 only asked nicely in the prompt).

    Passed as the run `context`; the MCP tool filter hides a tool once its
    budget is spent, so the model physically cannot call it again.
    """
    max_source_calls: int = 3
    max_memory_calls: int = 1
    source_calls: int = 0
    memory_calls: int = 0
    kind: str | None = None          # topic kind; None = every source tool allowed
    calls: list[str] = field(default_factory=list)
    label: str = ""                  # topic name, for progress messages

    def allows(self, tool_name: str) -> bool:
        if tool_name in SOURCE_TOOLS:
            if self.source_calls >= self.max_source_calls:
                return False
            allowed = KIND_TOOLS.get(self.kind or "")
            if allowed is not None and tool_name not in allowed:
                return False
            # research topics: PubMed first; news search only after a paper search
            if (self.kind == "research" and tool_name == "search_news"
                    and "search_research_papers" not in self.calls):
                return False
            return True
        if tool_name in MEMORY_TOOLS:
            return self.memory_calls < self.max_memory_calls
        return True

    def record(self, tool_name: str) -> None:
        self.calls.append(tool_name)
        if tool_name in SOURCE_TOOLS:
            self.source_calls += 1
        elif tool_name in MEMORY_TOOLS:
            self.memory_calls += 1


def budget_tool_filter(filter_context, tool) -> bool:
    """MCP dynamic tool filter: show a tool only while the run's budget allows it."""
    budget = getattr(filter_context.run_context, "context", None)
    if isinstance(budget, ToolBudget):
        return budget.allows(tool.name)
    return True


# ---------------------------------------------------------------- topic plan + widening
# M4 user testing: all 5 testers were confused by the kind and day-range fields, so the
# web form is now a topic box plus optional notes, and a planner infers the plan.
DEFAULT_DAYS = {"news": 7, "artist": 30, "research": 14}
SOURCE_LABELS = {"search_news": "news", "search_research_papers": "research papers (PubMed)",
                 "get_artist_releases": "music releases (MusicBrainz)"}
STOPWORDS = {"the", "and", "for", "with", "news", "latest", "new", "update", "updates",
             "about", "from", "this", "that", "what", "into", "your", "their"}


def default_plan(topic: dict) -> dict:
    """Plan used when the topic gives no kind and the planner can't run: a news search."""
    kind = topic.get("kind") if topic.get("kind") in DEFAULT_DAYS else "news"
    return {"kind": kind, "query": (topic.get("query") or topic["name"]).strip(),
            "days": int(topic.get("days") or DEFAULT_DAYS[kind])}


MAX_TOPICS = 10
def load_topics(path: Path) -> list[dict]:
    """Load and validate the user's topic list (max 10 topics)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    topics = data["topics"] if isinstance(data, dict) else data
    if not topics:
        raise ValueError("topics file has no topics")
    if len(topics) > MAX_TOPICS:
        print(f"[warn] {len(topics)} topics given; SignalBrief keeps the first {MAX_TOPICS}.")
        topics = topics[:MAX_TOPICS]
    for t in topics:
        t.setdefault("query", t["name"])
        # kind and days are optional (advanced): with no kind, the planner infers both
        if t.get("kind") in DEFAULT_DAYS:
            t.setdefault("days", DEFAULT_DAYS[t["kind"]])
        else:
            t.pop("kind", None)
    return topics


def widen_plan(topic: dict) -> list[tuple[str, dict]]:
    """Searches to try, in order, when the Scout's tools returned nothing at all.

    Wider window first, then the other source that fits, then the plain topic name.
    """
    kind, name = topic.get("kind", "news"), topic["name"]
    query, days = topic.get("query") or name, int(topic.get("days") or 7)
    wide = min(30, max(days * 4, 14))
    plan: list[tuple[str, dict]] = []
    if kind == "research":
        plan.append(("search_research_papers", {"query": query, "days": 60}))
    if kind == "artist":
        plan.append(("get_artist_releases", {"artist": name, "days": 120}))
    plan.append(("search_news", {"query": query, "days": wide}))
    if name.strip().lower() != query.strip().lower():
        plan.append(("search_news", {"query": name, "days": wide}))
    return plan


def significant_terms(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return list(dict.fromkeys(w for w in words if len(w) >= 3 and w not in STOPWORDS))


def relevant_to(topic: dict, title: str) -> bool:
    """Widened results skip the Scout's judgment, so code checks them: the title must
    share at least two of the topic's terms (or its only term), matched on the first
    5 letters so 'computers' matches 'computer'. Keeps a nonsense topic (E4) empty."""
    terms = significant_terms(f"{topic['name']} {topic.get('query', '')}")
    if not terms:
        return False
    stems = {w[:5] for w in significant_terms(title)}
    hits = sum(t[:5] in stems for t in terms)
    return hits >= min(2, len(terms))


def describe_searches(calls: list[tuple[str, dict]]) -> list[str]:
    """['news, last 7 days', 'news, last 30 days'] from (tool, args) pairs, deduplicated."""
    out = []
    for tool, args in calls:
        if tool in SOURCE_LABELS:
            label = f"{SOURCE_LABELS[tool]}, last {args.get('days', '?')} days"
            if label not in out:
                out.append(label)
    return out


# ---------------------------------------------------------------- ReAct trace
def _observation_summary(output: str) -> str:
    try:
        data = json.loads(output)
        if isinstance(data, dict) and isinstance(data.get("text"), str):
            data = json.loads(data["text"])
    except (json.JSONDecodeError, TypeError):
        return output[:120]
    if not isinstance(data, dict):
        return str(data)[:120]
    if data.get("error"):
        return f"error: {data['error']}"
    for key in ("articles", "papers", "releases", "already_sent"):
        if key in data:
            return f"{len(data[key])} {key.replace('_', ' ')}"
    return str(data)[:120]


def react_trace(steps: list[tuple[str, object]]) -> list[dict]:
    """Group a run's items into Thought -> Action -> Observation steps.

    `steps` is a simplified list of (kind, payload) built from the SDK's
    run items: ("thought", text), ("action", (name, args)), ("observation", text),
    ("answer", text). Thoughts come from gpt-oss's own reasoning output.
    """
    trace: list[dict] = []
    current: dict = {}
    for kind, payload in steps:
        if kind == "thought":
            if current.get("action") or current.get("thought"):
                trace.append(current)
                current = {}
            current["thought"] = str(payload).strip()
        elif kind == "action":
            name, args = payload
            if current.get("action"):
                trace.append(current)
                current = {}
            current["action"] = f"{name}({args})"
        elif kind == "observation":
            current["observation"] = _observation_summary(str(payload))
            trace.append(current)
            current = {}
        elif kind == "answer":
            if current:
                trace.append(current)
                current = {}
            trace.append({"answer": str(payload).strip()[:300]})
    if current:
        trace.append(current)
    return trace


# ---------------------------------------------------------------- handoff 1
def build_research_packet(topic: dict, scout_text: str, sources: dict,
                          memory_match: Callable[[dict], dict | None] | None = None) -> dict:
    """HANDOFF 1 payload (Scout -> Editor), built from real tool records.

    - Each ref the Scout selected must exist in `sources` (what tools returned
      this run); anything else is counted as invented and dropped.
    - Each surviving record is checked against coverage memory; repeats are
      moved to `already_covered` and NOT passed to the Editor.
    """
    candidates, covered, invented = [], [], []
    seen: set[str] = set()
    for line in scout_text.splitlines():
        refs = REF_PATTERN.findall(line)
        why = REF_GROUP_PATTERN.sub("", BULLET_PATTERN.sub("", line.strip())).strip(" -:–—")
        for ref in refs:
            if ref in seen:
                continue
            seen.add(ref)
            rec = sources.get(ref)
            if rec is None:
                invented.append(ref)
                continue
            item = {
                "ref": ref,
                "title": rec.get("title", ""),
                "source": rec.get("source") or rec.get("journal") or "MusicBrainz",
                "published": rec.get("published", ""),
                "type": rec.get("type", ""),
                "why_relevant": why[:300],
            }
            match = memory_match(rec) if memory_match else None
            if match:
                covered.append({**item, "covered_by": match.get("title", ""),
                                "sent_on": match.get("sent_on", ""), "match": match.get("match")})
            else:
                candidates.append(item)
    return {
        "topic": {k: topic.get(k) for k in ("name", "kind", "days", "why")},
        "candidates": candidates,
        "already_covered": covered,
        "invented_refs": invented,
        "sources_returned": len(sources),
    }


def handoff_to_editor(packet: dict) -> bool:
    """Trigger for HANDOFF 1: at least one verified, not-yet-covered candidate."""
    return len(packet["candidates"]) > 0


def editor_input(packet: dict) -> str:
    """What the Editor actually receives (no URLs, no covered items)."""
    return json.dumps({"topic": packet["topic"], "candidates": packet["candidates"]},
                      ensure_ascii=False, indent=1)


# ---------------------------------------------------------------- handoff 2
def split_bullets(text: str) -> list[str]:
    """Normalize the Editor's output to '- ...' bullets.

    A line that cites a ref counts as a bullet even without a '- ' marker:
    gpt-oss sometimes drops the dash when it writes a single bullet, and M2
    silently threw those lines away.
    """
    out = []
    for line in text.strip().splitlines():
        s = line.strip()
        m = BULLET_PATTERN.match(s)
        if m:
            out.append("- " + s[m.end():].strip())
        elif REF_PATTERN.search(s):
            out.append("- " + s)
    return out


def build_factcheck_request(bullets: list[str], packet: dict) -> dict:
    """HANDOFF 2 payload (Editor -> Fact-checker): each bullet + the records it cites."""
    by_ref = {c["ref"]: c for c in packet["candidates"]}
    items = []
    for i, b in enumerate(bullets):
        cited = [by_ref[r] for r in dict.fromkeys(REF_PATTERN.findall(b)) if r in by_ref]
        items.append({
            "id": i,
            "bullet": b,
            "cited_sources": [{k: c[k] for k in ("ref", "title", "source", "published", "type")}
                              for c in cited],
        })
    return {"topic": packet["topic"]["name"], "items": items}


class Claim(BaseModel):
    claim: str = Field(description="One factual claim made by the bullet")
    in_source: bool = Field(description="True only if a cited headline/metadata states it or "
                                        "directly implies it")


class Verdict(BaseModel):
    id: int = Field(description="id of the bullet being checked")
    claims: list[Claim] = Field(default_factory=list,
                                description="Every factual claim in the bullet, checked one by one")
    reasoning: str = Field(description="Step by step: list each claim in the bullet and "
                                       "whether the cited headline/metadata states it.")
    verdict: Literal["supported", "overstated", "unsupported"]
    revised_bullet: str = Field(default="", description="For 'overstated' only: the bullet "
                                "rewritten to claim only what the sources state, keeping its [ref] ids.")


class FactCheckReport(BaseModel):
    verdicts: list[Verdict]


# Phrases that mean the checker itself found a claim missing from the source.
NOT_IN_SOURCE = re.compile(
    r"not (?:mentioned|stated|present|supported by|in the (?:headline|source|title))"
    r"|does(?:n['’]t| not) (?:mention|state|say|support)|no mention", re.I)


def effective_verdict(v: Verdict) -> tuple[str, str]:
    """The verdict code will act on, plus why it differs from the model's (if it does).

    Seen in live test L6: gpt-oss wrote "top-selling track of the week - not
    mentioned" in its reasoning and still answered "supported". A "supported"
    verdict is only accepted if the checker's own claim list and reasoning agree.
    """
    if v.verdict == "supported":
        missing = [c.claim for c in v.claims if not c.in_source]
        if missing:
            return "overstated", f"claims marked not in source: {missing}"
        if NOT_IN_SOURCE.search(v.reasoning):
            return "overstated", "reasoning says a claim is not in the source"
    return v.verdict, ""


def apply_verdicts(bullets: list[str], report: FactCheckReport | None) -> tuple[list[str], dict]:
    """Keep supported bullets, swap in revisions for overstated ones, drop unsupported.

    A bullet with no verdict (checker failed or skipped it, even after the retry
    in signalbrief_agent) is left out and counted in `dropped_unchecked` (M4: in M3
    it was published and counted as `unchecked`; `unchecked` = bullets published
    without a verdict, now always 0). A "supported" verdict that contradicts the
    checker's own reasoning is treated as overstated (counted in `overridden`);
    with no rewrite offered, that bullet is dropped.
    """
    stats = {"supported": 0, "overstated": 0, "unsupported": 0, "unchecked": 0,
             "dropped_unchecked": 0, "overridden": 0}
    verdicts = {v.id: v for v in (report.verdicts if report else [])}
    kept = []
    for i, b in enumerate(bullets):
        v = verdicts.get(i)
        verdict, override = effective_verdict(v) if v else (None, "")
        if override:
            stats["overridden"] += 1
        if v is None:
            stats["dropped_unchecked"] += 1  # never publish a bullet nobody checked
        elif verdict == "supported":
            stats["supported"] += 1
            kept.append(b)
        elif verdict == "overstated":
            stats["overstated"] += 1
            revised = v.revised_bullet.strip()
            if not revised:
                continue  # no safe rewrite offered -> drop rather than publish the overstatement
            if not REF_PATTERN.search(revised):  # checker dropped the citation; restore it
                refs = " ".join(f"[{r}]" for r in dict.fromkeys(REF_PATTERN.findall(b)))
                revised = f"{revised} {refs}"
            kept.append(revised if BULLET_PATTERN.match(revised) else "- " + revised)
        else:
            stats["unsupported"] += 1
    return kept, stats
