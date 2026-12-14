"""Board operations — the portable half of the monolith's
``src/api/routes/notion_kanban.py`` + ``src/api/kanban_manager.py``.

Everything here is expressible as "a Notion database used as a Kanban
board". What is *not* here, and why:

* the ``POST /api/notion/webhook`` dispatcher, ``run_ready_cards``,
  ``invoke_kanban_agent``, and ``start_now`` — these fire and resume
  agents-platform runs. They belong to agents-platform, not to Notion, and
  reimplementing them here would hardcode this app to one orchestrator.
* the Telegram approval keyboard (``send_approval_batch``) — owned by the
  Agents Platform bot, reachable only from the monolith's network position.

``attach_presentation`` *is* here, and it is the one place this module reaches
outside Notion: it calls aw-app-presentations over the workspace API (see
``notion_app/presentations.py``). That coupling is app-to-app and optional —
the client is injected, and a failure to reach it degrades to a clear error
rather than taking the board down.

``create_card`` therefore creates the card and stops. The monolith's
version created *and* notified *and* optionally dispatched, in one call; the
notification half returns ``approval_sent: false`` here with a note, rather
than silently doing nothing under a name that promises delivery.
"""
from __future__ import annotations

import functools
import json
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any

from .client import (
    NotionClient,
    NotionError,
    build_property_payload,
    coerce_transport_value,
    extract_property_value,
    heading_block,
    notion_media_type,
    page_title,
    paragraph_blocks,
    split_text_blocks,
    status_property_name,
    text_to_rich_text,
)
from .check_hint_lint import lint_check_hint
from .config import KanbanConfig
from .deploy_lint import lint_deploy_component, lint_deploy_to_version
from .provenance import current_run_id
from .. import apmt

log = logging.getLogger("aw_apps.notion.kanban")

# Priority labels the monolith accepted (pt-BR) → the board's option names.
_PRIORITY_MAP = {
    "Alta": "High", "Média": "Medium", "Media": "Medium", "Baixa": "Low",
    "High": "High", "Medium": "Medium", "Low": "Low",
}

# Write-time lint for the fields kanban_check_deployed's adapter registry
# dispatches on — same reasoning as CheckHint's lint above, just scoped to
# the Deploy* schema (architect decision, card 4165bf3b-9510-8162-89d0-dca46ba66481).
_DEPLOY_LINTERS = {
    "DeployComponent": lint_deploy_component,
    "DeployToVersion": lint_deploy_to_version,
}

QA_FINDINGS_TAG = "qa-findings"
QA_FINDINGS_KEY_PREFIX = "qa-findings:"

_PROVENANCE_PROPERTIES = frozenset({"CreateRunId", "UpdateRunIds"})
_PROVENANCE_LIMIT = 2000


def _cap_run_ids(run_ids: list[str]) -> list[str]:
    """Drop the OLDEST ids until the JSON encoding fits Notion's rich_text
    limit. The newest id (last) is always kept, so provenance never blocks the
    real write on a card that has accumulated many runs."""
    capped = list(run_ids)
    while len(capped) > 1 and len(json.dumps(capped, separators=(",", ":"))) > _PROVENANCE_LIMIT:
        capped.pop(0)
    return capped


def _tracked_mutation(fn):
    """Stamp one successful logical mutation, including compound operations."""
    @functools.wraps(fn)
    def wrapped(self, *args, **kwargs):
        depth = getattr(self._mutation_state, "depth", 0)
        outermost = depth == 0
        self._mutation_state.depth = depth + 1
        try:
            result = fn(self, *args, **kwargs)
        finally:
            self._mutation_state.depth = depth
        if (outermost and isinstance(result, dict) and result.get("ok")
                and not result.get("skipped") and not result.get("is_new")):
            page_id = str(result.get("page_id") or "").strip()
            run_id = current_run_id()
            if page_id and run_id:
                # Provenance is best-effort: the real write already succeeded,
                # so a stamping failure must never turn it into an error.
                try:
                    self._record_update_run(page_id, run_id)
                except Exception as exc:  # noqa: BLE001
                    log.warning("UpdateRunIds stamp failed for %s: %s", page_id, exc)
        return result
    return wrapped


