"""
notion_app's backend sub-app.

Unlike aw-app-template's mode-agnostic ``build_routes()`` (no ``ctx``, works
standalone too), this app has **no standalone mode** — every route here
needs ``ctx.secrets`` (the token store), ``ctx.config`` (the Kanban board
settings) and ``ctx.package_dir`` (where this app's own ``mcp.json`` gets
regenerated), all of which only exist inside the real F4 framework runtime.
Same reasoning as aw-app-git, which has no ``__main__.py`` either.

``build_routes(ctx)`` is called once from ``plugin.py``'s ``activate()`` and
mounted at ``/api/apps/notion`` behind the runtime's ``IdentityGuard`` — see
``docs/knowledge_base/docs/architecture/adr-app-front-back-routes-dual-mode.md``.

The token itself is intentionally **not** routed through the generic
``POST /api/apps/notion/config`` endpoint (which would land it in
``loaded.config`` — plain, cloud-syncable app config, see
``src/apps/routes.py``'s ``save_app_config``). ``POST /settings`` here goes
straight to ``ctx.secrets`` instead, same pattern as aw-app-git's
``github_token`` — the config_schema's ``notion_token`` field exists only so
the settings UI knows to render it as a password input (``x-secret``); its
value is read here, in this app's own route, not by the generic config path.

The Kanban board settings (``kanban_database_id``, ``kanban_statuses``) are
the opposite case: a database id is not a credential, so it rides the generic
config path and is read back off ``ctx.config``.
"""
from __future__ import annotations

from fastapi import Body, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from . import apmt as apmt_mod, mcp_config, sync as sync_mod
from .job import SyncJob
from .kanban import schema as schema_mod
from .kanban.cards import KanbanBoard
from .kanban.client import NotionClient, NotionError
from .kanban.config import KanbanConfig
from .kanban.provenance import CALLER_RUN_ID_HEADER, caller_run

TOKEN_KEY = "notion_token"


