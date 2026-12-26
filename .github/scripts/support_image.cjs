const { execFileSync } = require('child_process');

const RELEASES = 20;

// A run of a fork lies in this repository under any name it likes: only a release from main counts.
const releasedFromMain = (run, repository) => run.path === '.github/workflows/release.yml'
  && ['workflow_run', 'workflow_dispatch'].includes(run.event)
  && run.head_branch === 'main'
  && run.head_repository?.full_name === `${repository.owner}/${repository.repo}`
  && run.conclusion === 'success';

const leftByRelease = async (github, repository, name) => {
  const { data } = await github.rest.actions.listWorkflowRuns({
    ...repository, workflow_id: 'release.yml', branch: 'main', status: 'success', per_page: RELEASES,
  });
  for (const run of data.workflow_runs.filter(candidate => releasedFromMain(candidate, repository))) {
    const { data: left } = await github.rest.actions.listWorkflowRunArtifacts({
      ...repository, run_id: run.id, name, per_page: 100,
    });
    const artifact = left.artifacts.find(candidate => candidate.name === name && !candidate.expired);
    if (artifact) return { run: run.id, artifact: artifact.id };
  }
  return null;
};

module.exports = async ({ github, context, core }, image) => {
  const folder = execFileSync('git', ['rev-parse', '--verify', `HEAD:deploy/${image}`], { encoding: 'utf8' }).trim();
  const name = `support-image-${image}-${folder}`;
  let found = null;
  try {
    found = await leftByRelease(github, context.repo, name);
  } catch (error) {
    core.warning(`The releases could not be read: ${error.message}`);
  }
  if (found) {
    core.info(`Release run ${found.run} left ${name}.`);
    core.setOutput('run', found.run);
    core.setOutput('artifact', found.artifact);
  } else {
    core.notice(`Building ${image}: none of the last ${RELEASES} releases left ${name}.`);
  }
};
