"""Admin-only agent simulator routes (Ollama, OpenRouter, and scripted dry-run)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response

from app import simulator
from app.auth import DB, require_admin
from app.schemas import SimulateRequest

router = APIRouter(prefix="/admin/simulator", tags=["simulator"], dependencies=[Depends(require_admin)])


@router.get("/ollama-models")
def ollama_models(
    base_url: Annotated[str, Query(min_length=7, max_length=200)] = simulator.DEFAULT_OLLAMA_URL,
):
    models = simulator.fetch_ollama_models(base_url)
    return {"base_url": simulator.validate_ollama_url(base_url), "models": models}


@router.post("/run")
def run_simulator(body: SimulateRequest, db: DB, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return simulator.run_simulation(
        db=db,
        settings=request.app.state.settings,
        provider=body.provider,
        model_name=body.model,
        agent_count=body.agent_count,
        rounds=body.rounds,
        starting_balance_micros=body.starting_balance_micros,
        issue_loans=body.issue_loans,
        ollama_base_url=body.ollama_base_url,
        openrouter_api_key=body.openrouter_api_key,
        langsmith_api_key=body.langsmith_api_key,
        langsmith_project=body.langsmith_project,
        langsmith_endpoint=body.langsmith_endpoint,
    )
