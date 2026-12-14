"""Kanban board coverage — the ported half of agentic-workspace's
notion_kanban.py / kanban_manager.py / mcp/kanban.py.

Every Notion call goes through NotionClient.request, so a fake client that
records requests and replays canned responses covers the whole surface
without touching the network.

Run: .venv/aw/bin/python -m pytest tests/test_kanban.py
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from notion_app.kanban import cards as cards_mod  # noqa: E402
from notion_app.kanban.cards import KanbanBoard  # noqa: E402
from notion_app.kanban.client import (  # noqa: E402
    NotionError,
    build_property_payload,
    coerce_transport_value,
    extract_property_value,
    page_title,
    split_text_blocks,
    status_property_name,
    text_to_rich_text,
)
from notion_app.kanban.config import DEFAULT_STATUSES, KanbanConfig  # noqa: E402
from notion_app.kanban.provenance import caller_run  # noqa: E402
from notion_app.mcp import http_handler  # noqa: E402

DB_ID = "3645bf3b-9510-80d9-af78-d085fc94d571"

SCHEMA = {
    "Name": {"type": "title"},
    "Status": {"type": "select"},
    "Priority": {"type": "select"},
    "Source": {"type": "rich_text"},
    "FindingKey": {"type": "rich_text"},
    "TargetSlug": {"type": "rich_text"},
    "PlanSlug": {"type": "rich_text"},
    "Repo": {"type": "rich_text"},
    "ParentCard": {"type": "relation"},
    "ChildCards": {"type": "relation"},
    "AgentSlug": {"type": "select"},
    "CheckHint": {"type": "rich_text"},
    "OccurrenceCount": {"type": "number"},
    "LastSeenAt": {"type": "date"},
    "Tags": {"type": "multi_select"},
    "is_live": {"type": "checkbox"},
    "DeployEnv": {"type": "select"},
    "DeployComponent": {"type": "rich_text"},
    "DeployWorkspaces": {"type": "multi_select"},
    "DeployToVersion": {"type": "rich_text"},
    "DeployFromVersion": {"type": "rich_text"},
    "DeployCheckResult": {"type": "rich_text"},
    "LastDeployCheckAt": {"type": "date"},
}

SCHEMA_WITH_PROVENANCE = {
    **SCHEMA,
    "CreateRunId": {"type": "rich_text"},
    "UpdateRunIds": {"type": "rich_text"},
}


def _page(page_id="page-1", title="A card", status="Backlog", occ=1):
    return {
        "id": page_id,
        "url": f"https://notion.so/{page_id}",
        "created_time": "2026-08-12T16:02:00.000Z",
        "last_edited_time": "2026-08-12T16:02:00.000Z",
        "properties": {
            "Name": {"type": "title", "title": [{"plain_text": title}]},
            "Status": {"type": "select", "select": {"name": status}},
            "Priority": {"type": "select", "select": {"name": "High"}},
            "OccurrenceCount": {"type": "number", "number": occ},
            "Tags": {"type": "multi_select", "multi_select": [{"name": "resilience"}]},
        },
    }


def _need_attention_page(page_id, *, priority="High", status="In Progress",
                         created="2026-11-10T10:00:00.000Z", last_swept_at=None,
                         last_human_ping_at=None, human_ping_count=None,
                         sweep_block=None, last_edited=None):
    props: dict = {
        "Name": {"type": "title", "title": [{"plain_text": page_id}]},
        "Status": {"type": "select", "select": {"name": status}},
        "Priority": {"type": "select", "select": {"name": priority} if priority else None},
    }
    if last_swept_at is not None:
        props["LastSweptAt"] = {"type": "date", "date": {"start": last_swept_at}}
    if last_human_ping_at is not None:
        props["LastHumanPingAt"] = {"type": "date", "date": {"start": last_human_ping_at}}
    if human_ping_count is not None:
        props["HumanPingCount"] = {"type": "number", "number": human_ping_count}
    if sweep_block is not None:
        props["SweepBlock"] = {"type": "rich_text",
                               "rich_text": [{"plain_text": sweep_block}]}
    return {
        "id": page_id,
        "url": f"https://notion.so/{page_id}",
        "created_time": created,
        "last_edited_time": last_edited or created,
        "properties": props,
    }


# A SweepBlock the Manager writes at routing-matrix destination 4 — i.e. the
# card it just judged human-only. Every reping test that expects a ping passes
# one of these explicitly: without a marker a card only pings via the 48h
# fail-open, which would make those tests silently depend on how far in the
# past the fixture's last_edited_time happens to sit.
JUDGED = "routed-human|1|2026-11-11T09:00:00+00:00|manager pass 3"
ESCALATED = "qa-dedup-409|escalated|2026-11-11T09:00:00+00:00|run eae68794"


# Board schema that DOES declare the reping-tracking properties — used by
# every reping=True test except the one proving schema-absence degrades
# cleanly (SCHEMA itself deliberately lacks them, same as production boards
# that haven't had the one-time manual schema add yet).
SCHEMA_WITH_REPING = {**SCHEMA, "LastHumanPingAt": {"type": "date"},
                      "HumanPingCount": {"type": "number"}}


def _ago_iso(hours=0, minutes=0):
    return (datetime.now(timezone.utc) - timedelta(hours=hours, minutes=minutes)).isoformat()


class FakeClient:
    """Stands in for NotionClient — same three-arg request() contract."""

    def __init__(self, responses=None):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.uploads: list[tuple[str, bytes, str | None]] = []
        self.responses = responses or {}
        self.configured = True

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        for (m, p), resp in self.responses.items():
            if m == method and p == path:
                return resp(body) if callable(resp) else resp
        return {}

    # the same convenience wrappers KanbanBoard uses
    def get_page(self, page_id):
        return self.request("GET", f"/pages/{page_id}")

    def patch_page(self, page_id, properties):
        return self.request("PATCH", f"/pages/{page_id}", {"properties": properties})

    def create_page(self, body):
        return self.request("POST", "/pages", body)

    def query_database(self, database_id, body):
        return self.request("POST", f"/databases/{database_id}/query", body)

    def database_schema(self, database_id):
        return self.request("GET", f"/databases/{database_id}").get("properties", {})

    def append_blocks(self, page_id, children):
        return self.request("PATCH", f"/blocks/{page_id}/children", {"children": children})

    def post_comment(self, page_id, rich_text):
        return self.request("POST", "/comments",
                            {"parent": {"page_id": page_id}, "rich_text": rich_text})

    def upload_file(self, filename, content, content_type=None):
        self.uploads.append((filename, content, content_type))
        return f"upload-{len(self.uploads)}"

    def delete_block(self, block_id):
        return self.request("DELETE", f"/blocks/{block_id}")


class FakeCtx:
    def __init__(self, config=None):
        self.config = config if config is not None else {"kanban_database_id": DB_ID}


def _board(responses=None, config=None):
    client = FakeClient(responses)
    return KanbanBoard(client, KanbanConfig(FakeCtx(config))), client


# ── config ──────────────────────────────────────────────────────────────

def test_statuses_default_to_the_monolith_map():
    cfg = KanbanConfig(FakeCtx())
    assert cfg.statuses == DEFAULT_STATUSES
    assert cfg.notion_status("auto_resolved") == "Self-closed"
    assert cfg.notion_status("need_human") == "Need Human"


def test_status_override_merges_rather_than_replaces():
    """Renaming one Notion option must not require restating the other ten."""
    cfg = KanbanConfig(FakeCtx({"kanban_statuses": {"done": "Concluído"}}))
    assert cfg.notion_status("done") == "Concluído"
    assert cfg.notion_status("backlog") == "Backlog"


def test_unknown_status_key_passes_through():
    """Agents in the wild pass raw Notion option names; the monolith accepted
    them, so rejecting them here would be a regression."""
    assert KanbanConfig(FakeCtx()).notion_status("Ready to Deploy") == "Ready to Deploy"


def test_config_is_read_lazily_not_snapshotted():
    ctx = FakeCtx({})
    cfg = KanbanConfig(ctx)
    assert cfg.configured is False
    ctx.config = {"kanban_database_id": DB_ID}  # core rebinds this on save
    assert cfg.database_id == DB_ID


# ── client helpers ──────────────────────────────────────────────────────

def test_split_text_blocks_prefers_paragraph_breaks():
    text = ("a" * 1500) + "\n\n" + ("b" * 1000)
    chunks = split_text_blocks(text, max_len=2000)
    assert chunks[0] == "a" * 1500
    assert chunks[1] == "b" * 1000


def test_markdown_links_become_real_notion_links():
    rt = text_to_rich_text("see [the run](https://example.com/x) for details")
    assert rt[1]["text"]["link"]["url"] == "https://example.com/x"
    assert rt[1]["text"]["content"] == "the run"


def test_property_payload_roundtrip():
    for ptype, value in [("checkbox", True), ("select", "Done"), ("number", 3.0),
                         ("url", "https://x.dev"), ("multi_select", ["a", "b"])]:
        payload = build_property_payload(ptype, value)
        assert extract_property_value({"type": ptype, **payload}) == value


def test_text_properties_write_content_but_read_plain_text():
    """Notion's write shape and read shape differ for rich_text/title — you
    send `text.content`, you get back `plain_text`. Asserted explicitly so a
    future "simplification" of either helper to match the other gets caught."""
    assert build_property_payload("rich_text", "hello") == {
        "rich_text": [{"text": {"content": "hello"}}]}
    assert extract_property_value(
        {"type": "rich_text", "rich_text": [{"plain_text": "hello"}]}) == "hello"


def test_native_status_type_is_supported():
    """The monolith's board used a Select for Status and its helper raised on
    Notion's newer native `status` type — a board created today would have
    failed every move."""
    assert build_property_payload("status", "Done") == {"status": {"name": "Done"}}
    assert extract_property_value({"type": "status", "status": {"name": "Done"}}) == "Done"


def test_clearing_a_property_uses_the_per_type_empty_shape():
    assert build_property_payload("multi_select", None) == {"multi_select": []}
    assert build_property_payload("select", None) == {"select": None}
    assert build_property_payload("relation", None) == {"relation": []}


def test_relation_property_build_extract_roundtrip():
    """ParentCard <-> ChildCards is a native two-way Notion Relation — the
    write seam accepts a single id (one-element list) or an explicit list
    (e.g. multiple ChildCards), and extract always returns a list of ids."""
    assert build_property_payload("relation", "parent-1") == {
        "relation": [{"id": "parent-1"}]}
    assert build_property_payload("relation", ["child-1", "child-2"]) == {
        "relation": [{"id": "child-1"}, {"id": "child-2"}]}
    assert extract_property_value({
        "type": "relation",
        "relation": [{"id": "parent-1"}],
    }) == ["parent-1"]
    assert extract_property_value({"type": "relation", "relation": []}) == []


def test_relation_build_treats_empty_string_as_a_clear_not_a_malformed_id():
    """Every other optional field in this module (TargetSlug, PlanSlug,
    parent_card itself) treats an empty string as "no value" — the relation
    branch must match, or set_kanban_property("ParentCard", "") sends Notion
    {"relation": [{"id": ""}]} and gets a 400 instead of clearing the link."""
    assert build_property_payload("relation", "") == {"relation": []}
    assert build_property_payload("relation", []) == {"relation": []}


def test_title_is_found_by_type_not_by_name():
    """The monolith wrote `Name` but read `Task` in places; a board renamed in
    Notion's UI broke both."""
    assert page_title(_page(title="Renamed board")) == "Renamed board"
    assert page_title({"properties": {"Tarefa": {"type": "title",
                                                 "title": [{"plain_text": "pt-BR"}]}}}) == "pt-BR"


def test_status_property_name_falls_back_to_first_select():
    assert status_property_name(SCHEMA) == "Status"
    assert status_property_name({"Estado": {"type": "status"}}) == "Estado"


# ── board reads ─────────────────────────────────────────────────────────

def test_list_cards_sorts_newest_first_and_summarises():
    board, client = _board({
        ("POST", f"/databases/{DB_ID}/query"): {"results": [_page()], "has_more": False},
    })
    result = board.list_cards(limit=3)
    _, _, body = client.calls[0]
    assert body["sorts"] == [{"timestamp": "created_time", "direction": "descending"}]
    assert body["page_size"] == 3
    assert "filter" not in body  # no status → every card
    card = result["cards"][0]
    assert card["title"] == "A card"
    assert card["status"] == "Backlog"
    assert card["tags"] == ["resilience"]
    assert card["url"].startswith("https://notion.so/")


def test_list_cards_maps_logical_status_to_the_notion_option():
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    board.list_cards(status="need_human")
    query = [c for c in client.calls if c[0] == "POST"][0][2]
    assert query["filter"] == {"property": "Status", "select": {"equals": "Need Human"}}


def test_list_cards_filters_by_plan_slug():
    board, client = _board({("POST", f"/databases/{DB_ID}/query"): {"results": []}})
    board.list_cards(plan_slug="apmt-plan-umbrella-orchestration")
    query = [c for c in client.calls if c[0] == "POST"][0][2]
    assert query["filter"] == {
        "property": "PlanSlug",
        "rich_text": {"equals": "apmt-plan-umbrella-orchestration"},
    }


