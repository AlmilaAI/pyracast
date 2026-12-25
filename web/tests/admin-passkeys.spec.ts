import { readFile } from "node:fs/promises";
import { createServer, type ServerResponse } from "node:http";
import path from "node:path";
import { expect, test as base, type Page } from "./support/test";

type CredentialSignal = { credentialId: string; rpId: string };

declare global {
    interface Window {
        createDevicePasskey: () => Promise<string>;
        assertDevicePasskey: (id: string) => Promise<boolean>;
        recordCredentialSignal: (signal: CredentialSignal) => Promise<void>;
        proofAcknowledged: () => Promise<void>;
    }
}

const settings = "/admin/settings/";
const workspace = "/admin/workspaces/1/";
const openVisit = "/admin/workspaces/1/open/";
const remove = "/admin/passkeys/2/removal/";
const keyList = "/admin/passkeys/";
const addKey = "/admin/passkeys/new/";
const activate = "/admin/passkeys/new/verify/";
const confirm = "/admin/confirm/";
const answer = "/api/auth/browser/v1/auth/webauthn/reauthenticate";
const drafts = "/admin/drafts/";
const saveDraft = "/admin/drafts/save/";
const searchDrafts = "/admin/drafts/search/";
const printDraft = "/drafts/print/";
const language = "/admin/language/";

const initialLimit = 24;
const proofWindowMs = 7_200_000;
const removalWindowMs = 300_000;
const keptKey = { id: "a2VwdA", name: "Laptop" };
const removableKey = { id: "c3BhcmU", name: "Spare key" };
const newKey = { id: "bmV3", name: "New device key" };
const initialSession = "initial";
const peerSession = "peer";
const owner = "71";
const rpId = "localhost";

const feedback = `<p role="alert" data-passkey-feedback hidden></p>
  <span hidden data-passkey-dismissed>No passkey was used. Try again.</span>
  <span hidden data-passkey-refused>The passkey could not be confirmed. Try again.</span>
  <span hidden data-passkey-unsupported>This browser cannot use passkeys. Use another supported browser.</span>
  <span hidden data-passkey-existing>This device already has a passkey for this account. Add it on another device.</span>`;
const csrf = `<input type="hidden" name="csrfmiddlewaretoken" value="token">`;
const challenge = "AAAAAAAAAAAAAAAAAAAAAA";
const creationOptions = JSON.stringify({
    publicKey: {
        challenge,
        rp: { name: "Test console", id: rpId },
        user: { id: "AAAA", name: "operator", displayName: "Operator" },
        pubKeyCredParams: [{ type: "public-key", alg: -7 }],
    },
}).replaceAll('"', "&quot;");

function assertionOptions(id: string) {
    return {
        publicKey: {
            challenge,
            allowCredentials: [{ id, type: "public-key" }],
        },
    };
}

function document(heading: string, body: string) {
    return `<!doctype html><html lang="en"><title>${heading}</title>
      <h1>${heading}</h1>${body}<script src="/admin-passkeys.js" defer></script></html>`;
}

function guardedConsole(freshFor: number, content: string) {
    return `<main data-console-passkey-confirm="${answer}"
      data-console-passkey-fresh-for="${freshFor}" data-console-passkey-window="${proofWindowMs}">
      <template data-console-passkey-feedback><div>${feedback}</div></template>
      ${content}
    </main>`;
}

function draftEditor(freshFor: number) {
    return `<form method="post" action="${language}" target="draft-result">
      ${csrf}<button type="submit">Change language</button>
    </form>
    ${guardedConsole(
        freshFor,
        `<form method="post" action="/admin/drafts/preview/" target="draft-result" data-console-pause-review>
        ${csrf}
        <label>Named draft <input required name="draft"></label>
        <label><input type="checkbox" name="confirm_pause" value="yes"> Confirm pause</label>
        <button type="submit" name="action" value="preview">Preview</button>
        <button type="submit" name="action" value="save" formaction="${saveDraft}">Save draft</button>
      </form>
      <form id="quick-draft" method="post" action="${saveDraft}" target="draft-result">
        ${csrf}
        <label>Quick draft <input required name="draft"></label>
      </form>
      <form method="post" action="${searchDrafts}" target="draft-result">
        <label>Search text <input name="query"></label>
        <button type="submit" formmethod="get">Search drafts</button>
      </form>
      <form method="post" action="${printDraft}" target="draft-result">
        <button type="submit">Print preview</button>
      </form>
      <iframe name="draft-result" title="Draft result"></iframe>`,
    )}`;
}

function passkeyForm(
    action: string,
    back: string,
    button: string,
    confirmation:
        { kind: "confirm" } | { kind: "support" | "removal"; freshFor: number },
) {
    const freshness =
        confirmation.kind === "confirm"
            ? ""
            : ` data-passkey-fresh-for="${confirmation.freshFor}"`;
    const fields =
        confirmation.kind === "confirm"
            ? `<input type="hidden" name="next" value="${back}">`
            : "";
    return `<form method="post" action="${action}" data-passkey-action="${confirmation.kind}"${freshness}
        data-passkey-confirm="${answer}" data-passkey-return="${back}">
      ${csrf}${fields}${feedback}<button type="submit">${button}</button>
      </form>`;
}

function enrollment(bridge: boolean) {
    return document(
        "Add a passkey",
        `<form method="post" action="${addKey}" data-passkey-action="enroll"
            data-passkey-options="${creationOptions}" data-passkey-verify="${activate}"
            data-passkey-done="${keyList}" data-passkey-return="${addKey}" data-passkey-owner="${owner}">
          ${csrf}${feedback}
          <label data-passkey-name>Name (optional) <input name="name"></label>
          ${bridge ? "<p data-passkey-bridge>Authenticator code remains available.</p>" : ""}
          <p data-passkey-finish hidden>Use the new passkey once to finish.</p>
          <button type="submit" data-passkey-create>Create passkey</button>
          <button type="submit" data-passkey-use hidden>Use passkey</button>
        </form>`,
    );
}

function signIn(keyId: string) {
    return document(
        "Sign in",
        `<form method="post">
          <input type="hidden" name="credential">
          <button type="submit">Sign in with a passkey</button>
        </form>
        <script>
          const form = document.querySelector("form");
          form.addEventListener("submit", async (event) => {
            event.preventDefault();
            const publicKey = PublicKeyCredential.parseRequestOptionsFromJSON(
              ${JSON.stringify(assertionOptions(keyId).publicKey)}
            );
            const credential = await navigator.credentials.get({ publicKey });
            form.elements.namedItem("credential").value = credential.toJSON().id;
            form.submit();
          });
        </script>`,
    );
}

function redirect(response: ServerResponse, target: string, status = 302) {
    response.writeHead(status, { Location: target }).end();
}

function sendJson(response: ServerResponse, data: object, loseBody: boolean) {
    const json = JSON.stringify(data);
    response.setHeader("Content-Type", "application/json");
    if (loseBody) {
        response.setHeader("Content-Length", Buffer.byteLength(json));
        response.end(json.slice(0, -1));
        return;
    }
    response.end(json);
}

function setSessionCookie(response: ServerResponse, sessionId: string) {
    response.setHeader(
        "Set-Cookie",
        `sessionid=${sessionId}; Path=/; HttpOnly; SameSite=Lax; Secure`,
    );
}

type Passkey = typeof keptKey;
type Session = {
    proof: string | null;
    ceremony: "creation" | "verification" | "confirmation" | null;
};
type Fault = {
    request: string;
    delivery: "lost headers" | "lost JSON body" | "received 409" | 400 | 403;
};
type ConsoleOptions = {
    fault?: Fault;
    bridge?: boolean;
    removable?: boolean;
    confirmedWithKeptKey?: boolean;
    hostname?: string;
};