def _notify_need_human(page_id: str, run_id: str) -> threading.Thread | None:
    """Detached best-effort HITL hint on every card move (card 4365bf3b): never raises into, blocks
    or delays ``move_card``. Sends only the card id and the trusted run id."""
    def _run() -> None:
        try:
            apmt.notify_card_moved(page_id, run_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("hitl card-moved notify failed for %s: %s", page_id, exc)
    try:
        t = threading.Thread(target=_run, name="hitl-card-moved", daemon=True)
        t.start()
        return t
    except Exception as exc:  # noqa: BLE001
        log.warning("hitl card-moved notify not started for %s: %s", page_id, exc)
        return None


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _now_utc() -> datetime:
    """Seam over ``datetime.now`` — reping's 12h boundary check and its
    write-time stamp both go through this one function, so a test can pin
    "now" without fighting real wall-clock drift at an exact boundary."""
    return datetime.now(timezone.utc)


def _parse_instant(value: str | None) -> datetime | None:
    """Parse a Notion timestamp (datetime or date-only) into a comparable
    instant. ``Z`` → ``+00:00`` so ``fromisoformat`` accepts it; a date-only
    value (e.g. a plain ``LastSweptAt`` date) comes back naive, so it is
    normalised to midnight UTC rather than compared against a differently-
    offset instant."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _file_block_label(block: dict) -> str:
    """Filename/caption text for a file/pdf/image block — what a caller who
    only remembers "the PDF I attached last week" would recognise, since
    they never see the block_id Notion assigned it."""
    btype = block.get("type", "")
    data = block.get(btype, {})
    name = data.get("name") or ""
    caption = "".join(t.get("plain_text", "") for t in data.get("caption", []))
    return name or caption


class KanbanBoard:
    def __init__(self, client: NotionClient, config: KanbanConfig,
                 presentations: Any = None) -> None:
        self.client = client
        self.config = config
        # Injected so tests never touch the network, and lazy so that an app
        # instance that never attaches a presentation never builds one.
        self._presentations = presentations
        self._mutation_state = threading.local()
        self._provenance_locks_guard = threading.Lock()
        self._provenance_locks: dict[str, threading.Lock] = {}

    def _provenance_lock(self, page_id: str) -> threading.Lock:
        with self._provenance_locks_guard:
            return self._provenance_locks.setdefault(page_id, threading.Lock())

    def _record_update_run(self, page_id: str, run_id: str) -> None:
        """Merge one run into UpdateRunIds without duplicates or truncation."""
        with self._provenance_lock(page_id):
            for _attempt in range(4):
                page = self.client.get_page(page_id)
                props = page.get("properties", {})
                spec = props.get("UpdateRunIds")
                if not spec:
                    raise NotionError(409, "board schema is missing UpdateRunIds — POST "
                                           "/api/apps/notion/kanban/schema/ensure to add it")
                raw = extract_property_value(spec) or "[]"
                try:
                    values = json.loads(raw)
                except (TypeError, ValueError) as exc:
                    raise NotionError(409, "UpdateRunIds is not a JSON array") from exc
                if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                    raise NotionError(409, "UpdateRunIds is not a JSON string array")
                if run_id in values:
                    return
                merged = _cap_run_ids([*values, run_id])
                encoded = json.dumps(merged, separators=(",", ":"))
                self.client.patch_page(
                    page_id, {"UpdateRunIds": build_property_payload(spec.get("type", ""), encoded)})
                check = self.client.get_page(page_id).get("properties", {}).get("UpdateRunIds", {})
                try:
                    observed = json.loads(extract_property_value(check) or "[]")
                except (TypeError, ValueError):
                    observed = []
                if all(value in observed for value in merged):
                    return
            raise NotionError(409, "concurrent UpdateRunIds writes did not converge")

    def _require_db(self) -> str:
        db_id = self.config.database_id
        if not db_id:
            raise NotionError(503, "kanban_database_id is not configured — "
                                   "POST /api/apps/notion/config {\"kanban_database_id\": \"...\"}")
        return db_id

    # ── read ────────────────────────────────────────────────────────────
    def list_cards(self, *, status: str = "", source: str = "", plan_slug: str = "",
                   target_slug: str = "", repo: str = "", limit: int = 25, order: str = "created") -> dict:
        """Query the board. ``status`` is a logical key or a raw Notion option
        name; omit it for every card regardless of status.

        Sorted newest-first by default. ``order='edited'`` sorts by last edit
        instead — the monolith had no list tool at all (``_list_kanban_cards``
        existed in src/mcp/kanban.py but was never registered in its TOOLS
        list, so no agent could ever call it), so this is new surface rather
        than a port.
        """
        db_id = self._require_db()
        timestamp = "last_edited_time" if order == "edited" else "created_time"
        body: dict[str, Any] = {
            "sorts": [{"timestamp": timestamp, "direction": "descending"}],
            "page_size": max(1, min(int(limit or 25), 100)),
        }

        filters: list[dict] = []
        if status:
            schema = self.client.database_schema(db_id)
            prop_name = status_property_name(schema)
            prop_type = schema.get(prop_name, {}).get("type", "select")
            filters.append({"property": prop_name,
                            prop_type: {"equals": self.config.notion_status(status)}})
        if source:
            filters.append({"property": "Source", "rich_text": {"equals": source}})
        if plan_slug:
            filters.append({"property": "PlanSlug", "rich_text": {"equals": plan_slug}})
        if target_slug:
            filters.append({"property": "TargetSlug", "rich_text": {"equals": target_slug}})
        if repo:
            # Build the filter from the LIVE column type: a board can lack
            # Repo (migration not run yet) or hold it as a select (schema
            # repair never retypes), and Notion rejects a mismatched filter.
            repo_type = self.client.database_schema(db_id).get("Repo", {}).get("type")
            if repo_type not in ("rich_text", "select"):
                reason = ("board has no Repo property yet" if repo_type is None
                          else f"Repo property is type {repo_type!r}, not rich_text/select")
                return {"count": 0, "has_more": False, "cards": [],
                        "warning": f"repo filter not applied: {reason}"}
            filters.append({"property": "Repo", repo_type: {"equals": repo}})
        if len(filters) == 1:
            body["filter"] = filters[0]
        elif filters:
            body["filter"] = {"and": filters}

        result = self.client.query_database(db_id, body)
        return {
            "count": len(result.get("results", [])),
            "has_more": result.get("has_more", False),
            "cards": [self._summarise(p) for p in result.get("results", [])],
        }

    # Priority rank for the deterministic sweep-candidate ordering below —
    # missing/unrecognised priority sorts last, never first.
    _PRIORITY_RANK = {"High": 0, "Medium": 1, "Low": 2}

    # Scanned past this many cards, stop paginating and report truncated —
    # a full board export is a different tool, this one is a bounded sweep feed.
    _NEED_ATTENTION_SCAN_CAP = 500

    # reping=True: a Need Human card is due again once its last human ping is
    # this old (>=, not >) — the caller ticks every 6h, strict `>` would turn
    # the effective period into 18h. Cap bounds one batched Telegram send and
    # the write fan-out it triggers.
    _REPING_DUE_AFTER_S = 12 * 3600
    _REPING_CAP = 20

    # ...but a Need Human card nobody has *judged* human-only yet is left to
    # the Manager's routing matrix (architect/product-owner first) instead of
    # pinging — see _reping_is_due. That deferral is bounded: a markerless
    # card untouched for this long pings anyway, flagged fail-open, so a
    # starved card can never be suppressed forever (architect ruling, card
    # 4175bf3b-9510-81e0).
    _REPING_UNROUTED_FAILOPEN_S = 48 * 3600

    def lane_counts(self) -> dict:
        """Per-lane card counts for the Plan "Planned intake" gate.

        Pure read: pages the same In Progress + Need Human filter as
        ``list_cards_need_attention`` and counts per lane. No reping, no
        property writes, no blocker-type filter (human-only blockers count).
        ``truncated`` means the scan hit ``_NEED_ATTENTION_SCAN_CAP`` and the
        counts are a lower bound.
        """
        db_id = self._require_db()
        schema = self.client.database_schema(db_id)
        prop_name = status_property_name(schema)
        prop_type = schema.get(prop_name, {}).get("type", "select")
        running = self.config.notion_status("running")
        need_human = self.config.notion_status("need_human")
        body: dict[str, Any] = {
            "filter": {"or": [
                {"property": prop_name, prop_type: {"equals": running}},
                {"property": prop_name, prop_type: {"equals": need_human}},
            ]},
            "page_size": 100,
        }
        counts = {"in_progress": 0, "need_human": 0}
        scanned = 0
        truncated = False
        cursor: str | None = None
        while True:
            query = dict(body)
            if cursor:
                query["start_cursor"] = cursor
            result = self.client.query_database(db_id, query)
            for page in result.get("results", []):
                scanned += 1
                # The property the QUERY filtered on (a board may name it
                # "Stage"), not the literal "Status" _summarise reads.
                status = extract_property_value(
                    page.get("properties", {}).get(prop_name, {}))
                if status == need_human:
                    counts["need_human"] += 1
                elif status == running:
                    counts["in_progress"] += 1
            has_more = bool(result.get("has_more")) and bool(result.get("next_cursor"))
            if scanned >= self._NEED_ATTENTION_SCAN_CAP:
                truncated = has_more
                break
            if not has_more:
                break
            cursor = result.get("next_cursor")
        return {
            "need_human": counts["need_human"],
            "in_progress": counts["in_progress"],
            "total": counts["need_human"] + counts["in_progress"],
            "scanned": scanned,
            "truncated": truncated,
        }

    def list_cards_need_attention(self, *, limit: int = 10, reping: bool = False,
                                  offset: int = 0) -> dict:
        """Deterministic candidate list for the stale-card sweep: In Progress
        + Need Human cards, one merged ordered list, top ``limit`` (clamped
        1-25).

        Sort key, exact and in this order — do not reorder (owner-decided):
        (a) Priority — High before Medium before Low before missing/unknown;
        (b) created_time descending (most recent first);
        (c) LastSweptAt ascending, with unset/never-swept sorting first.

        No staleness filter and no run-check here — those stay agent-side
        (the Manager skill), same as the approved design on card 4115bf3b:
        this tool is pure deterministic Notion-property sorting.

        ``reping`` defaults to False and every existing caller gets exactly
        the read-only behaviour above — the side effect below is opt-in and
        reported, never silent (Kanban feature:kanban-need-human-deterministic-
        reping). When True: every Need Human card in the full scanned set
        (not just the top-``limit`` returned here — a low-priority card below
        the cut must still ping) that ``_reping_is_due`` says is due gets ONE
        batched Telegram reminder, and only cards in a confirmed-sent batch
        get LastHumanPingAt/HumanPingCount written. Never touches
        LastSweptAt, SweepBlock, or any other Manager marker — this reads
        SweepBlock, but it is a separate human-reminder channel and writes
        none of those.

        Cards held back by the human-judged gate are counted and named in
        ``reping["deferred_unrouted"]`` — suppressing a reminder is reported,
        never silent.
        """
        limit = max(1, min(int(limit), 25))
        # ``offset`` pages the SAME deterministic ordering, so a caller whose
        # first window is all back-offs/active runs can reach the cards behind
        # it (the sweep saw 10 of ~42 cards every pass and never the rest).
        offset = max(0, int(offset or 0))
        db_id = self._require_db()
        schema = self.client.database_schema(db_id)
        prop_name = status_property_name(schema)
        prop_type = schema.get(prop_name, {}).get("type", "select")
        need_human_status = self.config.notion_status("need_human")
        body: dict[str, Any] = {
            "filter": {"or": [
                {"property": prop_name, prop_type: {"equals": self.config.notion_status("running")}},
                {"property": prop_name, prop_type: {"equals": need_human_status}},
            ]},
            "page_size": 100,
        }

        pages: list[dict] = []
        truncated = False
        cursor: str | None = None
        while True:
            query = dict(body)
            if cursor:
                query["start_cursor"] = cursor
            result = self.client.query_database(db_id, query)
            pages.extend(result.get("results", []))
            has_more = bool(result.get("has_more")) and bool(result.get("next_cursor"))
            if len(pages) >= self._NEED_ATTENTION_SCAN_CAP:
                pages = pages[: self._NEED_ATTENTION_SCAN_CAP]
                truncated = has_more
                break
            if not has_more:
                break
            cursor = result.get("next_cursor")

        cards = []
        due: list[dict] = []
        deferred: list[dict] = []
        for page in pages:
            props = page.get("properties", {})
            last_swept_at = (extract_property_value(props["LastSweptAt"])
                             if "LastSweptAt" in props else None)
            last_human_ping_at = (extract_property_value(props["LastHumanPingAt"])
                                  if "LastHumanPingAt" in props else None)
            human_ping_count = (extract_property_value(props["HumanPingCount"])
                                if "HumanPingCount" in props else None)
            sweep_block = (extract_property_value(props["SweepBlock"])
                           if "SweepBlock" in props else None)
            # The board's own QA verdict, read the same tolerant way as the
            # markers above. Card 4175bf3b-9510-8191: an In Progress card
            # carrying QAStatus=need_human is a verdict somebody recorded and
            # nobody enacted — the Manager's Priority check needs that signal
            # from the CARD, because its other source (a list_runs scan for
            # flow_needs_human) saturates its 300-row window at ~11h and is
            # structurally blind to anything older. Purely additive: this tool
            # stays deterministic property-sorting, and what the signal MEANS
            # is the Manager's call, not this function's.
            qa_status = (extract_property_value(props["QAStatus"])
                         if "QAStatus" in props else None)
            card = self._summarise(page)
            card["last_swept_at"] = last_swept_at
            card["last_human_ping_at"] = last_human_ping_at
            card["human_ping_count"] = human_ping_count
            card["sweep_block"] = sweep_block
            card["qa_status"] = qa_status
            cards.append(card)
            if card["status"] == need_human_status and self._reping_ping_age_ok(last_human_ping_at):
                # Old enough to ping again — but only cards the Manager has
                # actually judged human-only (or starved past the fail-open)
                # go in the batch. The rest are the Manager's to route.
                if self._reping_is_due(card):
                    due.append(card)
                else:
                    deferred.append(card)

        cards.sort(key=self._need_attention_sort_key)
        window = cards[offset:offset + limit]
        result = {
            "count": len(window),
            "cards": window,
            "scanned": len(pages),
            "truncated": truncated,
            "offset": offset,
            "next_offset": offset + limit if offset + limit < len(cards) else None,
        }
        if reping:
            reping_result, re_pinged = self._run_reping(due, schema)
            # Set here rather than inside _run_reping so it is present on
            # every one of that method's degraded-return shapes too: a
            # suppressed card must be reported even on a pass that sent
            # nothing at all.
            reping_result["deferred_unrouted"] = {
                "count": len(deferred),
                "page_ids": [card["page_id"] for card in deferred],
            }
            result["re_pinged"] = re_pinged
            result["reping"] = reping_result
        return result

    def _reping_ping_age_ok(self, last_human_ping_at: str | None) -> bool:
        """Half of the due rule: has it been long enough since the last human
        ping. Unset (never pinged) qualifies."""
        ping_instant = _parse_instant(last_human_ping_at)
        if ping_instant is None:
            return True
        age_s = (_now_utc() - ping_instant).total_seconds()
        return age_s >= self._REPING_DUE_AFTER_S

    def _reping_human_judged(self, sweep_block: str | None) -> bool:
        """Has the Manager itself concluded this card is human-only.

        The two SweepBlock markers that mean exactly that — ``routed-human``
        (routing-matrix destination 4) and ``escalated`` (the N=3 third-rule
        backstop) — are written at the one moment an agent decided only a
        human can act. Anything else, including a malformed stamp, is treated
        as absent/not-judged, the same parse-fail-is-absent rule the Manager
        skill applies to SweepBlock itself.

        ``<detail>`` is free text and may legitimately contain a ``|``, so the
        shape check is "at least the four fields", not "exactly four" — a
        pipe in the detail must not silently un-arm a human's reminder.
        """
        parts = (sweep_block or "").strip().split("|")
        if len(parts) < 4:
            return False
        return parts[0].strip() == "routed-human" or parts[1].strip() == "escalated"

    def _reping_failopen_reason(self, card: dict) -> str | None:
        """Why an unjudged card is being pinged anyway, or None if it isn't.

        Two distinct reasons, labelled distinctly because they say different
        things to whoever reads the reminder: the card really has gone
        ``_REPING_UNROUTED_FAILOPEN_S`` without an edit, or its edit time
        couldn't be read at all — in which case the backstop can't be
        evaluated and errs toward pinging, which is the direction it exists
        to fail in. Only the first means "nothing has happened here in 48h".
        """
        edited_instant = _parse_instant(card.get("last_edited_time"))
        if edited_instant is None:
            return "unrouted, edit time unreadable — fail-open"
        if (_now_utc() - edited_instant).total_seconds() >= self._REPING_UNROUTED_FAILOPEN_S:
            return "unrouted ≥48h — fail-open"
        return None

    def _reping_is_due(self, card: dict) -> bool:
        """Whether one Need Human card should be in this pass's ping batch.

        Due = the last human ping is old enough (unset or >=12h) AND some
        agent has already judged the card human-only (``_reping_human_judged``)
        — an unjudged card is left to the Manager's routing matrix, which
        tries architect/product-owner before concluding a human is needed.

        Fail-open: an unjudged card pings anyway for either reason
        ``_reping_failopen_reason`` gives. Note that the ping's own
        LastHumanPingAt write resets Notion's last_edited_time, which is what
        keeps the 48h case self-limiting — the next fail-open needs another
        48h of real silence (architect ruling, card 4175bf3b-9510-81e0).
        """
        if not self._reping_ping_age_ok(card.get("last_human_ping_at")):
            return False
        if self._reping_human_judged(card.get("sweep_block")):
            return True
        return self._reping_failopen_reason(card) is not None

    def _run_reping(self, due: list[dict], schema: dict) -> tuple[dict, list[dict]]:
        """Send one batched Telegram reminder for ``due`` Need Human cards,
        then — only once that send is confirmed — stamp LastHumanPingAt/
        HumanPingCount on the cards actually sent. Never raises: every
        failure mode (no schema, no apmt relay, a failed send, a failed
        per-card write) degrades to a reported ``reping`` dict instead."""
        if "LastHumanPingAt" not in schema or "HumanPingCount" not in schema:
            return ({"due": len(due), "pinged": 0, "send_ok": False, "write_failed": [],
                     "skipped": "LastHumanPingAt/HumanPingCount not in board schema"}, [])
        if not due:
            return ({"due": 0, "pinged": 0, "send_ok": True, "write_failed": []}, [])

        reping_truncated = len(due) > self._REPING_CAP
        batch = due[: self._REPING_CAP]
        extra = {"reping_truncated": True} if reping_truncated else {}

        lines = []
        for card in batch:
            count = (card.get("human_ping_count") or 0) + 1
            edited = card.get("last_edited_time") or "unknown"
            # A card in this batch is either human-judged or it got here on
            # a fail-open — say which, and which fail-open, so a reminder
            # nobody routed doesn't read like one an agent deliberately
            # escalated, and an unreadable timestamp doesn't read as 48h of
            # genuine silence.
            reason = (None if self._reping_human_judged(card.get("sweep_block"))
                      else self._reping_failopen_reason(card))
            lines.append(f"• {card['title']} — {card['url']} "
                         f"(ping #{count}, last edited {edited})"
                         f"{f' ({reason})' if reason else ''}")
        title = f"⏰ {len(batch)} card(s) still waiting on you"

        try:
            sent = apmt.send_sysadmin_report(
                title, "\n".join(lines) + "\n\nTo answer, send /pending to this bot and select the card. If you received a "
                "separate Telegram question link, you can use it too. "
                "A card comment starting with `Answer:` also answers it, but only when a person "
                "(not an integration) writes it on a board connected with its own Notion token; "
                "any other comment is only a note and does not unblock the agent.")
        except apmt.ApmtNotConfigured as exc:
            return ({"due": len(due), "pinged": 0, "send_ok": False, "write_failed": [],
                     "skipped": str(exc), **extra}, [])
        except apmt.ApmtSyncError as exc:
            return ({"due": len(due), "pinged": 0, "send_ok": False, "write_failed": [],
                     "error": str(exc), **extra}, [])

        if not sent.get("ok"):
            return ({"due": len(due), "pinged": 0, "send_ok": False, "write_failed": [],
                     "error": f"telegram-report relay reported no send: {sent}", **extra}, [])

        re_pinged: list[dict] = []
        write_failed: list[dict] = []
        now_iso = _now_utc().isoformat()
        at_type = schema.get("LastHumanPingAt", {}).get("type", "date")
        count_type = schema.get("HumanPingCount", {}).get("type", "number")
        for card in batch:
            count = (card.get("human_ping_count") or 0) + 1
            # One PATCH carrying both properties, not two separate
            # set_property calls: if LastHumanPingAt alone landed and
            # HumanPingCount didn't, the next call would see a fresh
            # LastHumanPingAt and treat the card as not-due for up to 12h —
            # silently swallowing the very retry write_failed exists to
            # signal (code review finding, PR #9).
            try:
                payload = {
                    "LastHumanPingAt": build_property_payload(at_type, now_iso),
                    "HumanPingCount": build_property_payload(count_type, count),
                }
                self.client.patch_page(card["page_id"], payload)
            except (NotionError, ValueError) as exc:
                log.warning("reping: write failed for %s: %s", card["page_id"], exc)
                write_failed.append({"page_id": card["page_id"], "error": str(exc)})
                continue
            re_pinged.append({"page_id": card["page_id"], "title": card["title"],
                              "ping_count": count})

        return ({"due": len(due), "pinged": len(re_pinged), "send_ok": True,
                 "write_failed": write_failed, **extra}, re_pinged)

    def _need_attention_sort_key(self, card: dict) -> tuple:
        priority_rank = self._PRIORITY_RANK.get(card.get("priority"), 3)
        created_instant = _parse_instant(card.get("created_time"))
        # Negated so descending creation order falls out of an ascending sort.
        created_key = -created_instant.timestamp() if created_instant else 0.0
        swept_instant = _parse_instant(card.get("last_swept_at"))
        # None (never swept) sorts before any real instant.
        swept_key = (0, 0.0) if swept_instant is None else (1, swept_instant.timestamp())
        return (priority_rank, created_key, swept_key)

    def _summarise(self, page: dict) -> dict:
        props = page.get("properties", {})

        def val(name: str):
            return extract_property_value(props[name]) if name in props else None

        schema_status = val("Status")
        return {
            "page_id": page.get("id", ""),
            "title": page_title(page),
            "status": schema_status,
            "priority": val("Priority"),
            "source": val("Source"),
            "agent_slug": val("AgentSlug"),
            # The monolith's dispatch path read WorkflowSlug as the alternative
            # to AgentSlug. Boards without the property just get None — but a
            # summary that silently omits it makes a workflow card look like an
            # undispatchable one to anything reading this shape.
            "workflow_slug": val("WorkflowSlug"),
            "target_slug": val("TargetSlug"),
            "plan_slug": val("PlanSlug"),
            "repo": val("Repo"),
            "finding_key": val("FindingKey"),
            "tags": val("Tags"),
            # ParentCard is a relation (list-typed) even though the write
            # seam enforces single-parent — take the first id, or None.
            "parent_card": (val("ParentCard") or [None])[0],
            "child_cards": val("ChildCards"),
            "occurrence_count": val("OccurrenceCount"),
            "created_time": page.get("created_time"),
            "last_edited_time": page.get("last_edited_time"),
            "url": page.get("url", ""),
        }

    def get_card(self, page_id: str, *, include_body: bool = False,
                 include_comments: bool = False) -> dict:
        """One card. The summary is properties only — the *content* of a card
        on this board lives in its page body and its comment thread, so both
        are opt-in extras rather than always-on: they cost one paginated
        block fetch and one comments fetch each, and most callers only want
        the properties.

        Anything dispatching an agent from a card wants both — the task
        description is the body, and the history that makes it make sense is
        the comments.
        """
        card = self._summarise(self.client.get_page(page_id))
        if include_body or include_comments:
            # Imported here, not at module scope: sync.py imports this module,
            # so a top-level import back into it is a cycle.
            from ..sync import _blocks_to_md, _card_comments_md, _get_block_children
            if include_body:
                try:
                    blocks = _get_block_children(self.client, page_id)
                    card["body_md"] = _blocks_to_md(self.client, blocks)
                except NotionError as exc:
                    log.warning("kanban: could not read body of %s: %s", page_id, exc)
                    card["body_md"] = ""
            if include_comments:
                card["comments_md"] = _card_comments_md(self.client, page_id)
        return card

    def get_properties(self, page_id: str, names: list[str] | None = None) -> dict:
        props = self.client.get_page(page_id).get("properties", {})
        if names:
            props = {k: v for k, v in props.items() if k in names}
        return {k: extract_property_value(v) for k, v in props.items()}

    # ── write ───────────────────────────────────────────────────────────
    @_tracked_mutation
    def set_property(self, page_id: str, property_name: str, value: Any) -> dict:
        # Coerce first — everything downstream (the CheckHint linter, the
        # payload builder, and the value echoed back below) must see the
        # real value, not a transport-stringified "false"/"null" that would
        # make this method both write and report the wrong thing.
        value = coerce_transport_value(value)
        if property_name in _PROVENANCE_PROPERTIES:
            return {"ok": False, "error": f"{property_name} is managed server-side and cannot be set directly"}
        if property_name == "CheckHint" and isinstance(value, str) and value.strip():
            risks = lint_check_hint(value)
            if risks:
                return {"ok": False,
                        "error": "check_hint risks a false-green (tooling:checkhint-false-green-on-missing-target)",
                        "reasons": risks,
                        "hint": "rewrite so a missing/unreachable target fails closed (exit non-zero), "
                                "not so it exits 0 by never actually checking"}
        # No `value.strip()` guard here (unlike CheckHint above): an empty or
        # whitespace-only write is exactly the case lint_deploy_component/
        # lint_deploy_to_version themselves flag as a risk ("is empty — ...
        # treats an empty value as invalid, not pending") — skipping the
        # linter on falsy input would make that branch unreachable and let
        # an agent blank one of these fields straight past the fail-closed
        # check the whole lint exists for. `value is None` (an explicit
        # clear, per this method's own "pass null to clear" contract) still
        # bypasses it — clearing is a deliberate reset, not a malformed write.
        if property_name in _DEPLOY_LINTERS and isinstance(value, str):
            risks = _DEPLOY_LINTERS[property_name](value)
            if risks:
                return {"ok": False,
                        "error": f"{property_name} risks landing on kanban_check_deployed "
                                 "as permanently invalid",
                        "reasons": risks}
        db_id = self._require_db()
        schema = self.client.database_schema(db_id)
        spec = schema.get(property_name)
        if not spec:
            return {"ok": False,
                    "error": f"unknown property '{property_name}' — not in the board schema",
                    "available": sorted(schema.keys())}
        try:
            payload = build_property_payload(spec.get("type", ""), value)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        self.client.patch_page(page_id, {property_name: payload})
        return {"ok": True, "page_id": page_id, "property": property_name, "value": value}

    @_tracked_mutation
    def add_comment(self, page_id: str, text: str) -> dict:
        """Post a comment, chunked to Notion's rich_text limit.

        The monolith prefixed every comment with an agents-platform run
        byline (``**agent_slug** — [run_id](url)``), resolved by querying
        ``/api/runs?notion_task_id=``. That lookup is agents-platform-only, so
        it is dropped here rather than faked — a caller that wants a byline
        can just put one in ``text``.
        """
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "text is required"}
        rich_text = text_to_rich_text(text)
        if not rich_text:
            return {"ok": False, "error": "text produced no content"}
        self.client.post_comment(page_id, rich_text)
        return {"ok": True, "page_id": page_id}

    @_tracked_mutation
    def attach_file(self, page_id: str, file_path: str, caption: str = "") -> dict:
        """Upload a local file and append it to a page as a block.

        Works against any Notion page the integration can see, not just a
        Kanban card — ``page_id`` is taken as given, nothing here is
        board-specific. The upload goes straight to Notion from this
        process; the monolith proxied the bytes through an awserv route
        instead. The block type is chosen from the extension — an image
        renders inline, a PDF gets a viewer, everything else becomes a
        download chip.

        ``file_path`` is read from this container's filesystem, so it has to
        be a path this app can actually see: ``.tmp/`` and the mapped folders
        are shared, a path inside another app's container is not.
        """
        file_path = (file_path or "").strip()
        if not file_path:
            return {"ok": False, "error": "file_path is required"}
        if not os.path.isabs(file_path):
            return {"ok": False, "error": f"file_path must be absolute, got '{file_path}'"}
        if not os.path.isfile(file_path):
            return {"ok": False, "error": (
                f"no such file: {file_path} — note this reads the aw-workspace "
                "filesystem, not the caller's")}

        with open(file_path, "rb") as fh:
            content = fh.read()
        if not content:
            return {"ok": False, "error": f"{file_path} is empty — nothing to attach"}

        filename = os.path.basename(file_path)
        upload_id = self.client.upload_file(filename, content)
        media_type = notion_media_type(filename)
        self.client.append_blocks(page_id, [{
            "object": "block",
            "type": media_type,
            media_type: {"type": "file_upload",
                         "file_upload": {"id": upload_id},
                         "caption": text_to_rich_text(caption) if caption else []},
        }])
        return {"ok": True, "page_id": page_id, "filename": filename,
                "bytes": len(content), "block_type": media_type,
                "file_upload_id": upload_id}

    @_tracked_mutation
    def delete_block(self, page_id: str, block_id: str = "", match: str = "") -> dict:
        """Remove a block — either directly by ``block_id``, or by matching
        a top-level file/pdf/image block's filename/caption on ``page_id``
        when the caller only has that (the common case after
        ``attach_file``/``upload_file_to_page``, which never hand back a
        block_id).

        Archives rather than hard-deletes — see ``NotionClient.delete_block``.
        """
        block_id = (block_id or "").strip()
        if not block_id:
            match = (match or "").strip()
            if not match:
                return {"ok": False, "error": "pass either block_id or match (a filename/caption substring)"}
            if not page_id:
                return {"ok": False, "error": "page_id is required when matching by filename/caption"}
            # Imported here, not at module scope: sync.py imports this module,
            # so a top-level import back into it is a cycle.
            from ..sync import _get_block_children
            needle = match.lower()
            candidates = [
                b for b in _get_block_children(self.client, page_id)
                if b.get("type") in ("file", "pdf", "image")
                and needle in _file_block_label(b).lower()
            ]
            if not candidates:
                return {"ok": False, "error": f"no file/pdf/image block on {page_id} matches '{match}'"}
            if len(candidates) > 1:
                return {"ok": False,
                        "error": f"'{match}' matches {len(candidates)} blocks — be more specific or pass block_id directly",
                        "candidates": [{"block_id": b["id"], "label": _file_block_label(b)} for b in candidates]}
            block_id = candidates[0]["id"]

        self.client.delete_block(block_id)
        return {"ok": True, "page_id": page_id, "block_id": block_id}

    @property
    def presentations(self):
        if self._presentations is None:
            from ..presentations import PresentationsClient
            self._presentations = PresentationsClient()
        return self._presentations

    @_tracked_mutation
    def attach_presentation(self, page_id: str, presentation_id: str) -> dict:
        """Attach a presentation to a card as a PNG *and* a live share link.

        Both, not either: the export is a static snapshot that goes stale the
        next time the deck is edited, and the link stays current but shows
        nothing in the card preview. The monolith made the same call.

        A failure to mint the share link does not sink the attachment — the
        image is the part someone actually looks at, so a workspace with no
        published URL still gets a usable card, with ``shared`` false saying
        why.
        """
        presentation_id = (presentation_id or "").strip()
        if not presentation_id:
            return {"ok": False, "error": "presentation_id is required"}

        from ..presentations import PresentationsUnavailable
        try:
            png_path, title = self.presentations.export_png(presentation_id)
        except PresentationsUnavailable as exc:
            return {"ok": False, "error": f"could not export the presentation — {exc}"}

        attached = self.attach_file(page_id, png_path)
        if not attached.get("ok"):
            return attached

        url = ""
        share_error = ""
        try:
            url = self.presentations.share_url(presentation_id)
        except PresentationsUnavailable as exc:
            share_error = str(exc)

        if url:
            self.client.append_blocks(page_id, [{
                "object": "block",
                "type": "bookmark",
                "bookmark": {"url": url, "caption": text_to_rich_text(
                    f"Presentation: {title} ({presentation_id})")},
            }])

        result = {**attached, "presentation_id": presentation_id, "title": title,
                  "shared": bool(url)}
        if url:
            result["presentation_url"] = url
        else:
            result["note"] = share_error or (
                "Image attached, but no share link: this workspace has no published "
                "URL, so any link written here would not resolve from Notion.")
        return result

    @_tracked_mutation
    def move_card(self, page_id: str, status: str, comment: str = "") -> dict:
        """Move a card's status, posting ``comment`` first if given.

        ``need_human`` requires a comment — same guard as the monolith. A
        card parked for a human with no explanation of *what* the human is
        supposed to decide is the failure this rule exists to prevent.
        """
        if not status:
            return {"ok": False, "error": "status is required"}
        logical = status.strip()
        if logical == "need_human" and not (comment or "").strip():
            return {"ok": False,
                    "error": "status='need_human' requires a comment explaining the problem, "
                             "the options you see, and what needs to be decided"}

        db_id = self._require_db()
        schema = self.client.database_schema(db_id)
        prop_name = status_property_name(schema)
        prop_type = schema.get(prop_name, {}).get("type", "select")
        notion_status = self.config.notion_status(logical)

        commented = False
        if (comment or "").strip():
            commented = self.add_comment(page_id, comment).get("ok", False)

        self.client.patch_page(
            page_id, {prop_name: build_property_payload(prop_type, notion_status)})
        # Every move, not only Need Human: AP-MT re-reads the card and releases a
        # stale escalation when the card left Need Human (card 4365bf3b).
        _notify_need_human(page_id, current_run_id())
        return {"ok": True, "page_id": page_id, "status": notion_status,
                "comment_posted": commented,
                "note": "Status updated in Notion. Dispatching an agent run on 'ready' is "
                        "agents-platform's job and is not wired into this app."}

    @_tracked_mutation
    def set_qa_status(self, page_id: str, status: str, comment: str = "") -> dict:
        """QA verdict: stamp ``QAStatus`` when the board has it, then move.

        Without a ``page_id`` the caller has no card — the monolith returned a
        soft ok so QA agents could call it unconditionally at the end of every
        review. Same here.
        """
        if not status:
            return {"ok": False, "error": "status is required"}
        if not page_id:
            return {"ok": True, "page_id": None, "status": status,
                    "comment": comment or None,
                    "note": "No page_id — verdict recorded for this run only, nothing "
                            "persisted to Notion. Call again with page_id if this work is "
                            "later tied to a Kanban card."}
        stamped = self.set_property(page_id, "QAStatus", status)
        moved = self.move_card(page_id, status, comment)
        return {"ok": moved.get("ok", False), "page_id": page_id, "status": status,
                "qa_status_stamped": stamped.get("ok", False), "move": moved}

    @_tracked_mutation
    def set_blocker(self, page_id: str, comment: str) -> dict:
        """Blocked mid-task → comment + move to need_human.

        The monolith also pinged Frederico on Telegram from here. That
        notification is the Agents Platform bot's, so the card move is all
        this app can honestly do — said plainly in the response rather than
        left for the caller to assume.
        """
        if not (comment or "").strip():
            return {"ok": False, "error": "comment is required — say what's blocking you, "
                                          "what you tried, and what would unblock it"}
        result = self.move_card(page_id, "need_human", f"🚧 Blocker\n\n{comment.strip()}")
        result["note"] = ("Card moved to Need Human. No Telegram ping was sent — that "
                          "notification belongs to agents-platform, not this app.")
        return result

    # ── create ──────────────────────────────────────────────────────────
    @_tracked_mutation
    def create_card(self, *, title: str, finding_key: str = "", priority: str = "Medium",
                    agent_slug: str = "", target_slug: str = "", plan_slug: str = "", repo: str = "",
                    input_text: str = "", check_hint: str = "", description: str = "",
                    plan: str = "", source: str = "", tags: list[str] | None = None,
                    parent_card: str = "") -> dict:
        """Create a card, or bump the existing one with the same
        ``finding_key`` (dedup + occurrence counting + regression detection,
        all ported from the monolith's ``create_task_endpoint``).

        ``parent_card`` links this card to its parent via the native
        ParentCard<->ChildCards Notion Relation — a no-op when empty, or
        when the board lacks the property. The dedup bump path below does
        NOT re-parent a re-detected finding; it keeps its original parent
        even if a later create passes a different one.

        Unlike the monolith this never validates ``target_slug`` against
        agents-platform and never dispatches a run — see the module docstring.
        """
        title = (title or "").strip()
        if not title:
            return {"ok": False, "error": "title is required"}
        if check_hint.strip():
            risks = lint_check_hint(check_hint)
            if risks:
                return {"ok": False,
                        "error": "check_hint risks a false-green (tooling:checkhint-false-green-on-missing-target)",
                        "reasons": risks,
                        "hint": "rewrite so a missing/unreachable target fails closed (exit non-zero), "
                                "not so it exits 0 by never actually checking"}
        db_id = self._require_db()
        tags = tags or []
        input_text = input_text or f"Execute task: {title}"
        today = _today()

        existing = self._find_by_finding_key(db_id, finding_key) if finding_key else None
        if existing:
            return self._bump_existing(existing, plan=plan, today=today)

        schema = self.client.database_schema(db_id)
        if current_run_id():
            missing = sorted(_PROVENANCE_PROPERTIES.difference(schema))
            if missing:
                return {"ok": False, "error": (
                    "board schema is missing managed provenance properties: "
                    + ", ".join(missing) + ". The app adds them automatically on "
                    "activate/config change; to repair now, POST "
                    "/api/apps/notion/kanban/schema/ensure (?dry_run=true to preview)."),
                    "hint": "POST /api/apps/notion/kanban/schema/ensure"}
        status_prop = status_property_name(schema)
        status_type = schema.get(status_prop, {}).get("type", "select")
        title_prop = next((n for n, s in schema.items() if s.get("type") == "title"), "Name")

        properties: dict[str, Any] = {
            title_prop: {"title": [{"text": {"content": title}}]},
            status_prop: build_property_payload(
                status_type, self.config.notion_status("backlog")),
        }
        # Only write properties the board actually has — the monolith wrote a
        # fixed set and 400'd against any board shaped even slightly
        # differently.
        optional = {
            "Priority": _PRIORITY_MAP.get(priority, "Medium"),
            "Source": source or "",
            "TargetSlug": target_slug or "",
            "PlanSlug": plan_slug or "",
            "Repo": repo or "",
            "AgentSlug": agent_slug or "",
            "FindingKey": finding_key or "",
            "CheckHint": (check_hint or "")[:500],
            "OccurrenceCount": 1,
            "LastSeenAt": today,
            "Tags": tags[:5] if tags else None,
            "ParentCard": parent_card or "",
            "CreateRunId": current_run_id(),
            "UpdateRunIds": "[]" if current_run_id() else "",
        }
        for name, value in optional.items():
            if name not in schema or value in ("", None, []):
                continue
            try:
                properties[name] = build_property_payload(schema[name].get("type", ""), value)
            except ValueError:
                log.warning("kanban: skipping property %r — unsupported type %r",
                            name, schema[name].get("type"))

        children: list[dict] = []
        if description:
            children.append({"object": "block", "type": "callout", "callout": {
                "rich_text": [{"type": "text", "text": {"content": description[:2000]}}],
                "icon": {"type": "emoji", "emoji": "🔍"},
                "color": "yellow_background",
            }})
        children.append(heading_block("🎯 Instructions for the Executor"))
        children.extend(paragraph_blocks(input_text))
        if plan:
            children.append(heading_block("📋 Analysis & Execution Plan"))
            children.extend(paragraph_blocks(plan))

        page = self.client.create_page(
            {"parent": {"database_id": db_id}, "properties": properties, "children": children})
        return {"ok": True, "page_id": page.get("id", ""), "url": page.get("url", ""),
                "is_new": True, "occurrence_count": 1,
                "status": self.config.notion_status("backlog"),
                "approval_sent": False,
                "note": "Card created in Backlog. No Telegram approval was sent and no run "
                        "was dispatched — both belong to agents-platform, not this app."}

    # ── QA findings ─────────────────────────────────────────────────────
    @_tracked_mutation
    def record_qa_findings(self, *, target_slug: str, page_id: str, revision: str,
                           findings: list[dict], summary: str = "") -> dict:
        """Post QA findings to the target's single findings card.

        One card per target, keyed ``qa-findings:<target_slug>``: created in
        Backlog on the first finding, reused afterwards. A card already in
        Done or archived is reopened to Backlog, since new findings are new
        work for a human to triage. Each QA pass appends a section to the
        card body: a line linking the tested card, then one unchecked to-do
        per finding so a reviewer can tick them off in Notion.

        The card is tagged ``qa-findings`` and is never dispatched from here;
        deciding what to fix stays with a human.
        """
        target_slug = (target_slug or "").strip()
        revision = (revision or "").strip()
        if not target_slug:
            return {"ok": False, "error": "target_slug is required (findings are filed per target)"}
        clean: list[dict] = []
        for raw in findings or []:
            if not isinstance(raw, dict):
                continue
            title = str(raw.get("title") or "").strip()
            evidence = str(raw.get("evidence") or "").strip()
            if title and evidence:
                clean.append({"title": title[:300], "evidence": evidence[:1200],
                              "severity": str(raw.get("severity") or "minor").strip().lower()[:20]})
        if not clean:
            return {"ok": False, "error": "at least one finding with a title and evidence is required"}

        origin = self.get_card(page_id) if page_id else {}
        origin_title = origin.get("title") or page_id or "(no card)"
        origin_url = origin.get("url") or ""
        origin_ref = f"[{origin_title}]({origin_url})" if origin_url else origin_title

        created = self.create_card(
            title=f"QA findings: {target_slug}", finding_key=f"{QA_FINDINGS_KEY_PREFIX}{target_slug}",
            target_slug=target_slug, source="qa", tags=[QA_FINDINGS_TAG], priority="Medium",
            input_text=("Triage card, not a work order. Review each unchecked item, decide "
                        "whether to fix it, open a card for it, or dismiss it, then tick it. "
                        "Do not dispatch an agent on this card."),
            description=f"Findings QA reproduced against target {target_slug}.")
        if not created.get("ok"):
            return created
        findings_id = created["page_id"]
        reopened = False
        if created.get("skipped"):  # archived: new findings reopen it
            reopened = bool(self.move_card(findings_id, "backlog").get("ok"))
        elif created.get("regression"):
            reopened = True

        header = (f"{_today()} · {origin_ref}" + (f" · revision {revision}" if revision else "")
                  + (f"\n{summary.strip()}" if summary.strip() else ""))
        blocks: list[dict] = [{"object": "block", "type": "paragraph",
                               "paragraph": {"rich_text": text_to_rich_text(header)}}]
        for f in clean:
            text = f"[{f['severity']}] {f['title']}: {f['evidence']} ({origin_ref})"
            blocks.append({"object": "block", "type": "to_do",
                           "to_do": {"rich_text": text_to_rich_text(text), "checked": False}})
        self.client.append_blocks(findings_id, blocks)
        return {"ok": True, "findings_page_id": findings_id, "findings_url": created.get("url", ""),
                "is_new": bool(created.get("is_new")), "reopened": reopened,
                "added": len(clean), "origin_page_id": page_id}

    def _find_by_finding_key(self, db_id: str, finding_key: str) -> dict | None:
        try:
            result = self.client.query_database(db_id, {
                "filter": {"property": "FindingKey", "rich_text": {"equals": finding_key}},
                "page_size": 1,
            })
        except NotionError as exc:
            # A board without a FindingKey property can't dedup; that's a
            # degraded create, not a failure.
            log.warning("kanban: dedup query failed for finding_key=%s: %s", finding_key, exc)
            return None
        results = result.get("results", [])
        return results[0] if results else None

    def _bump_existing(self, page: dict, *, plan: str, today: str) -> dict:
        page_id = page["id"]
        props = page.get("properties", {})
        current_status = extract_property_value(props.get("Status", {})) or ""

        if current_status == self.config.notion_status("archived"):
            return {"ok": True, "page_id": page_id, "is_new": False, "skipped": True,
                    "reason": "archived", "url": page.get("url", "")}

        occ = (props.get("OccurrenceCount", {}).get("number") or 0) + 1
        is_regression = current_status == self.config.notion_status("done")

        patch: dict[str, Any] = {}
        if "OccurrenceCount" in props:
            patch["OccurrenceCount"] = {"number": occ}
        if "LastSeenAt" in props:
            patch["LastSeenAt"] = {"date": {"start": today}}
        if is_regression and "Status" in props:
            patch["Status"] = build_property_payload(
                props["Status"].get("type", "select"), self.config.notion_status("backlog"))
        if patch:
            self.client.patch_page(page_id, patch)

        note = " ⚠ REGRESSION" if is_regression else ""
        blocks: list[dict] = [{"object": "block", "type": "callout", "callout": {
            "rich_text": [{"type": "text", "text": {
                "content": f"🔁 Re-detected on {today}{note} (occurrence #{occ})"}}],
            "icon": {"type": "emoji", "emoji": "🔁"},
            "color": "orange_background" if is_regression else "gray_background",
        }}]
        if plan:
            blocks.append(heading_block(f"📋 Plan — {today}"))
            blocks.extend(paragraph_blocks(plan))
        self.client.append_blocks(page_id, blocks)

        return {"ok": True, "page_id": page_id, "url": page.get("url", ""), "is_new": False,
                "occurrence_count": occ, "regression": is_regression,
                "status": self.config.notion_status("backlog") if is_regression else current_status}


__all__ = ["KanbanBoard", "split_text_blocks"]