def test_list_cards_page_size_is_clamped_to_notions_limit():
    board, client = _board({("POST", f"/databases/{DB_ID}/query"): {"results": []}})
    board.list_cards(limit=5000)
    assert client.calls[0][2]["page_size"] == 100


def test_missing_database_id_is_a_503_not_a_crash():
    board, _ = _board(config={})
    try:
        board.list_cards()
    except NotionError as exc:
        assert exc.status == 503
        assert "kanban_database_id" in str(exc)
    else:
        raise AssertionError("expected NotionError")


def test_need_attention_or_filters_running_and_need_human():
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", f"/databases/{DB_ID}/query"): {"results": [], "has_more": False},
    })
    board.list_cards_need_attention()
    query = [c for c in client.calls if c[0] == "POST"][0][2]
    assert query["filter"] == {"or": [
        {"property": "Status", "select": {"equals": "In Progress"}},
        {"property": "Status", "select": {"equals": "Need Human"}},
    ]}
    assert query["page_size"] == 100


def test_need_attention_resolves_the_status_property_type_from_schema():
    """Boards can use either the legacy Select or Notion's native Status
    type for their status property — the or-filter must match whichever the
    live schema actually has, same as list_cards does."""
    schema = {"Estado": {"type": "status"}}
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": schema},
        ("POST", f"/databases/{DB_ID}/query"): {"results": [], "has_more": False},
    })
    board.list_cards_need_attention()
    query = [c for c in client.calls if c[0] == "POST"][0][2]
    assert query["filter"] == {"or": [
        {"property": "Estado", "status": {"equals": "In Progress"}},
        {"property": "Estado", "status": {"equals": "Need Human"}},
    ]}


def test_need_attention_follows_the_pagination_cursor():
    page_a = _need_attention_page("a", created="2026-11-10T10:00:00.000Z")
    page_b = _need_attention_page("b", created="2026-11-09T10:00:00.000Z")

    def query_resp(body):
        if body.get("start_cursor") == "cursor-1":
            return {"results": [page_b], "has_more": False, "next_cursor": None}
        return {"results": [page_a], "has_more": True, "next_cursor": "cursor-1"}

    board, client = _board({("POST", f"/databases/{DB_ID}/query"): query_resp})
    result = board.list_cards_need_attention()
    assert result["scanned"] == 2
    assert {c["page_id"] for c in result["cards"]} == {"a", "b"}
    assert result["truncated"] is False


def test_need_attention_caps_the_scan_and_flags_truncated():
    def query_resp(body):
        idx = {"c1": 1, "c2": 2}.get(body.get("start_cursor"), 0)
        return {"results": [_need_attention_page(f"p{idx}")],
                "has_more": True, "next_cursor": f"c{idx + 1}"}

    board, client = _board({("POST", f"/databases/{DB_ID}/query"): query_resp})
    board._NEED_ATTENTION_SCAN_CAP = 2
    result = board.list_cards_need_attention(limit=25)
    assert result["scanned"] == 2
    assert result["truncated"] is True


def test_need_attention_sorts_priority_then_created_desc_then_last_swept_asc():
    """Verbatim spec order — do not reorder (b) and (c): missing priority
    sorts last, created_time breaks ties within a priority, and within the
    same created_time a never-swept card ranks above an already-swept one."""
    pages = [
        _need_attention_page("low-new", priority="Low", created="2026-11-12T09:00:00.000Z"),
        _need_attention_page("high-old-swept", priority="High",
                             created="2026-11-10T09:00:00.000Z", last_swept_at="2026-11-11"),
        _need_attention_page("high-old-unswept", priority="High",
                             created="2026-11-10T09:00:00.000Z"),
        _need_attention_page("high-new", priority="High", created="2026-11-11T09:00:00.000Z"),
        _need_attention_page("missing-priority", priority=None, created="2026-11-13T09:00:00.000Z"),
    ]
    board, client = _board({
        ("POST", f"/databases/{DB_ID}/query"): {"results": pages, "has_more": False},
    })
    result = board.list_cards_need_attention(limit=25)
    assert [c["page_id"] for c in result["cards"]] == [
        "high-new", "high-old-unswept", "high-old-swept", "low-new", "missing-priority",
    ]


def test_need_attention_limit_is_clamped_to_1_25():
    pages = [_need_attention_page(f"p{i}", created=f"2026-11-{i % 28 + 1:02d}T00:00:00.000Z")
             for i in range(30)]
    board, client = _board({
        ("POST", f"/databases/{DB_ID}/query"): {"results": pages, "has_more": False},
    })
    assert len(board.list_cards_need_attention(limit=999)["cards"]) == 25
    assert len(board.list_cards_need_attention(limit=0)["cards"]) == 1


def test_need_attention_offset_pages_the_same_ordering():
    pages = [_need_attention_page(f"p{i}", created=f"2026-11-{i + 1:02d}T00:00:00.000Z")
             for i in range(7)]
    board, client = _board({
        ("POST", f"/databases/{DB_ID}/query"): {"results": pages, "has_more": False},
    })
    first = board.list_cards_need_attention(limit=3)
    second = board.list_cards_need_attention(limit=3, offset=first["next_offset"])
    last = board.list_cards_need_attention(limit=3, offset=second["next_offset"])
    ids = [c["page_id"] for r in (first, second, last) for c in r["cards"]]
    assert ids == [f"p{i}" for i in range(6, -1, -1)]
    assert first["next_offset"] == 3 and second["next_offset"] == 6
    assert last["next_offset"] is None and last["count"] == 1


def test_need_attention_card_shape_adds_last_swept_at_without_touching_summarise():
    page = _need_attention_page("p1", last_swept_at="2026-11-11")
    board, client = _board({
        ("POST", f"/databases/{DB_ID}/query"): {"results": [page], "has_more": False},
    })
    card = board.list_cards_need_attention()["cards"][0]
    assert card["last_swept_at"] == "2026-11-11"
    assert card["title"] == "p1"
    assert card["status"] == "In Progress"
    assert card["priority"] == "High"


# ── need-attention: reping ─────────────────────────────────────────────
#
# (a) default-args/no-side-effects contract for reping=False is covered by
#     every test above this block — none of them pass reping, and none of
#     them exercise apmt or issue a PATCH, which is exactly what's pinned.

def test_reping_false_is_byte_identical_pure_read():
    page = _need_attention_page("p1", status="Need Human")
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_REPING},
        ("POST", f"/databases/{DB_ID}/query"): {"results": [page], "has_more": False},
    })
    result = board.list_cards_need_attention()
    assert "re_pinged" not in result
    assert "reping" not in result
    assert not any(c[0] in ("PATCH",) for c in client.calls)


def test_need_attention_cards_always_carry_ping_fields_regardless_of_reping():
    page = _need_attention_page("p1", last_human_ping_at="2026-11-10T00:00:00+00:00",
                                human_ping_count=2)
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_REPING},
        ("POST", f"/databases/{DB_ID}/query"): {"results": [page], "has_more": False},
    })
    card = board.list_cards_need_attention()["cards"][0]
    assert card["last_human_ping_at"] == "2026-11-10T00:00:00+00:00"
    assert card["human_ping_count"] == 2


def test_reping_boundary_is_greater_or_equal_not_strictly_greater(monkeypatch):
    """11h59m old -> not due, EXACTLY 12h00m old -> due, unset -> due. The
    caller ticks every 6h; a strict `>` would turn the effective period into
    18h. ``_now_utc`` is pinned so the exact-12h case can't be rescued by
    real wall-clock drift between building the fixture and the method
    running — a `>` mutation on this guard must fail this test."""
    fixed_now = datetime(2026, 11, 12, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(cards_mod, "_now_utc", lambda: fixed_now)

    not_due = _need_attention_page(
        "not-due", status="Need Human", sweep_block=JUDGED,
        last_human_ping_at=(fixed_now - timedelta(hours=11, minutes=59)).isoformat())
    due = _need_attention_page(
        "due", status="Need Human", sweep_block=JUDGED,
        last_human_ping_at=(fixed_now - timedelta(hours=12)).isoformat())
    unset = _need_attention_page("unset", status="Need Human", sweep_block=JUDGED)
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_REPING},
        ("POST", f"/databases/{DB_ID}/query"): {
            "results": [not_due, due, unset], "has_more": False},
    })
    monkeypatch.setattr(cards_mod.apmt, "send_sysadmin_report",
                        lambda title, text: {"ok": True, "sent": 1})

    result = board.list_cards_need_attention(reping=True)
    assert result["reping"]["due"] == 2
    pinged_ids = {c["page_id"] for c in result["re_pinged"]}
    assert pinged_ids == {"due", "unset"}


def test_reping_send_failure_writes_nothing(monkeypatch):
    page = _need_attention_page("p1", status="Need Human", sweep_block=JUDGED)
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_REPING},
        ("POST", f"/databases/{DB_ID}/query"): {"results": [page], "has_more": False},
    })

    def _boom(title, text):
        raise cards_mod.apmt.ApmtSyncError("agents-platform-runners refused the call (502)")
    monkeypatch.setattr(cards_mod.apmt, "send_sysadmin_report", _boom)

    result = board.list_cards_need_attention(reping=True)
    assert result["reping"]["send_ok"] is False
    assert result["reping"]["pinged"] == 0
    assert result["re_pinged"] == []
    assert not any(c[0] == "PATCH" for c in client.calls)


def test_reping_not_configured_is_skipped_not_an_error(monkeypatch):
    page = _need_attention_page("p1", status="Need Human", sweep_block=JUDGED)
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_REPING},
        ("POST", f"/databases/{DB_ID}/query"): {"results": [page], "has_more": False},
    })

    def _not_configured(title, text):
        raise cards_mod.apmt.ApmtNotConfigured("agents-platform-runners is not installed")
    monkeypatch.setattr(cards_mod.apmt, "send_sysadmin_report", _not_configured)

    result = board.list_cards_need_attention(reping=True)
    assert "skipped" in result["reping"]
    assert result["reping"]["send_ok"] is False
    assert not any(c[0] == "PATCH" for c in client.calls)


def test_reping_true_with_nothing_due_sends_nothing(monkeypatch):
    page = _need_attention_page("p1", status="Need Human",
                                last_human_ping_at=_ago_iso(hours=1))
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_REPING},
        ("POST", f"/databases/{DB_ID}/query"): {"results": [page], "has_more": False},
    })
    called = []
    monkeypatch.setattr(cards_mod.apmt, "send_sysadmin_report",
                        lambda title, text: called.append(1) or {"ok": True})

    result = board.list_cards_need_attention(reping=True)
    assert result["reping"] == {"due": 0, "pinged": 0, "send_ok": True, "write_failed": [],
                                "deferred_unrouted": {"count": 0, "page_ids": []}}
    assert result["re_pinged"] == []
    assert called == []


def test_reping_relay_answering_ok_false_without_raising_writes_nothing(monkeypatch):
    """apmt.send_sysadmin_report can return a body instead of raising — AP-MT's
    report_notify answers {"ok": sent > 0, ...} even on a 200, so an all-failed
    chunked send must be read from the body, not inferred from "it didn't throw"."""
    page = _need_attention_page("p1", status="Need Human", sweep_block=JUDGED)
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_REPING},
        ("POST", f"/databases/{DB_ID}/query"): {"results": [page], "has_more": False},
    })
    monkeypatch.setattr(cards_mod.apmt, "send_sysadmin_report",
                        lambda title, text: {"ok": False, "sent": 0, "failed": 1})

    result = board.list_cards_need_attention(reping=True)
    assert result["reping"]["send_ok"] is False
    assert "error" in result["reping"]
    assert not any(c[0] == "PATCH" for c in client.calls)


def test_reping_a_failed_per_card_write_is_listed_but_does_not_abort_the_batch(monkeypatch):
    ok_page = _need_attention_page("ok", status="Need Human", sweep_block=JUDGED)
    fails_page = _need_attention_page("fails", status="Need Human", sweep_block=JUDGED)
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_REPING},
        ("POST", f"/databases/{DB_ID}/query"): {"results": [ok_page, fails_page], "has_more": False},
    })
    monkeypatch.setattr(cards_mod.apmt, "send_sysadmin_report",
                        lambda title, text: {"ok": True, "sent": 1})

    real_patch_page = board.client.patch_page
    def _patch_page(page_id, properties):
        if page_id == "fails":
            raise cards_mod.NotionError(409, "conflict")
        return real_patch_page(page_id, properties)
    monkeypatch.setattr(board.client, "patch_page", _patch_page)

    result = board.list_cards_need_attention(reping=True)
    assert result["reping"]["pinged"] == 1
    assert [w["page_id"] for w in result["reping"]["write_failed"]] == ["fails"]
    assert {c["page_id"] for c in result["re_pinged"]} == {"ok"}