def build_routes(ctx) -> FastAPI:
    app = FastAPI(title="notion")

    # Resolved per call, never snapshotted: a token saved (or cleared) at
    # runtime has to take effect without a restart.
    client = NotionClient(lambda: ctx.secrets.read(TOKEN_KEY))
    kanban_cfg = KanbanConfig(ctx)
    board = KanbanBoard(client, kanban_cfg)
    # One slot per app instance — see job.py for why it isn't a queue.
    job = SyncJob()

    def _kanban(fn, *args, **kwargs):
        """Run a board op, turning a NotionError into its real HTTP status
        instead of a 500 — a 404 from Notion ("shared with the integration?")
        and a 503 from us ("no database_id") are different problems and the
        caller can only tell them apart if we keep the codes."""
        try:
            return fn(*args, **kwargs)
        except NotionError as exc:
            return JSONResponse({"ok": False, "error": str(exc)},
                                status_code=exc.status if 400 <= exc.status < 600 else 502)

    @app.get("/status")
    async def status() -> dict:
        token = ctx.secrets.read(TOKEN_KEY)
        configured = bool(token)
        return {
            # "logged_in" is what the windows/main.json auth_status widget
            # binds to; "configured" is the same value under a name that
            # makes more sense outside that widget (tests, /mcp.json callers).
            "logged_in": configured,
            "configured": configured,
            "mcp_server_enabled": bool(mcp_config.build_mcp_servers(token)),
            "kanban": {
                "configured": kanban_cfg.configured,
                "database_id": kanban_cfg.database_id,
                "statuses": kanban_cfg.statuses,
                # Last ensure_schema outcome (activate / config change / the
                # ensure route) — cached, so polling status costs no Notion call.
                "schema": schema_mod.drift(schema_mod.last_result(kanban_cfg.database_id)),
            },
        }

    @app.post("/settings")
    async def save_settings(data: dict = Body(...)) -> dict:
        """Store the Notion token (secrets:own) and regenerate this app's
        own mcp.json from it. Does NOT hot-reload MCP Gateway — that
        requires aw-workspace core to call the gateway's internal /reload
        (see aw-app-mcp-tools/plugin.py's contributes.mcp.reload_on_save,
        which only fires off the generic config-save path this app
        deliberately avoids for the token). Reinstalling/restarting the
        mcp-gateway app picks up a freshly-saved token."""
        token = (data.get(TOKEN_KEY) or "").strip()
        if not token:
            return {"error": f"{TOKEN_KEY} is required"}
        ctx.secrets.write(TOKEN_KEY, token)
        doc = mcp_config.write_mcp_json(ctx.package_dir, token)
        # A new/rotated token may be the first one that can see the board —
        # repair its schema in the background (never delays this response).
        schema_mod.ensure_in_background(client, kanban_cfg.database_id)
        # Push the derived copy to agents-platform-multitenant (see apmt.py).
        # Deliberately NOT fatal: this app remains the source of truth, the
        # save has already succeeded locally, and the 360s reconcile repairs
        # a failed push without anyone doing anything. Reported in the body
        # so a failure is visible rather than only in a log.
        try:
            apmt = {"pushed": True, **apmt_mod.push_token(token, kanban_cfg.as_dict())}
        except apmt_mod.ApmtSyncError as exc:
            apmt = {"pushed": False, "reason": str(exc)}
        return {
            "ok": True,
            "logged_in": True,
            "configured": True,
            "mcp_server_enabled": bool(doc["mcpServers"]),
            "mcp_servers": sorted(doc["mcpServers"].keys()),
            "apmt": apmt,
        }

    @app.post("/logout")
    async def clear_token():
        """Disconnect Notion — locally AND in the control plane.

        The remote delete goes FIRST and a failure aborts the logout with the
        local token intact. Deleting locally first would leave the only copy
        of the token that can prove what to revoke in a service this app can
        no longer name, and would report success while a live token kept
        working — "I disconnected Notion" has to mean it everywhere or say so.
        Retrying the logout is safe: the remote delete is idempotent.
        """
        try:
            apmt = {"deleted": True, **apmt_mod.delete_token()}
        except apmt_mod.ApmtNotConfigured as exc:
            # No relay, therefore no remote copy to leave behind — the normal
            # state of a workspace that never pushed one. Logging out here is
            # not a lie, so it proceeds; the reason is still reported.
            apmt = {"deleted": False, "reason": str(exc)}
        except apmt_mod.ApmtSyncError as exc:
            return JSONResponse(
                {"ok": False, "logged_in": True, "configured": True,
                 "error": "the Notion token could not be deleted from "
                          f"agents-platform-multitenant, so it is still live there: {exc}",
                 "apmt": {"deleted": False, "reason": str(exc)}},
                status_code=502)
        ctx.secrets.delete(TOKEN_KEY)
        mcp_config.write_mcp_json(ctx.package_dir, None)
        return {"ok": True, "logged_in": False, "configured": False, "apmt": apmt}

    @app.get("/bot")
    async def bot_identity():
        """Read-only: this workspace's Notion bot identity, translated to the
        two ids agents-platform-multitenant's NotionSubscription mapping
        needs (Kanban "auto-criar sweep de Ready cards + automatizar/
        verificar webhook do Notion"). aw-app-agents-platform-runners calls
        this over loopback because it cannot read THIS app's Notion token —
        same boundary notion_token_sync.py already respects — see that
        app's notion_subscription.py for the caller.

        Notion's GET /v1/users/me for a bot integration carries no field
        literally named "integration_id" (verified against
        developers.notion.com/reference/get-self, 2026-09-21) — the bot's
        own top-level "id" IS what a webhook delivery's "integration_id"
        names (both identify the same internal-integration bot). "workspace_id"
        is bot.workspace_id, which Notion added specifically so an
        integration can discover it without the workspace owner's admin
        dashboard.
        """
        if not client.configured:
            return JSONResponse({"ok": False, "error": "no Notion token saved"},
                                status_code=409)

        def _fetch_bot() -> dict:
            me = client.request("GET", "/users/me")
            bot = me.get("bot") or {}
            return {
                "integration_id": me.get("id") or "",
                "workspace_id": bot.get("workspace_id") or "",
                "workspace_name": bot.get("workspace_name") or "",
            }

        return _kanban(_fetch_bot)

    @app.post("/apmt/sync")
    async def apmt_sync() -> dict:
        """Reconcile AP-MT's derived copy of the token against this app's own
        (see apmt.reconcile). Called every ``RECONCILE_INTERVAL_S`` (360s) by
        aw-app-agents-platform-runners' existing skills-sync watchdog, which
        is why there is no scheduler here; also a manual retry after a failed
        push or a half-failed logout."""
        return apmt_mod.reconcile(ctx.secrets.read(TOKEN_KEY), kanban_cfg.as_dict())

    @app.get("/mcp.json")
    async def mcp_json() -> dict:
        """Same document this app wrote to disk — convenience for
        inspecting what the gateway will see, without a shell into the
        container."""
        token = ctx.secrets.read(TOKEN_KEY)
        return {"mcpServers": mcp_config.build_mcp_servers(token)}

    # ------------------------------------------------------------------
    # Kanban — a REST mirror of the MCP tools. The MCP surface is what
    # agents use; these exist so the board is reachable from curl, the UI
    # and tests without speaking JSON-RPC.
    # ------------------------------------------------------------------

    @app.get("/kanban/cards")
    async def kanban_cards(status: str = "", source: str = "", plan_slug: str = "", repo: str = "",
                           limit: int = 25, order: str = "created"):
        return _kanban(board.list_cards, status=status, source=source,
                       plan_slug=plan_slug, repo=repo, limit=limit, order=order)

    @app.get("/kanban/cards/{page_id}")
    async def kanban_card(page_id: str, include_body: bool = False,
                          include_comments: bool = False):
        return _kanban(board.get_card, page_id, include_body=include_body,
                       include_comments=include_comments)

    @app.post("/kanban/cards")
    async def kanban_create(request: Request, data: dict = Body(...)):
        with caller_run(request.headers.get(CALLER_RUN_ID_HEADER)):
            return _kanban(board.create_card, **{
            k: data.get(k) for k in (
                "title", "finding_key", "priority", "agent_slug", "target_slug", "plan_slug", "repo",
                "input_text", "check_hint", "description", "plan", "source", "tags",
                "parent_card")
            if data.get(k) is not None
            })

    @app.post("/kanban/qa-findings")
    async def kanban_qa_findings(request: Request, data: dict = Body(...)):
        with caller_run(request.headers.get(CALLER_RUN_ID_HEADER)):
            return _kanban(board.record_qa_findings,
                           target_slug=data.get("target_slug") or "",
                           page_id=data.get("page_id") or "",
                           revision=data.get("revision") or "",
                           findings=data.get("findings") or [],
                           summary=data.get("summary") or "")

    @app.post("/kanban/move")
    async def kanban_move(request: Request, data: dict = Body(...)):
        with caller_run(request.headers.get(CALLER_RUN_ID_HEADER)):
            return _kanban(board.move_card, data.get("page_id") or "",
                           data.get("status") or "", data.get("comment") or "")

    @app.post("/kanban/comment")
    async def kanban_comment(request: Request, data: dict = Body(...)):
        with caller_run(request.headers.get(CALLER_RUN_ID_HEADER)):
            return _kanban(board.add_comment, data.get("page_id") or "",
                           data.get("text") or "")

    @app.get("/kanban/properties")
    async def kanban_get_properties(page_id: str, properties: str = ""):
        names = [p.strip() for p in properties.split(",") if p.strip()] or None
        return _kanban(board.get_properties, page_id, names)

    @app.post("/kanban/set-property")
    async def kanban_set_property(request: Request, data: dict = Body(...)):
        with caller_run(request.headers.get(CALLER_RUN_ID_HEADER)):
            return _kanban(board.set_property, data.get("page_id") or "",
                           data.get("property") or "", data.get("value"))

    @app.post("/kanban/schema/ensure")
    async def kanban_schema_ensure(dry_run: bool = False):
        """Validate the board against MANAGED_PROPERTIES and add whatever is
        missing (additive only — conflicts are reported, never touched).
        ``?dry_run=true`` reports without writing."""
        result = await run_in_threadpool(
            schema_mod.ensure_schema, client, kanban_cfg.database_id, dry_run)
        code = 200 if result["ok"] else (503 if not kanban_cfg.database_id else 502)
        return JSONResponse(result, status_code=code)

    @app.get("/kanban/cards-need-attention")
    async def kanban_cards_need_attention(limit: int = 10, reping: bool = False, offset: int = 0):
        """Sync wrapper over the same ``list_cards_need_attention`` the
        ``list_kanban_cards_need_attention`` MCP tool calls (_h_need_attention
        in mcp/http_handler.py) — for the kanban-sweep dag Workflow's
        synchronous http node to gate on, rather than requiring an MCP
        client. ``_kanban`` turns an unconfigured board's NotionError(503)
        into a real non-2xx, so the gate can tell "no work" from "broken".

        ``reping`` defaults to False — every existing caller (the dag
        Workflow's gate node included) keeps today's pure-read behaviour.
        See ``KanbanBoard.list_cards_need_attention`` for what True does
        (Kanban feature:kanban-need-human-deterministic-reping); whether the
        gate node itself opts in is a separate, not-yet-made decision.

        Run off the event loop via ``run_in_threadpool`` — this app is
        ``"tier": "inprocess"`` (shares the main server's single event loop),
        and the underlying scan is a paced, multi-request, possibly-retried
        Notion call (``NotionClient._pace()``'s own "served from a
        threadpool" invariant, client.py). The MCP path to the same method
        already gets this for free from its single dispatch point
        (mcp/http_handler.py's ``handle_request``); this route has no such
        shared wrapper, and is polled periodically by the kanban-sweep dag
        Workflow's http node, so a stall here recurs on every poll."""
        def _run(limit: int, reping: bool, offset: int) -> dict:
            result = board.list_cards_need_attention(limit=limit, reping=reping, offset=offset)
            out = {
                "has_work": result["count"] > 0,
                "cards": result["cards"],
                # Top-level mirror of counts.scanned: the AP-MT sweep gate
                # reads ``scanned`` from the body root (scanned/beyond_window).
                "scanned": result["scanned"],
                "next_offset": result.get("next_offset"),
                "counts": {"count": result["count"], "scanned": result["scanned"],
                          "truncated": result["truncated"]},
            }
            if reping:
                out["re_pinged"] = result["re_pinged"]
                out["reping"] = result["reping"]
            return out
        return await run_in_threadpool(_kanban, _run, limit, reping, offset)

    @app.get("/kanban/lane-counts")
    async def kanban_lane_counts():
        """Need Human / In Progress lane counts for the AP-MT ``planned_intake``
        gate node. Pure read (no reping, no writes); a non-2xx (503 when the
        board is unconfigured) lets the gate fail closed. Off the event loop
        for the same reason as ``cards-need-attention``."""
        return await run_in_threadpool(_kanban, board.lane_counts)

    @app.get("/kanban/planned-cards")
    async def kanban_planned_cards(plan_slug: str = "", target_slug: str = "",
                                   limit: int = 25):
        """Planned cards a Product Owner could pull into motion, for the
        ``plan-motion`` dag Workflow's http node (gate, then hand the payload
        to the PO agent node).

        ``plan_slug`` filters on the PlanSlug property (server side).
        ``target_slug`` filters on TargetSlug (also server side). Both are optional; with neither, the whole
        board's Planned column is returned. Alongside ``planned`` the
        payload carries ``in_flight`` — the Ready and In Progress cards of
        the same scope — so the picker can judge delivery order and the
        work already moving instead of ranking blind.

        ``has_work`` is true only when there is at least one Planned card;
        a scope with nothing Planned stops the workflow with zero LLM
        dispatch. Run off the event loop for the same reason as
        ``cards-need-attention``: several paced Notion calls."""
        def _run(plan_slug: str, target_slug: str, limit: int) -> dict:
            cap = max(1, min(int(limit or 25), 50))

            def scoped(status: str, n: int) -> list[dict]:
                # Both slugs are filtered inside the Notion query, never
                # after a single page: a post-filter on a full newest-first
                # page would report "no work" while matches sit on page 2.
                return board.list_cards(status=status, plan_slug=plan_slug,
                                        target_slug=target_slug, limit=n)["cards"]

            planned = scoped("planned", cap)
            in_flight = scoped("ready", 50) + scoped("running", 50)
            return {
                "has_work": len(planned) > 0,
                "plan_slug": plan_slug or None,
                "target_slug": target_slug or None,
                "planned": planned,
                "in_flight": in_flight,
                "counts": {"planned": len(planned), "in_flight": len(in_flight)},
            }
        return await run_in_threadpool(_kanban, _run, plan_slug, target_slug, limit)

    # ------------------------------------------------------------------
    # Notion → knowledge base sync (the monolith's ``./aw notion-sync``).
    # The CLI command in commands/notion_sync.py is a thin client over
    # these: the token lives in this app's secret store, which no other
    # process can read, so the work has to happen here.
    # ------------------------------------------------------------------

    @app.get("/sync/state")
    async def sync_state() -> dict:
        cfg = getattr(ctx, "config", None) or {}
        has_token = bool(ctx.secrets.read(TOKEN_KEY))
        return {
            **sync_mod.sync_state(),
            "root_page_id": cfg.get(sync_mod.ROOT_PAGE_KEY) or "",
            "bidirectional": bool(cfg.get(sync_mod.BIDIRECTIONAL_KEY, False)),
            "kanban_comments": bool(cfg.get(sync_mod.COMMENTS_KEY, True)),
            "kanban_flatten_migration": bool(cfg.get(sync_mod.FLATTEN_MIGRATION_KEY, False)),
            # Each half reports separately: a workspace can legitimately
            # mirror only the board, or only the notes.
            "notes_configured": has_token and bool(cfg.get(sync_mod.ROOT_PAGE_KEY)),
            "kanban_configured": has_token and kanban_cfg.configured,
        }

    @app.get("/sync/job")
    async def sync_job() -> dict:
        """The current (or last) sync job. Poll this after POST /sync."""
        return job.snapshot()

    @app.post("/sync")
    async def start_sync(data: dict = Body(default={})):
        """Kick off a sync in the BACKGROUND and return 202 immediately.

        A full sync walks every child page, every card, every nested block,
        then waits on the KB reindex — minutes, not seconds. Holding the HTTP
        connection open for that does not survive the BYOD tunnel, whose edge
        drops a long-held request and answers ``502 workspace offline`` while
        the work is still running perfectly well on this side. That is the
        same wall core's ``POST /api/apps/install`` hit (see its docstring),
        and this is the same answer: 202 + a pollable job.

        Poll ``GET /sync/job`` until ``status`` leaves ``running``.
        """
        cfg = getattr(ctx, "config", None) or {}
        override = data.get("bidirectional")
        flatten_override = data.get("flatten_migration")
        started = job.start(
            lambda: sync_mod.run_sync(
                client, cfg.get(sync_mod.ROOT_PAGE_KEY) or "", board,
                force=bool(data.get("force")),
                bidirectional=(bool(cfg.get(sync_mod.BIDIRECTIONAL_KEY, False))
                               if override is None else bool(override)),
                rebuild=data.get("rebuild", True) is not False,
                notes=data.get("notes", True) is not False,
                kanban=data.get("kanban", True) is not False,
                with_comments=bool(cfg.get(sync_mod.COMMENTS_KEY, True)),
                # §19 migration: off unless explicitly turned on via saved
                # config or this call's own override — never fires on a
                # routine sync by accident.
                flatten_migration=(bool(cfg.get(sync_mod.FLATTEN_MIGRATION_KEY, False))
                                   if flatten_override is None else bool(flatten_override)),
            ))
        if not started:
            return JSONResponse({"ok": False, "error": "a sync is already running",
                                 "job": job.snapshot()}, status_code=409)
        return JSONResponse(job.snapshot(), status_code=202)

    # ------------------------------------------------------------------
    # MCP — Streamable HTTP, auto-discovered by aw-mcp-gateway's app-scan
    # (see mcp/self_register.py + mcp/http_handler.py).
    # ------------------------------------------------------------------

    @app.post("/mcp")
    async def mcp_post(request: Request, data: dict | list = Body(...)):
        from .mcp.http_handler import handle_request as mcp_handle_request

        messages = data if isinstance(data, list) else [data]
        responses = []
        with caller_run(request.headers.get(CALLER_RUN_ID_HEADER)):
            for m in messages:
                r = await mcp_handle_request(m, board=board)
                if r is not None:
                    responses.append(r)
        if not responses:
            return Response(status_code=202)
        return JSONResponse(responses if isinstance(data, list) else responses[0])

    @app.get("/mcp")
    async def mcp_get():
        return Response(status_code=405)

    return app
