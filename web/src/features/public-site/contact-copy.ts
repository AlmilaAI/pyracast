import type { PublicLanguage } from "./home-copy";

type ContactDraft = Readonly<{
    id: "talk" | "offer" | "portfolio";
    intent: string;
    description: string;
    action: string;
    subject: string;
    body: string;
}>;

type ContactPractice = Readonly<{
    label: string;
    detail: string;
}>;

export type ContactCopy = Readonly<{
    leadPrefix: string;
    leadSuffix: string;
    draftsTitle: string;
    directNotePrefix: string;
    directNoteSuffix: string;
    drafts: readonly ContactDraft[];
    practicesTitle: string;
    practices: readonly ContactPractice[];
}>;

export const contactCopy: Readonly<Record<PublicLanguage, ContactCopy>> = {
    tr: {
        leadPrefix: "Pyracast’i ",
        leadSuffix: " işletir.",
        draftsTitle: "Bize yazın",
        directNotePrefix: "E-posta uygulamanız açılmazsa doğrudan ",
        directNoteSuffix: " adresine yazabilirsiniz.",
        drafts: [
            {
                id: "talk",
                intent: "Görüşme",
                description: "Ürün, teknik sorular veya çalışma şekli.",
                action: "Görüşme taslağı aç",
                subject: "Pyracast — Görüşme",
                body: "Şirket:\nKonu:",
            },
            {
                id: "offer",
                intent: "Teklif",
                description:
                    "Tek santral için ücretli kullanım ve yazılı teklif.",
                action: "Teklif taslağı aç",
                subject: "Pyracast — Teklif",
                body: "Şirket:\nSantral adı veya ili:\nLisans durumu:",
            },
            {
                id: "portfolio",
                intent: "Portföy",
                description:
                    "Toplayıcılar ve birden fazla santral yöneten portföyler.",
                action: "Portföy taslağı aç",
                subject: "Pyracast — Portföy",
                body: "Şirket veya toplayıcı:\nSantral sayısı:\nİller:",
            },
        ],
        practicesTitle: "Uygulamalarımız",
        practices: [
            {
                label: "Destek erişimi",
                detail: "Uygulama içindeki çalışma alanı destek ziyaretleri süre sınırlıdır; ziyaret, okumalar ve değişiklikler kaydedilir.",
            },
            {
                label: "İki adımlı giriş",
                detail: "Hesabınızda doğrulama uygulaması, geçiş anahtarı ve kurtarma kodlarıyla iki adımlı giriş isteğe bağlı olarak açılabilir; doğrudan geçiş anahtarıyla giriş de desteklenir.",
            },
            {
                label: "Ayrı çalışma alanları",
                detail: "Her şirket kendi çalışma alanında çalışır; üyelik, roller ve santral kayıtları çalışma alanı sınırında ayrılır.",
            },
            {
                label: "Barındırma",
                detail: "Uygulama ve ana veritabanı Belçika’daki Google Cloud sunucusunda barındırılır.",
            },
        ],
    },
    en: {
        leadPrefix: "Pyracast is operated by ",
        leadSuffix: ".",
        draftsTitle: "Write to us",
        directNotePrefix: "If your mail app does not open, write directly to ",
        directNoteSuffix: ".",
        drafts: [
            {
                id: "talk",
                intent: "Talk",
                description: "Product, technical questions, or how we work.",
                action: "Open talk draft",
                subject: "Pyracast — Talk",
                body: "Company:\nTopic:",
            },
            {
                id: "offer",
                intent: "Offer",
                description:
                    "Paid service and a written offer for a single plant.",
                action: "Open offer draft",
                subject: "Pyracast — Offer",
                body: "Company:\nPlant or province:\nLicensing status:",
            },
            {
                id: "portfolio",
                intent: "Portfolio",
                description:
                    "Aggregators and portfolios managing multiple plants.",
                action: "Open portfolio draft",
                subject: "Pyracast — Portfolio",
                body: "Company or aggregator:\nNumber of plants:\nProvinces or regions:",
            },
        ],
        practicesTitle: "Operating practices",
        practices: [
            {
                label: "Support access",
                detail: "In-app workspace support visits are time-limited; visits, reads, and changes are recorded.",
            },
            {
                label: "Two-step sign-in",
                detail: "Optional two-step sign-in with an authenticator app, passkey, and recovery codes is available, alongside direct passkey sign-in.",
            },
            {
                label: "Separate workspaces",
                detail: "Each company works in its own workspace; memberships, roles, and plant records are scoped to that workspace.",
            },
            {
                label: "Hosting",
                detail: "The application and primary database are hosted on Google Cloud in Belgium.",
            },
        ],
    },
};