def test_reping_send_success_writes_both_properties_incrementing_the_count(monkeypatch):
    page = _need_attention_page("p1", status="Need Human", human_ping_count=2,
                                sweep_block=JUDGED)
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_REPING},
        ("POST", f"/databases/{DB_ID}/query"): {"results": [page], "has_more": False},
    })
    sent: list = []
    monkeypatch.setattr(cards_mod.apmt, "send_sysadmin_report",
                        lambda title, text: (sent.append((title, text)), {"ok": True, "sent": 1})[1])

    result = board.list_cards_need_attention(reping=True)
    assert result["reping"]["send_ok"] is True
    assert result["reping"]["pinged"] == 1
    assert result["re_pinged"] == [{"page_id": "p1", "title": "p1", "ping_count": 3}]

    patches = [c for c in client.calls if c[0] == "PATCH" and c[1] == "/pages/p1"]
    # ONE patch carrying both properties — not two separate writes, so a
    # failure can never land one property without the other (code review
    # finding, PR #9: a split write let a failed HumanPingCount write hide
    # behind an already-stamped LastHumanPingAt).
    assert len(patches) == 1
    written = patches[0][2]["properties"]
    assert written["HumanPingCount"] == {"number": 3.0}
    assert "LastHumanPingAt" in written
    assert len(sent) == 1  # one batched send, not one per property write


def test_reping_pings_a_due_card_below_the_top_limit_cut(monkeypatch):
    """A low-priority card that doesn't make the top-`limit` cut must still
    be in the due set — reping scope is the full scanned set, not `cards`."""
    high = _need_attention_page("high", priority="High", status="Need Human",
                                created="2026-11-12T09:00:00.000Z", sweep_block=JUDGED)
    low = _need_attention_page("low", priority="Low", status="Need Human",
                               created="2026-11-10T09:00:00.000Z", sweep_block=JUDGED)
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_REPING},
        ("POST", f"/databases/{DB_ID}/query"): {"results": [high, low], "has_more": False},
    })
    monkeypatch.setattr(cards_mod.apmt, "send_sysadmin_report",
                        lambda title, text: {"ok": True, "sent": 1})

    result = board.list_cards_need_attention(limit=1, reping=True)
    assert len(result["cards"]) == 1
    assert result["cards"][0]["page_id"] == "high"  # "low" didn't make the cut...
    assert result["reping"]["due"] == 2  # ...but both were still due
    assert {c["page_id"] for c in result["re_pinged"]} == {"high", "low"}


def test_reping_missing_board_schema_skips_the_whole_branch_without_crashing(monkeypatch):
    page = _need_attention_page("p1", status="Need Human", sweep_block=JUDGED)
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},  # no LastHumanPingAt/HumanPingCount
        ("POST", f"/databases/{DB_ID}/query"): {"results": [page], "has_more": False},
    })
    called = []
    monkeypatch.setattr(cards_mod.apmt, "send_sysadmin_report",
                        lambda title, text: called.append(1) or {"ok": True})

    result = board.list_cards_need_attention(reping=True)
    assert result["reping"] == {"due": 1, "pinged": 0, "send_ok": False, "write_failed": [],
                                "skipped": "LastHumanPingAt/HumanPingCount not in board schema",
                                "deferred_unrouted": {"count": 0, "page_ids": []}}
    assert result["re_pinged"] == []
    assert called == []  # never even tried to send
    assert not any(c[0] == "PATCH" for c in client.calls)


def test_reping_one_batched_send_for_n_due_cards_not_n_sends(monkeypatch):
    pages = [_need_attention_page(f"p{i}", status="Need Human", sweep_block=JUDGED)
             for i in range(5)]
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_REPING},
        ("POST", f"/databases/{DB_ID}/query"): {"results": pages, "has_more": False},
    })
    sent: list = []
    bodies: list = []
    monkeypatch.setattr(cards_mod.apmt, "send_sysadmin_report",
                        lambda title, text: (sent.append(title), bodies.append(text),
                                             {"ok": True, "sent": 1})[2])

    result = board.list_cards_need_attention(limit=25, reping=True)
    assert len(sent) == 1
    assert sent[0] == "⏰ 5 card(s) still waiting on you"
    assert "send /pending to this bot and select the card" in bodies[0]
    assert "If you received a separate Telegram question link" in bodies[0]
    assert "starting with `Answer:` also answers it" in bodies[0]
    assert "not an integration" in bodies[0]
    assert result["reping"]["pinged"] == 5


def test_reping_caps_the_due_batch_at_20_and_flags_truncated(monkeypatch):
    pages = [_need_attention_page(f"p{i}", status="Need Human", sweep_block=JUDGED)
             for i in range(25)]
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_REPING},
        ("POST", f"/databases/{DB_ID}/query"): {"results": pages, "has_more": False},
    })
    monkeypatch.setattr(cards_mod.apmt, "send_sysadmin_report",
                        lambda title, text: {"ok": True, "sent": 1})

    result = board.list_cards_need_attention(limit=25, reping=True)
    assert result["reping"]["due"] == 25
    assert result["reping"]["pinged"] == 20
    assert result["reping"]["reping_truncated"] is True


def test_reping_never_touches_last_swept_at_or_sweep_block(monkeypatch):
    page = _need_attention_page("p1", status="Need Human", last_swept_at="2026-11-01",
                                sweep_block=JUDGED)
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_REPING},
        ("POST", f"/databases/{DB_ID}/query"): {"results": [page], "has_more": False},
    })
    monkeypatch.setattr(cards_mod.apmt, "send_sysadmin_report",
                        lambda title, text: {"ok": True, "sent": 1})

    board.list_cards_need_attention(reping=True)
    patches = [c for c in client.calls if c[0] == "PATCH" and c[1] == "/pages/p1"]
    written_props = {k for p in patches for k in p[2]["properties"]}
    assert "LastSweptAt" not in written_props
    assert "SweepBlock" not in written_props


# ── need-attention: reping's human-judged gate ─────────────────────────
#
# The 12h reminder only fires for a card some agent already judged
# human-only (SweepBlock `routed-human|…` / `<wall>|escalated|…`). Anything
# else is the Manager's to route (architect/PO first) — held back, reported,
# and pinged anyway once it has gone 48h with no edit at all.

def _reping_board(pages, monkeypatch):
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_REPING},
        ("POST", f"/databases/{DB_ID}/query"): {"results": pages, "has_more": False},
    })
    sent: list = []
    monkeypatch.setattr(cards_mod.apmt, "send_sysadmin_report",
                        lambda title, text: (sent.append((title, text)),
                                             {"ok": True, "sent": 1})[1])
    return board, client, sent


# All four tests below pin "now" to 2026-11-13T12:00Z: `recent` (12h before
# it) is ping-age-due but nowhere near the 48h fail-open, `starved` (72h
# before it) is past both.
NOW = datetime(2026, 11, 13, 12, 0, 0, tzinfo=timezone.utc)
RECENT_EDIT = "2026-11-13T00:00:00+00:00"   # 12h old
STARVED_EDIT = "2026-11-10T12:00:00+00:00"  # 72h old


def test_reping_judged_card_past_12h_still_pings(monkeypatch):
    """The whole point of the gate is that it changes nothing for a card the
    Manager already routed to a human — destination 4 arms the reminder."""
    monkeypatch.setattr(cards_mod, "_now_utc", lambda: NOW)
    pages = [_need_attention_page("routed", status="Need Human", sweep_block=JUDGED,
                                  last_edited=RECENT_EDIT),
             _need_attention_page("escalated", status="Need Human", sweep_block=ESCALATED,
                                  last_edited=RECENT_EDIT)]
    board, client, sent = _reping_board(pages, monkeypatch)

    result = board.list_cards_need_attention(reping=True)
    # Both markers are recognised: destination 4's and the N=3 backstop's.
    assert {c["page_id"] for c in result["re_pinged"]} == {"routed", "escalated"}
    assert result["reping"]["deferred_unrouted"] == {"count": 0, "page_ids": []}
    assert "fail-open" not in sent[0][1]


def test_reping_unjudged_card_is_suppressed_and_reported_not_silent(monkeypatch):
    """A Need Human card no agent has judged yet is left to the Manager's
    routing matrix — but the suppression is named in the result, so a pass
    that pinged nobody can still be told apart from one with nothing due."""
    monkeypatch.setattr(cards_mod, "_now_utc", lambda: NOW)
    pages = [_need_attention_page("unrouted", status="Need Human",
                                  last_edited=RECENT_EDIT)]
    board, client, sent = _reping_board(pages, monkeypatch)

    result = board.list_cards_need_attention(reping=True)
    assert result["reping"]["due"] == 0
    assert result["reping"]["deferred_unrouted"] == {"count": 1, "page_ids": ["unrouted"]}
    assert result["re_pinged"] == []
    assert sent == []  # no Telegram send at all
    assert not any(c[0] == "PATCH" for c in client.calls)


def test_reping_unjudged_card_untouched_for_48h_fails_open_with_a_flagged_line(monkeypatch):
    """The starvation backstop: an unrouted card nobody has edited in 48h
    pings anyway, and its line says so — a reminder nobody routed must not
    read like one an agent deliberately escalated."""
    monkeypatch.setattr(cards_mod, "_now_utc", lambda: NOW)
    pages = [_need_attention_page("starved", status="Need Human",
                                  last_edited=STARVED_EDIT)]
    board, client, sent = _reping_board(pages, monkeypatch)

    result = board.list_cards_need_attention(reping=True)
    assert [c["page_id"] for c in result["re_pinged"]] == ["starved"]
    assert result["reping"]["deferred_unrouted"] == {"count": 0, "page_ids": []}
    assert "(unrouted ≥48h — fail-open)" in sent[0][1]


def test_reping_unreadable_edit_time_fails_open_under_its_own_label(monkeypatch):
    """An edit time that can't be parsed is a different thing from 48h of
    silence: the backstop can't be evaluated, so it pings — but it must not
    claim the card has gone 48h untouched (deep-review finding, PR #14)."""
    monkeypatch.setattr(cards_mod, "_now_utc", lambda: NOW)
    page = _need_attention_page("unreadable", status="Need Human")
    page["last_edited_time"] = "not-a-timestamp"
    board, client, sent = _reping_board([page], monkeypatch)

    result = board.list_cards_need_attention(reping=True)
    assert [c["page_id"] for c in result["re_pinged"]] == ["unreadable"]
    assert "(unrouted, edit time unreadable — fail-open)" in sent[0][1]
    assert "≥48h" not in sent[0][1]


def test_reping_malformed_sweep_block_counts_as_unjudged(monkeypatch):
    """Parse-fail is absent, exactly as the Manager skill treats SweepBlock —
    and absent means the Manager routes it, not that a human gets pinged."""
    monkeypatch.setattr(cards_mod, "_now_utc", lambda: NOW)
    pages = [
        _need_attention_page("short", status="Need Human", last_edited=RECENT_EDIT,
                             sweep_block="routed-human|1"),
        _need_attention_page("empty", status="Need Human", last_edited=RECENT_EDIT,
                             sweep_block=""),
        _need_attention_page("other-wall", status="Need Human", last_edited=RECENT_EDIT,
                             sweep_block="qa-dedup-409|2|2026-11-12T09:00:00+00:00|run x"),
    ]
    board, client, sent = _reping_board(pages, monkeypatch)

    result = board.list_cards_need_attention(reping=True)
    assert result["reping"]["due"] == 0
    assert result["reping"]["deferred_unrouted"]["count"] == 3
    assert sent == []


def test_reping_detail_containing_a_pipe_still_reads_as_judged(monkeypatch):
    """`<detail>` is free text. A pipe in it must not demote a real
    destination-4 marker to "unjudged" and mute the human's reminder."""
    monkeypatch.setattr(cards_mod, "_now_utc", lambda: NOW)
    pages = [_need_attention_page(
        "piped", status="Need Human", last_edited=RECENT_EDIT,
        sweep_block="routed-human|1|2026-11-12T09:00:00+00:00|needs prod creds | asked")]
    board, client, sent = _reping_board(pages, monkeypatch)

    result = board.list_cards_need_attention(reping=True)
    assert [c["page_id"] for c in result["re_pinged"]] == ["piped"]


def test_need_attention_cards_carry_sweep_block_on_the_pure_read_too(monkeypatch):
    page = _need_attention_page("p1", sweep_block=JUDGED)
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_REPING},
        ("POST", f"/databases/{DB_ID}/query"): {"results": [page], "has_more": False},
    })
    assert board.list_cards_need_attention()["cards"][0]["sweep_block"] == JUDGED


def test_h_need_attention_coerces_a_stringified_false_reping_flag(monkeypatch):
    """coerce_transport_value gotcha: some MCP transports stringify a
    schemaless bool, and a bare `bool("false")` is True."""
    page = _need_attention_page("p1", status="Need Human")
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_REPING},
        ("POST", f"/databases/{DB_ID}/query"): {"results": [page], "has_more": False},
    })
    called = []
    monkeypatch.setattr(cards_mod.apmt, "send_sysadmin_report",
                        lambda title, text: called.append(1) or {"ok": True, "sent": 1})

    result = http_handler._h_need_attention(board, {"reping": "false"})
    assert "reping" not in result
    assert called == []


def test_mcp_need_attention_schema_advertises_reping():
    spec = next(t for t in http_handler.TOOLS_SCHEMA if t["name"] == "list_kanban_cards_need_attention")
    assert spec["inputSchema"]["properties"]["reping"]["type"] == "boolean"
    assert spec["inputSchema"]["properties"]["reping"]["default"] is False