function freshSession(): Session {
    return { proof: null, ceremony: null };
}

async function serveConsole({
    fault,
    bridge,
    removable,
    confirmedWithKeptKey,
    hostname = "127.0.0.1",
}: ConsoleOptions = {}) {
    const script = await readFile(
        path.resolve(
            "../src/pyracast/regions/static/pyracast/admin-passkeys.js",
        ),
    );
    const requests: string[] = [];
    const state = {
        keys: bridge ? [] : removable ? [keptKey, removableKey] : [keptKey],
        bridge: bridge ?? false,
        notices: [] as Passkey[],
        peerRevocations: 0,
        confirmations: 0,
        limit: initialLimit,
        visitOpen: false,
    };
    const sessions = new Map([
        [
            initialSession,
            {
                ...freshSession(),
                proof: confirmedWithKeptKey ? keptKey.id : null,
            },
        ],
        [peerSession, freshSession()],
    ]);
    let sessionNumber = 0;
    const returnPages = new Set([settings, workspace, remove, keyList]);

    function startSession(response: ServerResponse, session: Session) {
        const id = `session-${++sessionNumber}`;
        sessions.set(id, session);
        setSessionCookie(response, id);
    }

    const server = createServer((request, response) => {
        response.setHeader("Connection", "close");
        const url = new URL(request.url ?? "/", "http://localhost");
        if (url.pathname === "/admin-passkeys.js") {
            response.setHeader("Content-Type", "application/javascript");
            response.end(script);
            return;
        }
        if (url.pathname === "/favicon.ico") {
            response.writeHead(204).end();
            return;
        }

        const method = request.method ?? "";
        const requestLine = `${method} ${url.pathname}${url.search}`;
        requests.push(requestLine);
        const delivery =
            requestLine === fault?.request ? fault.delivery : undefined;
        const sessionId =
            /(?:^|; )sessionid=([^;]+)/.exec(
                request.headers.cookie ?? "",
            )?.[1] ?? "";
        const session = sessions.get(sessionId);
        const next = url.searchParams.get("next") ?? "";
        const returnTo = returnPages.has(next) ? next : settings;
        let body = "";
        request.setEncoding("utf8");
        request.on("data", (chunk: string) => {
            body += chunk;
        });
        request.on("end", () => {
            const form = new URLSearchParams(body);
            const sendPage = (html: string, status = 200) => {
                response
                    .writeHead(status, {
                        "Content-Type": "text/html; charset=utf-8",
                    })
                    .end(html);
            };

            if (url.pathname === "/admin/login/") {
                return redirect(response, `/app/?next=${returnTo}`);
            }
            if (url.pathname === "/app/" && method === "GET" && state.keys[0]) {
                return sendPage(signIn(state.keys[0].id));
            }
            if (
                url.pathname === "/app/" &&
                method === "POST" &&
                state.keys.some(({ id }) => id === form.get("credential"))
            ) {
                startSession(response, freshSession());
                return redirect(response, returnTo);
            }
            if (!session) {
                return redirect(response, `/admin/login/?next=${url.pathname}`);
            }

            if (requestLine === `GET ${settings}`) {
                return sendPage(
                    document(
                        "Settings",
                        `<form method="post">
                  <label>Daily limit <input name="limit" value="${state.limit}"></label>
                  <button type="submit">Save limit</button></form>`,
                    ),
                );
            }
            if (requestLine === `GET ${drafts}`) {
                return sendPage(
                    document(
                        "Edit draft",
                        draftEditor(session.proof ? proofWindowMs : 0),
                    ),
                );
            }
            if (
                (requestLine === `POST ${saveDraft}` ||
                    requestLine === `POST ${drafts}`) &&
                session.proof
            ) {
                return sendPage("<h1>Draft received</h1>");
            }
            if (url.pathname === searchDrafts && method === "GET") {
                return sendPage("<h1>Search results</h1>");
            }
            if (requestLine === `POST ${printDraft}`) {
                return sendPage("<h1>Print view</h1>");
            }
            if (requestLine === `POST ${language}`) {
                return sendPage("<h1>Language updated</h1>");
            }
            if (requestLine === `POST ${settings}`) {
                if (session.proof) {
                    state.limit = Number(form.get("limit"));
                    return redirect(response, settings);
                }
                return sendPage(
                    document(
                        "Confirm with your passkey",
                        passkeyForm(confirm, settings, "Use passkey", {
                            kind: "confirm",
                        }),
                    ),
                    403,
                );
            }
            if (
                requestLine === `POST ${confirm}` &&
                session.proof &&
                form.get("next") === settings
            ) {
                return redirect(response, settings);
            }
            if (requestLine === `GET ${workspace}`) {
                const freshFor = session.proof ? proofWindowMs : 0;
                return sendPage(
                    document(
                        "Test workspace",
                        state.visitOpen
                            ? "<p>Support visit open.</p>"
                            : guardedConsole(
                                  freshFor,
                                  passkeyForm(
                                      openVisit,
                                      workspace,
                                      "Start support visit",
                                      {
                                          kind: "support",
                                          freshFor,
                                      },
                                  ),
                              ),
                    ),
                );
            }
            if (requestLine === `POST ${openVisit}` && session.proof) {
                state.visitOpen = true;
                return redirect(response, workspace);
            }
            if (
                requestLine === `GET ${remove}` &&
                state.keys.includes(removableKey)
            ) {
                return sendPage(
                    document(
                        "Remove “Spare key”?",
                        passkeyForm(remove, remove, "Remove passkey", {
                            kind: "removal",
                            freshFor:
                                session.proof === keptKey.id
                                    ? removalWindowMs
                                    : 0,
                        }),
                    ),
                );
            }
            if (
                requestLine === `POST ${remove}` &&
                session.proof === keptKey.id
            ) {
                state.keys = state.keys.filter((key) => key !== removableKey);
                return redirect(response, keyList);
            }
            if (requestLine === `GET ${keyList}`) {
                return sendPage(
                    document(
                        "Passkeys",
                        state.keys.length
                            ? `<ul>${state.keys.map(({ name }) => `<li>${name}</li>`).join("")}</ul>
                               <a href="${addKey}">Add a passkey</a>`
                            : "<p>No passkeys yet.</p>",
                    ),
                );
            }
            if (requestLine === `GET ${addKey}`) {
                session.ceremony = "creation";
                return sendPage(enrollment(state.bridge));
            }
            if (
                requestLine === `GET ${answer}` &&
                state.keys.includes(keptKey)
            ) {
                session.ceremony = "confirmation";
                return sendJson(
                    response,
                    { data: { request_options: assertionOptions(keptKey.id) } },
                    delivery === "lost JSON body",
                );
            }

            const ceremony = session.ceremony;
            session.ceremony = null;
            if (delivery === "received 409") {
                return response.writeHead(409).end();
            }
            if (
                requestLine === `POST ${addKey}` &&
                ceremony === "creation" &&
                credentialId(body) === newKey.id
            ) {
                session.ceremony = "verification";
                if (delivery === "lost headers") return response.destroy();
                return sendJson(
                    response,
                    { options: assertionOptions(newKey.id) },
                    delivery === "lost JSON body",
                );
            }
            if (
                requestLine === `POST ${activate}` &&
                ceremony === "verification" &&
                credentialId(body) === newKey.id
            ) {
                if (typeof delivery === "number") {
                    return response.writeHead(delivery).end();
                }
                state.keys.push(newKey);
                state.bridge = false;
                state.notices.push(newKey);
                if (sessions.delete(peerSession)) state.peerRevocations += 1;
                sessions.delete(sessionId);
                startSession(response, { proof: newKey.id, ceremony: null });
                if (delivery === "lost headers") return response.destroy();
                return redirect(response, keyList, 303);
            }
            if (
                requestLine === `POST ${answer}` &&
                ceremony === "confirmation" &&
                credentialId(body) === keptKey.id
            ) {
                if (typeof delivery === "number") {
                    return response.writeHead(delivery).end();
                }
                state.confirmations += 1;
                sessions.delete(sessionId);
                startSession(response, { proof: keptKey.id, ceremony: null });
                if (delivery === "lost headers") return response.destroy();
                return sendJson(
                    response,
                    { status: 200, meta: { is_authenticated: true } },
                    false,
                );
            }
            return sendPage(document("Console error", ""), 404);
        });
    });

    await new Promise<void>((resolve) =>
        server.listen(0, "127.0.0.1", resolve),
    );
    const address = server.address();
    if (!address || typeof address === "string")
        throw new Error("No console port");
    return {
        origin: `http://${hostname}:${address.port}`,
        requests,
        state,
        sessions,
        close: () =>
            new Promise<void>((resolve, reject) => {
                server.close((error) => (error ? reject(error) : resolve()));
            }),
    };
}

