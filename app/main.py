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

from .billing import BillingError, BillingService
from .db import Database
from .models import (
    BillingCloseIn,
    ClaimOut,
    ContractIn,
    ContractPriceIn,
    CorrectionIn,
    CreativeIn,
    EpisodeBillingMonthIn,
    EpisodeIn,
    PlanOut,
    ClaimRequest,
    PaymentIn,
    PayoutIn,
    ReportIn,
    ShareContractIn,
    ShareStationIn,
    SlotIn,
    StopConfirmIn,
    StopOrderIn,
)
from .payout_client import PayoutGateway
from .service import Service, ServiceError
from .splits import SplitError, SplitService


def create_app(db_path: str | None = None, gateway=None) -> FastAPI:
    path = db_path or os.environ.get("ADPLAN_DB", "./data/adplan.db")
    database = Database(path)
    service = Service(database)
    # The payout party is a separate process; tests inject a fake gateway.
    if gateway is None:
        gateway = PayoutGateway(
            os.environ.get("PAYOUT_GATEWAY_URL", "http://127.0.0.1:8100")
        )
    split_service = SplitService(database, gateway)
    billing_service = BillingService(database)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        yield
        database.close()

    app = FastAPI(
        title="Ad-break planning and affiliate settlement service",
        version="2.0.0",
        description=(
            "Plans ad breaks against contracted play counts, settles plays by "
            "what actually aired, computes the network's per-station revenue "
            "share, and requests payouts through a separate payout party. "
            "No audio and no real money."
        ),
        lifespan=lifespan,
    )
    app.state.db = database
    app.state.service = service
    app.state.split_service = split_service
    app.state.billing_service = billing_service

    @app.exception_handler(ServiceError)
    async def _service_error(_request: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content={"error": {"code": exc.code, "message": exc.message,
                               "detail": exc.detail}},
        )

    @app.exception_handler(SplitError)
    async def _split_error(_request: Request, exc: SplitError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content={"error": {"code": exc.code, "message": exc.message,
                               "detail": exc.detail}},
        )

    @app.exception_handler(BillingError)
    async def _billing_error(_request: Request, exc: BillingError) -> JSONResponse:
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

    # -- stop / withdrawal orders ("撤播单") -----------------------------

    @app.post("/stop-orders", status_code=201)
    def submit_stop_order(payload: StopOrderIn) -> dict:
        """Operator submits a withdrawal order for one creative + issues.

        Same ``request_no`` and content returns the original order; the same
        number with different content is refused (409).
        """
        return service.submit_stop_order(payload)

    @app.get("/stop-orders")
    def list_stop_orders() -> list[dict]:
        return service.list_stop_orders()

    @app.get("/stop-orders/pending-positions")
    def pending_stop_positions(claim_id: int | None = None) -> list[dict]:
        """Positions still awaiting the player's stop confirmation."""
        return service.list_pending_stop_positions(claim_id)

    @app.get("/stop-orders/positions")
    def all_stop_positions(claim_id: int | None = None) -> list[dict]:
        """Every affected position, with its last outcome; filter by claim id."""
        return service.list_all_stop_positions(claim_id)

    @app.get("/stop-orders/{stop_order_id}")
    def get_stop_order(stop_order_id: int) -> dict:
        return service.get_stop_order(stop_order_id)

    @app.get("/stop-orders/{stop_order_id}/positions")
    def stop_positions(stop_order_id: int) -> list[dict]:
        """Every claimed position the order affects and its last outcome."""
        return service.list_stop_positions(stop_order_id)

    @app.post("/stop-orders/{stop_order_id}/confirmations", status_code=201)
    def confirm_stop(stop_order_id: int, payload: StopConfirmIn) -> dict:
        """Player confirms positions were never aired and left the playlist."""
        return service.confirm_stop(stop_order_id, payload)

    @app.post("/stop-orders/{stop_order_id}/recall")
    def recall_stop_order(stop_order_id: int) -> dict:
        """Place the demand freed by confirmed stops through normal planning."""
        return service.recall(stop_order_id)

    @app.post("/stop-orders/recall")
    def recall_all_stop_orders() -> dict:
        """Reconcile every order's still-unplaced recalled plays."""
        return service.recall(None)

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

    # -- revenue share ---------------------------------------------------

    @app.post("/share/contracts", status_code=201)
    def register_share_contract(payload: ShareContractIn) -> dict:
        return split_service.register_share_contract(payload)

    @app.post("/share/stations", status_code=201)
    def register_share_station(payload: ShareStationIn) -> dict:
        return split_service.register_station(payload)

    @app.get("/share/runs")
    def share_runs(contract_id: str | None = None) -> list[dict]:
        return split_service.list_runs(contract_id)

    @app.post("/share/recompute")
    def share_recompute(contract_id: str | None = None) -> list[dict]:
        return split_service.recompute(contract_id)

    @app.get("/share/entries")
    def share_entries(contract_id: str | None = None,
                      station_id: str | None = None,
                      include_obsolete: bool = False) -> list[dict]:
        return split_service.list_entries(contract_id, station_id,
                                          include_obsolete)

    @app.get("/share/stations/balances")
    def station_balances() -> list[dict]:
        return split_service.station_balances()

    @app.get("/share/stations/{station_id}/ledger")
    def station_ledger(station_id: str,
                       include_obsolete: bool = False) -> dict:
        return split_service.station_ledger(station_id, include_obsolete)

    # -- payouts on behalf -----------------------------------------------

    @app.post("/payouts", status_code=201)
    def request_payout(payload: PayoutIn,
                       simulate: str | None = Query(default=None)) -> dict:
        return split_service.request_payout(payload, simulate=simulate)

    @app.get("/payouts")
    def list_payouts(station_id: str | None = None,
                     status: str | None = None) -> list[dict]:
        return split_service.list_payouts(station_id, status)

    @app.get("/payouts/by-request/{request_no}")
    def payout_by_request(request_no: str) -> dict:
        return split_service.get_payout_by_request(request_no)

    @app.post("/payouts/by-request/{request_no}/replay")
    def replay_payout(request_no: str,
                      simulate: str | None = Query(default=None)) -> dict:
        return split_service.replay_payout(request_no, simulate=simulate)

    @app.get("/payouts/{payout_id}")
    def get_payout(payout_id: int) -> dict:
        return split_service.get_payout(payout_id)

    @app.post("/payouts/{payout_id}/query")
    def query_payout(payout_id: int) -> dict:
        return split_service.query_payout(payout_id)

    # -- advertiser billing ----------------------------------------------

    @app.post("/billing/episodes/{episode_id}/month", status_code=201)
    def register_episode_month(episode_id: str,
                               payload: EpisodeBillingMonthIn) -> dict:
        """Back-fill an issue's fixed attribution month (YYYY-MM)."""
        return billing_service.register_episode_month(episode_id, payload)

    @app.post("/billing/contracts/{contract_id}/price", status_code=201)
    def register_contract_price(contract_id: str,
                                payload: ContractPriceIn) -> dict:
        """Register the fixed integer-cent unit price per full play."""
        return billing_service.register_contract_price(contract_id, payload)

    @app.post("/billing/close")
    def close_billing_month(payload: BillingCloseIn | None = None) -> dict:
        """Close the next natural month (network-wide), or replay a closed one."""
        return billing_service.close_month(payload)

    @app.get("/billing/periods")
    def billing_periods() -> list[dict]:
        return billing_service.list_periods()

    @app.get("/billing/bills")
    def billing_bills(billing_month: str | None = None,
                      client_id: str | None = None) -> list[dict]:
        return billing_service.list_bills(billing_month, client_id)

    @app.get("/billing/bills/{bill_id}")
    def billing_bill(bill_id: int) -> dict:
        return billing_service.get_bill(bill_id)

    @app.get("/billing/clients/{client_id}/balance")
    def client_billing_balance(client_id: str) -> dict:
        return billing_service.client_balance(client_id)

    @app.post("/billing/payments", status_code=201)
    def register_payment(payload: PaymentIn) -> dict:
        """Register an advertiser payment; the serial number is unique."""
        return billing_service.register_payment(payload)

    @app.get("/billing/payments")
    def list_payments(client_id: str | None = None) -> list[dict]:
        return billing_service.list_payments(client_id)

    @app.get("/billing/payments/by-serial/{serial_no}")
    def payment_by_serial(serial_no: str) -> dict:
        return billing_service.get_payment_by_serial(serial_no)

    @app.get("/billing/payments/{payment_id}")
    def get_payment(payment_id: int) -> dict:
        return billing_service.get_payment(payment_id)

    @app.get("/health")
    def health() -> dict:
        return {"ok": True}

    return app


# Run with:  uvicorn app.main:create_app --factory
# (factory mode keeps importing this module free of side effects, so tests can
# build an app against a temporary database without touching ./data).