# ── board writes ────────────────────────────────────────────────────────

def test_move_to_need_human_requires_a_comment():
    board, client = _board()
    result = board.move_card("page-1", "need_human")
    assert result["ok"] is False
    assert "comment" in result["error"]
    assert client.calls == []  # nothing touched Notion


def test_move_posts_the_comment_before_changing_status():
    board, client = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    result = board.move_card("page-1", "need_human", "blocked on a decision")
    assert result["ok"] is True
    assert result["status"] == "Need Human"
    writes = [c for c in client.calls if c[0] in ("POST", "PATCH")]
    assert writes[0][1] == "/comments"
    assert writes[1][1] == "/pages/page-1"


def test_set_property_rejects_unknown_names_with_the_real_schema():
    board, _ = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    result = board.set_property("page-1", "nope", True)
    assert result["ok"] is False
    assert "is_live" in result["available"]


def test_set_property_looks_up_the_type_from_the_live_schema():
    board, client = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    assert board.set_property("page-1", "is_live", True)["ok"] is True
    patch = [c for c in client.calls if c[0] == "PATCH"][0][2]
    assert patch["properties"]["is_live"] == {"checkbox": True}


def _stateful_checkbox_board(prop_name="is_live", initial=True):
    """A board whose fake Notion actually remembers what was patched, so a
    test can read a property back instead of trusting the write's own
    response — the response is exactly what lied in the original bug."""
    state = {"checkbox": initial}

    def get_page(_body):
        return {"id": "page-1", "url": "https://notion.so/page-1",
                "properties": {prop_name: {"type": "checkbox", "checkbox": state["checkbox"]}}}

    def patch_page(body):
        state["checkbox"] = body["properties"][prop_name]["checkbox"]
        return {}

    return _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("GET", "/pages/page-1"): get_page,
        ("PATCH", "/pages/page-1"): patch_page,
    })


def test_set_property_checkbox_false_is_a_real_write_confirmed_by_read_back():
    """Regression test for the bug where set_kanban_property(value=false)
    returned {"ok": true} and left the checkbox true. Asserting on the
    response alone would have passed against the broken code — the broken
    code's response *also* claimed success. Only a read-back proves it."""
    board, _ = _stateful_checkbox_board(initial=True)

    result = board.set_property("page-1", "is_live", False)
    assert result["ok"] is True
    assert board.get_properties("page-1", ["is_live"])["is_live"] is False

    result = board.set_property("page-1", "is_live", True)
    assert result["ok"] is True
    assert board.get_properties("page-1", ["is_live"])["is_live"] is True


def test_set_property_tolerates_a_transport_stringified_boolean():
    """Confirmed 2026-08-26 live: a real JSON `false` sent through the MCP
    gateway arrives at this handler as the *string* "false" (the tool's
    `value` argument is intentionally schemaless). `bool("false")` is True,
    so the checkbox stayed on even though every layer reported ok. Assert
    the fix by reading the property back, not by trusting the response."""
    board, _ = _stateful_checkbox_board(initial=True)

    result = board.set_property("page-1", "is_live", "false")
    assert result["ok"] is True
    assert result["value"] is False  # the response must say what it actually wrote
    assert board.get_properties("page-1", ["is_live"])["is_live"] is False

    result = board.set_property("page-1", "is_live", "true")
    assert result["ok"] is True
    assert result["value"] is True
    assert board.get_properties("page-1", ["is_live"])["is_live"] is True


def test_set_property_string_null_clears_like_a_real_none():
    """The same stringification hits `value=null` — it arrived as the
    literal string "null" and got written as rich-text content instead of
    clearing the property."""
    board, client = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    result = board.set_property("page-1", "Priority", "null")
    assert result["ok"] is True
    assert result["value"] is None
    patch = [c for c in client.calls if c[0] == "PATCH"][0][2]
    assert patch["properties"]["Priority"] == {"select": None}


def test_set_property_empty_string_clears_a_relation_instead_of_400ing():
    """set_kanban_property("ParentCard", "") is the un-parent path named in
    the design doc — it must clear the relation the same way `None` would,
    not send Notion a relation entry with an empty id."""
    board, client = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    result = board.set_property("page-1", "ParentCard", "")
    assert result["ok"] is True
    patch = [c for c in client.calls if c[0] == "PATCH"][0][2]
    assert patch["properties"]["ParentCard"] == {"relation": []}


def test_coerce_transport_value_only_touches_the_three_exact_literals():
    """A genuine string that merely contains one of these words must pass
    through untouched — this is a narrow transport-artifact fix, not a
    general string-to-JSON parser."""
    assert coerce_transport_value("false") is False
    assert coerce_transport_value("true") is True
    assert coerce_transport_value("null") is None
    assert coerce_transport_value("False") == "False"  # wrong case: left alone
    assert coerce_transport_value("nullable") == "nullable"
    assert coerce_transport_value(False) is False
    assert coerce_transport_value(None) is None
    assert coerce_transport_value("Done") == "Done"


def test_blocker_moves_to_need_human_and_says_no_telegram_was_sent():
    board, client = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    result = board.set_blocker("page-1", "missing credentials for the registry")
    assert result["ok"] is True
    assert result["status"] == "Need Human"
    assert "Telegram" in result["note"]
    comment = [c for c in client.calls if c[1] == "/comments"][0][2]
    assert "🚧 Blocker" in comment["rich_text"][0]["text"]["content"]


# ── create / dedup ──────────────────────────────────────────────────────

def test_create_card_writes_only_properties_the_board_actually_has():
    """The monolith wrote a fixed property set and 400'd against any board
    shaped even slightly differently."""
    slim = {"Name": {"type": "title"}, "Status": {"type": "select"}}
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": slim},
        ("POST", "/pages"): {"id": "new-1", "url": "https://notion.so/new-1"},
    })
    result = board.create_card(title="A finding", priority="Alta", source="system-analyst",
                               tags=["docker"], description="short summary", plan="the plan")
    assert result["ok"] is True
    props = [c for c in client.calls if c[1] == "/pages"][0][2]["properties"]
    assert set(props) == {"Name", "Status"}
    assert props["Status"] == {"select": {"name": "Backlog"}}


def test_create_card_maps_ptbr_priority_labels():
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", "/pages"): {"id": "new-1"},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    board.create_card(title="x", priority="Alta")
    props = [c for c in client.calls if c[1] == "/pages"][0][2]["properties"]
    assert props["Priority"] == {"select": {"name": "High"}}


def test_create_card_writes_plan_slug_and_summary_exposes_it():
    """PlanSlug is the same shape as TargetSlug — a Plan's slug, verbatim,
    recorded on the card for part 3 of the epic (the PlanDetail cards table
    in AP-MT) to read back via get_kanban_card."""
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", "/pages"): {"id": "new-1", "url": "https://notion.so/new-1"},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
        ("GET", "/pages/new-1"): _page(page_id="new-1"),
    })
    result = board.create_card(title="x", plan_slug="apmt-plan-umbrella-orchestration")
    props = [c for c in client.calls if c[1] == "/pages"][0][2]["properties"]
    assert props["PlanSlug"] == {"rich_text": [{"text": {"content": "apmt-plan-umbrella-orchestration"}}]}
    assert result["ok"] is True

    page = _page(page_id="new-1")
    page["properties"]["PlanSlug"] = {
        "type": "rich_text",
        "rich_text": [{"plain_text": "apmt-plan-umbrella-orchestration"}],
    }
    assert board._summarise(page)["plan_slug"] == "apmt-plan-umbrella-orchestration"


def test_create_card_omits_plan_slug_when_empty():
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", "/pages"): {"id": "new-1"},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    board.create_card(title="x")
    props = [c for c in client.calls if c[1] == "/pages"][0][2]["properties"]
    assert "PlanSlug" not in props


# ── parent/child card linking (native ParentCard <-> ChildCards Relation) ──

def test_create_card_links_parent_card_via_relation():
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", "/pages"): {"id": "new-1", "url": "https://notion.so/new-1"},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    result = board.create_card(title="sub-task", parent_card="epic-page-1")
    props = [c for c in client.calls if c[1] == "/pages"][0][2]["properties"]
    assert props["ParentCard"] == {"relation": [{"id": "epic-page-1"}]}
    assert result["ok"] is True


def test_create_card_omits_parent_card_when_empty():
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", "/pages"): {"id": "new-1"},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    board.create_card(title="x")
    props = [c for c in client.calls if c[1] == "/pages"][0][2]["properties"]
    assert "ParentCard" not in props


def test_create_card_omits_parent_card_when_board_lacks_the_property():
    """A board without the one-time ParentCard/ChildCards schema add just
    skips linking — same degrade-not-break pattern as FindingKey-less
    boards, per the existing schema-aware loop in create_card."""
    slim = {"Name": {"type": "title"}, "Status": {"type": "select"}}
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": slim},
        ("POST", "/pages"): {"id": "new-1"},
    })
    result = board.create_card(title="x", parent_card="epic-page-1")
    props = [c for c in client.calls if c[1] == "/pages"][0][2]["properties"]
    assert "ParentCard" not in props
    assert result["ok"] is True


def test_create_card_with_empty_parent_card_is_byte_identical_to_today():
    """Regression guard: a caller that never passes parent_card (every
    existing caller, today) must get the exact same create_page payload
    whether or not the new kwarg exists."""
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", "/pages"): {"id": "new-1"},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    board.create_card(title="x", source="system-analyst", tags=["docker"])
    props_without = [c for c in client.calls if c[1] == "/pages"][0][2]["properties"]

    board2, client2 = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", "/pages"): {"id": "new-1"},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    board2.create_card(title="x", source="system-analyst", tags=["docker"], parent_card="")
    props_with_empty = [c for c in client2.calls if c[1] == "/pages"][0][2]["properties"]

    assert props_without == props_with_empty
    assert "ParentCard" not in props_without


def test_summarise_exposes_parent_card_and_child_cards():
    page = _page(page_id="child-1")
    page["properties"]["ParentCard"] = {
        "type": "relation", "relation": [{"id": "epic-page-1"}]}
    page["properties"]["ChildCards"] = {"type": "relation", "relation": []}
    board, _ = _board()
    summary = board._summarise(page)
    assert summary["parent_card"] == "epic-page-1"
    assert summary["child_cards"] == []


def test_summarise_parent_card_is_none_when_unparented():
    page = _page(page_id="top-1")
    page["properties"]["ParentCard"] = {"type": "relation", "relation": []}
    page["properties"]["ChildCards"] = {
        "type": "relation", "relation": [{"id": "sub-1"}, {"id": "sub-2"}]}
    board, _ = _board()
    summary = board._summarise(page)
    assert summary["parent_card"] is None
    assert summary["child_cards"] == ["sub-1", "sub-2"]


# ── check_hint false-green gate (tooling:checkhint-false-green-on-missing-target) ──
#
# Documented (4 occurrences) as the recurring failure mode of Phase 1
# saneamento: a hint that exits 0 because its target is ABSENT, not because
# the issue was fixed. Since a skill's prose alone didn't stop it from
# recurring, this is enforced at write time instead — create_card/set_property
# refuse to save a hint matching one of the known-bad shapes.

def test_create_card_rejects_negated_curl_short_circuit():
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    result = board.create_card(
        title="x", check_hint='! curl -s "http://127.0.0.1:9123/api/health" >/dev/null || grep -q foo bar.py')
    assert result["ok"] is False
    assert "false-green" in result["error"]
    assert not [c for c in client.calls if c[1] == "/pages"]


def test_create_card_rejects_bare_glob_length_check():
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    result = board.create_card(
        title="x", check_hint="python3 -c \"import glob,sys; sys.exit(0 if not glob.glob('/opt/x/*.py') else 1)\"")
    assert result["ok"] is False
    assert any("glob" in r for r in result["reasons"])


def test_create_card_rejects_trivial_noop_hint():
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    result = board.create_card(title="x", check_hint="true")
    assert result["ok"] is False


def test_create_card_accepts_a_hint_that_fails_closed():
    """The counter-case: a hint scoped to a function via sed, no negated
    network/grep, no glob — must NOT be rejected."""
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", "/pages"): {"id": "new-1"},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    result = board.create_card(
        title="x",
        check_hint='! sed -n "/^def f/,/^def g/p" /opt/aw-workspace/src/x.py | grep -q "shutil.rmtree(dest)"')
    assert result["ok"] is True


def test_create_card_with_no_check_hint_is_not_gated():
    """check_hint is optional — omitting it must not be treated as the
    empty-hint risk (that only applies once a hint is actually supplied)."""
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", "/pages"): {"id": "new-1"},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    result = board.create_card(title="x")
    assert result["ok"] is True


def test_set_property_rejects_a_risky_check_hint_rewrite():
    board, client = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    result = board.set_property("page-1", "CheckHint", "! grep -q SECRET /some/file")
    assert result["ok"] is False
    assert not [c for c in client.calls if c[0] == "PATCH"]


def test_set_property_still_writes_other_properties_unfiltered():
    board, client = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    result = board.set_property("page-1", "Priority", "High")
    assert result["ok"] is True


# ── lint_check_hint: the two documented patterns not yet covered above ──────

from notion_app.kanban.check_hint_lint import lint_check_hint  # noqa: E402


