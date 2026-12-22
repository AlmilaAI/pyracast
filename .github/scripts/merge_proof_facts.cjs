const { runFacts } = require('./run_facts.cjs');

const queuedPullRequest = async (github, repository, workflow, group) => {
  const number = /^gh-readonly-queue\/main\/pr-([0-9]+)-/.exec(group.head_branch)?.[1];
  if (!number) return null;
  const { data: pull } = await github.rest.pulls.get({ ...repository, pull_number: Number(number) });
  const runs = await github.paginate(github.rest.actions.listWorkflowRuns, {
    ...repository, workflow_id: workflow.id, event: 'pull_request', head_sha: pull.head.sha, per_page: 100,
  });
  const tested = [];
  for (const run of runs) {
    tested.push(await runFacts(github, repository, run));
  }
  return {
    number: pull.number, head_sha: pull.head.sha, base_ref: pull.base.ref, merged: pull.merged,
    head_repository: pull.head.repo?.full_name ?? null, runs: tested,
  };
};

module.exports = async ({ github, context }) => {
  try {
    const repository = context.repo;
    const { data: workflow } = await github.rest.actions.getWorkflow({
      ...repository, workflow_id: 'ci.yml',
    });
    const proof = {
      sha: context.sha, repository: `${repository.owner}/${repository.repo}`,
      workflow_id: workflow.id, sonar_enabled: process.env.SONAR_ENABLED === 'true',
      landings: (await github.paginate(github.rest.actions.listWorkflowRuns, {
        ...repository, workflow_id: workflow.id, event: 'push', branch: 'main', head_sha: context.sha,
        per_page: 100,
      })).map(run => ({ id: run.id, created_at: run.created_at })),
      main_runs: (await github.rest.actions.listWorkflowRuns({
        ...repository, workflow_id: workflow.id, event: 'push', branch: 'main', status: 'success',
        per_page: 100,
      })).data.workflow_runs.map(run => ({ id: run.id, head_sha: run.head_sha, created_at: run.created_at })),
      runs: [],
    };
    const runs = await github.paginate(github.rest.actions.listWorkflowRuns, {
      ...repository, workflow_id: workflow.id, event: 'merge_group', head_sha: context.sha, per_page: 100,
    });
    for (const run of runs) {
      proof.runs.push({
        ...await runFacts(github, repository, run),
        pull_request: await queuedPullRequest(github, repository, workflow, run)
          .catch(error => ({ error: error.message })),
      });
    }
    return proof;
  } catch (error) {
    return { error: error.message };
  }
};