function credentialId(body: string): unknown {
    try {
        const data = JSON.parse(body) as { credential?: { id?: unknown } };
        return data.credential?.id;
    } catch {
        return undefined;
    }
}

type Console = Awaited<ReturnType<typeof serveConsole>>;

const test = base.extend<{
    startConsole: (options?: ConsoleOptions) => Promise<Console>;
}>({
    startConsole: async ({ context }, provide) => {
        let localConsole: Console | undefined;
        try {
            await provide(async (options) => {
                localConsole = await serveConsole(options);
                await context.addCookies([
                    {
                        name: "sessionid",
                        value: initialSession,
                        domain: new URL(localConsole.origin).hostname,
                        path: "/",
                        httpOnly: true,
                        secure: true,
                        sameSite: "Lax",
                    },
                ]);
                return localConsole;
            });
        } finally {
            await localConsole?.close();
        }
    },
});

async function mockPasskeys(page: Page, dismissAt?: number) {
    const devices: string[] = [];
    const assertions: string[] = [];
    await page.exposeFunction("createDevicePasskey", () => {
        devices.push(newKey.id);
        return newKey.id;
    });
    await page.exposeFunction("assertDevicePasskey", (id: string) => {
        assertions.push(id);
        return assertions.length === dismissAt;
    });
    await page.addInitScript(() => {
        const credential = (id: string) => ({
            toJSON: () => ({ id, type: "public-key" }),
        });
        Object.defineProperty(navigator.credentials, "create", {
            value: async () => credential(await window.createDevicePasskey()),
        });
        Object.defineProperty(navigator.credentials, "get", {
            value: async ({ publicKey }: CredentialRequestOptions) => {
                const buffer = publicKey?.allowCredentials?.[0]?.id;
                if (!buffer) throw new Error("Expected a mock passkey choice");
                const bytes = ArrayBuffer.isView(buffer)
                    ? new Uint8Array(
                          buffer.buffer,
                          buffer.byteOffset,
                          buffer.byteLength,
                      )
                    : new Uint8Array(buffer);
                const id = btoa(String.fromCharCode(...bytes)).replace(
                    /=+$/,
                    "",
                );
                if (await window.assertDevicePasskey(id)) {
                    throw new DOMException("Dismissed", "NotAllowedError");
                }
                return credential(id);
            },
        });
    });
    return { devices, assertions };
}

async function captureSignal(
    page: Page,
    mode: "supported" | "absent" | "reject" = "supported",
) {
    const signals: CredentialSignal[] = [];
    await page.exposeFunction(
        "recordCredentialSignal",
        (signal: CredentialSignal) => {
            signals.push(signal);
        },
    );
    await page.addInitScript((mode) => {
        Object.defineProperty(PublicKeyCredential, "signalUnknownCredential", {
            value:
                mode === "absent"
                    ? undefined
                    : async (signal: CredentialSignal) => {
                          await window.recordCredentialSignal(signal);
                          if (mode === "reject")
                              throw new Error("Provider unavailable");
                      },
        });
    }, mode);
    return signals;
}

async function holdPasskeyProof(page: Page) {
    const held = Promise.withResolvers<void>();
    const release = Promise.withResolvers<void>();
    await page.route(`**${answer}`, async (route) => {
        if (route.request().method() === "POST") {
            held.resolve();
            await release.promise;
        }
        await route.continue();
    });
    return { held: held.promise, release: release.resolve };
}

async function observeProofAcknowledgement(page: Page) {
    const acknowledged = Promise.withResolvers<void>();
    await page.exposeFunction("proofAcknowledged", acknowledged.resolve);
    await page.addInitScript((answer) => {
        const fetch = window.fetch.bind(window);
        window.fetch = async (input, init) => {
            const response = await fetch(input, init);
            if (init?.method === "POST" && response.url.endsWith(answer)) {
                const readJson = response.json.bind(response);
                response.json = async () => {
                    const json: unknown = await readJson();
                    window.setTimeout(() => void window.proofAcknowledged(), 0);
                    return json;
                };
            }
            return response;
        };
    }, answer);
    return { acknowledged: acknowledged.promise };
}

async function seePage(
    page: Page,
    console: Console,
    target: string,
    heading: string,
) {
    await expect(page).toHaveURL(`${console.origin}${target}`);
    await expect(
        page.getByRole("heading", { name: heading, exact: true }),
    ).toBeVisible();
    await expect(page.getByRole("alert")).toHaveCount(0);
}

function returnNavigation(page: Page, console: Console, target: string) {
    return page.waitForEvent(
        "framenavigated",
        (frame) =>
            frame === page.mainFrame() &&
            frame.url() === `${console.origin}${target}`,
    );
}

async function expectCookie(page: Page, console: Console, value: string) {
    expect(await page.context().cookies(console.origin)).toEqual([
        expect.objectContaining({ name: "sessionid", value }),
    ]);
}

async function refuseSettingsSave(page: Page, console: Console) {
    await page.goto(`${console.origin}${settings}`);
    await page.getByRole("textbox", { name: "Daily limit" }).fill("72");
    await page.getByRole("button", { name: "Save limit" }).click();
    await expect(
        page.getByRole("heading", { name: "Confirm with your passkey" }),
    ).toBeVisible();
}

function signInRequests(target: string) {
    return [
        `GET ${target}`,
        `GET /admin/login/?next=${target}`,
        `GET /app/?next=${target}`,
    ];
}

test("a lost options request reads settings without opening the passkey picker", async ({
    page,
    startConsole,
}) => {
    const console = await startConsole();
    const device = await mockPasskeys(page);
    const attempted: string[] = [];
    await page.route(`**${answer}`, async (route) => {
        attempted.push(route.request().method());
        await route.abort();
    });

    await refuseSettingsSave(page, console);
    await page.getByRole("button", { name: "Use passkey" }).click();

    await seePage(page, console, settings, "Settings");
    await expect(
        page.getByRole("textbox", { name: "Daily limit" }),
    ).toHaveValue("24");
    expect(attempted).toEqual(["GET"]);
    expect(console.requests).toEqual([
        `GET ${settings}`,
        `POST ${settings}`,
        `GET ${settings}`,
    ]);
    expect(device).toEqual({ devices: [], assertions: [] });
    expect(console.state.limit).toBe(initialLimit);
    expect(console.sessions.get(initialSession)?.proof).toBeNull();
    await expectCookie(page, console, initialSession);
});