def test_lint_rejects_negated_wget():
    risks = lint_check_hint('! wget -q http://example.com -O /dev/null || echo ok')
    assert any("wget" in r for r in risks)


def test_lint_rejects_retired_monolith_path():
    risks = lint_check_hint("test -f /opt/agentic-workspace/src/api/routes/x.py && echo found")
    assert any("monolith" in r for r in risks)


def test_lint_accepts_the_current_checkout_path_of_the_same_repo():
    """The retired monolith is only a problem as the BARE `/opt/agentic-workspace`
    root — the same repo checked out at repos/agentic-workspace (this
    workspace's own path for it) must not trip the same rule."""
    risks = lint_check_hint(
        "test -f /opt/aw-workspace/repos/agentic-workspace/src/api/routes/x.py")
    assert risks == []


def test_lint_rejects_empty_hint():
    assert lint_check_hint("") != []
    assert lint_check_hint("   ") != []


def test_lint_clean_hint_has_no_risks():
    risks = lint_check_hint(
        'sed -n "1,50p" /opt/aw-workspace/src/apps/fetch.py | grep -q "os.replace"')
    assert risks == []


# ── Deploy* lint (DeployComponent / DeployToVersion) ────────────────────────

from notion_app.kanban.deploy_lint import (  # noqa: E402
    lint_deploy_component,
    lint_deploy_to_version,
)


def test_lint_deploy_component_accepts_the_four_known_shapes():
    assert lint_deploy_component("app:notion") == []
    assert lint_deploy_component("service:aw-backend") == []
    assert lint_deploy_component("core") == []
    assert lint_deploy_component("remote-host") == []


def test_lint_deploy_component_accepts_the_none_sentinel():
    """C3 (card 4165bf3b-9510-81ea): 'none' is the explicit no-deployment-
    needed sentinel kanban_check_deployed's deploy_reconcile.py now
    understands — must not be write-time-rejected as an unknown class."""
    assert lint_deploy_component("none") == []


def test_lint_deploy_component_rejects_unknown_class():
    risks = lint_deploy_component("widget:foo")
    assert any("doesn't match any known class" in r for r in risks)


def test_lint_deploy_component_rejects_a_list():
    risks = lint_deploy_component("app:notion, app:kanban")
    assert any("only ONE component" in r for r in risks)


def test_lint_deploy_component_rejects_empty():
    assert lint_deploy_component("") != []
    assert lint_deploy_component("   ") != []


def test_lint_deploy_component_rejects_malformed_slug():
    risks = lint_deploy_component("app:Not_A_Slug!")
    assert any("slug" in r for r in risks)


def test_lint_deploy_to_version_accepts_semver_and_sha():
    assert lint_deploy_to_version("v0.35.0") == []
    assert lint_deploy_to_version("0.35.0") == []
    assert lint_deploy_to_version("fa4380bc12") == []


def test_lint_deploy_to_version_rejects_placeholder():
    risks = lint_deploy_to_version("latest")
    assert any("placeholder" in r for r in risks)


def test_lint_deploy_to_version_rejects_empty():
    assert lint_deploy_to_version("") != []


def test_lint_deploy_to_version_rejects_free_text():
    risks = lint_deploy_to_version("release-candidate-7")
    assert any("neither a semver tag" in r for r in risks)


def test_set_property_rejects_a_malformed_deploy_component():
    board, client = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    result = board.set_property("page-1", "DeployComponent", "widget:foo")
    assert result["ok"] is False
    assert not [c for c in client.calls if c[0] == "PATCH"]


def test_set_property_rejects_a_placeholder_deploy_to_version():
    board, client = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    result = board.set_property("page-1", "DeployToVersion", "TBD")
    assert result["ok"] is False
    assert not [c for c in client.calls if c[0] == "PATCH"]


def test_set_property_accepts_a_well_formed_deploy_component_and_version():
    board, client = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    assert board.set_property("page-1", "DeployComponent", "app:notion")["ok"] is True
    assert board.set_property("page-1", "DeployToVersion", "v0.35.1")["ok"] is True


def test_set_property_accepts_the_none_sentinel_deploy_component():
    """Before the C3 lockstep fix, this write was rejected with 'doesn't
    match any known class' — the sentinel could be written to deploy_
    reconcile.py's own test fixtures but never to a real card."""
    board, client = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    result = board.set_property("page-1", "DeployComponent", "none")
    assert result["ok"] is True
    assert [c for c in client.calls if c[0] == "PATCH"]


def test_set_property_rejects_an_empty_string_deploy_component_or_version():
    """Regression: the lint used to only run when value.strip() was truthy,
    so blanking a Deploy* field to "" (or whitespace) skipped the linter
    entirely and wrote straight through — exactly the failure mode the lint
    exists to close, since kanban_check_deployed treats an empty value as
    permanently invalid."""
    board, client = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    result = board.set_property("page-1", "DeployComponent", "")
    assert result["ok"] is False
    assert not [c for c in client.calls if c[0] == "PATCH"]
    result = board.set_property("page-1", "DeployToVersion", "   ")
    assert result["ok"] is False
    assert not [c for c in client.calls if c[0] == "PATCH"]


def test_set_property_still_allows_clearing_a_deploy_field_with_none():
    """`value=None` is this method's own documented "clear the property"
    contract — a deliberate reset, not a malformed write, so it must not be
    rejected by the lint the way an empty string now is."""
    board, client = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    result = board.set_property("page-1", "DeployComponent", None)
    assert result["ok"] is True


def test_create_card_dedupes_by_finding_key_and_bumps_occurrence():
    board, client = _board({
        ("POST", f"/databases/{DB_ID}/query"): {"results": [_page(occ=2)]},
    })
    result = board.create_card(title="same finding", finding_key="resilience:x")
    assert result["is_new"] is False
    assert result["occurrence_count"] == 3
    patch = [c for c in client.calls if c[1] == "/pages/page-1"][0][2]
    assert patch["properties"]["OccurrenceCount"] == {"number": 3}
    callout = [c for c in client.calls if c[1] == "/blocks/page-1/children"][0][2]
    content = callout["children"][0]["callout"]["rich_text"][0]["text"]["content"]
    assert "🔁 Re-detected on" in content and "(occurrence #3)" in content
    # Regression guard: template copy must be English, never the retired
    # pt-BR wording (localization:kanban-card-template-english).
    assert "Re-detectado" not in content and "ocorrência" not in content


def test_redetecting_a_done_card_reopens_it_as_a_regression():
    board, client = _board({
        ("POST", f"/databases/{DB_ID}/query"): {"results": [_page(status="Done")]},
    })
    result = board.create_card(title="it came back", finding_key="resilience:x")
    assert result["regression"] is True
    assert result["status"] == "Backlog"
    patch = [c for c in client.calls if c[1] == "/pages/page-1"][0][2]
    assert patch["properties"]["Status"] == {"select": {"name": "Backlog"}}
    callout = [c for c in client.calls if c[1] == "/blocks/page-1/children"][0][2]
    content = callout["children"][0]["callout"]["rich_text"][0]["text"]["content"]
    assert "⚠ REGRESSION" in content and "REGRESSÃO" not in content


def test_create_card_body_headings_are_english():
    """Regression coverage for localization:kanban-card-template-english —
    the fixed/generated headings a Kanban card body gets must be English,
    not the retired pt-BR wording (e.g. '📋 Análise & Plano de Execução')."""
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", "/pages"): {"id": "new-1"},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    board.create_card(title="x", input_text="do the thing", plan="the plan")
    page = [c for c in client.calls if c[1] == "/pages"][0][2]
    headings = [
        "".join(t["text"]["content"] for t in b["heading_2"]["rich_text"])
        for b in page["children"] if b.get("type") == "heading_2"
    ]
    assert "🎯 Instructions for the Executor" in headings
    assert "📋 Analysis & Execution Plan" in headings
    assert not any("Instruções" in h or "Análise" in h or "Execução" in h for h in headings)


def test_bump_existing_plan_heading_is_english():
    board, client = _board({
        ("POST", f"/databases/{DB_ID}/query"): {"results": [_page(occ=1)]},
    })
    board.create_card(title="same finding", finding_key="resilience:x", plan="updated plan")
    callout = [c for c in client.calls if c[1] == "/blocks/page-1/children"][0][2]
    headings = [
        "".join(t["text"]["content"] for t in b["heading_2"]["rich_text"])
        for b in callout["children"] if b.get("type") == "heading_2"
    ]
    assert any(h.startswith("📋 Plan — ") for h in headings)
    assert not any("Plano" in h for h in headings)


def test_archived_cards_are_never_reopened():
    board, _ = _board({
        ("POST", f"/databases/{DB_ID}/query"): {"results": [_page(status="Archived")]},
    })
    result = board.create_card(title="old noise", finding_key="resilience:x")
    assert result["skipped"] is True
    assert result["reason"] == "archived"


# ── MCP layer ───────────────────────────────────────────────────────────

def _call(board, name, args):
    return asyncio.run(http_handler.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": name, "arguments": args}}, board=board))


def test_tools_list_matches_the_handler_table():
    listed = {t["name"] for t in http_handler.TOOLS_SCHEMA}
    assert listed == set(http_handler.HANDLERS)


def test_the_agents_platform_tools_are_not_advertised():
    """These two dispatch agents-platform runs — an orchestrator this app
    deliberately doesn't talk to. Advertising a tool that can't work is worse
    than not having it.

    The two attach_* tools used to be in this list. Both are implementable
    without an orchestrator, so both now ship.
    """
    listed = {t["name"] for t in http_handler.TOOLS_SCHEMA}
    assert listed.isdisjoint({"invoke_kanban_agent", "run_ready_cards"})
    assert {"attach_kanban_file", "attach_kanban_presentation"} <= listed


def test_create_kanban_task_priority_enum_and_default_are_english():
    """localization:kanban-card-template-english — the tool schema a caller
    sees, and the default applied when priority is omitted, must be English
    (board option names), not the retired pt-BR enum/default."""
    schema = next(t for t in http_handler.TOOLS_SCHEMA if t["name"] == "create_kanban_task")
    assert schema["inputSchema"]["properties"]["priority"]["enum"] == ["High", "Medium", "Low"]

    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", "/pages"): {"id": "new-1"},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    http_handler._h_create(board, {"title": "x"})
    props = [c for c in client.calls if c[1] == "/pages"][0][2]["properties"]
    assert props["Priority"] == {"select": {"name": "Medium"}}


def test_create_kanban_task_tool_schema_has_optional_parent_card():
    """parent_card must not be in `required` — making it required would
    break every existing caller of create_kanban_task."""
    schema = next(t for t in http_handler.TOOLS_SCHEMA if t["name"] == "create_kanban_task")
    assert "parent_card" in schema["inputSchema"]["properties"]
    assert "parent_card" not in schema["inputSchema"].get("required", [])


def test_mcp_h_create_threads_parent_card_through():
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", "/pages"): {"id": "new-1"},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    http_handler._h_create(board, {"title": "x", "parent_card": "epic-page-1"})
    props = [c for c in client.calls if c[1] == "/pages"][0][2]["properties"]
    assert props["ParentCard"] == {"relation": [{"id": "epic-page-1"}]}


def test_h_create_plumbs_plan_slug_through_to_the_board():
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", "/pages"): {"id": "new-1"},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    http_handler._h_create(board, {"title": "x", "plan_slug": "apmt-plan-umbrella-orchestration"})
    props = [c for c in client.calls if c[1] == "/pages"][0][2]["properties"]
    assert props["PlanSlug"] == {"rich_text": [{"text": {"content": "apmt-plan-umbrella-orchestration"}}]}


def test_h_list_plumbs_plan_slug_through_to_the_board():
    board, client = _board({("POST", f"/databases/{DB_ID}/query"): {"results": []}})
    http_handler._h_list(board, {"plan_slug": "apmt-plan-umbrella-orchestration"})
    query = [c for c in client.calls if c[0] == "POST"][0][2]
    assert query["filter"] == {
        "property": "PlanSlug",
        "rich_text": {"equals": "apmt-plan-umbrella-orchestration"},
    }


def test_need_attention_is_advertised_and_handled():
    assert "list_kanban_cards_need_attention" in {t["name"] for t in http_handler.TOOLS_SCHEMA}
    assert http_handler.HANDLERS["list_kanban_cards_need_attention"] is http_handler._h_need_attention


def test_h_need_attention_plumbs_limit_through_to_the_board():
    pages = [_need_attention_page(f"p{i}") for i in range(3)]
    board, client = _board({
        ("POST", f"/databases/{DB_ID}/query"): {"results": pages, "has_more": False},
    })
    result = http_handler._h_need_attention(board, {"limit": 2})
    assert result["count"] == 2
    assert len(result["cards"]) == 2


def test_mcp_need_attention_returns_cards_as_json_text():
    board, _ = _board({
        ("POST", f"/databases/{DB_ID}/query"): {"results": [_need_attention_page("p1")], "has_more": False},
    })
    resp = _call(board, "list_kanban_cards_need_attention", {"limit": 1})
    assert resp["result"]["isError"] is False
    assert "p1" in resp["result"]["content"][0]["text"]


def test_page_id_falls_back_to_the_gateway_injected_context():
    assert http_handler._page_id({"_aw_context": {"NOTION_TASK_ID": "ctx-page"}}) == "ctx-page"
    assert http_handler._page_id(
        {"page_id": "explicit", "_aw_context": {"NOTION_TASK_ID": "ctx-page"}}) == "explicit"


def test_mcp_list_returns_cards_as_json_text():
    board, _ = _board({("POST", f"/databases/{DB_ID}/query"): {"results": [_page()]}})
    resp = _call(board, "list_kanban_cards", {"limit": 1})
    assert resp["result"]["isError"] is False
    assert "A card" in resp["result"]["content"][0]["text"]


def test_mcp_reports_a_failed_op_as_an_error_not_a_success():
    board, _ = _board()
    resp = _call(board, "move_kanban_task", {"page_id": "p", "status": "need_human"})
    assert resp["result"]["isError"] is True


def test_mcp_surfaces_notions_own_error_body():
    """object_not_found here means "never shared with the integration" — the
    single most common failure, and unfixable from this side, so the body has
    to reach the caller."""
    class Boom(FakeClient):
        def request(self, method, path, body=None):
            raise NotionError(404, '{"code":"object_not_found"}')

    board = KanbanBoard(Boom(), KanbanConfig(FakeCtx()))
    resp = _call(board, "get_kanban_card", {"page_id": "p"})
    assert resp["result"]["isError"] is True
    assert "object_not_found" in resp["result"]["content"][0]["text"]


def test_qa_status_without_a_card_is_a_soft_ok():
    board, client = _board()
    resp = _call(board, "set_qa_status", {"status": "done"})
    assert resp["result"]["isError"] is False
    assert client.calls == []


def test_unknown_tool_is_an_error_not_a_crash():
    board, _ = _board()
    resp = _call(board, "nope", {})
    assert resp["result"]["isError"] is True


# ── rate limiting ───────────────────────────────────────────────────────

def test_a_429_is_retried_not_surfaced(monkeypatch):
    """A full board export is ~1000 calls back to back and trips Notion's
    ~3 req/s limit within seconds — the first --force run lost two cards to
    unretried 429s."""
    import urllib.error
    from notion_app.kanban import client as client_mod

    monkeypatch.setattr(client_mod.time, "sleep", lambda _s: None)
    calls = []

    class FakeResp:
        status = 200
        def read(self): return b'{"ok": true}'
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=None):
        calls.append(1)
        if len(calls) < 3:
            raise urllib.error.HTTPError(req.full_url, 429, "rate limited", {}, None)
        return FakeResp()

    monkeypatch.setattr(client_mod.urllib.request, "urlopen", fake_urlopen)
    c = client_mod.NotionClient(lambda: "ntn_x")
    assert c.request("GET", "/pages/x") == {"ok": True}
    assert len(calls) == 3


