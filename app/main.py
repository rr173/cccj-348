"""FastAPI application.

No audio is accepted or produced here and no money moves: the service only
decides which creatives go into which ad break, and records what players say
actually aired.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from .db import Database
from .models import (
    ClaimOut,
    ContractIn,
    CorrectionIn,
    CreativeIn,
    EpisodeIn,
    PlanOut,
    ClaimRequest,
    ReportIn,
    SlotIn,
)
from .service import Service, ServiceError


def create_app(db_path: str | None = None) -> FastAPI:
    path = db_path or os.environ.get("ADPLAN_DB", "./data/adplan.db")
    database = Database(path)
    service = Service(database)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        yield
        database.close()

    app = FastAPI(
        title="Ad-break planning service",
        version="1.0.0",
        description=(
            "Plans ad breaks against contracted play counts. Plays are settled "
            "by what actually aired, not by being scheduled. No audio and no "
            "billing."
        ),
        lifespan=lifespan,
    )
    app.state.db = database
    app.state.service = service

    @app.exception_handler(ServiceError)
    async def _service_error(_request: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content={"error": {"code": exc.code, "message": exc.message,
                               "detail": exc.detail}},
        )

    # -- catalogue -------------------------------------------------------

    @app.post("/episodes", status_code=201)
    def create_episode(payload: EpisodeIn) -> dict:
        return service.create_episode(payload)

    @app.get("/episodes")
    def list_episodes() -> list[dict]:
        return service.list_episodes()

    @app.post("/episodes/{episode_id}/status")
    def set_episode_status(episode_id: str, status: str = Query(...)) -> dict:
        return service.set_episode_status(episode_id, status)

    @app.post("/slots", status_code=201)
    def create_slot(payload: SlotIn) -> dict:
        return service.create_slot(payload)

    @app.get("/slots")
    def list_slots() -> list[dict]:
        return service.list_slots()

    @app.post("/creatives", status_code=201)
    def create_creative(payload: CreativeIn) -> dict:
        return service.create_creative(payload)

    @app.get("/creatives")
    def list_creatives() -> list[dict]:
        return service.list_creatives()

    @app.post("/contracts", status_code=201)
    def create_contract(payload: ContractIn) -> dict:
        return service.create_contract(payload)

    @app.get("/contracts")
    def list_contracts() -> list[dict]:
        return service.list_contracts()

    # -- planning --------------------------------------------------------

    @app.post("/plans", status_code=201)
    def create_plan() -> PlanOut:
        return service.create_plan()

    @app.get("/plans")
    def list_plans() -> list[dict]:
        return service.list_plans()

    @app.get("/plans/{plan_id}")
    def get_plan(plan_id: int) -> PlanOut:
        return service.get_plan(plan_id)

    @app.post("/plans/{plan_id}/claims", status_code=201)
    def claim_plan(plan_id: int, payload: ClaimRequest | None = None) -> list[ClaimOut]:
        """The player claims whole segments.  Omit the body for the whole plan."""
        slot_ids = payload.slot_ids if payload is not None else None
        return service.claim_plan(plan_id, slot_ids)

    @app.get("/claims")
    def list_claims(slot_id: str | None = None) -> list[ClaimOut]:
        return service.list_claims(slot_id)

    @app.get("/claims/{claim_id}")
    def get_claim(claim_id: int) -> ClaimOut:
        return service.get_claim(claim_id)

    @app.post("/claims/{claim_id}/reports", status_code=201)
    def report(claim_id: int, payload: ReportIn) -> dict:
        return service.report(claim_id, payload)

    @app.post("/claims/{claim_id}/corrections", status_code=201)
    def correct(claim_id: int, payload: CorrectionIn) -> dict:
        return service.correct(claim_id, payload)

    @app.post("/claims/{claim_id}/return")
    def return_segment(claim_id: int) -> dict:
        return service.return_segment(claim_id)

    @app.get("/claims/{claim_id}/reports")
    def list_reports(claim_id: int) -> list[dict]:
        return service.list_reports(claim_id)

    # -- reporting -------------------------------------------------------

    @app.get("/facts")
    def list_facts(contract_id: str | None = None,
                   claim_id: int | None = None) -> list[dict]:
        return [f.model_dump() for f in service.list_facts(contract_id, claim_id)]

    @app.get("/status")
    def status() -> dict:
        return service.status()

    @app.get("/audit")
    def audit(entity: str | None = None, entity_id: str | None = None) -> list[dict]:
        return service.list_audit(entity, entity_id)

    @app.get("/health")
    def health() -> dict:
        return {"ok": True}

    return app


# Run with:  uvicorn app.main:create_app --factory
# (factory mode keeps importing this module free of side effects, so tests can
# build an app against a temporary database without touching ./data).
