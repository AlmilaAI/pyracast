const { runFacts } = require('./run_facts.cjs');

const pullRequestFacts = (pull, runs) => ({
  number: pull.number, head_sha: pull.head.sha, base_ref: pull.base.ref, merged: pull.merged,
  head_repository: pull.head.repo?.full_name ?? null, runs,
});

const runById = async (github, repository, id) => {
  const { data: run } = await github.rest.actions.getWorkflowRun({ ...repository, run_id: id });
  return runFacts(github, repository, run);
};

// A run that reused another one names it in an artifact; the decision judges that run as well.
const reusedRuns = async (github, repository, tested) => {
  const known = new Set(tested.map(({ run }) => run.id));
  const reused = [];
  for (const { name } of tested.flatMap(({ artifacts }) => artifacts)) {
    const id = Number(/^reused-run-([0-9]+)$/.exec(name)?.[1]);
    if (!id || known.has(id)) continue;
    known.add(id);
    reused.push(await runById(github, repository, id));
  }
  return reused;
};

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
  return pullRequestFacts(pull, [...tested, ...await reusedRuns(github, repository, tested)]);
};

const pullRequestOnThisTree = async (github, repository, context) => {
  const { data: pull } = await github.rest.pulls.get({
    ...repository, pull_number: context.payload.pull_request.number,
  });
  const { data: commit } = await github.rest.git.getCommit({ ...repository, commit_sha: context.sha });
  const markers = await github.paginate(github.rest.actions.listArtifactsForRepo, {
    ...repository, name: `ci-tree-${commit.tree.sha}`, per_page: 100,
  });
  const tested = [];
  for (const id of new Set(markers.map(marker => marker.workflow_run.id))) {
    tested.push(await runById(github, repository, id));
  }
  return pullRequestFacts(pull, tested);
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
      landings: [], main_runs: [], runs: [],
    };
    if (context.eventName === 'pull_request') {
      proof.runs.push({
        ...await runById(github, repository, context.runId),
        pull_request: await pullRequestOnThisTree(github, repository, context),
      });
      return proof;
    }
    proof.landings = (await github.paginate(github.rest.actions.listWorkflowRuns, {
      ...repository, workflow_id: workflow.id, event: 'push', branch: 'main', head_sha: context.sha,
      per_page: 100,
    })).map(run => ({ id: run.id, created_at: run.created_at }));
    proof.main_runs = (await github.rest.actions.listWorkflowRuns({
      ...repository, workflow_id: workflow.id, event: 'push', branch: 'main', status: 'success',
      per_page: 100,
    })).data.workflow_runs.map(run => ({ id: run.id, head_sha: run.head_sha, created_at: run.created_at }));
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
