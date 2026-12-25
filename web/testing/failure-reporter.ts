import { appendFileSync, statSync } from "node:fs";
import path from "node:path";
import { stripVTControlCharacters } from "node:util";
import type {
    FullConfig,
    FullResult,
    Reporter,
    Suite,
    TestCase,
    TestError,
    TestResult,
    TestStep,
    WorkerInfo,
} from "@playwright/test/reporter";
import type { CoveragePartIdentity } from "./merge-coverage";

const summaryLimitBytes = 1024 * 1024;
const htmlEntities: Record<string, string> = {
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
};

type Part = Pick<CoveragePartIdentity, "index" | "count">;
type FailureScope = { browser: true } | { part: Part };
type ReporterOptions = { browser?: true; part?: Part };

export function literalText(text: string): string {
    return stripVTControlCharacters(text)
        .replace(/[\p{Cc}\p{Cf}\u2028\u2029]+/gu, " ")
        .replace(
            /[&<>"'*_[\]`\\|~#@]/gu,
            (character) =>
                htmlEntities[character] ?? `&#${character.charCodeAt(0)};`,
        );
}

function firstErrorLine(error: TestError): string {
    for (const text of [error.message, error.value, error.stack]) {
        const line = stripVTControlCharacters(text ?? "")
            .split(/[\r\n\u2028\u2029]/u)
            .map((part) => literalText(part).trim())
            .find(Boolean);
        if (line) return line;
    }
    return "See the Playwright step log for error details.";
}

function sameError(error: TestError, observed: TestError): boolean {
    if (observed === error || (error.stack && observed.stack === error.stack))
        return true;
    const description = error.message ?? error.value;
    return (
        !!description &&
        (observed.message ?? observed.value) === description &&
        (!error.stack ||
            !observed.stack ||
            observed.stack.endsWith(error.stack) ||
            error.stack.endsWith(observed.stack))
    );
}

function matchingSteps(
    steps: readonly TestStep[],
    error: TestError,
): TestStep[] {
    return steps.flatMap((step) => {
        const inner = matchingSteps(step.steps, error);
        if (inner.length) return inner;
        return step.error && sameError(error, step.error) ? [step] : [];
    });
}

function executionFailures(
    label: string,
    test: TestCase,
    execution: TestResult,
): string[] {
    if (
        execution.status === test.expectedStatus ||
        execution.status === "skipped"
    )
        return [];

    const attempt =
        test.results.length > 1 ? ` (attempt ${execution.retry + 1})` : "";
    const prefix = `- ${label}${attempt}`;
    if (execution.errors.length === 0) {
        if (execution.status === "interrupted") return [];
        return [
            `${prefix} [test]: Playwright reported ${execution.status} (expected ${test.expectedStatus}).`,
        ];
    }

    return execution.errors.map((error) => {
        const [match, duplicate] = matchingSteps(execution.steps, error);
        const step = duplicate ? undefined : match;
        const phase = literalText(step?.category ?? "test");
        const stepTitle = step ? ` (${literalText(step.title)})` : "";
        return `${prefix}${stepTitle} [${phase}]: ${firstErrorLine(error)}`;
    });
}

function failedCases(
    tests: readonly TestCase[],
    failOnFlakyTests = false,
): TestCase[] {
    return tests.filter((test) => {
        const outcome = test.outcome();
        return (
            outcome === "unexpected" ||
            (outcome === "flaky" && failOnFlakyTests)
        );
    });
}

function failedCaseLines(test: TestCase, root: string): string[] {
    const file = path
        .relative(root, test.location.file)
        .split(path.sep)
        .join("/");
    const title = test.titlePath().slice(3).join(" › ");
    const label = `${literalText(test.id)} — ${literalText(file)}:${test.location.line} — ${literalText(title)}`;
    return test.results.flatMap((execution) =>
        executionFailures(label, test, execution),
    );
}

// Playwright gives a reporter named on its command line no options: the part is then its shard.
function failureScope(
    { browser, part }: ReporterOptions,
    config?: FullConfig,
): FailureScope {
    if (browser) return { browser };
    const { current, total } = config?.shard ?? { current: 1, total: 1 };
    return { part: part ?? { index: current, count: total } };
}

function failureContext(scope: FailureScope, cases: readonly TestCase[]) {
    const browser = "browser" in scope;
    const label = browser
        ? "Browser scenarios"
        : `Web part ${scope.part.index}/${scope.part.count}`;
    const attempt = process.env.GITHUB_RUN_ATTEMPT;
    const traceAvailable = cases.some((test) =>
        test.results.some((execution) =>
            execution.attachments.some(
                ({ name }) => name === "trace" || name === "error-context",
            ),
        ),
    );
    const artifactPrefix = browser
        ? "playwright-results-browser"
        : `playwright-results-web-${scope.part.index}`;
    const scenario = browser && process.env.PYTEST_CURRENT_TEST;
    const heading = [`### ${label}\n`];
    if (scenario) heading.push(`Pytest scenario: ${literalText(scenario)}\n`);
    if (attempt && traceAvailable)
        heading.push(
            `Trace artifact: ${artifactPrefix}-${literalText(attempt)}\n`,
        );

    const browserOutput = browser && process.env.BROWSER_OUTPUT_DIR;
    const invocation = browserOutput
        ? ` (${literalText(path.basename(browserOutput))})`
        : "";
    return {
        label: `${label}${invocation}`,
        heading: `${heading.join("\n")}\n`,
    };
}

function failureSections(
    caseCount: number,
    testErrors: readonly string[],
    runnerErrors: readonly string[],
    status: FullResult["status"],
): string {
    const sections = [];
    if (testErrors.length)
        sections.push(
            `Failed tests (${caseCount}):\n\n${testErrors.join("\n")}`,
        );
    if (runnerErrors.length)
        sections.push(`Runner errors:\n\n${runnerErrors.join("\n")}`);
    if (!sections.length)
        sections.push(`Playwright run status: ${status}. See this step's log.`);
    return sections.join("\n\n");
}

function writeFailureSummary(
    summary: string,
    report: string,
    overflow: {
        label: string;
        context: string;
        tests: number;
        entries: number;
    },
): void {
    const used = statSync(summary, { throwIfNoEntry: false })?.size ?? 0;
    if (used + Buffer.byteLength(report) <= summaryLimitBytes) {
        appendFileSync(summary, report, "utf8");
        return;
    }

    const marker = `Playwright failure details for ${overflow.label}`;
    console.log(`${marker}\n${report}`);
    const pointer = `\n${overflow.context}See “${marker}” in this step's log for the complete list (${overflow.tests} failed tests, ${overflow.entries} entries).\n`;
    if (used + Buffer.byteLength(pointer) <= summaryLimitBytes)
        appendFileSync(summary, pointer, "utf8");
}

export default class FailureReporter implements Reporter {
    private readonly options: ReporterOptions;
    private tests: TestCase[] = [];
    private config?: FullConfig;
    private readonly runnerErrors: string[] = [];

    constructor(options: ReporterOptions) {
        this.options = options;
    }

    onBegin(config: FullConfig, suite: Suite): void {
        this.config = config;
        this.tests = suite.allTests();
    }

    onError(error: TestError, worker?: WorkerInfo): void {
        const project = worker?.project.name;
        const location = worker
            ? ` (worker ${worker.workerIndex}${project ? `, ${literalText(project)}` : ""})`
            : "";
        this.runnerErrors.push(
            `- Runner error${location}: ${firstErrorLine(error)}`,
        );
    }

    onEnd(result: FullResult): void {
        const summary = process.env.GITHUB_STEP_SUMMARY;
        if (
            !summary ||
            (result.status === "passed" && !this.runnerErrors.length)
        )
            return;

        const root = this.config?.configFile
            ? path.dirname(this.config.configFile)
            : (this.config?.rootDir ?? process.cwd());
        const cases = failedCases(this.tests, this.config?.failOnFlakyTests);
        const testErrors = cases.flatMap((test) => failedCaseLines(test, root));
        const { label, heading } = failureContext(
            failureScope(this.options, this.config),
            cases,
        );
        const sections = failureSections(
            cases.length,
            testErrors,
            this.runnerErrors,
            result.status,
        );
        writeFailureSummary(summary, `\n${heading}${sections}\n`, {
            label,
            context: heading,
            tests: cases.length,
            entries: testErrors.length + this.runnerErrors.length,
        });
    }
}
