const { describeRun, attemptJobs, runArtifacts } = require('./run_facts.cjs');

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
        run: describeRun(run),
        jobs: await attemptJobs(github, repository, run),
        artifacts: await runArtifacts(github, repository, run),
      });
    }
    return proof;
  } catch (error) {
    return { error: error.message };
  }
};
