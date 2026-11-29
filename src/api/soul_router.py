"""FastAPI router exposing Agent Soul capabilities inside girlfriend-agent.

Endpoints:
- GET  /soul/context                 Compact ~800-token soul context + structured state
- GET  /soul/status                  Self-model, affect, presence, queue stats, SQS, brain cap
- POST /soul/planner/step            Execute one guarded autonomous planner step
- POST /soul/planner/prepare         Grok Bot Routine step 1: run guards & get planning brief
- POST /soul/planner/commit          Grok Bot Routine step 2: record action & discovery
- POST /soul/introspect              Run evidence-gated self-cognition correction
- GET  /soul/introspect/prepare      Grok Bot Routine step 1: get verified evidence packet
- POST /soul/self-model/revise       Grok Bot Routine step 2: commit evidence-backed revision
- POST /soul/correction              Capture explicit user correction / cognitive mismatch
- POST /soul/sleep                   Run sleep consolidation + decay + diary + SQS
- GET  /soul/work-queue              List autonomous work items
- POST /soul/work-queue              Enqueue a new goal / work item
- GET  /soul/revisions               List self-model revision history & introspections
- GET  /soul/diary                   List sleep diary entries
- GET  /soul/score                   Compute 8-metric Soul Quality Score (SQS)
- GET  /soul/evolutions              List risk-tiered evolution proposals
- POST /soul/evolutions/propose      Propose a new self-improvement
- POST /soul/evolutions/{id}/approve Approve a medium/high-risk evolution
- POST /soul/evolutions/{id}/reject  Reject a pending evolution
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

router = APIRouter(prefix="/soul", tags=["soul"])


class PlannerStepRequest(BaseModel):
    ignore_presence: bool = False


class PlannerCommitRequest(BaseModel):
    action: str
    reason: str
    outcome: str = "success"
    detail: str = ""
    discovery: str = ""
    new_goal: str = ""
    goal_plan: list[str] = Field(default_factory=list)
    planner_source: str = "host"


class SelfModelReviseRequest(BaseModel):
    summary: str | None = None
    strategy: str
    next_question: str | None = None
    uncertainties: list[str] | None = None
    evidence_strength: str | None = None
    corrections: list[dict[str, Any]] = Field(default_factory=list)
    new_rules: list[dict[str, str]] = Field(default_factory=list)
    evidence_ids: list[str] | None = None
    trigger_action: str = "host_introspect"


class UserCorrectionRequest(BaseModel):
    previous_assumption: str
    corrected_truth: str
    subject: str = "user_preference"
    key_name: str = "correction"
    detail: str = ""


class SleepRequest(BaseModel):
    min_age_hours: float = 24.0


class WorkItemCreateRequest(BaseModel):
    title: str
    description: str = ""
    source: str = "user"
    priority: int = 2
    set_as_working_goal: bool = True
    plan: list[str] = Field(default_factory=list)


class ProposeEvolutionRequest(BaseModel):
    description: str | None = None
    category: str | None = None
    code: str | None = None


class RejectEvolutionRequest(BaseModel):
    reason: str = "Rejected by user"


def _get_soul(request: Request):
    soul = getattr(request.app.state, "soul_engine", None)
    if soul is None:
        raise HTTPException(status_code=503, detail="SoulEngine not initialized")
    return soul


@router.get("/context")
async def soul_context(request: Request, max_chars: int = 3200, surface_discoveries: bool = False):
    soul = _get_soul(request)
    soul.store.record_host_access()
    return soul.get_context(max_chars=max_chars, surface_discoveries=surface_discoveries)


@router.get("/status")
async def soul_status(request: Request):
    soul = _get_soul(request)
    soul.store.record_host_access()
    return soul.get_status()


@router.post("/planner/step")
async def planner_step(req: PlannerStepRequest, request: Request):
    soul = _get_soul(request)
    return soul.planner.run_planner_step(ignore_presence=req.ignore_presence)


@router.post("/planner/prepare")
async def planner_prepare(req: PlannerStepRequest, request: Request):
    soul = _get_soul(request)
    soul.store.record_host_access()
    return soul.planner.prepare_planner_turn(ignore_presence=req.ignore_presence)


@router.post("/planner/commit")
async def planner_commit(req: PlannerCommitRequest, request: Request):
    soul = _get_soul(request)
    return soul.planner.commit_planner_turn(
        action=req.action,
        reason=req.reason,
        outcome=req.outcome,
        detail=req.detail,
        discovery=req.discovery,
        new_goal=req.new_goal,
        goal_plan=req.goal_plan,
        planner_source=req.planner_source,
    )


@router.post("/introspect")
async def soul_introspect(request: Request):
    soul = _get_soul(request)
    return soul.self_cognition.run_introspect()


@router.get("/introspect/prepare")
async def soul_introspect_prepare(request: Request):
    soul = _get_soul(request)
    soul.store.record_host_access()
    return soul.self_cognition.prepare_introspection()


@router.post("/self-model/revise")
async def soul_revise_self_model(req: SelfModelReviseRequest, request: Request):
    soul = _get_soul(request)
    res = soul.self_cognition.commit_revision(
        summary=req.summary,
        strategy=req.strategy,
        next_question=req.next_question,
        uncertainties=req.uncertainties,
        evidence_strength=req.evidence_strength,
        corrections=req.corrections,
        new_rules=req.new_rules,
        evidence_ids=req.evidence_ids,
        trigger_action=req.trigger_action,
    )
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("reason", "Revision rejected"))
    return res


@router.post("/correction")
async def soul_record_correction(req: UserCorrectionRequest, request: Request):
    soul = _get_soul(request)
    return soul.self_cognition.record_user_correction(
        previous_assumption=req.previous_assumption,
        corrected_truth=req.corrected_truth,
        subject=req.subject,
        key_name=req.key_name,
        detail=req.detail,
    )


@router.post("/sleep")
async def soul_sleep(req: SleepRequest, request: Request):
    soul = _get_soul(request)
    return soul.sleep_engine.run_sleep_cycle(min_age_hours=req.min_age_hours)


@router.get("/work-queue")
async def soul_work_queue_list(request: Request, status: str | None = None, limit: int = 20):
    soul = _get_soul(request)
    items = soul.store.list_work_items(status=status, limit=limit)  # type: ignore[arg-type]
    return {
        "stats": soul.store.get_work_item_stats().model_dump(),
        "items": [i.model_dump() for i in items],
    }


@router.post("/work-queue")
async def soul_work_queue_add(req: WorkItemCreateRequest, request: Request):
    soul = _get_soul(request)
    src = req.source if req.source in ("planner", "user", "evolution", "host", "care") else "user"
    item = soul.store.create_work_item(
        title=req.title,
        description=req.description,
        source=src,  # type: ignore[arg-type]
        priority=req.priority,
    )
    if req.set_as_working_goal:
        soul.store.set_working_goal(req.title, plan=req.plan or ([req.description] if req.description else []))
    return {"ok": True, "item": item.model_dump()}


@router.get("/revisions")
async def soul_revisions(request: Request, limit: int = 20):
    soul = _get_soul(request)
    return {
        "self_model": soul.store.get_self_model().model_dump(),
        "revisions": [r.model_dump() for r in soul.store.list_self_model_revisions(limit=limit)],
        "introspections": [i.model_dump() for i in soul.store.list_introspection_events(limit=limit)],
    }


@router.get("/diary")
async def soul_diary(request: Request, limit: int = 10):
    soul = _get_soul(request)
    return {"entries": [d.model_dump() for d in soul.store.list_diary_entries(limit=limit)]}


@router.get("/score")
async def soul_score(request: Request, window_hours: int = 24):
    soul = _get_soul(request)
    return soul.sleep_engine.compute_soul_score(window_hours=window_hours).model_dump()


@router.get("/evolutions")
async def soul_evolutions_list(request: Request, limit: int = 20):
    soul = _get_soul(request)
    return {"evolutions": [e.model_dump() for e in soul.store.list_evolutions(limit=limit)]}


@router.post("/evolutions/propose")
async def soul_evolutions_propose(req: ProposeEvolutionRequest, request: Request):
    soul = _get_soul(request)
    return soul.planner.propose_evolution(
        description=req.description,
        category=req.category,
        code=req.code,
    )


@router.post("/evolutions/{evo_id}/approve")
async def soul_evolutions_approve(evo_id: str, request: Request):
    soul = _get_soul(request)
    res = soul.planner.approve_evolution(evo_id)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("detail", "Approve failed"))
    return res


@router.post("/evolutions/{evo_id}/reject")
async def soul_evolutions_reject(evo_id: str, req: RejectEvolutionRequest, request: Request):
    soul = _get_soul(request)
    res = soul.planner.reject_evolution(evo_id, reason=req.reason)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("detail", "Not found"))
    return res
