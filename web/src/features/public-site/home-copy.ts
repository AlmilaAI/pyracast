import en from "./home-copy.en.json";
import tr from "./home-copy.tr.json";

export type PublicLanguage = "en" | "tr";

type HomeCopy = typeof tr;

export const homeCopy: Record<PublicLanguage, HomeCopy> = { en, tr };
