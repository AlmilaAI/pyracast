import type { Language } from "@/i18n/language";
import credit from "@/lib/forecast-credits.json";
import { publicPagePath } from "@/lib/public-paths";
import { proofViewerProperties } from "@/styles/tokens";

type ViewerCopy = Readonly<{
    pageTitle: string;
    loadingTitle: string;
    loadingBody: string;
    printLabel: string;
    retryLabel: string;
    expiryPrefix: string;
    istanbulSuffix: string;
    englishReportNote: string | null;
    unavailableTitle: string;
    unavailableBody: string;
    throttledTitle: string;
    throttledWithWait: string;
    throttledGeneric: string;
    temporaryTitle: string;
    temporaryBody: string;
    timeoutBody: string;
    offlineBody: string;
    malformedBody: string;
    noscriptBody: string;
    secUnit: string;
    minUnitSingular: string;
    minUnitPlural: string;
    hourUnitSingular: string;
    hourUnitPlural: string;
}>;

const VIEWER_COPY: Readonly<Record<Language, ViewerCopy>> = {
    tr: {
        pageTitle: "Özel santral karşılaştırması | Pyracast",
        loadingTitle: "Karşılaştırma yükleniyor",
        loadingBody: "Özel karşılaştırma belgesi hazırlanıyor.",
        printLabel: "Yazdır / PDF kaydet",
        retryLabel: "Tekrar dene",
        expiryPrefix: "Bağlantı geçerlilik sonu:",
        istanbulSuffix: "(İstanbul saati)",
        englishReportNote: null,
        unavailableTitle: "Bu karşılaştırma bağlantısı kullanılamıyor",
        unavailableBody:
            "Bağlantı eksik, hatalı, iptal edilmiş veya süresi dolmuş olabilir. Sayfayı yenilediyseniz size iletilen özgün bağlantıyı yeniden açın.",
        throttledTitle: "Kısa süre bekleyin",
        throttledWithWait:
            "Çok fazla deneme yapıldı. Yaklaşık {wait} sonra yeniden deneyebilirsiniz.",
        throttledGeneric:
            "Çok fazla deneme yapıldı. Kısa bir süre sonra yeniden deneyebilirsiniz.",
        temporaryTitle: "Karşılaştırma şu an açılamadı",
        temporaryBody:
            "Geçici bir sunucu sorunu oluştu. Kısa bir süre sonra yeniden deneyebilirsiniz.",
        timeoutBody:
            "İstek zaman aşımına uğradı. Bağlantınızı kontrol edip yeniden deneyebilirsiniz.",
        offlineBody:
            "Sunucuya ulaşılamadı. İnternet bağlantınızı kontrol edip yeniden deneyebilirsiniz.",
        malformedBody:
            "Sunucudan beklenmeyen bir yanıt alındı. Özgün bağlantıyı daha sonra yeniden açmayı deneyin.",
        noscriptBody:
            "Bu özel karşılaştırma bağlantısını güvenli biçimde açmak için JavaScript gereklidir.",
        secUnit: "saniye",
        minUnitSingular: "dakika",
        minUnitPlural: "dakika",
        hourUnitSingular: "saat",
        hourUnitPlural: "saat",
    },
    en: {
        pageTitle: "Private plant comparison | Pyracast",
        loadingTitle: "Loading comparison",
        loadingBody: "Preparing your private comparison sheet.",
        printLabel: "Print / Save PDF",
        retryLabel: "Try again",
        expiryPrefix: "Link valid until:",
        istanbulSuffix: "(Istanbul time)",
        englishReportNote: "The comparison report below is in Turkish.",
        unavailableTitle: "This comparison link is unavailable",
        unavailableBody:
            "The link may be missing, invalid, revoked, or expired. If you reloaded this page, reopen the original link that was sent to you.",
        throttledTitle: "Please wait a moment",
        throttledWithWait:
            "Too many requests were made. You can try again in about {wait}.",
        throttledGeneric:
            "Too many requests were made. Wait a moment and try again.",
        temporaryTitle: "Could not open the comparison right now",
        temporaryBody:
            "A temporary server issue occurred. You can try again shortly.",
        timeoutBody:
            "The request timed out. Check your connection and try again.",
        offlineBody:
            "Could not reach the server. Check your internet connection and try again.",
        malformedBody:
            "We received an unexpected reply from the server. Try reopening the original link later.",
        noscriptBody:
            "JavaScript is required to open this private comparison link safely.",
        secUnit: "seconds",
        minUnitSingular: "minute",
        minUnitPlural: "minutes",
        hourUnitSingular: "hour",
        hourUnitPlural: "hours",
    },
};

