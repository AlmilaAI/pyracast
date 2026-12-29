import { eu15Path } from "@/lib/eu15-metadata";
import { methodologyPath } from "@/lib/methodology-metadata";
import {
    marketPages,
    publicPath,
    type PublicPage,
} from "@/lib/public-metadata";
import { routes } from "@/lib/routes";
import { signUpPath } from "@/lib/sign-up-path";
import { timestampAlignmentPath } from "@/lib/timestamp-alignment-metadata";
import { Brand } from "@/ui/brand";
import { ContactEmail } from "@/ui/contact-email";
import { headers } from "next/headers";
import type { ReactNode } from "react";
import { homeCopy, type PublicLanguage } from "./home-copy";
import { LanguageLink } from "./language-link";
import styles from "./public-site.module.css";

const NAV_ENHANCEMENT = `(()=>{
const h=document.currentScript?.closest("header");
if(!h)return;
const m=h.querySelector("details[data-mobile-menu]");
const closeMob=(focus)=>{if(m?.open){m.open=false;if(focus)m.querySelector("summary")?.focus();}};
h.addEventListener("click",(e)=>{
const t=e.target;if(!(t instanceof Element))return;
if(m&&(t.closest("[data-scrim]")||(t.closest("details[data-mobile-menu] a")&&!t.closest("summary"))))closeMob(false);
});
h.addEventListener("focusout",(e)=>{
const r=e.relatedTarget;if(!(r instanceof Node))return;
if(m&&!m.contains(r))closeMob(false);
});
document.addEventListener("pointerdown",(e)=>{
const t=e.target;if(!(t instanceof Node))return;
if(m&&!m.contains(t))closeMob(false);
});
document.addEventListener("keydown",(e)=>{
if(e.key==="Escape"&&m?.open)closeMob(true);
});
if(!h.querySelector('[aria-current="page"]')){
let n=0;
const sync=()=>{
if(!Object.keys(h).some((k)=>k.startsWith("__reactFiber"))&&++n<40){requestAnimationFrame(sync);return;}
const p=location.pathname.endsWith("/")?location.pathname:location.pathname+"/";
if(p==="/"||p==="/tr/")return;
for(const a of document.querySelectorAll("header a[href], footer a[href]")){
const u=new URL(a.href,location.origin);
if(!u.hash&&(u.pathname===p||u.pathname+"/"===p))a.setAttribute("aria-current","page");
}
};
requestAnimationFrame(sync);
}
})();`;

async function NavEnhancement() {
    const nonce = (await headers()).get("x-nonce") ?? undefined;
    return (
        <script
            nonce={nonce}
            dangerouslySetInnerHTML={{ __html: NAV_ENHANCEMENT }}
        />
    );
}

