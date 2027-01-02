"""The cause evidence every case needs, and the issues that will provide what cannot be shown yet."""

from __future__ import annotations

from .cause_evidence import LOG_ACCESS, CauseEvidence, Demand, EvidenceSource

LIVENESS = "server#12195"
FINDING_REASONS = "server#12197"
OPERATIONS_NOTICES = "server#12101"
JOB_AND_UPDATE_REASONS = "server#12199"
INSTALLER_EVENTS = "installer#439"

INBOX, ALARM, STACK_EVENT, ECS, LOG, PROBE, JOB = (
    EvidenceSource.INBOX, EvidenceSource.ALARM, EvidenceSource.STACK_EVENT, EvidenceSource.ECS, EvidenceSource.LOG,
    EvidenceSource.PROBE, EvidenceSource.JOB)

ANYTHING = r"\S"
IMAGE_ERROR = r"Cannot(Pull|Create|Start)|exec format error|exit code [1-9]"
START_ERROR = r"ResourceInitializationError|{missing_secret}"

FAILED_SERVICE = CauseEvidence(
    "the failed service resource with its reason", STACK_EVENT,
    ({"resource": r"^Service$", "status": r"_FAILED$", "reason": r"^(?!Resource \w+ cancelled)\S"},))
QUIET_UPGRADE = (
    CauseEvidence("no entry", INBOX, ({"rule": ANYTHING},), Demand.NEVER),
    CauseEvidence("no alarm", ALARM, ({"alarm": ANYTHING},), Demand.NEVER),
)
BAD_CONFIG = (
    CauseEvidence("the missing secret, or that a task could not be initialized", ECS, ({"reason": START_ERROR},)),
    CauseEvidence("the same reason in the failed-deployment or failed-task entry", INBOX,
                  ({"rule": r"^ecs-", "text": START_ERROR},), provided_by=(FINDING_REASONS, OPERATIONS_NOTICES)),
    FAILED_SERVICE,
)
BAD_IMAGE = (
    CauseEvidence("the pull or start error with the image", ECS, ({"images": r"{bad_image}", "reason": IMAGE_ERROR},)),
    CauseEvidence("the same error in the entry", INBOX,
                  ({"rule": r"^(ecs|image)-", "text": IMAGE_ERROR},), provided_by=(FINDING_REASONS,)),
    FAILED_SERVICE,
)

