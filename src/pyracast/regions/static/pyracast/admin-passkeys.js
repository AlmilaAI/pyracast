(function () {
    const { document, PublicKeyCredential, navigator } = window;
    const openedAt = window.Date.now() - window.performance.now();

    // performance.now may stand still while the computer sleeps, and the wall clock may be set back.
    function sincePageOpened() {
        return Math.max(
            window.performance.now(),
            window.Date.now() - openedAt,
        );
    }

    function supported() {
        return (
            window.isSecureContext &&
            typeof PublicKeyCredential !== "undefined" &&
            typeof PublicKeyCredential.parseCreationOptionsFromJSON ===
                "function" &&
            typeof PublicKeyCredential.parseRequestOptionsFromJSON ===
                "function" &&
            typeof PublicKeyCredential.prototype.toJSON === "function"
        );
    }

    class PasskeyCeremonyInterrupted extends Error {}

    function unreadableResponse(error) {
        throw new PasskeyCeremonyInterrupted(
            "Passkey response could not be read",
            { cause: error },
        );
    }

    async function request(form, url, body, redirect = "error") {
        const options = { redirect, cache: "no-store", mode: "same-origin" };
        if (body) {
            options.method = "POST";
            options.headers = {
                Accept: "application/json",
                "Content-Type": "application/json",
                "X-CSRFToken": form.elements.namedItem("csrfmiddlewaretoken")
                    .value,
            };
            options.body = JSON.stringify(body);
        }
        return window.fetch(url, options).catch(unreadableResponse);
    }

    function requireAvailableChallenge(response) {
        if (response.status === 409) {
            throw new PasskeyCeremonyInterrupted(
                "Passkey challenge unavailable",
            );
        }
    }

    async function readJson(response) {
        if (!response.ok) throw new Error();
        return response.json().catch(unreadableResponse);
    }

    async function assertKey(options) {
        const publicKey = PublicKeyCredential.parseRequestOptionsFromJSON(
            options.publicKey,
        );
        const credential = await navigator.credentials.get({ publicKey });
        return credential.toJSON();
    }

    async function provePasskey(form, url = form.dataset.passkeyConfirm) {
        const options = await readJson(await request(form, url));
        const credential = await assertKey(options.data.request_options);
        const startedAt = sincePageOpened();
        const response = await request(form, url, { credential });
        requireAvailableChallenge(response);
        if (!response.ok) throw new Error();
        return { response, startedAt };
    }

    async function confirmWorkForm(form, url) {
        const { response, startedAt } = await provePasskey(form, url);
        const result = await response.json();
        if (result?.status !== 200 || result.meta?.is_authenticated !== true) {
            throw new Error();
        }
        return startedAt;
    }

    function show(container, feedback, message) {
        feedback.textContent = container.querySelector(
            "[data-passkey-" + message + "]",
        ).textContent;
        feedback.hidden = false;
    }

    const failures = new Map([
        ["NotAllowedError", "dismissed"],
        ["InvalidStateError", "existing"],
    ]);

    function businessPost(form, submitter) {
        if (
            !form.matches(
                "form:not([data-console-support], [data-passkey-action])",
            )
        ) {
            return false;
        }
        const method =
            submitter?.getAttribute("formmethod") ??
            form.getAttribute("method");
        if (method?.toLowerCase() !== "post") return false;
        const action =
            submitter?.getAttribute("formaction") ??
            form.getAttribute("action");
        const destination = new URL(
            action || window.location.href,
            document.baseURI,
        );
        return (
            destination.origin === window.location.origin &&
            destination.pathname.startsWith("/admin/")
        );
    }

    function prepareConfirmedSubmission(form, submitter) {
        if (
            !form.isConnected ||
            (submitter && (submitter.disabled || submitter.form !== form))
        ) {
            return false;
        }
        const consent =
            form.matches("[data-console-pause-review]") &&
            form.elements.namedItem("confirm_pause");
        if (consent) consent.checked = false;
        return true;
    }

    function guardWorkForms(main) {
        const feedback = main
            .querySelector("[data-console-passkey-feedback]")
            .content.firstElementChild.cloneNode(true);
        const alert = feedback.querySelector("[data-passkey-feedback]");
        const {
            consolePasskeyConfirm,
            consolePasskeyFreshFor,
            consolePasskeyWindow,
        } = main.dataset;
        let deadline = Number(consolePasskeyFreshFor);
        let confirming = false;
        let resuming;

        window.addEventListener(
            "submit",
            async (event) => {
                const { target: form, submitter } = event;
                if (form === resuming) {
                    resuming = undefined;
                    return;
                }
                if (!main.contains(form) || !businessPost(form, submitter))
                    return;
                if (!confirming && sincePageOpened() < deadline) return;
                event.preventDefault();
                event.stopImmediatePropagation();
                if (
                    confirming ||
                    "submitting" in form.dataset ||
                    form.getAttribute("aria-busy") === "true"
                ) {
                    return;
                }

                confirming = true;
                feedback.remove();
                alert.hidden = true;
                const focus = submitter ?? document.activeElement;
                try {
                    const startedAt = await confirmWorkForm(
                        form,
                        consolePasskeyConfirm,
                    );
                    deadline = startedAt + Number(consolePasskeyWindow);
                    if (!prepareConfirmedSubmission(form, submitter)) return;
                    resuming = form;
                    if (submitter) form.requestSubmit(submitter);
                    else form.requestSubmit();
                } catch (error) {
                    form.before(feedback);
                    show(
                        feedback,
                        alert,
                        failures.get(error.name) ?? "refused",
                    );
                    focus?.focus();
                } finally {
                    resuming = undefined;
                    confirming = false;
                }
            },
            true,
        );
    }

    async function signalUnknownKey(response, verificationUrl, creation) {
        if (
            ![400, 403, 409].includes(response.status) ||
            response.url !== verificationUrl.href ||
            !creation.credentialId ||
            !creation.rpId ||
            !creation.owner ||
            response.headers.get("X-Unknown-Passkey") !==
                `${creation.owner} ${creation.credentialId}` ||
            typeof PublicKeyCredential.signalUnknownCredential !== "function"
        ) {
            return;
        }
        try {
            await PublicKeyCredential.signalUnknownCredential({
                credentialId: creation.credentialId,
                rpId: creation.rpId,
            });
        } catch {
            return;
        }
    }

    function bindConfirmation(form) {
        const feedback = form.querySelector("[data-passkey-feedback]");
        let busy = false;
        if (!supported()) show(form, feedback, "unsupported");
        form.addEventListener("submit", async (event) => {
            if (sincePageOpened() < Number(form.dataset.passkeyFreshFor)) {
                return;
            }
            event.preventDefault();
            if (busy) return;
            const button = event.submitter;
            feedback.hidden = true;
            if (!supported()) {
                show(form, feedback, "unsupported");
                button.focus();
                return;
            }
            busy = button.disabled = true;
            try {
                await provePasskey(form);
                form.submit();
            } catch (error) {
                if (error instanceof PasskeyCeremonyInterrupted) {
                    window.location.assign(form.dataset.passkeyReturn);
                } else {
                    show(form, feedback, failures.get(error.name) ?? "refused");
                }
            } finally {
                busy = button.disabled = false;
                button.focus();
            }
        });
    }

    function bindEnrollment(form) {
        const feedback = form.querySelector("[data-passkey-feedback]");
        let busy = false;
        const addPage = form.dataset.passkeyReturn;
        const listPage = form.dataset.passkeyDone;
        let phase = { action: "create" };
        if (!supported()) show(form, feedback, "unsupported");
        form.addEventListener("submit", async (event) => {
            event.preventDefault();
            if (busy) return;
            const button = event.submitter;
            feedback.hidden = true;
            if (!supported()) {
                show(form, feedback, "unsupported");
                button.focus();
                return;
            }
            if (phase.action === "read") {
                window.location.assign(phase.destination);
                return;
            }
            busy = button.disabled = true;
            let focus = button;
            try {
                if (phase.action === "use") {
                    const credential = await assertKey(phase.options);
                    const creation = phase.creation;
                    phase = { action: "read", destination: listPage };
                    const verificationUrl = new URL(
                        form.dataset.passkeyVerify,
                        window.location.href,
                    );
                    const response = await request(
                        form,
                        verificationUrl,
                        { credential },
                        "manual",
                    );
                    if (response.type !== "opaqueredirect") {
                        await signalUnknownKey(
                            response,
                            verificationUrl,
                            creation,
                        );
                        requireAvailableChallenge(response);
                        throw new Error();
                    }
                    window.location.assign(listPage);
                } else {
                    const options = JSON.parse(form.dataset.passkeyOptions);
                    const publicKey =
                        PublicKeyCredential.parseCreationOptionsFromJSON(
                            options.publicKey,
                        );
                    const key = await navigator.credentials.create({
                        publicKey,
                    });
                    const credential = key.toJSON();
                    const creation = {
                        credentialId: credential.id,
                        rpId: options.publicKey.rp.id,
                        owner: form.dataset.passkeyOwner,
                    };
                    const name = form.elements.namedItem("name").value;
                    phase = { action: "read", destination: addPage };
                    const response = await request(form, form.action, {
                        name,
                        credential,
                    });
                    requireAvailableChallenge(response);
                    const staged = await readJson(response);
                    phase = {
                        action: "use",
                        options: staged.options,
                        creation,
                    };
                    for (const field of form.querySelectorAll(
                        "[data-passkey-name], [data-passkey-bridge], [data-passkey-create]",
                    )) {
                        field.hidden = true;
                    }
                    form.querySelector("[data-passkey-finish]").hidden = false;
                    focus = form.querySelector("[data-passkey-use]");
                    focus.hidden = false;
                }
            } catch (error) {
                if (error instanceof PasskeyCeremonyInterrupted) {
                    window.location.assign(phase.destination);
                } else {
                    show(form, feedback, failures.get(error.name) ?? "refused");
                }
            } finally {
                busy = button.disabled = false;
                focus.focus();
            }
        });
    }

    for (const form of document.querySelectorAll("form[data-passkey-action]")) {
        if (form.dataset.passkeyAction === "enroll") bindEnrollment(form);
        else bindConfirmation(form);
    }
    const main = document.querySelector("[data-console-passkey-confirm]");
    if (main && supported()) guardWorkForms(main);
})();
