"use strict";

(() => {
    const document = window.document;
    const page = document.querySelector("[data-plant-leads]");
    const unread = page.querySelector("[data-unread]");
    if (!unread) return;
    const leads = page.querySelector("[data-leads]");
    const others = page.querySelector("[data-others]");
    const progress = page.querySelector("progress");
    const state = page.querySelector("[data-reading-state]");
    const ANSWER_LIMIT = 60_000;

    // Null for a plant that cannot be read; the confirmation page and the sign-in end the reading.
    async function read(url) {
        try {
            const response = await window.fetch(url, {
                signal: window.AbortSignal.timeout(ANSWER_LIMIT),
            });
            if (response.redirected || response.status === 403) return { ended: true };
            if (response.status !== 200) return { row: null };
            const answer = new window.DOMParser().parseFromString(await response.text(), "text/html");
            return { row: answer.querySelector("li") };
        } catch {
            return { row: null };
        }
    }

    // The largest lead stands first.
    function place(row) {
        if (!("lead" in row.dataset)) {
            others.append(row);
            return;
        }
        const smaller = [...leads.children].find(
            (other) => Number(other.dataset.lead) < Number(row.dataset.lead),
        );
        leads.insertBefore(row, smaller ?? null);
    }

    function showFilledSections() {
        page.querySelectorAll("[data-section]").forEach((section) => {
            section.hidden = !section.querySelector("li");
        });
    }

    async function readAll() {
        // One at a time: the console shares two request threads with the customers.
        for (const waiting of [...unread.children]) {
            const { ended, row } = await read(waiting.dataset.figures);
            if (ended) {
                page.querySelector("[data-stopped]").hidden = false;
                state.textContent = "";
                progress.hidden = true;
                return;
            }
            if (row) {
                place(row);
                waiting.remove();
            } else {
                waiting.querySelector("[data-unreadable]").hidden = false;
            }
            progress.value += 1;
            showFilledSections();
        }
        const complete = unread.children.length === 0;
        state.textContent = complete ? state.dataset.finished : state.dataset.incomplete;
        progress.hidden = true;
        page.querySelector("[data-no-lead]").hidden = !complete || leads.children.length > 0;
    }

    void readAll();
})();
