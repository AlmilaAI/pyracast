const RECENT = 10;

const productionDeployments = async ({ github, context }) => {
  const { data: deployments } = await github.rest.repos.listDeployments({
    ...context.repo, environment: 'production', per_page: RECENT,
  });
  const records = [];
  for (const { id, sha, created_at } of deployments) {
    const statuses = await github.paginate(github.rest.repos.listDeploymentStatuses, {
      ...context.repo, deployment_id: id, per_page: 100,
    });
    records.push({
      id, sha, created_at,
      statuses: statuses.map(status => ({ id: status.id, state: status.state, created_at: status.created_at })),
    });
  }
  return records;
};

const unfinishedReleases = async ({ github, context }) => {
  const { data } = await github.rest.actions.listWorkflowRuns({
    ...context.repo, workflow_id: 'release.yml', branch: 'main', per_page: 100,
  });
  const releases = [];
  for (const run of data.workflow_runs) {
    if (run.status === 'completed' || run.id === context.runId) continue;
    const jobs = await github.paginate(github.rest.actions.listJobsForWorkflowRunAttempt, {
      ...context.repo, run_id: run.id, attempt_number: run.run_attempt, per_page: 100,
    });
    releases.push({
      name: run.display_title,
      jobs: jobs.map(({ name, status, conclusion, steps }) => ({
        name, status, conclusion,
        steps: (steps ?? []).map(step => ({ name: step.name, conclusion: step.conclusion })),
      })),
    });
  }
  return releases;
};

module.exports = { productionDeployments, unfinishedReleases };
