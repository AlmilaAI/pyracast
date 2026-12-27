import { loadCatalogue } from "@/i18n/catalogue";
import { isLanguage } from "@/i18n/language";
import { askEarly } from "@/lib/api/lane";
import { appQuery, routes, screenOf } from "@/lib/routes";
import {
    clearDraftsWith,
    clearInvitationWith,
    lastSessionTag,
    openSession,
} from "@/lib/session-client";
import { askSocialProviders } from "@/lib/social-providers";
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
    askBesideSession(pathname);
    const { language } = appQuery(new URLSearchParams(search));
    const rendered = document.documentElement.lang;
    if (!language && isLanguage(rendered))
        loadCatalogue(rendered).catch(() => {});
}

// What the screen at the address waits for after the session, asked beside it: the sign-in
// options where no one was last seen signed in, else the workspaces and the address's plants.
function askBesideSession(pathname: string) {
    const tag = lastSessionTag();
    if (!tag) return askSocialProviders();
    askEarly("/api/tenants/", tag);
    const screen = screenOf(pathname);
    if (screen === "portfolio" || screen === "plant")
        askEarly(`/api/tenants/${pathname.split("/")[3]}/sites/`, tag);
}
