"use strict";

(() => {
    const document = window.document;
    const content = document.querySelector("[data-retrospective-content]");
    const announcement = document.querySelector("[data-retrospective-announcement]");
    const progressSelector = "[data-retrospective-progress]";
    const pauseSelector = "[data-retrospective-pause]";
    const refreshSelector = "[data-retrospective-refresh]";
    const formSelector = "[data-retrospective-form]";
    const previewSelector = "[data-retrospective-selection]";
    const sizeSelector = "[data-retrospective-size]";
    const wholeSelector = "[data-retrospective-whole-period]";
    const confirmSelector = "[data-console-confirm]";
    const delays = [20_000, 40_000, 80_000];
    const notices = {
        reconnecting: "[data-retrospective-reconnecting]",
        paused: "[data-retrospective-paused]",
        stopped: "[data-retrospective-stopped]",
        proof: "[data-retrospective-proof]",
        session: "[data-retrospective-session]",
    };

    const path = (url) => url.pathname + url.search;
    const currentAddress = () => new window.URL(window.location.href);
    const recordAddress = (url) => {
        window.history.replaceState(window.history.state, "", url);
        document.querySelector("[data-console-language-next]").value = path(url);
        const confirm = document.querySelector(confirmSelector);
        if (confirm) updateReturn(confirm, url);
    };

    function updateReturn(link, url) {
        const destination = new window.URL(link.href);
        destination.searchParams.set("next", path(url));
        link.href = destination.href;
    }

    function copySelection(params, fields) {
        for (const name of ["first_day", "last_day"]) params.set(name, fields.get(name));
    }

    function updateWholeLink(form, address) {
        const whole = form.querySelector(wholeSelector);
        if (!whole) return;
        const link = new window.URL(whole.href);
        const first = link.searchParams.get("first_day");
        const last = link.searchParams.get("last_day");
        const days = (window.Date.parse(last) - window.Date.parse(first)) / 86_400_000 + 1;
        const same = first === address.searchParams.get("first_day")
            && last === address.searchParams.get("last_day");
        whole.hidden = days > Number(form.dataset.maxUnits) || same;
        const destination = new window.URL(address);
        destination.searchParams.set("first_day", first);
        destination.searchParams.set("last_day", last);
        whole.href = destination.href;
    }

    function saveSelection(form) {
        const address = currentAddress();
        copySelection(address.searchParams, new window.FormData(form));
        recordAddress(address);
        updateWholeLink(form, address);
    }

    function updateStartVisibility(form) {
        const size = form.querySelector(sizeSelector);
        const start = form.querySelector('button[type="submit"]');
        start.hidden = size.dataset.selectionState === "saved";
    }

    function parse(html) {
        return new window.DOMParser().parseFromString(html, "text/html");
    }

    let previewRequest;

    async function refreshPreview(form) {
        previewRequest?.abort();
        const controller = new window.AbortController();
        previewRequest = controller;
        const url = new window.URL(form.dataset.previewUrl, window.location.origin);
        copySelection(url.searchParams, new window.FormData(form));
        const size = form.querySelector(sizeSelector);
        const start = form.querySelector('button[type="submit"]');
        size.textContent = "";
        size.dataset.selectionState = "";
        start.disabled = true;
        let next;
        try {
            const response = await window.fetch(url, { signal: controller.signal });
            next = response.status === 200 && !response.redirected
                ? parse(await response.text()).querySelector(previewSelector) : null;
        } catch {
            next = null;
        }
        if (controller.signal.aborted) return;
        const nextSize = next?.querySelector(sizeSelector);
        if (nextSize) {
            size.textContent = nextSize.textContent;
            size.dataset.selectionState = nextSize.dataset.selectionState;
            form.querySelector(wholeSelector)?.parentElement.remove();
            const whole = next.querySelector(wholeSelector);
            if (whole) size.before(whole.parentElement);
            updateWholeLink(form, currentAddress());
        }
        updateStartVisibility(form);
        start.disabled = false;
        previewRequest = undefined;
    }

    content.addEventListener("change", (event) => {
        const form = event.target.closest(formSelector);
        if (form) {
            saveSelection(form);
            void refreshPreview(form);
        }
    });
    content.addEventListener("submit", (event) => {
        if (!event.target.matches(formSelector)) return;
        saveSelection(event.target);
        event.target.querySelector('button[type="submit"]').disabled = true;
    });
    window.addEventListener("pageshow", () => {
        const submit = content.querySelector(formSelector)?.querySelector('button[type="submit"]');
        if (submit && !previewRequest) submit.disabled = false;
    });
    const form = content.querySelector(formSelector);
    if (form) updateStartVisibility(form);

    let fragment = content.querySelector(progressSelector);
    if (fragment.dataset.state !== "open") return;
    let latestSnapshot = fragment;

    const address = currentAddress();
    const progressUrl = new window.URL(fragment.dataset.progressUrl, window.location.href);
    address.searchParams.set("request", progressUrl.searchParams.get("request"));
    recordAddress(address);

    let paused = false;
    let connection = "updating";
    let failures = 0;
    let timer;
    let request;
    let refreshRequested = false;
    let heading = fragment.dataset.runHeading;
    let previousHeading = heading;
    let milestone = reachedMilestones(fragment);
    let spokenFailures = Number(fragment.dataset.failed);
    let lastFailureAt = -Infinity;

    function reachedMilestones(element) {
        const { done, total } = element.dataset;
        const percentage = 100 * Number(done) / Number(total);
        return [25, 50, 75].filter((value) => value <= percentage).length;
    }

    function replace(previous, next) {
        const active = document.activeElement;
        const heldFocus = previous.contains(active);
        const href = active.closest("a")?.href;
        const selector = [pauseSelector, refreshSelector].find((item) => active.matches(item));
        const left = window.scrollX;
        const top = window.scrollY;
        previous.replaceWith(next);
        if (heldFocus) {
            const control = selector
                ? next.querySelector(selector)
                : Array.from(next.querySelectorAll("a")).find((link) => link.href === href);
            const destination = control && !control.closest("[hidden]")
                ? control : next.querySelector("#calculation-heading");
            destination?.focus({ preventScroll: true });
        }
        window.scrollTo(left, top);
    }

    function pauseButton(root) {
        const button = root.querySelector(pauseSelector);
        button.hidden = !["updating", "reconnecting"].includes(connection);
        button.textContent = paused ? button.dataset.resumeLabel : button.dataset.pauseLabel;
    }

    function displayNotice(mode) {
        const focused = document.activeElement;
        let message;
        let action;
        for (const [name, selector] of Object.entries(notices)) {
            const notice = fragment.querySelector(selector);
            notice.hidden = name !== mode;
            if (notice.hidden) continue;
            if (notice.dataset.message) {
                notice.textContent = notice.dataset.message.replace("{time}", latestSnapshot.dataset.snapshotTime);
            }
            action = notice.querySelector("a, button");
            if (action?.matches("a")) updateReturn(action, currentAddress());
            message = notice.firstChild.textContent.trim();
        }
        for (const detail of fragment.querySelectorAll("[data-retrospective-activity], [data-retrospective-estimate]")) {
            detail.hidden = mode !== "updating";
        }
        pauseButton(fragment);
        if (fragment.contains(focused) && focused.closest("[hidden]")) action?.focus({ preventScroll: true });
        return message;
    }

    function showNotice(mode) {
        const changed = connection !== mode;
        connection = mode;
        const message = displayNotice(mode);
        if (changed) announcement.textContent = message;
    }

    function failedRefresh() {
        failures += 1;
        showNotice(failures <= delays.length ? "reconnecting" : "stopped");
    }

    function announceSnapshot(next, restored) {
        const messages = [];
        if (restored) messages.push(announcement.dataset.recovered);
        const nextHeading = next.dataset.runHeading;
        if (nextHeading !== heading && nextHeading === previousHeading) {
            heading = nextHeading;
            messages.push(heading);
        }
        previousHeading = nextHeading;
        const crossed = reachedMilestones(next);
        if (crossed > milestone) {
            milestone = crossed;
            messages.push(next.querySelector("[data-retrospective-done]").textContent.trim());
        }
        const count = Number(next.dataset.failed);
        const now = window.Date.now();
        if (count > spokenFailures && now - lastFailureAt >= 300_000) {
            spokenFailures = count;
            lastFailureAt = now;
            messages.push(next.dataset.failuresAnnouncement);
        }
        if (messages.length) announcement.textContent = messages.join(" · ");
    }

    function showSnapshot(next) {
        const restored = connection !== "updating";
        connection = "updating";
        failures = 0;
        pauseButton(next);
        replace(fragment, next);
        fragment = next;
        announceSnapshot(next, restored);
    }

    function syncConfirmation(page) {
        const current = document.querySelector(confirmSelector);
        const next = page.querySelector(confirmSelector);
        const heldFocus = document.activeElement === current;
        if (next) {
            if (current) current.parentElement.replaceWith(next.parentElement);
            else {
                const notices = document.querySelector("[data-console-notices]");
                notices.insertBefore(next.parentElement, notices.querySelector("[data-console-bridge]"));
            }
            updateReturn(next, currentAddress());
        } else {
            current?.parentElement.remove();
        }
        if (heldFocus) (next || content.querySelector("#calculation-heading"))?.focus({ preventScroll: true });
    }

    function finish(page, nextContent) {
        const next = nextContent.querySelector(progressSelector);
        const completion = next.dataset.completionAnnouncement;
        const left = window.scrollX;
        const top = window.scrollY;
        const heldFocus = content.contains(document.activeElement);
        const href = document.activeElement.closest("a")?.href;
        content.replaceChildren(...nextContent.children);
        fragment = next;
        syncConfirmation(page);
        const nextForm = content.querySelector(formSelector);
        if (nextForm) updateStartVisibility(nextForm);
        if (heldFocus) {
            const link = Array.from(content.querySelectorAll("a")).find((item) => item.href === href);
            (link || next.querySelector("#calculation-heading"))?.focus({ preventScroll: true });
        }
        window.scrollTo(left, top);
        announcement.textContent = completion;
    }

    function stopTimer() {
        window.clearTimeout(timer);
    }

    function open() {
        return fragment.dataset.state === "open";
    }

    function canRefresh(manual = false) {
        return open() && !paused && !document.hidden && (
            connection === "updating" || connection === "reconnecting"
            || (manual && connection === "stopped")
        );
    }

    function schedule() {
        if (!canRefresh()) return;
        const interval = connection === "reconnecting" ? delays[failures - 1] : 10_000;
        timer = window.setTimeout(() => void refresh(), interval);
    }

    async function read(url, signal) {
        const response = await window.fetch(url, { signal });
        if (signal.aborted) return null;
        if (response.redirected) showNotice("session");
        else if (response.status === 403) showNotice("proof");
        else if (response.status === 200) return parse(await response.text());
        else failedRefresh();
        return null;
    }

    async function refresh(manual = false) {
        if (!canRefresh(manual) || request) return;
        stopTimer();
        const controller = new window.AbortController();
        const signal = controller.signal;
        request = controller;
        try {
            if (latestSnapshot.dataset.state === "open") {
                const page = await read(fragment.dataset.progressUrl, signal);
                if (!page || signal.aborted) return;
                const next = page.querySelector(progressSelector);
                if (next?.dataset.state === "open") {
                    latestSnapshot = next;
                    showSnapshot(next);
                    return;
                }
                if (next?.dataset.state !== "finished") {
                    failedRefresh();
                    return;
                }
                latestSnapshot = next;
                failures = 0;
            }
            const page = await read(window.location.href, signal);
            if (!page || signal.aborted) return;
            const result = page.querySelector("[data-retrospective-content]");
            if (result?.querySelector(progressSelector)?.dataset.state === "finished") finish(page, result);
            else failedRefresh();
        } catch {
            if (!signal.aborted) failedRefresh();
        } finally {
            request = undefined;
            if (refreshRequested) {
                refreshRequested = false;
                void refresh();
            } else {
                schedule();
            }
        }
    }

    function refreshNow() {
        if (!canRefresh()) return;
        stopTimer();
        if (request?.signal.aborted) refreshRequested = true;
        else if (!request) void refresh();
    }

    function suspend() {
        stopTimer();
        request?.abort();
    }

    content.addEventListener("click", (event) => {
        if (event.target.closest(pauseSelector)) {
            paused = !paused;
            displayNotice(paused ? "paused" : "updating");
            if (paused) suspend();
            else refreshNow();
        } else if (event.target.closest(refreshSelector)) {
            void refresh(true);
        }
    });
    document.addEventListener("visibilitychange", () => {
        if (document.hidden) suspend();
        else refreshNow();
    });
    window.addEventListener("online", () => {
        if (connection === "reconnecting") refreshNow();
    });
    pauseButton(fragment);
    schedule();
})();
