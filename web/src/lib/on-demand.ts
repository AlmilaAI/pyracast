import { newerReleaseServed } from "./release-update";

class SectionUnavailable extends Error {}

// The bundler runtime keeps a failed chunk failed for the life of the document (an offline moment,
// or a release that replaced the files), so only a reload loads the section again.
export function sectionUnavailable(cause: unknown): never {
    throw new SectionUnavailable("A screen section could not be loaded.", {
        cause,
    });
}

export function reloadPage() {
    window.location.reload();
}

// A change between a plant's sections asks the server for no page, so a release may first show as
// a section whose code is gone. Call when the code is asked for: a screen since left is not reloaded.
export function reloadForNewRelease() {
    const asked = window.location.href;
    return async (cause: unknown): Promise<never> => {
        if ((await newerReleaseServed()) && window.location.href === asked) {
            reloadPage();
            return new Promise<never>(() => {});
        }
        return sectionUnavailable(cause);
    };
}

export function reloadAfter(settled: Promise<unknown>, reload = reloadPage) {
    let active = true;
    void settled.then(() => {
        if (active) reload();
    });
    return () => {
        active = false;
    };
}

export function recovery(error: unknown, retry: () => void) {
    return error instanceof SectionUnavailable ? reloadPage : retry;
}

export function revealElement(
    element: HTMLElement | null,
    block: ScrollLogicalPosition = "start",
): boolean {
    if (!element) return false;
    element.scrollIntoView({ block });
    element.focus({ preventScroll: true });
    return true;
}

export function focusFragmentTarget(id: string): boolean {
    if (window.location.hash !== `#${id}`) return false;
    const section = document.getElementById(id);
    if (!section) return false;
    const element =
        section.querySelector<HTMLElement>(
            "[data-fragment-target], button.button:not(.secondary)",
        ) ?? section;
    return revealElement(element, "center");
}
