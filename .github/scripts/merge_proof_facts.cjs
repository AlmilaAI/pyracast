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
        const jobs = (await github.paginate(github.rest.actions.listJobsForWorkflowRunAttempt, {
          ...repository, run_id: run.id, attempt_number: run.run_attempt, per_page: 100,
        })).map(job => ({
          name: job.name, conclusion: job.conclusion, started_at: job.started_at, completed_at: job.completed_at,
        }));
        const artifacts = (await github.paginate(github.rest.actions.listWorkflowRunArtifacts, {
          ...repository, run_id: run.id, per_page: 100,
        })).map(artifact => ({
          id: artifact.id, name: artifact.name, expired: artifact.expired,
          head_sha: artifact.workflow_run?.head_sha ?? null, created_at: artifact.created_at,
        }));
        proof.runs.push({
          run: {
            id: run.id, run_attempt: run.run_attempt, workflow_id: run.workflow_id,
            path: run.path, repository: run.repository.full_name,
            head_repository: run.head_repository?.full_name ?? null, event: run.event,
            head_branch: run.head_branch, head_sha: run.head_sha, status: run.status,
            conclusion: run.conclusion, created_at: run.created_at,
            run_started_at: run.run_started_at,
          },
          jobs,
          artifacts,
        });
      }
    }
    return proof;
  } catch (error) {
    return { error: error.message };
  }
};