test("options without their JSON body return to settings without an answer", async ({
    page,
    startConsole,
}) => {
    const console = await startConsole({
        fault: { request: `GET ${answer}`, delivery: "lost JSON body" },
    });
    const device = await mockPasskeys(page);
    await refuseSettingsSave(page, console);

    const options = page.waitForResponse(`${console.origin}${answer}`);
    await page.getByRole("button", { name: "Use passkey" }).click();
    expect((await options).status()).toBe(200);

    await seePage(page, console, settings, "Settings");
    expect(console.requests).toEqual([
        `GET ${settings}`,
        `POST ${settings}`,
        `GET ${answer}`,
        `GET ${settings}`,
    ]);
    expect(device).toEqual({ devices: [], assertions: [] });
    expect(console.state.limit).toBe(initialLimit);
    expect(console.sessions.get(initialSession)?.proof).toBeNull();
    await expectCookie(page, console, initialSession);
});

for (const delivery of [
    "lost headers",
    "lost JSON body",
    "received 409",
] as const) {
    test(`staging with ${delivery} returns to Add without accepting the device key`, async ({
        page,
        startConsole,
    }) => {
        const console = await startConsole({
            bridge: true,
            fault: { request: `POST ${addKey}`, delivery },
        });
        const device = await mockPasskeys(page);
        await page.goto(`${console.origin}${addKey}`);

        const [reply] = await Promise.all([
            delivery === "lost headers"
                ? undefined
                : page.waitForResponse(
                      (response) =>
                          response.url() === `${console.origin}${addKey}` &&
                          response.request().method() === "POST",
                  ),
            returnNavigation(page, console, addKey),
            page.getByRole("button", { name: "Create passkey" }).click(),
        ]);
        if (reply)
            expect(reply.status()).toBe(
                delivery === "received 409" ? 409 : 200,
            );
        await seePage(page, console, addKey, "Add a passkey");

        await expect(
            page.getByRole("button", { name: "Create passkey" }),
        ).toBeVisible();
        await expect(
            page.getByRole("button", { name: "Use passkey" }),
        ).toBeHidden();
        await expect(
            page.getByText("Authenticator code remains available."),
        ).toBeVisible();
        expect(console.requests).toEqual([
            `GET ${addKey}`,
            `POST ${addKey}`,
            `GET ${addKey}`,
        ]);
        expect(device).toEqual({ devices: [newKey.id], assertions: [] });
        expect(console.state).toMatchObject({
            keys: [],
            bridge: true,
            notices: [],
            peerRevocations: 0,
        });
        await expectCookie(page, console, initialSession);
        expect(console.sessions.has(initialSession)).toBe(true);
    });
}

test("dismissing the verification prompt leaves the device key ready to verify", async ({
    page,
    startConsole,
}) => {
    const console = await startConsole({ bridge: true });
    const device = await mockPasskeys(page, 1);
    await page.goto(`${console.origin}${addKey}`);
    await page.getByRole("button", { name: "Create passkey" }).click();
    const usePasskey = page.getByRole("button", { name: "Use passkey" });
    await usePasskey.click();

    await expect(page.getByRole("alert")).toHaveText(
        "No passkey was used. Try again.",
    );
    await expect(usePasskey).toBeFocused();
    expect(console.requests).toEqual([`GET ${addKey}`, `POST ${addKey}`]);
    expect(device).toEqual({ devices: [newKey.id], assertions: [newKey.id] });
    expect(console.state).toMatchObject({
        keys: [],
        bridge: true,
        notices: [],
        peerRevocations: 0,
    });

    await usePasskey.click();
    await seePage(page, console, keyList, "Passkeys");
    await expect(page.getByRole("listitem")).toHaveText([newKey.name]);
    expect(console.requests.slice(2)).toEqual([
        `POST ${activate}`,
        `GET ${keyList}`,
    ]);
    expect(device).toEqual({
        devices: [newKey.id],
        assertions: [newKey.id, newKey.id],
    });
});

for (const delivery of ["no answer received", "received 409"] as const) {
    test(`activation with ${delivery} reads the list with the previously accepted key`, async ({
        page,
        startConsole,
    }) => {
        const console = await startConsole({
            fault:
                delivery === "received 409"
                    ? { request: `POST ${activate}`, delivery }
                    : undefined,
        });
        const device = await mockPasskeys(page);
        const signals = await captureSignal(page);
        const attempted: string[] = [];
        if (delivery === "no answer received") {
            await page.route(`**${activate}`, async (route) => {
                attempted.push(route.request().method());
                await route.abort();
            });
        }
        await page.goto(`${console.origin}${addKey}`);
        await page.getByRole("button", { name: "Create passkey" }).click();

        const [conflict] = await Promise.all([
            delivery === "received 409"
                ? page.waitForResponse(`${console.origin}${activate}`)
                : undefined,
            page.getByRole("button", { name: "Use passkey" }).click(),
        ]);
        if (conflict) expect(conflict.status()).toBe(409);

        await seePage(page, console, keyList, "Passkeys");
        await expect(page.getByRole("listitem")).toHaveText([keptKey.name]);
        expect(attempted).toEqual(
            delivery === "no answer received" ? ["POST"] : [],
        );
        expect(console.requests).toEqual([
            `GET ${addKey}`,
            `POST ${addKey}`,
            ...(delivery === "received 409" ? [`POST ${activate}`] : []),
            `GET ${keyList}`,
        ]);
        expect(device).toEqual({
            devices: [newKey.id],
            assertions: [newKey.id],
        });
        expect(signals).toEqual([]);
        expect(console.state).toMatchObject({
            keys: [keptKey],
            bridge: false,
            notices: [],
            peerRevocations: 0,
        });
        expect(console.sessions.has(peerSession)).toBe(true);
        expect(console.sessions.has(initialSession)).toBe(true);
        await expectCookie(page, console, initialSession);
    });
}

test("activation with lost response headers shows the added passkey after fresh sign-in", async ({
    page,
    startConsole,
}) => {
    const console = await startConsole({
        bridge: true,
        fault: { request: `POST ${activate}`, delivery: "lost headers" },
    });
    const device = await mockPasskeys(page);
    const signals = await captureSignal(page);
    await page.goto(`${console.origin}${addKey}`);
    await page.getByRole("button", { name: "Create passkey" }).click();
    await page.getByRole("button", { name: "Use passkey" }).click();

    await seePage(page, console, `/app/?next=${keyList}`, "Sign in");
    const signInButton = page.getByRole("button", {
        name: "Sign in with a passkey",
    });
    await expect(signInButton).toBeVisible();
    const throughSignIn = [
        `GET ${addKey}`,
        `POST ${addKey}`,
        `POST ${activate}`,
        ...signInRequests(keyList),
    ];
    expect(console.requests).toEqual(throughSignIn);
    expect(device).toEqual({ devices: [newKey.id], assertions: [newKey.id] });
    expect(console.sessions.has(initialSession)).toBe(false);
    expect(console.sessions.get("session-1")?.proof).toBe(newKey.id);
    await expectCookie(page, console, initialSession);

    await signInButton.click();
    await seePage(page, console, keyList, "Passkeys");
    await expect(page.getByRole("listitem")).toHaveText([newKey.name]);
    expect(console.requests).toEqual([
        ...throughSignIn,
        `POST /app/?next=${keyList}`,
        `GET ${keyList}`,
    ]);
    expect(device).toEqual({
        devices: [newKey.id],
        assertions: [newKey.id, newKey.id],
    });
    expect(signals).toEqual([]);
    expect(console.state).toMatchObject({
        keys: [newKey],
        bridge: false,
        notices: [newKey],
        peerRevocations: 1,
    });
    expect(console.sessions.has(peerSession)).toBe(false);
    expect(console.sessions.get("session-2")?.proof).toBeNull();
    await expectCookie(page, console, "session-2");
});

