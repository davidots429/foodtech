"""Versioned comparison of two currently usable cooking assessments."""

import hashlib
import json
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict

from .cooking import SCORE_ITEMS, _context, _jeyuk_feed_safety_current, _pk, _read, _store_call
from .cooking_store import Conflict

router = APIRouter(prefix="/api/customer/cooking-jobs", tags=["assessment-comparison"])
LOAD_BAND_ORDER = {"PARTIAL": 0, "REFERENCE": 1, "OVER_RECOMMENDED": 2}


class ComparisonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    baseline_job_id: UUID


def _usable(meta: dict, pointer: dict | None) -> bool:
    return bool(meta["status"] == "COMPLETED" and meta["safety_status"] == "PASSED" and
                _jeyuk_feed_safety_current(meta) and
                not meta["evaluation_blocked"] and pointer and pointer["usable"] and
                int(pointer["safety_version"]) == int(meta["safety_version"]))


@router.post("/{candidate_job_id}/comparisons", status_code=201)
async def compare(candidate_job_id: UUID, request: Request, body: ComparisonRequest) -> dict:
    session, store = await _context(request, write=True)
    return await _calculate(session.subject, store, str(candidate_job_id), str(body.baseline_job_id),
                            expected_epoch=session.epoch)


async def _calculate(subject: str, store, candidate_id: str, baseline_id: str, *,
                     expected_epoch: int | None) -> dict:
    if baseline_id == candidate_id:
        raise HTTPException(422, "서로 다른 두 조리작업을 선택해야 합니다.")
    candidate_pk, baseline_pk = _pk(subject, candidate_id), _pk(subject, baseline_id)
    candidate_meta, candidate_pointer = await _store_call(store, store.read, candidate_pk)
    baseline_meta, baseline_pointer = await _store_call(store, store.read, baseline_pk)
    if not candidate_meta or not baseline_meta:
        raise HTTPException(404, "조리작업을 찾을 수 없습니다.")
    if not _usable(candidate_meta, candidate_pointer) or not _usable(baseline_meta, baseline_pointer):
        raise HTTPException(409, "두 작업 모두 현재 사용 가능한 완료 평가와 안전 통과 상태가 필요합니다.")
    assert candidate_pointer is not None and baseline_pointer is not None
    baseline = await _store_call(store, store.assessment, baseline_pk, int(baseline_pointer["version"]))
    candidate = await _store_call(store, store.assessment, candidate_pk, int(candidate_pointer["version"]))
    if not baseline or not candidate or baseline["status"] != "COMPLETED" or candidate["status"] != "COMPLETED" or \
            baseline["sk"] != baseline_pointer["assessment_sk"] or \
            candidate["sk"] != candidate_pointer["assessment_sk"]:
        raise HTTPException(409, "현재 평가 기록이 변경되었습니다. 다시 조회해 주세요.")
    if baseline_meta["menu"] != baseline["menu"] or candidate_meta["menu"] != candidate["menu"] or \
            baseline_meta["equipment_profile"] != baseline["equipment_profile"] or \
            candidate_meta["equipment_profile"] != candidate["equipment_profile"] or \
            (baseline_meta["menu"], baseline["scale_version"], baseline["equipment_profile"]) != \
            (candidate_meta["menu"], candidate["scale_version"], candidate["equipment_profile"]) or \
            set(baseline["scores"]) != set(SCORE_ITEMS) or set(candidate["scores"]) != set(SCORE_ITEMS) or \
            baseline["load_band"] not in LOAD_BAND_ORDER or \
            candidate["load_band"] not in LOAD_BAND_ORDER or \
            abs(LOAD_BAND_ORDER[baseline["load_band"]] -
                LOAD_BAND_ORDER[candidate["load_band"]]) > 1 or \
            (candidate_meta["menu"] != "JEYUK" and
             "OVER_RECOMMENDED" in {baseline["load_band"], candidate["load_band"]}):
        raise HTTPException(422, "메뉴·평가척도·장비와 조리량 구간이 비교 기준에 맞지 않습니다.")
    deltas = {name: int(candidate["scores"][name]) - int(baseline["scores"][name]) for name in SCORE_ITEMS}
    total_delta = sum(deltas.values())
    selector = {"baseline_job_id": baseline_id, "candidate_job_id": candidate_id,
                "baseline_job_version": int(baseline_meta["version"]),
                "candidate_job_version": int(candidate_meta["version"]),
                "baseline_assessment_version": int(baseline_pointer["version"]),
                "candidate_assessment_version": int(candidate_pointer["version"]),
                "baseline_safety_version": int(baseline_meta["safety_version"]),
                "candidate_safety_version": int(candidate_meta["safety_version"])}
    comparison_id = hashlib.sha256(json.dumps(selector, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    record = {"comparison_id": comparison_id, **selector,
              "derivation_version": "individual-improvement-v1",
              "compared_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "menu": candidate_meta["menu"], "equipment_profile": candidate["equipment_profile"],
              "scale_version": candidate["scale_version"],
              "baseline_recipe_version": baseline_meta["recipe_version"],
              "candidate_recipe_version": candidate_meta["recipe_version"],
              "baseline_load_band": baseline["load_band"], "candidate_load_band": candidate["load_band"],
              "load_band_relation": ("SAME" if baseline["load_band"] == candidate["load_band"]
                                     else "ADJACENT"),
              "baseline_actual_portions": baseline["actual_portions"],
              "candidate_actual_portions": candidate["actual_portions"],
              "baseline_actual_mass_kg": baseline["actual_mass_kg"],
              "candidate_actual_mass_kg": candidate["actual_mass_kg"],
              "baseline_load_percent": baseline["load_percent"],
              "candidate_load_percent": candidate["load_percent"],
              "baseline_score_percent": baseline["score_percent"],
              "candidate_score_percent": candidate["score_percent"],
              "baseline_quality_passed": baseline["quality_passed"],
              "candidate_quality_passed": candidate["quality_passed"],
              "candidate_quality_target": candidate["quality_target"],
              "score_deltas": deltas, "score_total_delta": total_delta,
              "improvement_status": "OBSERVED" if total_delta >= 2 else "NOT_OBSERVED",
              "recipe_improvement_status": "NOT_EVALUATED", "provenance": "SYNTHETIC"}
    try:
        return await _store_call(store, store.save_comparison, baseline_pk, candidate_pk,
                                 baseline_meta, candidate_meta, baseline_pointer, candidate_pointer, record,
                                 expected_epoch)
    except Conflict as exc:
        raise HTTPException(409, "평가 또는 안전 상태가 변경되었습니다. 다시 비교해 주세요.") from exc


async def refresh_dependents(store, job_pk: str, *, expected_epoch: int | None = None) -> dict[str, int]:
    prefix = "SCOPE#USER#"
    if not job_pk.startswith(prefix) or "#JOB#" not in job_pk:
        raise ValueError("invalid comparison dependency job scope")
    subject, job_id = job_pk[len(prefix):].rsplit("#JOB#", 1)
    if not subject or not job_id:
        raise ValueError("invalid comparison dependency job scope")
    refreshed = blocked = 0
    for dependency in await _store_call(store, store.comparison_dependencies, job_pk):
        baseline_pk, candidate_pk = dependency["baseline_pk"], dependency["candidate_pk"]
        if job_pk not in (baseline_pk, candidate_pk) or \
                not baseline_pk.startswith(f"SCOPE#USER#{subject}#JOB#") or \
                not candidate_pk.startswith(f"SCOPE#USER#{subject}#JOB#"):
            raise ValueError("invalid comparison dependency scope")
        baseline_id = baseline_pk.rsplit("#JOB#", 1)[1]
        candidate_id = candidate_pk.rsplit("#JOB#", 1)[1]
        try:
            if str(UUID(baseline_id)) != baseline_id or str(UUID(candidate_id)) != candidate_id:
                raise ValueError
        except ValueError as exc:
            raise ValueError("invalid comparison dependency job ID") from exc
        if dependency["sk"] != f"COMPARISON#DEP#{candidate_id}#{baseline_id}":
            raise ValueError("invalid comparison dependency key")
        baseline_meta, baseline_pointer = await _store_call(store, store.read, baseline_pk)
        candidate_meta, candidate_pointer = await _store_call(store, store.read, candidate_pk)
        if not baseline_meta or not candidate_meta or \
                not _usable(baseline_meta, baseline_pointer) or \
                not _usable(candidate_meta, candidate_pointer):
            blocked += 1
            continue
        await _calculate(subject, store, candidate_id, baseline_id, expected_epoch=expected_epoch)
        refreshed += 1
    return {"refreshed_group_count": refreshed, "blocked_group_count": blocked}


@router.get("/{candidate_job_id}/comparisons/history")
async def list_comparison_results(candidate_job_id: UUID, request: Request,
                                  limit: int = Query(20, ge=1, le=50),
                                  cursor: str | None = None) -> dict:
    if cursor and (len(cursor) != 64 or any(char not in "0123456789abcdef" for char in cursor)):
        raise HTTPException(400, "비교 결과 커서가 올바르지 않습니다.")
    _, store, candidate_pk, _, _ = await _read(request, str(candidate_job_id))
    return await _store_call(store, store.list_comparison_results, candidate_pk, limit, cursor)


@router.get("/{candidate_job_id}/comparisons/{comparison_id}")
async def get_comparison(candidate_job_id: UUID, comparison_id: str, request: Request) -> dict:
    _, _, record = await _record(candidate_job_id, comparison_id, request)
    return record


@router.get("/{candidate_job_id}/comparisons")
async def list_current_comparisons(candidate_job_id: UUID, request: Request,
                                   limit: int = Query(20, ge=1, le=50),
                                   cursor: str | None = None) -> dict:
    if cursor:
        try:
            if str(UUID(cursor)) != cursor:
                raise ValueError
        except ValueError as exc:
            raise HTTPException(400, "비교 목록 커서가 올바르지 않습니다.") from exc
    _, store, candidate_pk, _, _ = await _read(request, str(candidate_job_id))
    return await _store_call(store, store.list_current_comparisons, candidate_pk, limit, cursor)


@router.get("/{candidate_job_id}/comparisons/from/{baseline_job_id}/current")
async def get_current_comparison(candidate_job_id: UUID, baseline_job_id: UUID,
                                 request: Request) -> dict:
    _, store, candidate_pk, _, _ = await _read(request, str(candidate_job_id))
    pointer = await _store_call(store, store.current_comparison, candidate_pk, str(baseline_job_id))
    if not pointer:
        raise HTTPException(404, "현재 비교 결과를 찾을 수 없습니다.")
    comparison_id = pointer.get("comparison_id", "")
    if len(comparison_id) != 64 or any(char not in "0123456789abcdef" for char in comparison_id):
        raise HTTPException(404, "현재 비교 결과를 찾을 수 없습니다.")
    record = await _store_call(store, store.comparison, candidate_pk, comparison_id)
    if not record or record.get("baseline_job_id") != str(baseline_job_id) or \
            record.get("candidate_job_id") != str(candidate_job_id) or \
            record.get("comparison_id") != comparison_id:
        raise HTTPException(404, "현재 비교 결과를 찾을 수 없습니다.")
    return record


async def _record(candidate_job_id: UUID, comparison_id: str, request: Request, *, write: bool = False):
    if len(comparison_id) != 64 or any(char not in "0123456789abcdef" for char in comparison_id):
        raise HTTPException(400, "비교 기록 ID가 올바르지 않습니다.")
    session, store, pk, _, _ = await _read(request, str(candidate_job_id), write=write)
    record = await _store_call(store, store.comparison, pk, comparison_id)
    if not record or record.get("candidate_job_id") != str(candidate_job_id) or \
            record.get("comparison_id") != comparison_id:
        raise HTTPException(404, "비교 기록을 찾을 수 없습니다.")
    return session, store, record


@router.get("/{candidate_job_id}/comparisons/{comparison_id}/status")
async def comparison_status(candidate_job_id: UUID, comparison_id: str, request: Request) -> dict:
    session, store, record = await _record(candidate_job_id, comparison_id, request)
    changed = []
    for role in ("baseline", "candidate"):
        job_id = record[f"{role}_job_id"]
        meta, pointer = await _store_call(store, store.read, _pk(session.subject, job_id))
        if not meta or not _usable(meta, pointer) or \
                int(meta["version"]) != int(record[f"{role}_job_version"]) or \
                int(meta["safety_version"]) != int(record[f"{role}_safety_version"]) or \
                int(pointer["version"]) != int(record[f"{role}_assessment_version"]):
            changed.append(job_id)
    return {"comparison_id": comparison_id, "status": "STALE" if changed else "CURRENT",
            "changed_job_ids": changed, "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


@router.post("/{candidate_job_id}/comparisons/{comparison_id}/refresh", status_code=201)
async def refresh_comparison(candidate_job_id: UUID, comparison_id: str, request: Request) -> dict:
    session, store, record = await _record(candidate_job_id, comparison_id, request, write=True)
    try:
        baseline_id = UUID(record["baseline_job_id"])
    except (KeyError, ValueError, TypeError) as exc:
        raise HTTPException(409, "저장된 비교 조건을 다시 사용할 수 없습니다.") from exc
    return await _calculate(session.subject, store, str(candidate_job_id), str(baseline_id),
                            expected_epoch=session.epoch)
