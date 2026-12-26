import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const srcRoot = path.resolve(
    path.dirname(fileURLToPath(import.meta.url)),
    "../src",
);

const resolveTs = (base) =>
    [`${base}.ts`, `${base}.tsx`, path.join(base, "index.ts")].find(existsSync);

registerHooks({
    resolve(specifier, context, nextResolve) {
        const target = specifier.startsWith("@/")
            ? resolveTs(path.join(srcRoot, specifier.slice(2)))
            : (specifier.startsWith("./") || specifier.startsWith("../")) &&
                context.parentURL?.startsWith("file://")
              ? resolveTs(
                    path.resolve(
                        path.dirname(fileURLToPath(context.parentURL)),
                        specifier,
                    ),
                )
              : undefined;
        return target
            ? { url: pathToFileURL(target).href, shortCircuit: true }
            : nextResolve(specifier, context);
    },
});
