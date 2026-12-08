const { describeRun, attemptJobs, runArtifacts } = require('./run_facts.cjs');

module.exports = async ({ github, context }) => {
  try {
    const repository = context.repo;
    const { data: workflow } = await github.rest.actions.getWorkflow({
      ...repository, workflow_id: 'ci.yml',
    });
    const pulls = await github.paginate(github.rest.repos.listPullRequestsAssociatedWithCommit, {
      ...repository, commit_sha: context.sha, per_page: 100,
    });
    const merged = pulls.filter(pull => pull.merged_at && pull.merge_commit_sha === context.sha);
    const proof = {
      sha: context.sha, repository: `${repository.owner}/${repository.repo}`,
      workflow_id: workflow.id, sonar_enabled: process.env.SONAR_ENABLED === 'true',
      pull_requests: merged.map(pull => ({
        number: pull.number, merge_commit_sha: pull.merge_commit_sha, merged_at: pull.merged_at,
        base_ref: pull.base.ref, base_repository: pull.base.repo.full_name,
        head_repository: pull.head.repo?.full_name ?? null, head_sha: pull.head.sha,
      })),
      runs: [],
    };
    if (merged.length === 1) {
      const runs = await github.paginate(github.rest.actions.listWorkflowRuns, {
        ...repository, workflow_id: workflow.id, event: 'pull_request', head_sha: merged[0].head.sha, per_page: 100,
      });
      for (const run of runs) {
        proof.runs.push({
          run: describeRun(run),
          jobs: await attemptJobs(github, repository, run),
          artifacts: await runArtifacts(github, repository, run),
        });
      }
    }
    return proof;
  } catch (error) {
    return { error: error.message };
  }
};