const confirmationPages = [
    { target: settings, heading: "Settings", button: "Use passkey" },
    {
        target: workspace,
        heading: "Test workspace",
        button: "Start support visit",
    },
    {
        target: remove,
        heading: "Remove “Spare key”?",
        button: "Remove passkey",
    },
];

for (const { target, heading, button } of confirmationPages) {
    for (const delivery of ["lost headers", "received 409"] as const) {
        test(`confirmation with ${delivery} returns to ${heading} without the protected change`, async ({
            page,
            startConsole,
        }) => {
            const console = await startConsole({
                removable: target === remove,
                fault: { request: `POST ${answer}`, delivery },
            });
            const device = await mockPasskeys(
                page,
                target === settings ? undefined : 3,
            );
            const initialRequests = [`GET ${target}`];
            if (target === settings) {
                await refuseSettingsSave(page, console);
                initialRequests.push(`POST ${settings}`);
            } else {
                await page.goto(`${console.origin}${target}`);
            }

            const destination =
                delivery === "received 409" ? target : `/app/?next=${target}`;
            const [conflict] = await Promise.all([
                delivery === "received 409"
                    ? page.waitForResponse(
                          (response) =>
                              response.url() === `${console.origin}${answer}` &&
                              response.request().method() === "POST",
                      )
                    : undefined,
                returnNavigation(page, console, destination),
                page.getByRole("button", { name: button }).click(),
            ]);
            if (conflict) expect(conflict.status()).toBe(409);
            const throughAnswer = [
                ...initialRequests,
                `GET ${answer}`,
                `POST ${answer}`,
            ];
            const expectedState = {
                keys: target === remove ? [keptKey, removableKey] : [keptKey],
                limit: initialLimit,
                visitOpen: false,
                confirmations: delivery === "lost headers" ? 1 : 0,
                bridge: false,
                notices: [],
                peerRevocations: 0,
            };

            if (delivery === "received 409") {
                await seePage(page, console, target, heading);
                expect(console.requests).toEqual([
                    ...throughAnswer,
                    `GET ${target}`,
                ]);
                expect(console.state).toMatchObject(expectedState);
                expect(device).toEqual({
                    devices: [],
                    assertions: [keptKey.id],
                });
                expect(console.sessions.get(initialSession)?.proof).toBeNull();
                expect(console.sessions.has(peerSession)).toBe(true);
                await expectCookie(page, console, initialSession);
                return;
            }

            const throughSignIn = [...throughAnswer, ...signInRequests(target)];
            await seePage(page, console, `/app/?next=${target}`, "Sign in");
            const signInButton = page.getByRole("button", {
                name: "Sign in with a passkey",
            });
            await expect(signInButton).toBeVisible();
            expect(console.requests).toEqual(throughSignIn);
            expect(device).toEqual({ devices: [], assertions: [keptKey.id] });
            expect(console.sessions.has(initialSession)).toBe(false);
            expect(console.sessions.get("session-1")?.proof).toBe(keptKey.id);
            await expectCookie(page, console, initialSession);

            await signInButton.click();
            await seePage(page, console, target, heading);
            const returned = [
                ...throughSignIn,
                `POST /app/?next=${target}`,
                `GET ${target}`,
            ];
            expect(console.requests).toEqual(returned);
            expect(console.state).toMatchObject(expectedState);
            expect(console.sessions.has(peerSession)).toBe(true);
            expect(console.sessions.get("session-2")?.proof).toBeNull();
            expect(device).toEqual({
                devices: [],
                assertions: [keptKey.id, keptKey.id],
            });
            await expectCookie(page, console, "session-2");

            if (target === settings) {
                await expect(
                    page.getByRole("textbox", { name: "Daily limit" }),
                ).toHaveValue("24");
                await page.getByRole("button", { name: "Save limit" }).click();
                await expect(
                    page.getByRole("heading", {
                        name: "Confirm with your passkey",
                    }),
                ).toBeVisible();
                expect(console.requests).toEqual([
                    ...returned,
                    `POST ${settings}`,
                ]);
                expect(console.state).toMatchObject(expectedState);
            } else {
                await page.getByRole("button", { name: button }).click();
                await expect(page.getByRole("alert")).toHaveText(
                    "No passkey was used. Try again.",
                );
                expect(console.requests).toEqual([
                    ...returned,
                    `GET ${answer}`,
                ]);
                expect(device.assertions).toEqual([
                    keptKey.id,
                    keptKey.id,
                    keptKey.id,
                ]);
                expect(console.state).toMatchObject(expectedState);
            }
        });
    }
}

test("a refused support proof keeps the visit closed and returns focus to its action", async ({
    page,
    startConsole,
}) => {
    const console = await startConsole({
        fault: { request: `POST ${answer}`, delivery: 403 },
    });
    const device = await mockPasskeys(page);
    await page.goto(`${console.origin}${workspace}`);
    const start = page.getByRole("button", { name: "Start support visit" });
    await start.press("Enter");
    await expect(page.getByRole("alert")).toHaveText(
        "The passkey could not be confirmed. Try again.",
    );
    await expect(start).toBeFocused();
    await expect(page).toHaveURL(`${console.origin}${workspace}`);
    expect(console.requests).toEqual([
        `GET ${workspace}`,
        `GET ${answer}`,
        `POST ${answer}`,
    ]);
    expect(device.assertions).toEqual([keptKey.id]);
    expect(console.state.visitOpen).toBe(false);
});

test("an acknowledged confirmation submits its initiating form exactly once", async ({
    page,
    startConsole,
}) => {
    const console = await startConsole();
    const device = await mockPasskeys(page);
    await refuseSettingsSave(page, console);
    await page.getByRole("button", { name: "Use passkey" }).click();

    await seePage(page, console, settings, "Settings");
    expect(console.requests).toEqual([
        `GET ${settings}`,
        `POST ${settings}`,
        `GET ${answer}`,
        `POST ${answer}`,
        `POST ${confirm}`,
        `GET ${settings}`,
    ]);
    expect(device).toEqual({ devices: [], assertions: [keptKey.id] });
    expect(console.state).toMatchObject({
        limit: initialLimit,
        confirmations: 1,
        peerRevocations: 0,
    });
    expect(console.sessions.get("session-1")?.proof).toBe(keptKey.id);
    await expectCookie(page, console, "session-1");
});

test("a browser without passkeys is told so before any press", async ({
    page,
    startConsole,
}) => {
    const console = await startConsole({ bridge: true });
    await page.addInitScript(() => {
        Reflect.deleteProperty(window, "PublicKeyCredential");
    });
    await page.goto(`${console.origin}${addKey}`);
    await expect(page.getByRole("alert")).toHaveText(
        "This browser cannot use passkeys. Use another supported browser.",
    );
    const create = page.getByRole("button", { name: "Create passkey" });
    await create.press("Enter");
    await expect(create).toBeFocused();
    await expect(page.getByRole("alert")).toHaveText(
        "This browser cannot use passkeys. Use another supported browser.",
    );
    expect(console.requests).toEqual([`GET ${addKey}`]);
});

test("a device that already holds a passkey for the account is named as the reason", async ({
    page,
    startConsole,
}) => {
    const console = await startConsole();
    await page.addInitScript(() => {
        Object.defineProperty(navigator.credentials, "create", {
            value: () =>
                Promise.reject(
                    new DOMException("Excluded", "InvalidStateError"),
                ),
        });
    });
    await page.goto(`${console.origin}${addKey}`);
    const create = page.getByRole("button", { name: "Create passkey" });
    await create.click();
    await expect(page.getByRole("alert")).toHaveText(
        "This device already has a passkey for this account. Add it on another device.",
    );
    await expect(create).toBeFocused();
    expect(console.requests).toEqual([`GET ${addKey}`]);
});