CAUSE_EVIDENCE: dict[str, tuple[CauseEvidence, ...]] = {
    "ecs_task_kill": (
        CauseEvidence("the stopped task with its stop code", ECS,
                      ({"kind": r"^stopped-task$", "task": r"^{stopped_task}$", "stopCode": r"^UserInitiated$"},)),
        CauseEvidence("no entry that blames the image, memory, a secret or the database", INBOX,
                      ({"headline": r"(?i)image|memory|\boom\b|secret|database|\brds-"},), Demand.NEVER),
    ),
    "database_failover": (
        CauseEvidence("a failover entry about this database", INBOX,
                      ({"rule": r"^rds-failover$", "subject": r'(^|[:"]){database}($|")'},)),
        CauseEvidence("the database's own event message", INBOX,
                      ({"rule": r"^rds-", "text": r"{failover_message}"},), provided_by=(FINDING_REASONS,)),
        CauseEvidence("a request or readiness failure that names the database", LOG, (
            {"line": r'"Id":\s*5021\b'}, {"line": r"Database unavailable"},
            {"line": r'"CheckName":\s*"DatabaseHealth",\s*"Status":\s*"Unhealthy"'})),
        CauseEvidence("liveness answers 200 all through", PROBE, ({"status": r"^200$"},), Demand.ALWAYS,
                      provided_by=(LIVENESS,)),
        CauseEvidence("no task is replaced", ECS, (
            {"kind": r"^started-task$"}, {"kind": r"^stopped-task$", "reason": r"(?i)health check"}), Demand.NEVER,
            provided_by=(LIVENESS,)),
        CauseEvidence("no watchdog notice that blames the deployment or the tasks", INBOX,
                      ({"rule": r"^watchdog-incident$", "title": r"diagnosed:(deployment_unknown|tasks_unhealthy)"},),
                      Demand.NEVER, provided_by=(LIVENESS, INSTALLER_EVENTS)),
    ),
    "worker_killed_mid_job": (
        CauseEvidence("why a failed import's attempt ended, with its worker", JOB, (
            {"job": r"^{failed_job}$", "message": r"^Attempt \d+ of \d+ lost", "worker": ANYTHING},
            {"job": r"^{failed_job}$", "errorCode": r"^import\.interrupted$", "worker": ANYTHING}),
            for_each="failed_job"),
        CauseEvidence("the lost attempt of an import another worker took over, with the first worker", JOB,
                      ({"job": r"^{resumed_job}$", "message": r"^Attempt \d+ of \d+ lost", "worker": ANYTHING},),
                      provided_by=(JOB_AND_UPDATE_REASONS,), for_each="resumed_job"),
        CauseEvidence("a failed-job entry that names the job", INBOX,
                      ({"rule": r"^background-job-failed$", "evidenceRefs": r'execution-job:{failed_job}"'},),
                      for_each="failed_job"),
    ),
    "worker_killed_without_warning": (
        CauseEvidence("the killed task with its stop code and the exit code of the server", ECS, (
            {"kind": r"^stopped-task$", "task": r"^{stopped_task}$", "stopCode": r"^EssentialContainerExited$",
             "reason": r"\bhonua ended with exit code 137\b"},)),
        CauseEvidence("the lost attempt of an import another worker took over, with the first worker", JOB,
                      ({"job": r"^{resumed_job}$", "message": r"^Attempt \d+ of \d+ lost", "worker": ANYTHING},),
                      provided_by=(JOB_AND_UPDATE_REASONS,), for_each="resumed_job"),
        CauseEvidence("no entry that blames memory", INBOX,
                      ({"headline": r"(?i)memory|\boom\b"},), Demand.NEVER),
    ),
    "bad_config_push": BAD_CONFIG,
    "upgrade_bad_config": BAD_CONFIG,
    "bad_image_deploy": BAD_IMAGE,
    "upgrade_bad_image": BAD_IMAGE,
    "expired_credential": (
        CauseEvidence("the refused key's request", LOG,
                      ({"line": r'(?=.*{refused_request}).*"StatusCode":\s*401\b'},)),
        CauseEvidence("no database or crash entry", INBOX,
                      ({"rule": r"^rds-|^ecs-task-(stopped|oom|crash-loop)$"},), Demand.NEVER),
    ),
    "s3_access_denied": (
        CauseEvidence("an object-storage-unreachable entry in the ops inbox", INBOX,
                      ({"rule": r"^object-storage-unreachable$", "subject": r"output-object-store"},)),
        CauseEvidence("a staged upload storage failure line naming the session", LOG, (
            {"line": r'(?=.*{failed_upload_session}).*"Id":\s*5660\b'},
            {"line": r'(?=.*"Id":\s*5660\b).*{failed_upload_session}'},
            {"line": r"Staged upload storage failed.*{failed_upload_session}"})),
        CauseEvidence("no task is replaced", ECS, (
            {"kind": r"^started-task$"}, {"kind": r"^stopped-task$", "reason": r"(?i)health check"}), Demand.NEVER),
        CauseEvidence("no entry that blames the image, memory, a secret or the database", INBOX,
                      ({"headline": r"(?i)image|memory|\boom\b|secret|database|\brds-"},), Demand.NEVER),
    ),
    "bake_time_synthetic_probe": (
        CauseEvidence("the alarm that fired in the bake window", ALARM, ({"alarm": r"^{fired_alarm}$"},)),
        CauseEvidence("the undo's reason, which names that alarm", STACK_EVENT,
                      ({"status": r"^UPDATE_ROLLBACK_IN_PROGRESS$", "reason": r"{fired_alarm}\b"},)),
        CauseEvidence("the alarm's name in the entry", INBOX,
                      ({"rule": r"^cloudwatch-alarm$", "text": r"{fired_alarm}\b"},),
                      provided_by=(OPERATIONS_NOTICES,)),
        CauseEvidence("that the release was undone", INBOX,
                      ({"text": r"(?i)UPDATE_ROLLBACK_(IN_PROGRESS|COMPLETE)|undone|rolled back"},),
                      provided_by=(JOB_AND_UPDATE_REASONS, INSTALLER_EVENTS)),
    ),
    "upgrade_good_image": QUIET_UPGRADE,
    "upgrade_good_config": QUIET_UPGRADE,
    "mixed_load_rolling_update": QUIET_UPGRADE,
}


def issues_behind(case_ids: list[str]) -> tuple[str, ...]:
    """Every run reads the server's log, so the access to it is always among them."""
    return tuple(sorted({LOG_ACCESS, *(reference for case_id in case_ids for item in CAUSE_EVIDENCE[case_id]
                                       for reference in item.provided_by)}))