function escapeHtml(text: string): string {
    return text
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#39;");
}

function safeNonceValue(raw: string): string {
    return raw.replace(/[^A-Za-z0-9+/=_-]/g, "");
}

function safeJsonForScript(value: unknown): string {
    return JSON.stringify(value)
        .replaceAll("<", "\\u003c")
        .replaceAll(">", "\\u003e")
        .replaceAll("&", "\\u0026")
        .replaceAll("\u2028", "\\u2028")
        .replaceAll("\u2029", "\\u2029");
}

function buildViewerCss(): string {
    const vars = Object.entries(proofViewerProperties)
        .map(([key, value]) => `${key}:${value}`)
        .join(";");
    return [
        `:root{${vars}}`,
        `[hidden]{display:none !important}`,
        `*,*::before,*::after{box-sizing:border-box}`,
        `body{margin:0;background:var(--pv-bg);color:var(--pv-ink);font:1rem/1.55 system-ui,-apple-system,Segoe UI,sans-serif}`,
        `.pv-chrome{max-width:54rem;margin:1rem auto 0;padding:0.75rem 1rem;background:var(--pv-surface);border:1px solid var(--pv-line);border-radius:10px;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:0.75rem 1rem}`,
        `.pv-chrome-info{display:grid;gap:0.2rem;min-width:0}`,
        `.pv-brand{margin:0;font-weight:750;letter-spacing:0.03em;color:var(--pv-accent);font-size:0.95rem}`,
        `.pv-meta{margin:0;font-size:0.88rem;color:var(--pv-muted);overflow-wrap:anywhere}`,
        `.pv-btn{display:inline-flex;align-items:center;justify-content:center;min-height:44px;padding:0.55rem 1.05rem;border:0;border-radius:8px;background:var(--pv-accent);color:var(--pv-white);font:inherit;font-size:0.94rem;font-weight:600;cursor:pointer}`,
        `.pv-btn:hover{background:var(--pv-accent-hover)}`,
        `.pv-btn:focus-visible{outline:3px solid var(--pv-focus);outline-offset:2px}`,
        `.pv-status{max-width:42rem;margin:2rem auto;padding:1.5rem;background:var(--pv-surface);border:1px solid var(--pv-line);border-top:4px solid var(--pv-accent);border-radius:10px}`,
        `.pv-status:focus{outline:3px solid var(--pv-focus);outline-offset:2px}`,
        `.pv-status h1{margin:0 0 0.6rem;font-size:1.35rem;line-height:1.25;color:var(--pv-ink)}`,
        `.pv-status p{margin:0;color:var(--pv-muted)}`,
        `.pv-status-actions{margin-top:1rem}`,
        `.pv-report{margin:0}`,
        `@media (max-width:44rem){.pv-chrome{margin:0;border-radius:0;border-left:0;border-right:0;border-top:0}.pv-status{margin:1rem;padding:1.2rem}}`,
        `@media print{[data-proof-chrome]{display:none !important}body{background:var(--pv-white)}}`,
    ].join("");
}

