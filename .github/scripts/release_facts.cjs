const { landedFacts } = require('./merge_proof_facts.cjs');
const { runFacts } = require('./run_facts.cjs');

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

const dispatchedRun = async ({ github, context }, workflow, sha) => {
  const { data } = await github.rest.actions.listWorkflowRuns({
    ...context.repo, workflow_id: workflow.id, branch: 'main', event: 'workflow_dispatch', status: 'success',
    head_sha: sha, per_page: 1,
  });
  const [run] = data.workflow_runs;
  return run ? runFacts(github, context.repo, run) : null;
};

module.exports = async ({ github, context, core }, sha) => {
  const { data: workflow } = await github.rest.actions.getWorkflow({ ...context.repo, workflow_id: 'ci.yml' });
  const facts = {
    event: context.eventName, release_sha: sha,
    repository: `${context.repo.owner}/${context.repo.repo}`, workflow_id: workflow.id,
    dispatched: await dispatchedRun({ github, context }, workflow, sha),
    proof: await landedFacts({ github, context: { repo: context.repo, sha } }),
    deployments: null,
  };
  // Unreadable deployments leave the decision to the host, which refuses an older commit.
  try {
    facts.deployments = await productionDeployments({ github, context });
  } catch (error) {
    core.warning(`Production deployments unavailable: ${error.message}`);
  }
  return facts;
};