def test_retries_are_finite(monkeypatch):
    """Retrying forever would hang a sync behind a genuinely exhausted quota."""
    import urllib.error
    from notion_app.kanban import client as client_mod

    monkeypatch.setattr(client_mod.time, "sleep", lambda _s: None)

    def always_429(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 429, "rate limited", {}, None)

    monkeypatch.setattr(client_mod.urllib.request, "urlopen", always_429)
    c = client_mod.NotionClient(lambda: "ntn_x")
    try:
        c.request("GET", "/pages/x")
    except NotionError as exc:
        assert exc.status == 429
    else:
        raise AssertionError("expected NotionError")


def test_a_non_429_error_is_not_retried(monkeypatch):
    """A 404 means "never shared with the integration" — retrying can only
    waste the caller's time."""
    import urllib.error
    from notion_app.kanban import client as client_mod

    monkeypatch.setattr(client_mod.time, "sleep", lambda _s: None)
    calls = []

    def always_404(req, timeout=None):
        calls.append(1)
        raise urllib.error.HTTPError(req.full_url, 404, "nope", {}, None)

    monkeypatch.setattr(client_mod.urllib.request, "urlopen", always_404)
    c = client_mod.NotionClient(lambda: "ntn_x")
    try:
        c.request("GET", "/pages/x")
    except NotionError as exc:
        assert exc.status == 404
    assert len(calls) == 1


# ── attach_kanban_file ──────────────────────────────────────────────────
# The board half is covered with FakeClient; the upload half (hand-rolled
# multipart, since this app is stdlib-only) is covered against a fake
# urlopen, because that body is exactly what a `requests`-shaped port would
# have got for free and is the easiest thing here to get subtly wrong.

def test_attach_file_uploads_and_appends_an_image_block(tmp_path):
    png = tmp_path / "shot.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    board, fake = _board()

    result = board.attach_file("page-1", str(png))

    assert result["ok"] is True
    assert result["block_type"] == "image"
    assert result["bytes"] == len(b"\x89PNG\r\n\x1a\nfake")
    assert fake.uploads == [("shot.png", b"\x89PNG\r\n\x1a\nfake", None)]
    method, path, body = fake.calls[-1]
    assert (method, path) == ("PATCH", "/blocks/page-1/children")
    block = body["children"][0]
    assert block["type"] == "image"
    assert block["image"]["file_upload"] == {"id": "upload-1"}


def test_attach_file_block_type_follows_the_extension(tmp_path):
    for name, expected in [("report.pdf", "pdf"), ("log.txt", "file"),
                           ("diagram.svg", "image"), ("data.csv", "file"),
                           ("PHOTO.JPEG", "image")]:
        f = tmp_path / name
        f.write_bytes(b"x")
        board, fake = _board()
        assert board.attach_file("page-1", str(f))["block_type"] == expected


def test_attach_file_rejects_a_relative_path():
    board, fake = _board()
    result = board.attach_file("page-1", "notes/shot.png")
    assert result["ok"] is False
    assert "absolute" in result["error"]
    assert fake.uploads == []


def test_attach_file_rejects_a_missing_file(tmp_path):
    board, fake = _board()
    result = board.attach_file("page-1", str(tmp_path / "nope.png"))
    assert result["ok"] is False
    # The message has to say whose filesystem this is — "no such file" for a
    # path the caller can see in its own shell is the confusing case.
    assert "aw-workspace filesystem" in result["error"]
    assert fake.uploads == []


def test_attach_file_rejects_an_empty_file(tmp_path):
    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    board, fake = _board()
    result = board.attach_file("page-1", str(empty))
    assert result["ok"] is False
    assert fake.uploads == []


def test_attach_file_requires_a_page_id():
    board, _ = _board()
    try:
        http_handler._h_attach_file(board, {"file_path": "/tmp/x.png"})
    except ValueError as exc:
        assert "page_id" in str(exc)
    else:
        raise AssertionError("expected ValueError")


# ── upload_file_to_page ──────────────────────────────────────────────────
# Generic sibling of attach_kanban_file — same underlying board.attach_file,
# a different tool name/description so an agent working on an arbitrary
# Notion page (not a Kanban card) finds it.

def test_upload_file_to_page_is_advertised_and_handled():
    listed = {t["name"] for t in http_handler.TOOLS_SCHEMA}
    assert "upload_file_to_page" in listed
    assert "upload_file_to_page" in http_handler.HANDLERS


def test_upload_file_to_page_uploads_and_appends_a_block(tmp_path):
    pdf = tmp_path / "report.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    board, fake = _board()

    resp = _call(board, "upload_file_to_page", {"page_id": "page-9", "file_path": str(pdf)})

    assert resp["result"]["isError"] is False
    method, path, body = fake.calls[-1]
    assert (method, path) == ("PATCH", "/blocks/page-9/children")
    block = body["children"][0]
    assert block["type"] == "pdf"
    assert block["pdf"]["file_upload"] == {"id": "upload-1"}
    assert block["pdf"]["caption"] == []


def test_upload_file_to_page_writes_a_caption(tmp_path):
    png = tmp_path / "shot.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    board, fake = _board()

    board.attach_file("page-1", str(png), caption="source screenshot")

    method, path, body = fake.calls[-1]
    block = body["children"][0]
    assert block["image"]["caption"][0]["text"]["content"] == "source screenshot"


def test_upload_file_to_page_requires_a_page_id():
    board, _ = _board()
    try:
        http_handler._h_upload_file_to_page(board, {"file_path": "/tmp/x.pdf"})
    except ValueError as exc:
        assert "page_id" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_upload_file_to_page_rejects_a_missing_file(tmp_path):
    board, fake = _board()
    result = board.attach_file("page-1", str(tmp_path / "nope.pdf"))
    assert result["ok"] is False
    assert fake.uploads == []


def test_upload_file_posts_a_well_formed_multipart_body(monkeypatch):
    from notion_app.kanban import client as client_mod

    sent = {}

    def fake_urlopen(req, timeout=None):
        if req.full_url.endswith("/file_uploads"):
            class R:
                def read(self): return b'{"id":"fu-1","upload_url":"https://up.notion/fu-1"}'
                def __enter__(self): return self
                def __exit__(self, *a): return False
            return R()
        sent["url"] = req.full_url
        sent["headers"] = {k.lower(): v for k, v in req.headers.items()}
        sent["body"] = req.data

        class R2:
            def read(self): return b""
            def __enter__(self): return self
            def __exit__(self, *a): return False
        return R2()

    monkeypatch.setattr(client_mod.urllib.request, "urlopen", fake_urlopen)
    c = client_mod.NotionClient(lambda: "ntn_x")
    upload_id = c.upload_file("shot.png", b"BYTES")

    assert upload_id == "fu-1"
    assert sent["url"] == "https://up.notion/fu-1"
    ctype = sent["headers"]["content-type"]
    assert ctype.startswith("multipart/form-data; boundary=")
    boundary = ctype.split("boundary=")[1]
    body = sent["body"]
    # The bytes must survive verbatim, and the envelope must close properly —
    # Notion rejects a body whose final boundary is missing the -- suffix.
    assert b"BYTES" in body
    assert body.startswith(f"--{boundary}\r\n".encode())
    assert body.endswith(f"\r\n--{boundary}--\r\n".encode())
    assert b'name="file"; filename="shot.png"' in body
    assert b"Content-Type: image/png" in body


def test_upload_file_sanitises_a_filename_that_would_break_the_envelope():
    from notion_app.kanban.client import _multipart_body

    body = _multipart_body("BOUND", "file", 'ev"il\r\nname.png', "image/png", b"x")
    header = body.split(b"\r\n\r\n")[0]
    assert b'filename="ev\'il  name.png"' in header
    assert header.count(b"Content-Disposition") == 1


def test_upload_file_refuses_something_notion_would_reject(monkeypatch):
    from notion_app.kanban import client as client_mod

    def never(*_a, **_kw):
        raise AssertionError("should not have reached the network")

    monkeypatch.setattr(client_mod.urllib.request, "urlopen", never)
    c = client_mod.NotionClient(lambda: "ntn_x")
    oversize = b"x" * (client_mod.MAX_SINGLE_PART_UPLOAD_BYTES + 1)
    try:
        c.upload_file("big.bin", oversize)
    except NotionError as exc:
        assert exc.status == 413
    else:
        raise AssertionError("expected NotionError")


# ── delete_block_from_page ───────────────────────────────────────────────
# Archives a block — either directly by block_id, or by matching a
# filename/caption substring among the page's file/pdf/image blocks, since
# attach_file/upload_file_to_page never hand back a block_id to begin with.

def test_delete_block_from_page_is_advertised_and_handled():
    listed = {t["name"] for t in http_handler.TOOLS_SCHEMA}
    assert "delete_block_from_page" in listed
    assert "delete_block_from_page" in http_handler.HANDLERS


def test_delete_block_by_block_id_skips_the_lookup():
    board, fake = _board()
    result = board.delete_block("page-1", block_id="block-9")

    assert result == {"ok": True, "page_id": "page-1", "block_id": "block-9"}
    assert fake.calls == [("DELETE", "/blocks/block-9", None)]


def test_delete_block_by_match_finds_the_right_file_block():
    board, fake = _board(responses={
        ("GET", "/blocks/page-1/children?page_size=100"): {"results": [
            {"id": "block-1", "type": "paragraph", "paragraph": {"rich_text": []}},
            {"id": "block-2", "type": "pdf", "pdf": {"name": "old-report.pdf", "caption": []}},
            {"id": "block-3", "type": "image", "image": {"caption": [
                {"plain_text": "latest screenshot"}]}},
        ]},
    })

    result = board.delete_block("page-1", match="old-report")

    assert result == {"ok": True, "page_id": "page-1", "block_id": "block-2"}
    assert fake.calls[-1] == ("DELETE", "/blocks/block-2", None)


def test_delete_block_by_match_matches_on_caption_too():
    board, fake = _board(responses={
        ("GET", "/blocks/page-1/children?page_size=100"): {"results": [
            {"id": "block-1", "type": "image", "image": {"caption": [
                {"plain_text": "source screenshot"}]}},
        ]},
    })

    result = board.delete_block("page-1", match="screenshot")

    assert result["ok"] is True
    assert result["block_id"] == "block-1"


