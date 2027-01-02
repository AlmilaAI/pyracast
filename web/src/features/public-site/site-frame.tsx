import type { ReactNode } from "react";
import type { Language } from "@/i18n/language";
import "@/styles/dm-sans.css";
import { homeCopy } from "./home-copy";

const NAV_ENHANCEMENT = `(()=>{
const h=document.currentScript?.closest("header"),m=h?.querySelector("details[data-mobile-menu]");
if(!h||!m)return;
const close=(f)=>{if(m.open){m.open=false;if(f)m.querySelector("summary")?.focus();}};
h.addEventListener("click",(e)=>{const t=e.target;if(t instanceof Element&&(t.closest("[data-scrim]")||(t.closest("details[data-mobile-menu] a")&&!t.closest("summary"))))close(false);});
h.addEventListener("focusout",(e)=>{if(e.relatedTarget instanceof Node&&!m.contains(e.relatedTarget))close(false);});
document.addEventListener("pointerdown",(e)=>{if(e.target instanceof Node&&!m.contains(e.target))close(false);});
document.addEventListener("keydown",(e)=>{if(e.key==="Escape"&&m.open)close(true);});
})();`;

/** The menu of a narrow header; `script` closes it after a choice, a tap outside or Escape. */
export function MobileMenu({
    language,
    className,
    script,
    children,
}: {
    language: Language;
    className?: string;
    script: { nonce: string | undefined } | null;
    children: ReactNode;
}) {
    const tr = language === "tr";
    return (
        <details className={className} data-mobile-menu="">
            <summary aria-label={tr ? "Menü" : "Menu"}>
                <svg
                    width="24"
                    height="24"
                    viewBox="0 0 24 24"
                    aria-hidden="true"
                >
                    {[8, 16].map((y) => (
                        <line
                            key={y}
                            data-menu-bar={y === 8 ? "top" : "bottom"}
                            x1="2"
                            y1={y}
                            x2="22"
                            y2={y}
                            stroke="currentColor"
                            strokeWidth="2"
                            strokeLinecap="round"
                        />
                    ))}
                </svg>
            </summary>
            <div data-scrim="" aria-hidden="true" />
            <nav aria-label={tr ? "Ana menü" : "Primary"}>{children}</nav>
            {script && (
                <script
                    nonce={script.nonce}
                    dangerouslySetInnerHTML={{ __html: NAV_ENHANCEMENT }}
                />
            )}
        </details>
    );
}

/** What every public page has around its content, whatever its header and footer look like. */
export function SiteFrame({
    language,
    page,
    className,
    skipClassName,
    adaptive = false,
    motion = true,
    header,
    footer,
    children,
}: {
    language: Language;
    page: string;
    className: string | undefined;
    skipClassName: string | undefined;
    adaptive?: boolean;
    motion?: boolean;
    header: ReactNode;
    footer: ReactNode;
    children: ReactNode;
}) {
    return (
        <div
            className={className}
            data-page={page}
            data-surface={adaptive ? "adaptive" : undefined}
        >
            {motion && (
                <link
                    rel="stylesheet"
                    href={
                        "/solar/motion.css?v=" +
                        (process.env.NEXT_PUBLIC_APP_BUILD ?? "dev")
                    }
                    precedence="default"
                />
            )}
            <a className={skipClassName} href="#main-content">
                {homeCopy[language].skip}
            </a>
            {header}
            {children}
            {footer}
        </div>
    );
}
