import en from "./home-copy.en.json";
import tr from "./home-copy.tr.json";

export type PublicLanguage = "en" | "tr";

type HomeCopy = {
    login: string;
    skip: string;
    privacy: string;
    terms: string;
    dataProcessing: string;
    contact: string;
    footer: string;
    title: string;
    intro: string;
    mailNote: string;
    answersTitle: string;
    answers: readonly { title: string; text: string }[];
    askTitle: string;
    askText: string;
    ask: string;
    askSubject: string;
    askBody: string;
    updated: string;
    contents: string;
    back: string;
};

export const homeCopy: Record<PublicLanguage, HomeCopy> = { en, tr };