function buildViewerScript(language: Language, copy: ViewerCopy): string {
    const config = safeJsonForScript({
        language,
        copy,
        credits: {
            ...credit.links,
            "Veri kaynakları":
                "https://pyracast.app" + publicPagePath("tr", "data-sources"),
        },
    });
    return `(()=>{
"use strict";
const scriptEl=document.currentScript;
const pageNonce=scriptEl&&typeof scriptEl.nonce==="string"?scriptEl.nonce:"";
const cfg=${config};
const TOKEN_RE=/^pyr_proof_[A-Za-z0-9_-]{43}$/;
const QUERY_CRED_KEYS=new Set(["token","key","proof_token"]);
const creditLinks=new Map(Object.entries(cfg.credits));
const ALLOWED_TAGS=new Set(["main","header","section","footer","div","h1","h2","h3","p","strong","span","dl","dt","dd","ul","li","table","thead","tbody","tr","th","td","time"]);
const ALLOWED_ATTRS=new Set(["class","lang","scope","datetime"]);
const DRAWING_TAGS=new Set(["svg","g","rect","path"]);
const DRAWING_ATTRS=new Set(["viewbox","width","height","transform","d","aria-hidden","focusable"]);
const VIEW_TIMEOUT_MS=15000;

const statusEl=document.getElementById("pv-status");
const statusTitleEl=document.getElementById("pv-status-title");
const statusBodyEl=document.getElementById("pv-status-body");
const statusActionsEl=document.getElementById("pv-status-actions");
const retryBtn=document.getElementById("pv-retry");
const reportEl=document.getElementById("pv-report");
const expiryEl=document.getElementById("pv-expiry");
const langNoteEl=document.getElementById("pv-lang-note");
const printBtn=document.getElementById("pv-print");

let retryToken=null;
let seq=0;
let activeController=null;
let loading=false;

function formatWait(seconds){
const s=Math.max(1,Math.ceil(seconds));
if(s<60)return s+" "+cfg.copy.secUnit;
if(s<3600){const m=Math.ceil(s/60);return m+" "+(m===1?cfg.copy.minUnitSingular:cfg.copy.minUnitPlural);}
const h=Math.ceil(s/3600);
return h+" "+(h===1?cfg.copy.hourUnitSingular:cfg.copy.hourUnitPlural);
}

function parseRetryAfter(response,body){
if(body&&typeof body.retry_after==="number"&&Number.isFinite(body.retry_after)&&body.retry_after>0)return body.retry_after;
const raw=response.headers.get("retry-after");
if(!raw)return null;
const t=raw.trim();
if(/^\\d+$/.test(t)){const n=Number.parseInt(t,10);return n>0?n:null;}
const ts=Date.parse(t);
if(!Number.isNaN(ts)){const d=Math.ceil((ts-Date.now())/1000);return d>0?d:null;}
return null;
}

function formatExpiry(iso){
const d=new Date(iso);
if(Number.isNaN(d.getTime()))return null;
const locale=cfg.language==="tr"?"tr-TR":"en-GB";
const formatted=new Intl.DateTimeFormat(locale,{timeZone:"Europe/Istanbul",day:"numeric",month:"long",year:"numeric",hour:"2-digit",minute:"2-digit",hour12:false}).format(d);
return cfg.copy.expiryPrefix+" "+formatted+" "+cfg.copy.istanbulSuffix;
}

function removeSheetStyle(){
const existing=document.head.querySelectorAll("style[data-proof-sheet-style]");
for(const el of existing)el.remove();
}

function clearReport(){
seq+=1;
if(activeController){activeController.abort();activeController=null;}
loading=false;
retryToken=null;
removeSheetStyle();
if(reportEl){reportEl.replaceChildren();reportEl.hidden=true;}
if(expiryEl){expiryEl.textContent="";expiryEl.hidden=true;}
if(langNoteEl){langNoteEl.hidden=true;}
if(printBtn){printBtn.hidden=true;}
}

function showStatus(title,body,allowRetry){
if(statusTitleEl)statusTitleEl.textContent=title;
if(statusBodyEl)statusBodyEl.textContent=body;
if(statusActionsEl)statusActionsEl.hidden=!allowRetry;
if(statusEl)statusEl.hidden=false;
}

function showUnavailable(){
showStatus(cfg.copy.unavailableTitle,cfg.copy.unavailableBody,false);
}

function takeTokenFromLocation(){
const searchParams=new URLSearchParams(window.location.search);
let hasQueryCred=false;
for(const key of searchParams.keys()){
if(QUERY_CRED_KEYS.has(key.toLowerCase())){hasQueryCred=true;break;}
}
if(hasQueryCred){
window.history.replaceState(null,"",window.location.pathname);
return null;
}
const rawHash=window.location.hash||"";
if(rawHash){
window.history.replaceState(null,"",window.location.pathname+window.location.search);
}
if(!rawHash.startsWith("#")||rawHash.length<2)return null;
const frag=new URLSearchParams(rawHash.slice(1));
const tokens=frag.getAll("token");
const keys=Array.from(frag.keys());
if(tokens.length!==1||keys.length!==1)return null;
const candidate=tokens[0];
return TOKEN_RE.test(candidate)?candidate:null;
}

function validateElementTree(root){
if(!root||root.tagName.toLowerCase()!=="main")return false;
if(root.getAttribute("lang")!=="tr"||!root.classList.contains("proof-sheet"))return false;
const nodes=[root,...Array.from(root.querySelectorAll("*"))];
for(const el of nodes){
const tag=el.tagName.toLowerCase();
if(tag==="a"){
if(!el.closest(".credits")||el.attributes.length!==1||el.childElementCount!==0)return false;
if(creditLinks.get(el.textContent)!==el.getAttribute("href"))return false;
continue;
}
const drawing=DRAWING_TAGS.has(tag);
if(!drawing&&!ALLOWED_TAGS.has(tag))return false;
for(const attr of Array.from(el.attributes)){
const name=attr.name.toLowerCase();
const val=attr.value;
if(drawing&&name==="xmlns"&&val==="http://www.w3.org/2000/svg")continue;
if(drawing&&name==="fill"&&/^#[0-9A-F]{6}$/i.test(val))continue;
if(drawing&&DRAWING_ATTRS.has(name)&&/^[a-zA-Z0-9 .,#()-]+$/.test(val))continue;
if(!ALLOWED_ATTRS.has(name))return false;
if(name==="class"&&!/^[a-zA-Z0-9 _-]+$/.test(val))return false;
if(name==="lang"&&val!=="tr")return false;
if(name==="scope"&&val!=="col"&&val!=="row")return false;
if(name==="datetime"&&!/^[0-9T:+.Z-]+$/.test(val))return false;
}
}
return true;
}

function mountServerSheet(htmlText){
const doc=new DOMParser().parseFromString(htmlText,"text/html");
const styles=doc.querySelectorAll("style");
const mains=doc.querySelectorAll("main");
if(styles.length!==1||mains.length!==1)return false;
const cssText=styles[0].textContent||"";
if(!cssText.trim()||/["'\\\\]|url\\s*\\(/i.test(cssText))return false;
const mainNode=mains[0];
if(!validateElementTree(mainNode))return false;
removeSheetStyle();
const styleEl=document.createElement("style");
if(pageNonce)styleEl.nonce=pageNonce;
styleEl.setAttribute("data-proof-sheet-style","1");
styleEl.textContent=cssText;
document.head.appendChild(styleEl);
const imported=document.importNode(mainNode,true);
if(!reportEl)return false;
reportEl.replaceChildren(imported);
reportEl.hidden=false;
return true;
}

function isPlainObject(v){
return typeof v==="object"&&v!==null&&!Array.isArray(v);
}

async function fetchProof(token){
if(loading)return;
const mySeq=++seq;
loading=true;
retryToken=null;
showStatus(cfg.copy.loadingTitle,cfg.copy.loadingBody,false);
if(typeof navigator!=="undefined"&&navigator.onLine===false){
loading=false;
retryToken=token;
showStatus(cfg.copy.temporaryTitle,cfg.copy.offlineBody,true);
return;
}
const controller=new AbortController();
activeController=controller;
const timer=window.setTimeout(()=>controller.abort(),VIEW_TIMEOUT_MS);
try{
const response=await fetch("/api/proofs/view/",{
method:"POST",
credentials:"omit",
cache:"no-store",
referrerPolicy:"no-referrer",
redirect:"error",
signal:controller.signal,
headers:{"Content-Type":"application/json","Accept":"application/json","Accept-Language":cfg.language},
body:JSON.stringify({token})
});
if(mySeq!==seq)return;
let raw=null;
try{raw=await response.json();}catch(parseErr){if(controller.signal.aborted||!(parseErr instanceof SyntaxError))throw parseErr;raw=null;}
if(mySeq!==seq)return;
const body=isPlainObject(raw)?raw:null;
if(response.status===200){
if(!body||typeof body.expires_at!=="string"||typeof body.html!=="string"||!isPlainObject(body.proof)||body.proof.kind!=="evidence"||body.proof.status!=="ready"){
showStatus(cfg.copy.temporaryTitle,cfg.copy.malformedBody,false);
return;
}
const expiryLine=formatExpiry(body.expires_at);
if(!expiryLine||!mountServerSheet(body.html)){
clearReport();
showStatus(cfg.copy.temporaryTitle,cfg.copy.malformedBody,false);
return;
}
if(statusEl)statusEl.hidden=true;
if(expiryEl){expiryEl.textContent=expiryLine;expiryEl.hidden=false;}
if(langNoteEl&&cfg.copy.englishReportNote){langNoteEl.hidden=false;}
if(printBtn){printBtn.hidden=false;}
return;
}
if(response.status===429){
retryToken=token;
const wait=parseRetryAfter(response,body);
const msg=wait!==null?cfg.copy.throttledWithWait.replace("{wait}",formatWait(wait)):cfg.copy.throttledGeneric;
showStatus(cfg.copy.throttledTitle,msg,true);
return;
}
if(response.status>=500){
retryToken=token;
showStatus(cfg.copy.temporaryTitle,cfg.copy.temporaryBody,true);
return;
}
showUnavailable();
}catch(err){
if(mySeq!==seq)return;
retryToken=token;
const timedOut=err&&typeof err==="object"&&err.name==="AbortError";
showStatus(cfg.copy.temporaryTitle,timedOut?cfg.copy.timeoutBody:cfg.copy.offlineBody,true);
}finally{
window.clearTimeout(timer);
if(activeController===controller)activeController=null;
if(mySeq===seq)loading=false;
}
}

function openFromLocation(){
clearReport();
const token=takeTokenFromLocation();
if(!token){
showUnavailable();
return;
}
void fetchProof(token);
}

if(printBtn)printBtn.addEventListener("click",()=>{window.print();});
if(retryBtn)retryBtn.addEventListener("click",()=>{
if(!retryToken||loading)return;
const token=retryToken;
retryToken=null;
void fetchProof(token);
});
let skipNextHashchange=false;
window.addEventListener("popstate",()=>{
skipNextHashchange=Boolean(window.location.hash);
openFromLocation();
});
window.addEventListener("hashchange",()=>{
if(skipNextHashchange){skipNextHashchange=false;return;}
openFromLocation();
});
window.addEventListener("pagehide",()=>{clearReport();showUnavailable();});
window.addEventListener("pageshow",(event)=>{if(event.persisted){clearReport();showUnavailable();}});

openFromLocation();
})();`;
}

