from pyracast.metering.jobs import ProjectionAdmission, ProjectionClassifier, run_epias_job


def deliver_epias(
    job_id: int,
    *,
    admit_background: ProjectionAdmission | None = None,
    classify: ProjectionClassifier | None = None,
) -> None:
    run_epias_job(job_id, admit_background=admit_background, classify=classify)
