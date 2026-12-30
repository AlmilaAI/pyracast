import type { Language } from "@/i18n/language";
import type { EicRefusal } from "@/lib/eic";
import type { components } from "@/lib/schema";

export type RequesterRole = components["schemas"]["RequesterRoleEnum"];

type RoleOption = Readonly<{
    value: RequesterRole;
    label: string;
}>;

export type ProofRequestCopy = Readonly<{
    backHome: string;
    eyebrow: string;
    title: string;
    intro: string;
    timing: string;
    languageNote: string | null;
    plantNameLabel: string;
    plantNameHint: string;
    identifierLegend: string;
    modeProvince: string;
    modeEic: string;
    provinceLabel: string;
    eicLabel: string;
    eicHint: string;
    emailLabel: string;
    roleLabel: string;
    rolePlaceholder: string;
    roles: readonly RoleOption[];
    noticeBeforeLink: string;
    noticeLinkLabel: string;
    noticeAfterLink: string;
    noticeNewTabHint: string;
    noticeVersionPrefix: string;
    submitLabel: string;
    submittingLabel: string;
    receivedTitle: string;
    errorSummaryTitle: string;
    validation: Readonly<{
        plantName: string;
        province: string;
        eicRequired: string;
        eic: Readonly<Record<EicRefusal, string>>;
        email: string;
        role: string;
        kvkk: string;
    }>;
    errors: Readonly<{
        staleNotice: string;
        noticeRefreshFailed: string;
        forbidden: string;
        throttledWithWait: (wait: string) => string;
        throttledGeneric: string;
        serverError: string;
        malformedReply: string;
        timeout: string;
        offline: string;
        checkFields: string;
    }>;
    refreshNoticeLabel: string;
    refreshingNoticeLabel: string;
    noticeRefreshedMessage: string;
}>;

export function formatRetryWait(language: Language, seconds: number): string {
    const safe = Math.max(1, Math.ceil(seconds));
    if (safe < 60) {
        return language === "tr" ? `${safe} saniye` : `${safe} seconds`;
    }
    if (safe < 3600) {
        const minutes = Math.ceil(safe / 60);
        return language === "tr"
            ? `${minutes} dakika`
            : `${minutes} ${minutes === 1 ? "minute" : "minutes"}`;
    }
    const hours = Math.ceil(safe / 3600);
    return language === "tr"
        ? `${hours} saat`
        : `${hours} ${hours === 1 ? "hour" : "hours"}`;
}

