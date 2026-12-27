const RELEASES = 20;

// A run of a fork lies in this repository under any name it likes: only a release from main counts.
const releasedFromMain = (run, repository) => run.path === '.github/workflows/release.yml'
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
    if (artifact) return { run: run.id, artifact: artifact.id, sha256: artifact.digest.replace('sha256:', '') };
  }
  return null;
};

module.exports = async ({ github, context, core }, name) => {
  const found = await leftByRelease(github, context.repo, name);
  if (found) {
    core.info(`Release run ${found.run} left ${name}.`);
    core.setOutput('artifact', found.artifact);
    core.setOutput('sha256', found.sha256);
  } else {
    core.notice(`None of the last ${RELEASES} releases left ${name}: building it.`);
  }
};
