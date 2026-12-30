import en from "./contact-copy.en.json";
import tr from "./contact-copy.tr.json";
import type { PublicLanguage } from "./home-copy";

type ContactCopy = typeof tr;

export const contactCopy: Readonly<Record<PublicLanguage, ContactCopy>> = {
    en,
    tr,
};
