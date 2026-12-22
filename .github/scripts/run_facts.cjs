const describeRun = run => ({
  id: run.id, run_attempt: run.run_attempt, workflow_id: run.workflow_id,
  path: run.path, repository: run.repository.full_name,
  head_repository: run.head_repository?.full_name ?? null, event: run.event,
  head_branch: run.head_branch, head_sha: run.head_sha, status: run.status,
  conclusion: run.conclusion, created_at: run.created_at,
  run_started_at: run.run_started_at,
  pulls: run.pull_requests?.map(pull => pull.number) ?? [],
});

const attemptJobs = async (github, repository, run) => (await github.paginate(github.rest.actions.listJobsForWorkflowRunAttempt, {
  ...repository, run_id: run.id, attempt_number: run.run_attempt, per_page: 100,
})).map(job => ({
  name: job.name, conclusion: job.conclusion, started_at: job.started_at, completed_at: job.completed_at,
}));

const runArtifacts = async (github, repository, run) => (await github.paginate(github.rest.actions.listWorkflowRunArtifacts, {
  ...repository, run_id: run.id, per_page: 100,
})).map(artifact => ({
  id: artifact.id, name: artifact.name, expired: artifact.expired,
  head_sha: artifact.workflow_run?.head_sha ?? null, created_at: artifact.created_at,
}));

const earlierAttempts = async (github, repository, run) => {
  const attempts = [];
  for (let attempt = 1; attempt < run.run_attempt; attempt += 1) {
    const { data } = await github.rest.actions.getWorkflowRunAttempt({
      ...repository, run_id: run.id, attempt_number: attempt,
    });
    attempts.push({ attempt, run_started_at: data.run_started_at });
  }
  return attempts;
};

const runFacts = async (github, repository, run) => ({
  run: describeRun(run),
  jobs: await attemptJobs(github, repository, run),
  artifacts: await runArtifacts(github, repository, run),
  earlier_attempts: await earlierAttempts(github, repository, run),
});

module.exports = { runFacts };
