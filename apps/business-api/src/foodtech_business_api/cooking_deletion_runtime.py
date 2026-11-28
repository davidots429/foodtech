"""Resume authorized cooking-data cleanup for one locked development request."""

import json
import os
import re
import sys
from uuid import UUID

import boto3
from botocore.config import Config

from .cooking_deletion_recovery import CookingDeletionRecovery
from .deletion_checkpoint_cipher import DeletionCheckpointCipher
from .deletion_progress import DeletionProgressStore
from .deletion_registry_recovery_cipher import DeletionRegistryRecoveryCipher
from .deletion_registry_store import DeletionRegistryStore
from .deletion_writer_fence import DeletionWriterFence
from .guarded_deletion_recovery import GuardedDeletionRecovery
from .job_binding_inventory import JobBindingInventory
from .job_binding_residual import JobBindingFinalResidualScan, JobBindingResidualScan
from .job_deletion_coordinator import JobDeletionCoordinator
from .job_deletion_inventory import JobDeletionInventory
from .job_deletion_recovery import JobDeletionRecovery
from .job_deletion_residual import JobFinalResidualScan, JobResidualScan
from .job_deletion_worker import JobDeletionWorker
from .job_meta_deletion import JobMetaDeletion
from .job_source_snapshot import JobSourceSnapshot
from .meal_aggregate_deletion_coordinator import MealAggregateDeletionCoordinator
from .meal_aggregate_deletion_inventory import MealAggregateDeletionInventory
from .meal_aggregate_deletion_recovery import MealAggregateDeletionRecovery
from .meal_aggregate_deletion_residual import MealAggregateResidualScan
from .meal_aggregate_deletion_worker import MealAggregateDeletionWorker
from .meal_deletion_coordinator import MealDeletionCoordinator
from .meal_deletion_inventory import MealDeletionInventory
from .meal_deletion_recovery import MealDeletionRecovery
from .meal_deletion_residual import MealFinalResidualScan, MealResidualScan
from .meal_deletion_worker import MealDeletionWorker
from .meal_meta_deletion import MealMetaDeletion
from .meal_source_snapshot import MealSourceSnapshot
from .profile_deletion_coordinator import ProfileDeletionCoordinator
from .profile_deletion_inventory import ProfileDeletionInventory
from .profile_deletion_recovery import ProfileDeletionRecovery
from .profile_deletion_residual import ProfileResidualScan
from .profile_deletion_worker import ProfileDeletionWorker
from .subject_identity import valid_subject
from .withdrawal_identity_worker import deadline


def compose_cleanup(*, source_table, progress, cipher, recovery):
    """Share the same storage, cipher and writer check across all cooking phases."""
    stores = {"source_table": source_table, "progress_store": progress, "cipher": cipher}
    fence = DeletionWriterFence(progress)
    boundary = {"recovery": recovery, "writer_fence": fence}

    profiles = ProfileDeletionInventory(**stores)
    profile = ProfileDeletionRecovery(**boundary, coordinator=ProfileDeletionCoordinator(
        inventory=profiles, worker=ProfileDeletionWorker(inventory=profiles, **stores),
        residual=ProfileResidualScan(**stores),
    ))

    jobs = JobDeletionInventory(**stores)
    job_residual = JobResidualScan(**stores)
    bindings = JobBindingResidualScan(**stores)
    job = JobDeletionRecovery(**boundary, coordinator=JobDeletionCoordinator(
        jobs=jobs, worker=JobDeletionWorker(inventory=jobs, **stores), bindings=JobBindingInventory(**stores),
        residual=job_residual, binding_residual=bindings,
        metadata=JobMetaDeletion(inventory=jobs, residual=job_residual, binding_residual=bindings),
        final_jobs=JobFinalResidualScan(**stores), final_bindings=JobBindingFinalResidualScan(**stores),
        sources=JobSourceSnapshot(inventory=jobs),
    ))

    meals = MealDeletionInventory(**stores)
    meal_residual = MealResidualScan(**stores)
    meal = MealDeletionRecovery(**boundary, coordinator=MealDeletionCoordinator(
        meals=meals, worker=MealDeletionWorker(inventory=meals, **stores), residual=meal_residual,
        metadata=MealMetaDeletion(inventory=meals, residual=meal_residual),
        final_residual=MealFinalResidualScan(**stores), sources=MealSourceSnapshot(inventory=meals),
    ))

    aggregates = MealAggregateDeletionInventory(**stores)
    aggregate = MealAggregateDeletionRecovery(**boundary, coordinator=MealAggregateDeletionCoordinator(
        inventory=aggregates, worker=MealAggregateDeletionWorker(inventory=aggregates),
        residual=MealAggregateResidualScan(**stores), writer_fence=fence,
    ))
    return CookingDeletionRecovery(profile=profile, job=job, meal=meal, aggregate=aggregate,
                                   progress_store=progress, cipher=cipher, writer_fence=fence)