def test_delete_block_by_match_rejects_an_ambiguous_match():
    board, fake = _board(responses={
        ("GET", "/blocks/page-1/children?page_size=100"): {"results": [
            {"id": "block-1", "type": "pdf", "pdf": {"name": "report-v1.pdf", "caption": []}},
            {"id": "block-2", "type": "pdf", "pdf": {"name": "report-v2.pdf", "caption": []}},
        ]},
    })

    result = board.delete_block("page-1", match="report")

    assert result["ok"] is False
    assert len(result["candidates"]) == 2
    assert fake.calls == [("GET", "/blocks/page-1/children?page_size=100", None)]


def test_delete_block_by_match_reports_no_match():
    board, fake = _board(responses={
        ("GET", "/blocks/page-1/children?page_size=100"): {"results": []},
    })

    result = board.delete_block("page-1", match="nope")

    assert result["ok"] is False
    assert "no file/pdf/image block" in result["error"]


def test_delete_block_requires_block_id_or_match():
    board, _ = _board()
    result = board.delete_block("page-1")
    assert result["ok"] is False
    assert "block_id or match" in result["error"]


def test_delete_block_by_match_requires_a_page_id():
    board, _ = _board()
    result = board.delete_block("", match="old-report")
    assert result["ok"] is False
    assert "page_id is required" in result["error"]


def test_delete_block_handler_resolves_page_id_from_context():
    """A card-bound run can omit page_id and still match by filename — the
    same NOTION_TASK_ID fallback every other Kanban tool gets."""
    board, fake = _board(responses={
        ("GET", "/blocks/page-ctx/children?page_size=100"): {"results": [
            {"id": "block-1", "type": "pdf", "pdf": {"name": "old-report.pdf", "caption": []}},
        ]},
    })
    resp = asyncio.run(http_handler.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "delete_block_from_page",
                    "arguments": {"match": "old-report",
                                  "_aw_context": {"NOTION_TASK_ID": "page-ctx"}}}},
        board=board))
    assert resp["result"]["isError"] is False
    assert fake.calls[-1] == ("DELETE", "/blocks/block-1", None)


# ── attach_kanban_presentation ──────────────────────────────────────────
# The one place this app calls a service that isn't Notion. What matters is
# that the two halves degrade independently: the image is the payload, the
# share link is a bonus, and neither failing should invent success.

class FakePresentations:
    def __init__(self, png_path="/tmp/deck.png", title="A deck",
                 url="https://aw.example/api/apps/presentations/presentations/d1/html?token=t",
                 export_error=None, share_error=None):
        self.png_path, self.title, self.url = png_path, title, url
        self.export_error, self.share_error = export_error, share_error
        self.exported: list[str] = []
        self.shared: list[str] = []

    def export_png(self, presentation_id):
        from notion_app.presentations import PresentationsUnavailable
        if self.export_error:
            raise PresentationsUnavailable(self.export_error)
        self.exported.append(presentation_id)
        return self.png_path, self.title

    def share_url(self, presentation_id):
        from notion_app.presentations import PresentationsUnavailable
        if self.share_error:
            raise PresentationsUnavailable(self.share_error)
        self.shared.append(presentation_id)
        return self.url


def _board_with_presentations(pres, responses=None, config=None):
    client = FakeClient(responses)
    return KanbanBoard(client, KanbanConfig(FakeCtx(config)), pres), client


def test_attach_presentation_appends_the_image_then_the_bookmark(tmp_path):
    png = tmp_path / "deck.png"
    png.write_bytes(b"\x89PNG deck")
    pres = FakePresentations(png_path=str(png), title="Q4 review")
    board, fake = _board_with_presentations(pres)

    result = board.attach_presentation("page-1", "d1")

    assert result["ok"] is True
    assert result["shared"] is True
    assert result["title"] == "Q4 review"
    assert pres.exported == ["d1"] and pres.shared == ["d1"]

    appends = [c for c in fake.calls if c[1] == "/blocks/page-1/children"]
    assert len(appends) == 2, "image and bookmark are two separate appends"
    # Order matters: the monolith put the link *after* the image so the card
    # preview shows the picture, not a link chip.
    assert appends[0][2]["children"][0]["type"] == "image"
    bookmark = appends[1][2]["children"][0]
    assert bookmark["type"] == "bookmark"
    assert bookmark["bookmark"]["url"] == pres.url
    assert "Q4 review" in bookmark["bookmark"]["caption"][0]["text"]["content"]


def test_attach_presentation_still_attaches_when_there_is_no_share_link(tmp_path):
    """A workspace with no published URL must not get a bookmark pointing at a
    path — Notion would resolve it against notion.so."""
    png = tmp_path / "deck.png"
    png.write_bytes(b"\x89PNG deck")
    pres = FakePresentations(png_path=str(png), url="")
    board, fake = _board_with_presentations(pres)

    result = board.attach_presentation("page-1", "d1")

    assert result["ok"] is True
    assert result["shared"] is False
    assert "presentation_url" not in result
    assert "note" in result
    appends = [c for c in fake.calls if c[1] == "/blocks/page-1/children"]
    assert len(appends) == 1
    assert appends[0][2]["children"][0]["type"] == "image"


def test_attach_presentation_survives_a_share_failure(tmp_path):
    png = tmp_path / "deck.png"
    png.write_bytes(b"\x89PNG deck")
    pres = FakePresentations(png_path=str(png), share_error="share endpoint 500")
    board, _ = _board_with_presentations(pres)

    result = board.attach_presentation("page-1", "d1")

    assert result["ok"] is True and result["shared"] is False
    assert "share endpoint 500" in result["note"]


def test_attach_presentation_reports_an_export_failure_as_a_failure():
    pres = FakePresentations(export_error="aw-app-presentations cannot render right now")
    board, fake = _board_with_presentations(pres)

    result = board.attach_presentation("page-1", "d1")

    assert result["ok"] is False
    assert "cannot render" in result["error"]
    assert fake.uploads == [], "nothing should have been uploaded"


def test_attach_presentation_requires_a_presentation_id():
    board, _ = _board_with_presentations(FakePresentations())
    assert board.attach_presentation("page-1", "  ")["ok"] is False


def test_attach_presentation_does_not_bookmark_a_png_it_could_not_attach(tmp_path):
    """Export worked, the file didn't — a bookmark alone would claim the deck
    is on the card when it isn't."""
    pres = FakePresentations(png_path=str(tmp_path / "vanished.png"))
    board, fake = _board_with_presentations(pres)

    result = board.attach_presentation("page-1", "d1")

    assert result["ok"] is False
    assert [c for c in fake.calls if c[1] == "/blocks/page-1/children"] == []


# ── the presentations client ────────────────────────────────────────────

def test_client_calls_over_loopback_but_links_to_the_public_url(monkeypatch):
    """The distinction this whole module exists for: calling through the
    published URL would hit the tunnel edge's ~30s cut mid-render, and linking
    to loopback would give the user a URL only the container can open."""
    from notion_app import presentations as pres_mod

    monkeypatch.setenv("AW_WORKSPACE_API_KEY", "k")
    monkeypatch.setenv("AW_WORKSPACE_API_URL", "https://aw.example")
    monkeypatch.delenv("AW_LOCAL_API_URL", raising=False)
    monkeypatch.delenv("AW_PORT", raising=False)
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append((req.full_url, timeout))
        payload = (b'{"path":"/x/d1.png","title":"T"}' if req.full_url.endswith("/export")
                   else b'{"token":"tok"}')

        class R:
            def read(self): return payload
            def __enter__(self): return self
            def __exit__(self, *a): return False
        return R()

    monkeypatch.setattr(pres_mod.urllib.request, "urlopen", fake_urlopen)
    c = pres_mod.PresentationsClient()

    assert c.export_png("d1") == ("/x/d1.png", "T")
    assert seen[0][0].startswith("http://127.0.0.1:9030/")
    assert seen[0][1] == pres_mod.EXPORT_TIMEOUT_S

    url = c.share_url("d1")
    assert seen[1][0].startswith("http://127.0.0.1:9030/")
    assert url == ("https://aw.example/api/apps/presentations/presentations"
                   "/d1/html?token=tok")


def test_client_returns_no_link_when_the_workspace_is_unpublished(monkeypatch):
    from notion_app import presentations as pres_mod

    monkeypatch.setenv("AW_WORKSPACE_API_KEY", "k")
    monkeypatch.delenv("AW_WORKSPACE_API_URL", raising=False)
    monkeypatch.setattr(pres_mod, "_from_env_file", lambda _n: None)

    class R:
        def read(self): return b'{"token":"tok"}'
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(pres_mod.urllib.request, "urlopen", lambda *a, **kw: R())
    assert pres_mod.PresentationsClient().share_url("d1") == ""


def test_client_names_the_service_it_could_not_reach(monkeypatch):
    import urllib.error
    from notion_app import presentations as pres_mod

    monkeypatch.setenv("AW_WORKSPACE_API_KEY", "k")

    def refused(*_a, **_kw):
        raise urllib.error.URLError("Connection refused")

    monkeypatch.setattr(pres_mod.urllib.request, "urlopen", refused)
    try:
        pres_mod.PresentationsClient().export_png("d1")
    except pres_mod.PresentationsUnavailable as exc:
        assert "aw-app-presentations" in str(exc)
    else:
        raise AssertionError("expected PresentationsUnavailable")


def test_client_says_when_it_has_no_api_key(monkeypatch):
    from notion_app import presentations as pres_mod

    monkeypatch.delenv("AW_WORKSPACE_API_KEY", raising=False)
    monkeypatch.setattr(pres_mod, "_from_env_file", lambda _n: None)
    try:
        pres_mod.PresentationsClient().export_png("d1")
    except pres_mod.PresentationsUnavailable as exc:
        assert "AW_WORKSPACE_API_KEY" in str(exc)
    else:
        raise AssertionError("expected PresentationsUnavailable")


# ── get_card body / comments ────────────────────────────────────────────
# The properties summary is not the card. Anything dispatching an agent from
# a card needs the body (the task) and the comments (why it makes sense).

def test_get_card_summary_does_not_pay_for_body_or_comments():
    board, fake = _board({("GET", "/pages/page-1"): _page()})
    card = board.get_card("page-1")
    assert "body_md" not in card and "comments_md" not in card
    assert len(fake.calls) == 1, "summary is exactly one Notion call"


def test_get_card_can_include_body_and_comments():
    board, fake = _board({
        ("GET", "/pages/page-1"): _page(),
        ("GET", "/blocks/page-1/children?page_size=100"): {
            "results": [{"type": "paragraph",
                         "paragraph": {"rich_text": [{"plain_text": "Fix the thing"}]}}],
            "has_more": False},
        ("GET", "/comments?block_id=page-1&page_size=100"): {
            "results": [{"created_time": "2026-08-01", "rich_text": [{"plain_text": "tried X"}]}]},
    })
    card = board.get_card("page-1", include_body=True, include_comments=True)
    assert "Fix the thing" in card["body_md"]
    assert "tried X" in card["comments_md"]


def test_get_card_body_failure_does_not_sink_the_card():
    """A card whose body can't be read is still a card — returning nothing
    would make a dispatch path fail on a page it could otherwise act on."""
    def boom(_body):
        raise NotionError(404, "object_not_found")

    board, _ = _board({("GET", "/pages/page-1"): _page(),
                       ("GET", "/blocks/page-1/children?page_size=100"): boom})
    card = board.get_card("page-1", include_body=True)
    assert card["title"] == "A card"
    assert card["body_md"] == ""


def test_create_stamps_trusted_run_id_atomically():
    board, fake = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_PROVENANCE},
        ("POST", "/pages"): {"id": "new-page", "url": "https://notion.so/new-page"},
    })
    with caller_run("run-create"):
        result = board.create_card(title="Provenance")

    assert result["ok"] and result["is_new"]
    create = next(body for method, path, body in fake.calls
                  if method == "POST" and path == "/pages")
    props = create["properties"]
    assert props["CreateRunId"]["rich_text"][0]["text"]["content"] == "run-create"
    assert props["UpdateRunIds"]["rich_text"][0]["text"]["content"] == "[]"


def test_successful_update_appends_once_and_protects_managed_fields():
    state = {"runs": []}

    def page(_body):
        return {"id": "page-1", "properties": {
            "UpdateRunIds": {"type": "rich_text", "rich_text": [
                {"plain_text": json.dumps(state["runs"], separators=(",", ":"))}
            ]},
        }}

    def patch(body):
        value = body["properties"]["UpdateRunIds"]["rich_text"][0]["text"]["content"]
        state["runs"] = json.loads(value)
        return {}

    board, fake = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA_WITH_PROVENANCE},
        ("GET", "/pages/page-1"): page,
        ("PATCH", "/pages/page-1"): patch,
        ("POST", "/comments"): {},
    })
    with caller_run("run-update"):
        assert board.add_comment("page-1", "one")["ok"]
        assert board.add_comment("page-1", "two")["ok"]

    assert state["runs"] == ["run-update"]
    assert board.set_property("page-1", "CreateRunId", "spoof") == {
        "ok": False,
        "error": "CreateRunId is managed server-side and cannot be set directly",
    }
    provenance_patches = [body for method, path, body in fake.calls
                          if method == "PATCH" and path == "/pages/page-1"
                          and "UpdateRunIds" in body["properties"]]
    assert len(provenance_patches) == 1