for (const status of [400, 403] as const) {
    test(`a second press after activation returns ${status} reads the key list`, async ({
        page,
        startConsole,
    }) => {
        const console = await startConsole({
            fault: { request: `POST ${activate}`, delivery: status },
        });
        const device = await mockPasskeys(page);
        await page.goto(`${console.origin}${addKey}`);
        await page.getByRole("button", { name: "Create passkey" }).click();

        const usePasskey = page.getByRole("button", { name: "Use passkey" });
        await usePasskey.click();
        await expect(page.getByRole("alert")).toHaveText(
            "The passkey could not be confirmed. Try again.",
        );
        await expect(usePasskey).toBeFocused();
        await expect(page).toHaveURL(`${console.origin}${addKey}`);

        await usePasskey.click();
        await seePage(page, console, keyList, "Passkeys");
        await expect(page.getByRole("listitem")).toHaveText([keptKey.name]);
        expect(console.requests).toEqual([
            `GET ${addKey}`,
            `POST ${addKey}`,
            `POST ${activate}`,
            `GET ${keyList}`,
        ]);
        expect(device).toEqual({
            devices: [newKey.id],
            assertions: [newKey.id],
        });
    });
}

test("a removal page open for five minutes asks for the kept key again", async ({
    page,
    startConsole,
}) => {
    const console = await startConsole({
        removable: true,
        confirmedWithKeptKey: true,
    });
    const device = await mockPasskeys(page);
    await page.goto(`${console.origin}${remove}`);
    await page.clock.fastForward(removalWindowMs);
    await page.getByRole("button", { name: "Remove passkey" }).click();

    await seePage(page, console, keyList, "Passkeys");
    expect(console.requests).toEqual([
        `GET ${remove}`,
        `GET ${answer}`,
        `POST ${answer}`,
        `POST ${remove}`,
        `GET ${keyList}`,
    ]);
    expect(device.assertions).toEqual([keptKey.id]);
});

test("a current confirmation with the kept key submits removal without opening the passkey picker", async ({
    page,
    startConsole,
}) => {
    const console = await startConsole({
        removable: true,
        confirmedWithKeptKey: true,
    });
    const device = await mockPasskeys(page);
    await page.goto(`${console.origin}${remove}`);
    await page.getByRole("button", { name: "Remove passkey" }).click();

    await seePage(page, console, keyList, "Passkeys");
    await expect(page.getByRole("listitem")).toHaveText([keptKey.name]);
    expect(console.requests).toEqual([
        `GET ${remove}`,
        `POST ${remove}`,
        `GET ${keyList}`,
    ]);
    expect(device.assertions).toEqual([]);
});

for (const named of [true, false]) {
    test(`an expired draft resumes its ${named ? "named" : "implicit"} submission after proof`, async ({
        page,
        startConsole,
    }) => {
        const console = await startConsole();
        const device = await mockPasskeys(page, named ? 1 : undefined);
        const proofMethods: string[] = [];
        let refuseProof = named;
        await page.route(`**${answer}`, async (route) => {
            const method = route.request().method();
            proofMethods.push(method);
            if (method === "POST" && refuseProof) {
                refuseProof = false;
                await route.fulfill({
                    contentType: "text/html",
                    body: "<p>Incomplete answer</p>",
                });
            } else {
                await route.continue();
            }
        });
        const submissions: (string | null)[] = [];
        page.on("request", (request) => {
            if (
                request.method() === "POST" &&
                new URL(request.url()).pathname.startsWith(drafts)
            ) {
                submissions.push(request.postData());
            }
        });

        await page.goto(`${console.origin}${drafts}`);
        const draft = page.getByRole("textbox", {
            name: named ? "Named draft" : "Quick draft",
        });
        const submit = named
            ? page.getByRole("button", { name: "Save draft" })
            : draft;
        await draft.fill("Updated name");
        if (named) {
            await page.getByRole("checkbox", { name: "Confirm pause" }).check();
            await submit.press("Enter");
            await expect(page.getByRole("alert")).toHaveText(
                "No passkey was used. Try again.",
            );
            await expect(submit).toBeFocused();
            expect(proofMethods).toEqual(["GET"]);
            expect(submissions).toEqual([]);

            await submit.press("Enter");
            await expect(page.getByRole("alert")).toHaveText(
                "The passkey could not be confirmed. Try again.",
            );
            await expect(submit).toBeFocused();
            await expect(draft).toHaveValue("Updated name");
            await expect(
                page.getByRole("checkbox", { name: "Confirm pause" }),
            ).toBeChecked();
            expect(submissions).toEqual([]);
            expect(proofMethods).toEqual(["GET", "GET", "POST"]);
        }

        await submit.press("Enter");
        await expect(
            page
                .frameLocator('[title="Draft result"]')
                .getByRole("heading", { name: "Draft received" }),
        ).toBeVisible();
        await expect(draft).toHaveValue("Updated name");
        if (named)
            await expect(
                page.getByRole("checkbox", { name: "Confirm pause" }),
            ).not.toBeChecked();
        await expect(page.getByRole("alert")).toHaveCount(0);
        expect(
            submissions.map((data) =>
                Object.fromEntries(new URLSearchParams(data ?? "")),
            ),
        ).toEqual([
            {
                csrfmiddlewaretoken: "token",
                draft: "Updated name",
                ...(named && { action: "save" }),
            },
        ]);
        expect(
            console.requests.filter((request) =>
                request.startsWith(`POST ${drafts}`),
            ),
        ).toEqual([`POST ${saveDraft}`]);
        expect(proofMethods).toEqual(
            named ? ["GET", "GET", "POST", "GET", "POST"] : ["GET", "POST"],
        );
        expect(device.assertions).toEqual(
            Array<string>(named ? 3 : 1).fill(keptKey.id),
        );
    });
}

const confirmedAbsent = `${owner} ${newKey.id}`;
const verificationRefusals = [
    {
        name: "definitive refusal",
        status: 400,
        header: confirmedAbsent,
        signals: true,
    },
    {
        name: "expired proof",
        status: 403,
        header: confirmedAbsent,
        signals: true,
    },
    { name: "plain forbidden", status: 403, header: "", signals: false },
    {
        name: "wrong owner",
        status: 403,
        header: `72 ${newKey.id}`,
        signals: false,
    },
    {
        name: "wrong credential",
        status: 403,
        header: `${owner} ${keptKey.id}`,
        signals: false,
    },
    {
        name: "malformed header",
        status: 400,
        header: `${confirmedAbsent} extra`,
        signals: false,
    },
    {
        name: "server error",
        status: 500,
        header: confirmedAbsent,
        signals: false,
    },
    {
        name: "a missing signal API",
        status: 400,
        header: confirmedAbsent,
        signals: false,
        mode: "absent",
    },
    {
        name: "a rejecting signal API",
        status: 403,
        header: confirmedAbsent,
        signals: true,
        mode: "reject",
    },
] as const;