export function renderProofViewerDocument(
    language: Language,
    nonce: string,
): string {
    const copy = VIEWER_COPY[language];
    const safeNonce = safeNonceValue(nonce);
    const nonceAttr = safeNonce ? ` nonce="${safeNonce}"` : "";
    const css = buildViewerCss();
    const script = buildViewerScript(language, copy);
    const englishNote = copy.englishReportNote
        ? `<p id="pv-lang-note" class="pv-meta" hidden>${escapeHtml(copy.englishReportNote)}</p>`
        : "";

    return `<!doctype html>
<html lang="${language}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<meta name="robots" content="noindex,nofollow">
<title>${escapeHtml(copy.pageTitle)}</title>
<link rel="icon" href="/icon.svg" type="image/svg+xml">
<style${nonceAttr}>${css}</style>
</head>
<body>
<header class="pv-chrome" data-proof-chrome>
<div class="pv-chrome-info">
<p class="pv-brand">Pyracast</p>
<p id="pv-expiry" class="pv-meta" hidden></p>
${englishNote}
</div>
<button id="pv-print" type="button" class="pv-btn" hidden>${escapeHtml(copy.printLabel)}</button>
</header>
<noscript>
<section class="pv-status" data-proof-chrome>
<h1>${escapeHtml(copy.unavailableTitle)}</h1>
<p>${escapeHtml(copy.noscriptBody)}</p>
</section>
</noscript>
<section id="pv-status" class="pv-status" data-proof-chrome aria-live="polite" tabindex="-1">
<h1 id="pv-status-title">${escapeHtml(copy.loadingTitle)}</h1>
<p id="pv-status-body">${escapeHtml(copy.loadingBody)}</p>
<div id="pv-status-actions" class="pv-status-actions" hidden>
<button id="pv-retry" type="button" class="pv-btn">${escapeHtml(copy.retryLabel)}</button>
</div>
</section>
<div id="pv-report" class="pv-report" hidden></div>
<script${nonceAttr}>${script}</script>
</body>
</html>`;
}