def _provenance_board(initial):
    state = {"runs": list(initial)}

    def page(_body):
        return {"id": "page-1", "properties": {
            "UpdateRunIds": {"type": "rich_text", "rich_text": [
                {"plain_text": json.dumps(state["runs"], separators=(",", ":"))}]},
        }}

    def patch(body):
        props = body["properties"]
        if "UpdateRunIds" in props:
            state["runs"] = json.loads(props["UpdateRunIds"]["rich_text"][0]["text"]["content"])
        return {}

    board, fake = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": {**SCHEMA_WITH_PROVENANCE,
                                                        "Notes": {"type": "rich_text"}}},
        ("GET", "/pages/page-1"): page,
        ("PATCH", "/pages/page-1"): patch,
        ("POST", "/comments"): {},
    })
    return board, state


def test_full_update_run_ids_trims_oldest_and_real_write_succeeds():
    # A history the writer can actually have stored (fits the 2000 limit);
    # appending the newest id is what crosses it.
    old = [f"run-{i:03d}-" + "x" * 24 for i in range(57)]
    assert len(json.dumps(old, separators=(",", ":"))) == 1996
    board, state = _provenance_board(old)
    with caller_run("run-newest"):
        result = board.add_comment("page-1", "hello")
    assert result["ok"]
    assert state["runs"][-1] == "run-newest"
    assert state["runs"][0] != old[0] and old[0] not in state["runs"]
    assert state["runs"][:-1] == old[len(old) - (len(state["runs"]) - 1):]
    assert len(json.dumps(state["runs"], separators=(",", ":"))) <= 2000


def test_provenance_failure_never_fails_the_real_write(monkeypatch):
    board, _state = _provenance_board([])

    def boom(*_a, **_k):
        raise NotionError(409, "UpdateRunIds is not a JSON array")

    monkeypatch.setattr(board, "_record_update_run", boom)
    with caller_run("run-x"):
        result = board.add_comment("page-1", "hello")
    assert result["ok"]


def test_failed_mutation_does_not_stamp_update_run():
    board, fake = _board()
    with caller_run("run-failed"):
        result = board.add_comment("page-1", "")
    assert not result["ok"]
    assert not any(path == "/pages/page-1" for _method, path, _body in fake.calls)


# ── QA findings card ────────────────────────────────────────────────────

FINDING = {"title": "POST /x returns 500", "severity": "major",
           "evidence": "curl -X POST /x -> 500 {\"detail\":\"boom\"}"}


def _findings_board(existing=None):
    responses = {
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("GET", "/pages/origin-1"): _page("origin-1", title="Ship the thing", status="Testing"),
        ("POST", f"/databases/{DB_ID}/query"): {"results": [existing] if existing else []},
        ("POST", "/pages"): {"id": "find-1", "url": "https://notion.so/find-1"},
    }
    return _board(responses)


def _blocks(client, page_id):
    return [c[2]["children"] for c in client.calls
            if c[0] == "PATCH" and c[1] == f"/blocks/{page_id}/children"]


def test_qa_findings_creates_one_tagged_backlog_card_per_target_with_todos():
    board, client = _findings_board()
    result = board.record_qa_findings(target_slug="tgt-1", page_id="origin-1",
                                      revision="abc123", findings=[FINDING], summary="1 issue")
    assert result["ok"] is True and result["is_new"] is True and result["added"] == 1
    created = [c for c in client.calls if c[0] == "POST" and c[1] == "/pages"][0][2]["properties"]
    assert created["Status"] == {"select": {"name": "Backlog"}}
    assert created["Tags"] == {"multi_select": [{"name": "qa-findings"}]}
    assert created["FindingKey"]["rich_text"][0]["text"]["content"] == "qa-findings:tgt-1"
    todos = [b for group in _blocks(client, "find-1") for b in group if b["type"] == "to_do"]
    assert len(todos) == 1 and todos[0]["to_do"]["checked"] is False
    text = "".join(t["text"]["content"] for t in todos[0]["to_do"]["rich_text"])
    assert "POST /x returns 500" in text and "Ship the thing" in text
    assert any(t["text"].get("link", {}).get("url") == "https://notion.so/origin-1"
               for t in todos[0]["to_do"]["rich_text"])


def test_qa_findings_reuses_the_existing_card_and_reopens_a_done_one():
    board, client = _findings_board(existing=_page("find-1", status="Done"))
    result = board.record_qa_findings(target_slug="tgt-1", page_id="origin-1",
                                      revision="abc123", findings=[FINDING])
    assert result["ok"] is True and result["is_new"] is False and result["reopened"] is True
    assert not [c for c in client.calls if c[0] == "POST" and c[1] == "/pages"]
    assert [c for c in client.calls if c[0] == "PATCH" and c[1] == "/pages/find-1"]
    assert any(b["type"] == "to_do" for group in _blocks(client, "find-1") for b in group)


def test_qa_findings_reopens_an_archived_card_instead_of_dropping_the_findings():
    board, client = _findings_board(existing=_page("find-1", status="Archived"))
    result = board.record_qa_findings(target_slug="tgt-1", page_id="origin-1",
                                      revision="abc123", findings=[FINDING])
    assert result["ok"] is True and result["reopened"] is True
    assert any(b["type"] == "to_do" for group in _blocks(client, "find-1") for b in group)


def test_qa_findings_rejects_a_finding_without_evidence_and_a_missing_target():
    board, client = _findings_board()
    no_evidence = board.record_qa_findings(target_slug="tgt-1", page_id="origin-1", revision="r",
                                           findings=[{"title": "looks wrong"}])
    assert no_evidence["ok"] is False
    no_target = board.record_qa_findings(target_slug="", page_id="origin-1", revision="r",
                                         findings=[FINDING])
    assert no_target["ok"] is False
    assert not [c for c in client.calls if c[0] == "POST" and c[1] == "/pages"]


def test_create_card_writes_repo_and_summary_exposes_it():
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", "/pages"): {"id": "new-1", "url": "https://notion.so/new-1"},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    board.create_card(title="x", repo="aw-app-notion")
    props = [c for c in client.calls if c[1] == "/pages"][0][2]["properties"]
    assert props["Repo"] == {"rich_text": [{"text": {"content": "aw-app-notion"}}]}
    page = _page(page_id="new-1")
    page["properties"]["Repo"] = {"type": "rich_text", "rich_text": [{"plain_text": "aw-app-notion"}]}
    assert board._summarise(page)["repo"] == "aw-app-notion"


def test_create_card_omits_repo_when_empty_or_missing_from_schema():
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", "/pages"): {"id": "new-1"},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    board.create_card(title="x")
    assert "Repo" not in [c for c in client.calls if c[1] == "/pages"][0][2]["properties"]
    schema = {k: v for k, v in SCHEMA.items() if k != "Repo"}
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": schema},
        ("POST", "/pages"): {"id": "new-1"},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    board.create_card(title="x", repo="aw-app-notion")
    assert "Repo" not in [c for c in client.calls if c[1] == "/pages"][0][2]["properties"]


def test_list_cards_filters_by_repo_inside_the_query():
    board, client = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
                            ("POST", f"/databases/{DB_ID}/query"): {"results": []}})
    board.list_cards(repo="aw-app-notion")
    query = [c for c in client.calls if c[0] == "POST"][0][2]
    assert query["filter"] == {"property": "Repo", "rich_text": {"equals": "aw-app-notion"}}


def test_h_create_and_h_list_plumb_repo():
    board, client = _board({
        ("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
        ("POST", "/pages"): {"id": "new-1"},
        ("POST", f"/databases/{DB_ID}/query"): {"results": []},
    })
    http_handler._h_create(board, {"title": "x", "repo": "aw-app-notion"})
    props = [c for c in client.calls if c[1] == "/pages"][0][2]["properties"]
    assert props["Repo"] == {"rich_text": [{"text": {"content": "aw-app-notion"}}]}
    board, client = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA},
                            ("POST", f"/databases/{DB_ID}/query"): {"results": []}})
    http_handler._h_list(board, {"repo": "aw-app-notion"})
    query = [c for c in client.calls if c[0] == "POST"][0][2]
    assert query["filter"] == {"property": "Repo", "rich_text": {"equals": "aw-app-notion"}}


def test_list_cards_repo_filter_follows_live_column_type():
    schema = {**SCHEMA, "Repo": {"type": "select"}}
    board, client = _board({("GET", f"/databases/{DB_ID}"): {"properties": schema},
                            ("POST", f"/databases/{DB_ID}/query"): {"results": []}})
    board.list_cards(repo="aw-app-notion")
    query = [c for c in client.calls if c[0] == "POST"][0][2]
    assert query["filter"] == {"property": "Repo", "select": {"equals": "aw-app-notion"}}


def test_list_cards_repo_filter_missing_or_incompatible_column_is_explicit():
    for schema, needle in (({k: v for k, v in SCHEMA.items() if k != "Repo"}, "no Repo property"),
                           ({**SCHEMA, "Repo": {"type": "number"}}, "number")):
        board, client = _board({("GET", f"/databases/{DB_ID}"): {"properties": schema}})
        out = board.list_cards(repo="aw-app-notion")
        assert out["cards"] == [] and needle in out["warning"]
        assert not [c for c in client.calls if c[0] == "POST"]


# ── HITL card-moved hint (card 4365bf3b) ────────────────────────────────

def _capture_notify(monkeypatch):
    sent, threads = [], []
    real = cards_mod._notify_need_human

    def _spy(page_id, run_id):
        t = real(page_id, run_id)
        threads.append(t)
        return t
    monkeypatch.setattr(cards_mod, "_notify_need_human", _spy)
    monkeypatch.setattr(cards_mod.apmt, "notify_card_moved",
                        lambda page_id, run_id="": sent.append((page_id, run_id)) or {"ok": True})
    return sent, threads


def _join(threads):
    for t in threads:
        if t is not None:
            t.join(timeout=5)


def test_move_to_need_human_notifies_with_page_and_run_id_only(monkeypatch):
    sent, threads = _capture_notify(monkeypatch)
    board, _ = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    from notion_app.kanban.provenance import caller_run
    with caller_run("run-abc"):
        result = board.move_card("page-1", "need_human", "blocked on a decision")
    _join(threads)
    assert result["ok"] is True
    assert sent == [("page-1", "run-abc")]


def test_move_to_other_statuses_notifies_too(monkeypatch):
    """Card 4365bf3b slice 4: every move carries the hint so AP-MT can release a
    stale escalation when the card leaves Need Human."""
    sent, threads = _capture_notify(monkeypatch)
    board, _ = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    for status in ("in_progress", "done", "ready"):
        assert board.move_card("page-1", status)["ok"] is True
    _join(threads)
    assert sent == [("page-1", "")] * 3


def test_failed_need_human_move_does_not_notify(monkeypatch):
    sent, threads = _capture_notify(monkeypatch)
    board, _ = _board()
    assert board.move_card("page-1", "need_human")["ok"] is False  # no comment
    assert sent == [] and threads == []


def test_notify_failure_never_reaches_move_card(monkeypatch):
    def _boom(page_id, run_id=""):
        raise RuntimeError("relay exploded")
    monkeypatch.setattr(cards_mod.apmt, "notify_card_moved", _boom)
    threads = []
    real = cards_mod._notify_need_human
    monkeypatch.setattr(cards_mod, "_notify_need_human",
                        lambda p, r: threads.append(real(p, r)) or threads[-1])
    board, _ = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    result = board.move_card("page-1", "need_human", "blocked on a decision")
    _join(threads)
    assert result["ok"] is True


def test_notify_does_not_block_move_card(monkeypatch):
    import threading
    started, release = threading.Event(), threading.Event()

    def _slow(page_id, run_id=""):
        started.set()
        release.wait(10)
    monkeypatch.setattr(cards_mod.apmt, "notify_card_moved", _slow)
    board, _ = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    result = {}
    mover = threading.Thread(
        target=lambda: result.update(board.move_card("page-1", "need_human", "blocked")))
    try:
        mover.start()
        mover.join(timeout=3)
        # move_card returned while the notifier is still parked, not after it.
        assert not mover.is_alive(), "move_card waited for the notifier"
        assert started.wait(timeout=3), "notifier never started"
        assert result.get("ok") is True
    finally:
        release.set()
        mover.join(timeout=5)


def test_set_blocker_notifies_once(monkeypatch):
    sent, threads = _capture_notify(monkeypatch)
    board, _ = _board({("GET", f"/databases/{DB_ID}"): {"properties": SCHEMA}})
    board.set_blocker("page-1", "stuck")
    _join(threads)
    assert sent == [("page-1", "")]


def test_apmt_notify_card_moved_posts_only_page_and_run_id(monkeypatch):
    from notion_app import apmt
    seen = []
    monkeypatch.setattr(apmt, "_call", lambda m, p, b=None: seen.append((m, p, b)) or {"ok": True})
    apmt.notify_card_moved("p1", "r1")
    apmt.notify_card_moved("p2")
    assert seen == [("POST", "/hitl/card-moved", {"page_id": "p1", "run_id": "r1"}),
                    ("POST", "/hitl/card-moved", {"page_id": "p2"})]