export function SiteShell({
    language,
    page = "home",
    currentPath,
    languageHref,
    adaptiveSurface = page === "guide" || page === "guideIndex",
    includeMotion = true,
    children,
}: {
    language: PublicLanguage;
    page?: PublicPage | "guide";
    currentPath?: string;
    languageHref?: string;
    adaptiveSurface?: boolean;
    includeMotion?: boolean;
    children: ReactNode;
}) {
    const copy = homeCopy[language];
    const other = language === "en" ? "tr" : "en";
    const otherLabel = other === "tr" ? "Türkçe" : "English";
    const home = publicPath(language, "home");
    const activePath =
        currentPath ??
        (page !== "guide" ? publicPath(language, page) : undefined);
    const currentFor = (href: string) =>
        activePath === href ? ("page" as const) : undefined;
    const contactHref = publicPath(language, "contact");
    const signInHref = routes.signIn(language);
    const trialHref = signUpPath(language);
    const navLabel = language === "tr" ? "Ana menü" : "Primary";
    const switchHref =
        languageHref ??
        `${publicPath(other, page === "guide" ? "home" : page)}?language=${other}`;

    const links = (
        <>
            <a href={home + "#how"}>{copy.how}</a>
            {language === "tr" ? (
                <>
                    <a href={`${marketPages.guideIndex.path}#hesaplayicilar`}>
                        Hesaplayıcılar
                    </a>
                    <a
                        href={marketPages.guideIndex.path}
                        aria-current={currentFor(marketPages.guideIndex.path)}
                    >
                        Rehberler
                    </a>
                </>
            ) : (
                <>
                    <a
                        href={methodologyPath}
                        aria-current={currentFor(methodologyPath)}
                    >
                        How we measure
                    </a>
                    <a href={eu15Path} aria-current={currentFor(eu15Path)}>
                        EU 15-min
                    </a>
                </>
            )}
            <a href={contactHref} aria-current={currentFor(contactHref)}>
                {copy.contact}
            </a>
        </>
    );

    const trial = (
        <a className={styles.trial} href={trialHref}>
            {copy.trial}
        </a>
    );

    return (
        <div
            className={styles.site}
            data-page={page}
            data-surface={adaptiveSurface ? "adaptive" : undefined}
        >
            {includeMotion && (
                <link
                    rel="stylesheet"
                    href={
                        "/solar/motion.css?v=" +
                        (process.env.NEXT_PUBLIC_APP_BUILD ?? "dev")
                    }
                    precedence="default"
                />
            )}
            <a className={styles.skip} href="#main-content">
                {copy.skip}
            </a>
            <header className={styles.hdr}>
                <div className={styles.bar}>
                    <a className={styles.brand} href={home}>
                        <Brand surface="light" />
                    </a>
                    <nav className={styles.nav} aria-label={navLabel}>
                        {links}
                    </nav>
                    <div className={styles.act}>
                        <LanguageLink
                            className={`${styles.lang} ${styles.deskAct}`}
                            href={switchHref}
                            language={other}
                        >
                            {otherLabel}
                        </LanguageLink>
                        <a
                            className={`${styles.login} ${styles.deskAct}`}
                            href={signInHref}
                        >
                            {copy.login}
                        </a>
                        {trial}
                        <details className={styles.mob} data-mobile-menu="">
                            <summary
                                aria-label={language === "tr" ? "Menü" : "Menu"}
                            >
                                <svg
                                    width="24"
                                    height="24"
                                    viewBox="0 0 24 24"
                                    aria-hidden="true"
                                >
                                    <line
                                        data-menu-bar="top"
                                        x1="2"
                                        y1="8"
                                        x2="22"
                                        y2="8"
                                        stroke="currentColor"
                                        strokeWidth="2"
                                        strokeLinecap="round"
                                    />
                                    <line
                                        data-menu-bar="bottom"
                                        x1="2"
                                        y1="16"
                                        x2="22"
                                        y2="16"
                                        stroke="currentColor"
                                        strokeWidth="2"
                                        strokeLinecap="round"
                                    />
                                </svg>
                            </summary>
                            <div data-scrim="" aria-hidden="true" />
                            <nav aria-label={navLabel}>
                                <div data-mobile-top="">
                                    <LanguageLink
                                        className={styles.lang}
                                        href={switchHref}
                                        language={other}
                                    >
                                        {otherLabel}
                                    </LanguageLink>
                                    <a
                                        className={styles.login}
                                        href={signInHref}
                                    >
                                        {copy.login}
                                    </a>
                                </div>
                                {links}
                                {trial}
                            </nav>
                        </details>
                    </div>
                </div>
                {includeMotion && <NavEnhancement />}
            </header>
            {children}
            <footer className={styles.ftr}>
                <div className={styles.foot}>
                    <div>
                        <a className={styles.brand} href={home}>
                            <Brand surface="light" />
                        </a>
                    </div>
                    <nav
                        aria-label={
                            language === "en"
                                ? "Legal and contact"
                                : "Yasal bilgiler ve iletişim"
                        }
                    >
                        {language === "tr" ? (
                            <a
                                href={marketPages.guideIndex.path}
                                aria-current={currentFor(
                                    marketPages.guideIndex.path,
                                )}
                            >
                                {marketPages.guideIndex.title}
                            </a>
                        ) : (
                            <>
                                <a
                                    href={methodologyPath}
                                    aria-current={currentFor(methodologyPath)}
                                >
                                    How we measure
                                </a>
                                <a
                                    href={eu15Path}
                                    aria-current={currentFor(eu15Path)}
                                >
                                    EU 15-min
                                </a>
                                <a
                                    href={timestampAlignmentPath}
                                    aria-current={currentFor(
                                        timestampAlignmentPath,
                                    )}
                                >
                                    Timestamp alignment
                                </a>
                            </>
                        )}
                        <a
                            href={publicPath(language, "terms")}
                            aria-current={currentFor(
                                publicPath(language, "terms"),
                            )}
                        >
                            {copy.terms}
                        </a>
                        <a
                            href={publicPath(language, "privacy")}
                            aria-current={currentFor(
                                publicPath(language, "privacy"),
                            )}
                        >
                            {copy.privacy}
                        </a>
                        <a
                            href={publicPath(language, "data-processing")}
                            aria-current={currentFor(
                                publicPath(language, "data-processing"),
                            )}
                        >
                            {copy.dataProcessing}
                        </a>
                        <a
                            href={contactHref}
                            aria-current={currentFor(contactHref)}
                        >
                            {copy.contact}
                        </a>
                        <ContactEmail />
                    </nav>
                </div>
            </footer>
        </div>
    );
}