def run_pass(worker, *, subject, request_id, limit, max_steps):
    if type(limit) is not int or not 1 <= limit <= 100 or type(max_steps) is not int or not 1 <= max_steps <= 25:
        raise ValueError("invalid cooking cleanup pass limits")
    blockers = ("writer_quiescence_required", "source_ownership_required", "residual_found")
    phases = {"PROFILE", "JOB", "MEAL", "AGGREGATES", "QUIESCENCE", "VERIFYING"}
    for steps in range(1, max_steps + 1):
        state = worker.step(authenticated_subject=subject, request_id=request_id, limit=limit)
        phase = state["phase"]
        if phase not in phases or any(name in state and state[name] is not True for name in blockers):
            raise ValueError("unexpected cooking cleanup phase")
        blocked = [name for name in blockers if name in state]
        if blocked or phase in {"QUIESCENCE", "VERIFYING"}:
            return {"phase": phase, "steps": steps, "blockers": blocked, "deletion_complete": False}
    return {"phase": phase, "steps": max_steps, "blockers": [], "deletion_complete": False}


def configured_worker():
    role_name = "foodtech-cooking-deletion-task-dev"
    if os.getenv("FOODTECH_COOKING_DELETION_ENABLED") != "true" or os.getenv("AWS_EXECUTION_ENV") != "AWS_ECS_FARGATE":
        raise ValueError("explicit ECS cooking cleanup configuration required")
    role = re.fullmatch(rf"arn:aws:iam::([0-9]{{12}}):role/{role_name}",
                        os.getenv("FOODTECH_COOKING_DELETION_ROLE_ARN", ""))
    if role is None:
        raise ValueError("reviewed cooking cleanup role required")
    account = role[1]
    region = "ap-southeast-2"
    key_pattern = rf"arn:aws:kms:{region}:{account}:key/[a-f0-9-]{{36}}"
    checkpoint, registry_key = (os.getenv(name, "") for name in
        ("FOODTECH_COOKING_DELETION_CHECKPOINT_KEY_ARN", "FOODTECH_COOKING_DELETION_REGISTRY_KEY_ARN"))
    if checkpoint == registry_key or any(not re.fullmatch(key_pattern, value) for value in (checkpoint, registry_key)):
        raise ValueError("separate reviewed checkpoint and Registry envelope keys required")

    session = boto3.Session(region_name=region)
    credentials = session.get_credentials()
    if credentials is None or credentials.method != "container-role":
        raise ValueError("ECS task credentials required")
    config = Config(retries={"mode": "standard", "total_max_attempts": 2}, connect_timeout=5,
                    read_timeout=15, proxies={}, ignore_configured_endpoint_urls=True,
                    account_id_endpoint_mode="disabled")
    sts = session.client("sts", config=config, endpoint_url=f"https://sts.{region}.amazonaws.com")
    identity = sts.get_caller_identity()
    expected = rf"arn:aws:sts::{account}:assumed-role/{role_name}/[A-Za-z0-9+=,.@_-]{{2,64}}"
    if identity.get("Account") != account or not re.fullmatch(expected, identity.get("Arn", "")):
        raise ValueError("unexpected cooking cleanup caller")

    endpoint = f"https://dynamodb.{region}.amazonaws.com"
    client = session.client("dynamodb", config=config, endpoint_url=endpoint)
    resource = session.resource("dynamodb", config=config, endpoint_url=endpoint)
    kms = session.client("kms", config=config, endpoint_url=f"https://kms.{region}.amazonaws.com")
    auth, registry, progress = ("foodtech-auth-sessions-dev", "foodtech-deletion-registry-dev",
                                "foodtech-deletion-progress-dev")
    store = DeletionProgressStore(auth_table=auth, registry_table=registry, progress_table=progress, client=client)
    source = resource.Table("foodtech-cooking-jobs-dev")
    cipher = DeletionCheckpointCipher(checkpoint, "dev", kms_client=kms,
        source_table_arn=f"arn:aws:dynamodb:{region}:{account}:table/{source.name}")
    recovery = GuardedDeletionRecovery(store=DeletionRegistryStore(registry, auth, client=client),
        recovery_cipher=DeletionRegistryRecoveryCipher(registry_key, "dev", kms_client=kms), client=client)
    return compose_cleanup(source_table=source, progress=store, cipher=cipher, recovery=recovery)


def main():
    try:
        subject = os.environ["FOODTECH_COOKING_DELETION_SUBJECT"]
        request_id = os.environ["FOODTECH_COOKING_DELETION_REQUEST_ID"]
        limit = int(os.getenv("FOODTECH_COOKING_DELETION_PAGE_SIZE", "20"))
        max_steps = int(os.getenv("FOODTECH_COOKING_DELETION_MAX_STEPS", "10"))
        seconds = int(os.getenv("FOODTECH_COOKING_DELETION_MAX_SECONDS", "120"))
        if (not valid_subject(subject) or str(UUID(request_id)) != request_id or not 1 <= limit <= 100
                or not 1 <= max_steps <= 25 or not 10 <= seconds <= 600):
            raise ValueError
    except (KeyError, ValueError):
        print("Explicit valid cooking cleanup scope and bounds required.", file=sys.stderr)
        return 2
    try:
        with deadline(seconds):
            result = run_pass(configured_worker(), subject=subject, request_id=request_id,
                              limit=limit, max_steps=max_steps)
    except Exception:
        print("Cooking cleanup could not continue. Reconcile the request before retrying.", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 1 if result["blockers"] or result["phase"] == "QUIESCENCE" else 0


if __name__ == "__main__":
    raise SystemExit(main())
