import { loadCatalogue } from "@/i18n/catalogue";
import { isLanguage } from "@/i18n/language";
import { appQuery, routes } from "@/lib/routes";
import {
    clearDraftsWith,
    clearInvitationWith,
    openSession,
} from "@/lib/session-client";
import { clearOtherPlantDrafts } from "@/features/portfolio/registration-draft-clear";
import { clearWorkspaceInvitation } from "@/features/workspace/workspace-invitation";

// Asks for what every app page waits for while the page still hydrates, which takes a slow phone
// about half a second.
export function openApp({ pathname, search }: Location) {
    // The first answer may end an earlier session, so its clean-up is set before the read.
    clearInvitationWith(clearWorkspaceInvitation);
    clearDraftsWith(clearOtherPlantDrafts);
    // The server also answers the entry without its trailing slash.
    if (!`${pathname}/`.startsWith(routes.entry())) return;
    openSession();
    const { language } = appQuery(new URLSearchParams(search));
    const rendered = document.documentElement.lang;
    if (!language && isLanguage(rendered))
        loadCatalogue(rendered).catch(() => {});
}
