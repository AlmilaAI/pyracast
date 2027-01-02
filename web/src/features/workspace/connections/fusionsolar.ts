// Remove each mark only after seeing that control in a Turkish portal.
const unverified: readonly string[] = [
    "current",
    "older",
    "username",
    "code",
    "associated",
    "portalDeadline",
    "basic",
    "portalPlants",
    "portalOk",
    "owner",
    "permission",
];
export const guidePublished = unverified.length === 0;
const guide = {
    tr: {
        menu: "Hangi menüyü görüyorsunuz?",
        current: "Sistem → Şirket Yönetimi → Northbound Yönetimi → Ekle",
        older: "Sistem → Sistem → Kurumsal Yönetim → Northbound Yönetimi → Ekle",
        portal: "Bilgisayarda FusionSolar’ı açın. Menünüzü seçip işaretli yolu izleyin.",
        paste: "Kullanıcı adı ve sistem kodunu yapıştırın",
        password: "Aşağıdaki kodu kullanın, kendi parolanızı yazmayın.",
        username: "Kullanıcı adı",
        code: "Sistem kodu",
        scope: "Yalnızca okuma izni verin",
        scopeHelp:
            "İlişkili kullanıcı olarak yönetici hesabınızı seçin. Bitiş tarihini olabildiğince ileri alın. İzinlerden yalnızca Basic’i (temel okuma), cihaz türlerinin hepsini seçin.",
        finish: "Santralleri seçip kaydedin",
        finishHelp: (firm?: string) =>
            firm
                ? `Yalnızca ${firm} için gereken santralleri seçin. » ile sağa taşıyıp Tamam’a basın.`
                : "Santralleri » ile sağa taşıyıp Tamam’a basın.",
        associated: "Associated user",
        portalDeadline: "Deadline",
        basic: "Basic APIs",
        portalPlants: "Plant list",
        portalOk: "OK",
        owner: "Santral sahibinden FusionSolar’da Santral Ayarları → API Erişimi iznini açmasını isteyin.",
        permission:
            "FusionSolar’da bu kullanıcıya Basic (temel okuma) izni verin.",
    },
    en: {
        menu: "Which menu do you see?",
        current: "System → Company Management → Northbound Management → Add",
        older: "System → System → Enterprise Management → Northbound Management → Add",
        portal: "Open FusionSolar on a computer. Choose the menu you see and follow the highlighted path.",
        paste: "Paste the username and system code",
        password:
            "Use this separate code for the new user. Keep your personal password private.",
        username: "Username",
        code: "System code",
        scope: "Allow read access only",
        scopeHelp:
            "Select your administrator account as Associated user. Choose the latest available deadline. Enable only Basic APIs and all device types.",
        finish: "Choose and save the plants",
        finishHelp: (firm?: string) =>
            firm
                ? `Select only the plants for ${firm}. Move them right with » and press OK.`
                : "Move the selected plants right with » and press OK.",
        associated: "Associated user",
        portalDeadline: "Deadline",
        basic: "Basic APIs",
        portalPlants: "Plant list",
        portalOk: "OK",
        owner: "Ask the plant owner to enable Plant Settings → Access to API in FusionSolar.",
        permission:
            "Grant Basic APIs read permission to this user in FusionSolar.",
    },
};
export function fusionSolar(locale: string) {
    return locale === "tr" ? guide.tr : guide.en;
}
