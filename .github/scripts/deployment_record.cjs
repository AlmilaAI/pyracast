const recordState = ({ github, context }, deployment, state, url) =>
  github.rest.repos.createDeploymentStatus({
    ...context.repo, deployment_id: Number(deployment), state, log_url: url,
  });

// The deployment GitHub makes for a job names the newest commit of main, not the released one.
const startDeployment = async ({ github, context }, sha) => {
  const { data: { jobs } } = await github.rest.actions.listJobsForWorkflowRunAttempt({
    ...context.repo, run_id: context.runId, attempt_number: Number(process.env.GITHUB_RUN_ATTEMPT), per_page: 100,
  });
  const job = jobs.find(({ name }) => name === 'deploy');
  const { data: deployment } = await github.rest.repos.createDeployment({
    ...context.repo, ref: sha, environment: 'production', auto_merge: false, required_contexts: [],
  });
  await recordState({ github, context }, deployment.id, 'in_progress', job.html_url);
  return { id: deployment.id, url: job.html_url };
};

module.exports = { startDeployment, recordState };