export const proofRequestCopy: Readonly<Record<Language, ProofRequestCopy>> = {
    tr: {
        backHome: "Ana sayfaya dön",
        eyebrow: "Özel karşılaştırma",
        title: "Santraliniz için özel karşılaştırma isteyin",
        intro: "Aynı gündüz saatlerindeki gün öncesi tahminimiz ile EPİAŞ'ta yayımlanan ilk KGÜP'ünüzü tek sayfada karşılaştırırız.",
        timing: "Ocak 2027 dönemi için ilk değerlendirme, uzlaştırma verileri kesinleştikten sonra en erken 16 Şubat 2027'de başlar. Paylaşım, santral yetkinizin doğrulanmasına ve yeterli kesinleşmiş veri bulunmasına bağlıdır.",
        languageNote: null,
        plantNameLabel: "Santral adı",
        plantNameHint: "Piyasa kodu girseniz de santral adını yazın.",
        identifierLegend: "Santral bilgisi",
        modeProvince: "İl",
        modeEic: "Piyasa kodu (EIC)",
        provinceLabel: "İl",
        eicLabel: "Piyasa kodu (EIC)",
        eicHint: "16 karakterli EIC kodu, örn. 40W...",
        emailLabel: "İş e-postası",
        roleLabel: "Santraldeki göreviniz",
        rolePlaceholder: "Görevinizi seçin",
        roles: [
            { value: "plant_owner", label: "Santral sahibi" },
            { value: "operations_engineer", label: "İşletme mühendisi" },
            { value: "trading_desk", label: "Ticaret masası" },
            { value: "aggregator", label: "Toplayıcı" },
            { value: "authorized_representative", label: "Yetkili temsilci" },
        ],
        noticeBeforeLink: "",
        noticeLinkLabel: "Aydınlatma metnini",
        noticeAfterLink: " okudum.",
        noticeNewTabHint: "(yeni sekmede açılır)",
        noticeVersionPrefix: "Aydınlatma metni sürümü",
        submitLabel: "Karşılaştırma iste",
        submittingLabel: "Gönderiliyor...",
        receivedTitle: "Talebiniz alındı",
        errorSummaryTitle: "Gönderimden önce şu alanları düzeltin",
        validation: {
            plantName: "Santral adını en az 2 karakter olarak yazın.",
            province: "Santralin bulunduğu ili en az 2 karakter olarak yazın.",
            eicRequired: "16 karakterli piyasa kodunu (EIC) yazın.",
            eic: {
                characters:
                    "Piyasa kodunda yalnızca rakam, büyük harf ve tire kullanın.",
                length: "Piyasa kodu tam 16 karakter olmalıdır.",
                shape: "Piyasa kodu biçimi geçersiz; örn. 40W ile başlayan kodu kontrol edin.",
                mistyped:
                    "Piyasa kodunun son kontrol karakteri uyuşmuyor; kodu tekrar kontrol edin.",
            },
            email: "Geçerli bir iş e-posta adresi yazın.",
            role: "Santraldeki görevinizi seçin.",
            kvkk: "Devam etmeden önce aydınlatma metnini okuduğunuzu işaretleyin.",
        },
        errors: {
            staleNotice:
                "Aydınlatma metni güncellenmiş. Yazdığınız bilgiler korunarak güncel metni yükleyebilir, inceleyip yeniden onaylayabilirsiniz.",
            noticeRefreshFailed:
                "Güncel aydınlatma metni sürümü şu an alınamadı. Yazdığınız bilgiler korundu; biraz sonra yeniden deneyin.",
            forbidden:
                "İstek kabul edilmedi. Yazdığınız bilgiler korundu; sayfayı yenileyip yeniden deneyebilirsiniz.",
            throttledWithWait: (wait) =>
                `Çok fazla istek gönderildi. Yaklaşık ${wait} sonra yeniden deneyin. Yazdığınız bilgiler korundu.`,
            throttledGeneric:
                "Çok fazla istek gönderildi. Kısa bir süre sonra yeniden deneyin. Yazdığınız bilgiler korundu.",
            serverError:
                "Sunucu talebinizi şu an işleyemedi. Yazdığınız bilgiler korundu; biraz sonra yeniden gönderebilirsiniz.",
            malformedReply:
                "Sunucudan beklenmeyen bir yanıt alındı; talebinizin ulaşıp ulaşmadığını doğrulayamadık. Yazdığınız bilgiler korundu, güvenle yeniden gönderebilirsiniz.",
            timeout:
                "İstek zaman aşımına uğradı; talebinizin ulaşıp ulaşmadığını doğrulayamadık. Yazdığınız bilgiler korundu, güvenle yeniden gönderebilirsiniz.",
            offline:
                "Sunucuya ulaşılamadı; bağlantınızı kontrol edip yeniden deneyin. Yazdığınız bilgiler korundu.",
            checkFields: "İşaretli alanları kontrol edip yeniden gönderin.",
        },
        refreshNoticeLabel: "Güncel aydınlatma metnini yükle",
        refreshingNoticeLabel: "Güncel sürüm yükleniyor...",
        noticeRefreshedMessage:
            "Güncel aydınlatma metni sürümü yüklendi. Yazdığınız bilgiler korundu; güncel metni inceleyip onay kutusunu yeniden işaretleyin.",
    },
    en: {
        backHome: "Back to home",
        eyebrow: "Private comparison",
        title: "Request a private plant comparison",
        intro: "Compare our day-ahead forecast with your first generation schedule (KGÜP) published on EPİAŞ on one sheet.",
        timing: "The earliest review for January 2027 starts on 16 February 2027 after settlement. Sharing depends on verifying your authority for the plant and having sufficient settled data.",
        languageNote: "The comparison report is prepared in Turkish.",
        plantNameLabel: "Plant name",
        plantNameHint:
            "Enter the plant name even when providing a market code.",
        identifierLegend: "Plant identifier",
        modeProvince: "Province",
        modeEic: "Market code (EIC)",
        provinceLabel: "Province",
        eicLabel: "Market code (EIC)",
        eicHint: "16-character EIC code, e.g. 40W...",
        emailLabel: "Work email",
        roleLabel: "Your role for this plant",
        rolePlaceholder: "Select a role",
        roles: [
            { value: "plant_owner", label: "Plant owner" },
            { value: "operations_engineer", label: "Operations engineer" },
            { value: "trading_desk", label: "Trading desk" },
            { value: "aggregator", label: "Aggregator" },
            {
                value: "authorized_representative",
                label: "Authorized representative",
            },
        ],
        noticeBeforeLink: "I have read the ",
        noticeLinkLabel: "privacy notice",
        noticeAfterLink: ".",
        noticeNewTabHint: "(opens in a new tab)",
        noticeVersionPrefix: "Privacy notice version",
        submitLabel: "Request comparison",
        submittingLabel: "Sending...",
        receivedTitle: "Request received",
        errorSummaryTitle: "Fix the highlighted fields before sending",
        validation: {
            plantName: "Enter a plant name of at least 2 characters.",
            province: "Enter the plant's province (at least 2 characters).",
            eicRequired: "Enter the 16-character market code (EIC).",
            eic: {
                characters:
                    "Use only letters, digits, and hyphens in the market code.",
                length: "A market code must be exactly 16 characters long.",
                shape: "This market code format is not valid; check the code starting with 40W.",
                mistyped:
                    "The market code check character does not match; check for a typo.",
            },
            email: "Enter a valid work email address.",
            role: "Select your role for this plant.",
            kvkk: "Confirm that you have read the privacy notice before continuing.",
        },
        errors: {
            staleNotice:
                "The privacy notice has been updated. Load the current version without losing your entries, then review and confirm it again.",
            noticeRefreshFailed:
                "Could not load the current privacy notice version right now. Your entries are still here; try again shortly.",
            forbidden:
                "The request was not accepted. Your entries are still here; refresh the page or try again.",
            throttledWithWait: (wait) =>
                `Too many requests were sent. Try again in about ${wait}. Your entries are still here.`,
            throttledGeneric:
                "Too many requests were sent. Wait a moment and try again. Your entries are still here.",
            serverError:
                "The server could not process your request right now. Your entries are still here; try again shortly.",
            malformedReply:
                "We received an unexpected reply and could not confirm whether your request arrived. Your entries are still here; you can safely submit again.",
            timeout:
                "The request timed out and we could not confirm whether it arrived. Your entries are still here; you can safely submit again.",
            offline:
                "Could not reach the server; check your connection and try again. Your entries are still here.",
            checkFields: "Check the highlighted fields and try again.",
        },
        refreshNoticeLabel: "Load current privacy notice",
        refreshingNoticeLabel: "Loading current version...",
        noticeRefreshedMessage:
            "Loaded the current privacy notice version. Your entries are still here; review the updated notice and check the confirmation box again.",
    },
};