for (const refusal of verificationRefusals) {
    test(`verification reports ${refusal.name} and keeps the enrollment name`, async ({
        page,
        startConsole,
    }) => {
        const console = await startConsole();
        const device = await mockPasskeys(page);
        const mode = "mode" in refusal ? refusal.mode : undefined;
        const signals = await captureSignal(page, mode);
        const verifications: unknown[] = [];
        await page.route(`**${activate}`, (route) => {
            verifications.push(credentialId(route.request().postData() ?? ""));
            return route.fulfill({
                status: refusal.status,
                headers: refusal.header
                    ? { "X-Unknown-Passkey": refusal.header }
                    : {},
                contentType: "text/html",
                body: "<h1>Confirm with your passkey</h1>",
            });
        });

        await page.goto(`${console.origin}${addKey}`);
        const name = page.getByRole("textbox", { name: "Name (optional)" });
        await name.fill("My travel key");
        await page.getByRole("button", { name: "Create passkey" }).click();
        const use = page.getByRole("button", { name: "Use passkey" });
        await expect(use).toBeFocused();
        await use.click();
        await expect(page.getByRole("alert")).toHaveText(
            "The passkey could not be confirmed. Try again.",
        );
        await expect(use).toBeFocused();
        await expect(page.locator('input[name="name"]')).toHaveValue(
            "My travel key",
        );
        expect(signals).toEqual(
            refusal.signals ? [{ rpId, credentialId: newKey.id }] : [],
        );
        expect(device.assertions).toEqual([newKey.id]);
        expect(verifications).toEqual([newKey.id]);
        expect(console.requests).toEqual([`GET ${addKey}`, `POST ${addKey}`]);
        expect(console.state.keys).toEqual([keptKey]);
    });
}

for (const reply of [
    { name: "a lost reply", type: "lost" },
    { name: "an expired challenge", type: "conflict" },
    { name: "an HTTP refusal", type: "forbidden" },
    { name: "a null reply", type: "null" },
    { name: "a refused proof in a readable reply", type: "refused" },
    {
        name: "an unauthenticated proof in a readable reply",
        type: "unauthenticated",
    },
] as const) {
    test(`an inline confirmation with ${reply.name} keeps the draft available to retry`, async ({
        page,
        startConsole,
    }) => {
        const console = await startConsole();
        const device = await mockPasskeys(page);
        const attempted: string[] = [];
        await page.route(`**${answer}`, async (route) => {
            if (route.request().method() === "GET") {
                await route.continue();
                return;
            }
            attempted.push(
                String(credentialId(route.request().postData() ?? "")),
            );
            if (reply.type === "lost") {
                await route.fetch();
                await route.abort();
            } else if (reply.type === "conflict") {
                await route.fulfill({ status: 409 });
            } else if (reply.type === "forbidden") {
                await route.fulfill({ status: 403 });
            } else {
                const json = {
                    status: reply.type === "refused" ? 400 : 200,
                    meta:
                        reply.type === "unauthenticated"
                            ? undefined
                            : { is_authenticated: true },
                };
                await route.fulfill({
                    contentType: "application/json",
                    body: JSON.stringify(reply.type === "null" ? null : json),
                });
            }
        });
        await page.goto(`${console.origin}${drafts}`);
        const draft = page.getByRole("textbox", { name: "Named draft" });
        const save = page.getByRole("button", { name: "Save draft" });
        await draft.fill("Still on screen");
        await save.press("Enter");
        await expect(page.getByRole("alert")).toHaveText(
            "The passkey could not be confirmed. Try again.",
        );
        await expect(save).toBeFocused();
        await expect(draft).toHaveValue("Still on screen");
        await expect(page).toHaveURL(`${console.origin}${drafts}`);
        expect(console.requests).toEqual([
            `GET ${drafts}`,
            `GET ${answer}`,
            ...(reply.type === "lost" ? [`POST ${answer}`] : []),
        ]);
        expect(attempted).toEqual([keptKey.id]);
        expect(device.assertions).toEqual([keptKey.id]);
        expect(console.state.confirmations).toBe(reply.type === "lost" ? 1 : 0);
    });
}

test("one pending confirmation resumes only the chosen action until the page proof expires", async ({
    page,
    startConsole,
}) => {
    const console = await startConsole();
    const device = await mockPasskeys(page);
    const proof = await holdPasskeyProof(page);
    await page.goto(`${console.origin}${drafts}`);
    const draft = page.getByRole("textbox", { name: "Named draft" });
    const save = page.getByRole("button", { name: "Save draft" });
    const preview = page.getByRole("button", { name: "Preview", exact: true });
    const saveRequests = [
        `GET ${drafts}`,
        `GET ${answer}`,
        `POST ${answer}`,
        `POST ${saveDraft}`,
    ];
    const draftResult = page
        .frameLocator('[title="Draft result"]')
        .getByRole("heading", { name: "Draft received" });

    await draft.fill("A single save");
    await save.press("Enter");
    await proof.held;
    try {
        await preview.press("Enter");
        await save.press("Enter");
        await expect(draftResult).toHaveCount(0);
        expect(console.requests).toEqual([`GET ${drafts}`, `GET ${answer}`]);
    } finally {
        proof.release();
    }
    await expect(draftResult).toBeVisible();
    expect(console.requests).toEqual(saveRequests);
    expect(device.assertions).toEqual([keptKey.id]);
    await expect(draft).toHaveValue("A single save");

    await draft.fill("A fresh save");
    const saved = page.waitForResponse(
        (response) =>
            response.url().endsWith(saveDraft) &&
            response.request().method() === "POST",
    );
    await save.press("Enter");
    expect((await saved).request().postData()).toContain("draft=A+fresh+save");
    expect(console.requests).toEqual([...saveRequests, `POST ${saveDraft}`]);
    expect(device.assertions).toEqual([keptKey.id]);

    await page.clock.fastForward(proofWindowMs);
    await draft.fill("A later save");
    const confirmedAgain = page.waitForResponse(
        (response) =>
            response.url().endsWith(saveDraft) &&
            response.request().method() === "POST",
    );
    await save.press("Enter");
    expect((await confirmedAgain).request().postData()).toContain(
        "draft=A+later+save",
    );
    expect(console.requests).toEqual([
        ...saveRequests,
        `POST ${saveDraft}`,
        `GET ${answer}`,
        `POST ${answer}`,
        `POST ${saveDraft}`,
    ]);
    expect(device.assertions).toEqual([keptKey.id, keptKey.id]);
});

test("a page opened after a passkey sign-in saves without another press for two hours", async ({
    page,
    startConsole,
}) => {
    const console = await startConsole({ confirmedWithKeptKey: true });
    const device = await mockPasskeys(page);
    await page.goto(`${console.origin}${drafts}`);
    await page.clock.fastForward(proofWindowMs - 60_000);
    await page.getByRole("textbox", { name: "Named draft" }).fill("Late save");
    await page.getByRole("button", { name: "Save draft" }).press("Enter");
    await expect(
        page
            .frameLocator('[title="Draft result"]')
            .getByRole("heading", { name: "Draft received" }),
    ).toBeVisible();
    expect(console.requests).toEqual([`GET ${drafts}`, `POST ${saveDraft}`]);
    expect(device.assertions).toEqual([]);
});

test("a page left open while the computer slept asks for the passkey before it saves", async ({
    page,
    startConsole,
}) => {
    const console = await startConsole({ confirmedWithKeptKey: true });
    const device = await mockPasskeys(page);
    await page.goto(`${console.origin}${drafts}`);
    // Only the wall clock moves, as in a browser whose monotonic clock stops in sleep.
    await page.clock.setSystemTime(
        (await page.evaluate(() => Date.now())) + proofWindowMs,
    );
    await page
        .getByRole("textbox", { name: "Named draft" })
        .fill("After lunch");
    await page.getByRole("button", { name: "Save draft" }).press("Enter");
    await expect(
        page
            .frameLocator('[title="Draft result"]')
            .getByRole("heading", { name: "Draft received" }),
    ).toBeVisible();
    expect(console.requests).toEqual([
        `GET ${drafts}`,
        `GET ${answer}`,
        `POST ${answer}`,
        `POST ${saveDraft}`,
    ]);
    expect(device.assertions).toEqual([keptKey.id]);
});

