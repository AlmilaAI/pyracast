import path from "node:path";

type Environment = Record<string, string | undefined>;

function servesProductionBuild(env: Environment): boolean {
    return env.PLAYWRIGHT_COVERAGE === "1" || !!env.CI;
}

export const productionServer = servesProductionBuild(process.env);
export const serverInspector = { host: "127.0.0.1", port: 9102 };
const coveragePort = 3102;
export const coverageLockPort = 9103;
export const coverageRunVariable = "PLAYWRIGHT_COVERAGE_RUN";
export const coverageOrigin = `http://127.0.0.1:${coveragePort}`;
// A public file outside the proxy matcher: readiness checks must not run authored server code.
export const coverageReadinessPath = "/identity/microsoft.svg";

export function coverageRun(
    env: Environment = process.env,
): string | undefined {
    if (env.PLAYWRIGHT_COVERAGE !== "1") return undefined;
    const run = env[coverageRunVariable];
    if (!run)
        throw new Error(
            `Coverage mode needs the run identifier that testing/run-coverage.mjs sets in ${coverageRunVariable}; start it with npm run test:coverage`,
        );
    return run;
}

export function serverSnapshots(run: string): string {
    return path.resolve("coverage", "v8", run);
}

const webPortVariable = "PLAYWRIGHT_WEB_PORT";
const defaultWebPort = 3100;

function webTestPort(env: Environment): number {
    const value = env[webPortVariable];
    if (!value) return defaultWebPort;
    const port = Number(value);
    if (!/^\d+$/.test(value) || port < 1024 || port > 65535)
        throw new Error(
            `${webPortVariable} must be a port number from 1024 to 65535`,
        );
    return port;
}

export function serverOrigin(
    coverageRun: boolean,
    env: Environment = process.env,
): string {
    return coverageRun
        ? coverageOrigin
        : `http://127.0.0.1:${webTestPort(env)}`;
}

type WebServer = {
    command: string;
    env: Record<string, string>;
    url: string;
    reuseExistingServer: boolean;
    timeout: number;
};

export function webServer(
    run: string | undefined,
    env: Environment = process.env,
): WebServer {
    const origin = serverOrigin(!!run, env);
    const start = `npm start -- --port ${new URL(origin).port}`;
    const settings = { timeout: 120_000 };
    const flags = { PYRACAST_PLANT_LINKS: "1" };
    return run
        ? {
              ...settings,
              command: `${start} --inspect=${serverInspector.host}:${serverInspector.port}`,
              env: { ...flags, NODE_V8_COVERAGE: serverSnapshots(run) },
              url: `${origin}${coverageReadinessPath}`,
              reuseExistingServer: false,
          }
        : {
              ...settings,
              command: servesProductionBuild(env)
                  ? start
                  : `npm run dev -- --port ${new URL(origin).port}`,
              env: flags,
              url: origin,
              reuseExistingServer: !env.CI,
          };
}