test("a clock set back does not extend the proof of an open page", async ({
    page,
    startConsole,
}) => {
    const console = await startConsole({ confirmedWithKeptKey: true });
    const device = await mockPasskeys(page);
    await page.goto(`${console.origin}${drafts}`);
    await page.clock.fastForward(proofWindowMs);
    await page.clock.setSystemTime(
        (await page.evaluate(() => Date.now())) - 300_000,
    );
    await page.getByRole("textbox", { name: "Named draft" }).fill("Set back");
    await page.getByRole("button", { name: "Save draft" }).press("Enter");
    await expect(
        page
            .frameLocator('[title="Draft result"]')
            .getByRole("heading", { name: "Draft received" }),
    ).toBeVisible();
    expect(device.assertions).toEqual([keptKey.id]);
});

test("search, print and shell actions bypass the inline confirmation", async ({
    page,
    startConsole,
}) => {
    const console = await startConsole();
    const device = await mockPasskeys(page);
    await page.goto(`${console.origin}${drafts}`);
    const draft = page.getByRole("textbox", { name: "Named draft" });
    await draft.fill("Working title");
    await page
        .getByRole("textbox", { name: "Search text" })
        .fill("Earlier title");
    const result = page.frameLocator('[title="Draft result"]');
    for (const { button, heading } of [
        { button: "Search drafts", heading: "Search results" },
        { button: "Print preview", heading: "Print view" },
        { button: "Change language", heading: "Language updated" },
    ]) {
        await page.getByRole("button", { name: button }).press("Enter");
        await expect(
            result.getByRole("heading", { name: heading }),
        ).toBeVisible();
    }
    await expect(draft).toHaveValue("Working title");
    expect(console.requests).toEqual([
        `GET ${drafts}`,
        `GET ${searchDrafts}?query=Earlier+title`,
        `POST ${printDraft}`,
        `POST ${language}`,
    ]);
    expect(device.assertions).toEqual([]);
});

test("an active form submission blocks a second save until the form is ready", async ({
    page,
    startConsole,
}) => {
    const console = await startConsole();
    const device = await mockPasskeys(page);
    await page.goto(`${console.origin}${drafts}`);
    await page
        .getByRole("textbox", { name: "Named draft" })
        .fill("Ready later");
    const save = page.getByRole("button", { name: "Save draft" });
    const form = page.locator("form[data-console-pause-review]");
    await form.evaluate((form) => form.setAttribute("data-submitting", ""));
    await save.press("Enter");
    await form.evaluate((form) => {
        form.removeAttribute("data-submitting");
        form.setAttribute("aria-busy", "true");
    });
    await save.press("Enter");
    await form.evaluate((form) => form.removeAttribute("aria-busy"));
    await save.press("Enter");
    await expect(
        page
            .frameLocator('[title="Draft result"]')
            .getByRole("heading", { name: "Draft received" }),
    ).toBeVisible();
    expect(console.requests).toEqual([
        `GET ${drafts}`,
        `GET ${answer}`,
        `POST ${answer}`,
        `POST ${saveDraft}`,
    ]);
    expect(device.assertions).toEqual([keptKey.id]);
});

for (const change of [
    "removed form",
    "disabled button",
    "reassigned button",
    "invalid draft",
] as const) {
    test(`confirmation sends no stale submission when the draft changes (${change})`, async ({
        page,
        startConsole,
    }) => {
        const console = await startConsole();
        const device = await mockPasskeys(page);
        const { acknowledged } = await observeProofAcknowledgement(page);
        const proof = await holdPasskeyProof(page);
        await page.goto(`${console.origin}${drafts}`);
        const draft = page.getByRole("textbox", { name: "Named draft" });
        const save = page.getByRole("button", { name: "Save draft" });
        await draft.fill("Earlier edit");
        await save.press("Enter");
        await proof.held;
        try {
            if (change === "invalid draft") {
                await draft.fill("");
                await save.focus();
            } else {
                await save.evaluate((button, change) => {
                    if (change === "removed form")
                        button.closest("form")?.remove();
                    if (change === "disabled button")
                        button.setAttribute("disabled", "");
                    if (change === "reassigned button")
                        button.setAttribute("form", "quick-draft");
                }, change);
            }
        } finally {
            proof.release();
        }
        await acknowledged;
        if (change === "invalid draft") await expect(draft).toBeFocused();
        await expect(page.getByRole("alert")).toHaveCount(0);
        const result = page.frameLocator('[title="Draft result"]');
        await expect(result.getByRole("heading")).toHaveCount(0);
        expect(console.requests).toEqual([
            `GET ${drafts}`,
            `GET ${answer}`,
            `POST ${answer}`,
        ]);

        if (change === "reassigned button") {
            await save.evaluate((button) => button.removeAttribute("form"));
        }
        const quick = page.getByRole("textbox", { name: "Quick draft" });
        const currentAction = change === "removed form" ? drafts : saveDraft;
        if (change === "removed form") {
            await quick.evaluate((input: HTMLInputElement) =>
                input.form?.removeAttribute("action"),
            );
        }
        await quick.fill("Current edit");
        const request = page.waitForRequest(
            (request) =>
                request.url().endsWith(currentAction) &&
                request.method() === "POST",
        );
        await quick.press("Enter");
        const posted = new URLSearchParams((await request).postData() ?? "");
        expect(Object.fromEntries(posted)).toEqual({
            csrfmiddlewaretoken: "token",
            draft: "Current edit",
        });
        await expect(
            result.getByRole("heading", { name: "Draft received" }),
        ).toBeVisible();
        expect(console.requests).toEqual([
            `GET ${drafts}`,
            `GET ${answer}`,
            `POST ${answer}`,
            `POST ${currentAction}`,
        ]);
        expect(device.assertions).toEqual([keptKey.id]);
    });
}

test("an expired stage signals only the credential named by the verification response", async ({
    page,
    startConsole,
}) => {
    const console = await startConsole({ hostname: rpId });
    const cdp = await page.context().newCDPSession(page);
    await cdp.send("WebAuthn.enable");
    await cdp.send("WebAuthn.addVirtualAuthenticator", {
        options: {
            protocol: "ctap2",
            transport: "internal",
            automaticPresenceSimulation: true,
        },
    });
    const signals = await captureSignal(page);
    let createdId = "";
    await page.route(`**${addKey}`, (route) => {
        if (route.request().method() === "GET") return route.continue();
        const id = credentialId(route.request().postData() ?? "");
        expect(typeof id).toBe("string");
        createdId = String(id);
        return route.fulfill({
            json: { options: assertionOptions(createdId) },
        });
    });
    await page.route(`**${activate}`, (route) => {
        const id = credentialId(route.request().postData() ?? "");
        expect(id).toBe(createdId);
        return route.fulfill({
            status: 409,
            headers: { "X-Unknown-Passkey": `${owner} ${createdId}` },
        });
    });
    await page.goto(`${console.origin}${addKey}`);
    await page.getByRole("button", { name: "Create passkey" }).click();
    await page.getByRole("button", { name: "Use passkey" }).click();
    await seePage(page, console, keyList, "Passkeys");
    await expect(page.getByRole("listitem")).toHaveText([keptKey.name]);
    expect(createdId).toBeTruthy();
    expect(signals).toEqual([{ rpId, credentialId: createdId }]);
    await page.getByRole("link", { name: "Add a passkey" }).click();
    await expect(
        page.getByRole("button", { name: "Create passkey" }),
    ).toBeVisible();
    expect(console.requests).toEqual([
        `GET ${addKey}`,
        `GET ${keyList}`,
        `GET ${addKey}`,
    ]);
});
