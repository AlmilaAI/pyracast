# Instructions

- Following Playwright test failed.
- Explain why, be concise, respect Playwright best practices.
- Provide a snippet of code with the fix, if possible.

# Test info

- Name: web/tests/vocabulary.spec.ts >> both languages carry the same message files and keys
- Location: web/tests/vocabulary.spec.ts:58:1

# Error details

```
Error: ENOENT: no such file or directory, scandir '/mnt/ssd/pyracast-local/clones/RP23c/messages/en'
```

# Test source

```ts
  1   | import { readFile, readdir } from "node:fs/promises";
  2   | import path from "node:path";
  3   | import { expect, test } from "@playwright/test";
  4   | import ts from "typescript";
  5   | import { vocabulary } from "../src/lib/vocabulary";
  6   | import enCore from "../messages/en/core.json";
  7   | import trCore from "../messages/tr/core.json";
  8   | 
  9   | const web = path.resolve();
  10  | type Schemas = Record<string, { enum?: unknown[] }>;
  11  | 
  12  | async function schemas(): Promise<Schemas> {
  13  |     const document = JSON.parse(
  14  |         await readFile(path.join(web, "openapi.json"), "utf8"),
  15  |     );
  16  |     return document.components.schemas;
  17  | }
  18  | 
  19  | async function sources(directory: string): Promise<string[]> {
  20  |     const entries = await readdir(directory, {
  21  |         recursive: true,
  22  |         withFileTypes: true,
  23  |     });
  24  |     return entries
  25  |         .filter((entry) => entry.isFile() && /\.tsx?$/.test(entry.name))
  26  |         .map((entry) => path.join(entry.parentPath, entry.name));
  27  | }
  28  | 
  29  | test("every label group names a generated enumeration and labels each of its values in both languages", async () => {
  30  |     const generated = await schemas();
  31  |     const catalogs = { en: enCore.Enums, tr: trCore.Enums } as Record<
  32  |         string,
  33  |         Record<string, Record<string, string>>
  34  |     >;
  35  |     for (const [group, schema] of Object.entries(vocabulary)) {
  36  |         const values = generated[schema]?.enum;
  37  |         expect(values, `${schema} is a generated enumeration`).toBeDefined();
  38  |         for (const [language, catalog] of Object.entries(catalogs))
  39  |             expect(
  40  |                 Object.keys(catalog[group] ?? {}).sort(),
  41  |                 `${language} Enums.${group}`,
  42  |             ).toEqual(values!.map(String).sort());
  43  |     }
  44  |     for (const catalog of Object.values(catalogs))
  45  |         expect(Object.keys(catalog).sort()).toEqual(
  46  |             Object.keys(vocabulary).sort(),
  47  |         );
  48  | });
  49  | 
  50  | function keys(node: unknown, prefix = ""): string[] {
  51  |     return node && typeof node === "object"
  52  |         ? Object.entries(node).flatMap(([key, value]) =>
  53  |               keys(value, `${prefix}${key}.`),
  54  |           )
  55  |         : [prefix.slice(0, -1)];
  56  | }
  57  | 
  58  | test("both languages carry the same message files and keys", async () => {
  59  |     const [english, turkish] = await Promise.all(
  60  |         ["en", "tr"].map(async (language) =>
> 61  |             (await readdir(path.join(web, "messages", language))).sort(),
      |              ^ Error: ENOENT: no such file or directory, scandir '/mnt/ssd/pyracast-local/clones/RP23c/messages/en'
  62  |         ),
  63  |     );
  64  |     expect(turkish).toEqual(english);
  65  |     expect(english).toContain("shell.json");
  66  |     for (const name of english!) {
  67  |         const [en, tr] = await Promise.all(
  68  |             ["en", "tr"].map(async (language) =>
  69  |                 JSON.parse(
  70  |                     await readFile(
  71  |                         path.join(web, "messages", language, name),
  72  |                         "utf8",
  73  |                     ),
  74  |                 ),
  75  |             ),
  76  |         );
  77  |         expect(keys(tr).sort(), name).toEqual(keys(en).sort());
  78  |     }
  79  | });
  80  | 
  81  | async function screenFiles() {
  82  |     return [
  83  |         ...(await sources(path.join(web, "src/features"))),
  84  |         ...(await sources(path.join(web, "src/ui"))),
  85  |     ].filter((file) => !file.endsWith(path.join("ui", "vocabulary.tsx")));
  86  | }
  87  | 
  88  | test("screens label statuses and kinds only through the shared vocabulary", async () => {
  89  |     const adHoc: string[] = [];
  90  |     for (const file of await screenFiles()) {
  91  |         const source = await readFile(file, "utf8");
  92  |         for (const pattern of [
  93  |             /Record<\s*(?:string|[\w.]+\[\s*["']\w+["']\s*\])\s*,\s*string\s*>\s*=\s*\{/gu,
  94  |             /\bt\.has\(|\.has\(`/g,
  95  |             /statuses\./g,
  96  |         ])
  97  |             for (const match of source.matchAll(pattern))
  98  |                 adHoc.push(
  99  |                     `${path.relative(web, file)}:${source.slice(0, match.index).split("\n").length}`,
  100 |                 );
  101 |     }
  102 |     expect(adHoc).toEqual([]);
  103 | });
  104 | 
  105 | test("screens never show a generated enumeration value or map it to labels themselves", async () => {
  106 |     const generated = await schemas();
  107 |     const groups = Object.values(vocabulary).map(
  108 |         (schema) => new Set(generated[schema]!.enum!.map(String)),
  109 |     );
  110 |     const inOneGroup = (values: string[]) =>
  111 |         values.length > 1 &&
  112 |         groups.some((group) => values.every((value) => group.has(value)));
  113 |     const files = await screenFiles();
  114 |     const program = ts.createProgram(
  115 |         files.filter((file) => file.endsWith(".tsx")),
  116 |         {
  117 |             strict: true,
  118 |             jsx: ts.JsxEmit.ReactJSX,
  119 |             module: ts.ModuleKind.ESNext,
  120 |             moduleResolution: ts.ModuleResolutionKind.Bundler,
  121 |             resolveJsonModule: true,
  122 |             skipLibCheck: true,
  123 |             noEmit: true,
  124 |             paths: { "@/*": ["./src/*"] },
  125 |             baseUrl: web,
  126 |         },
  127 |     );
  128 |     const checker = program.getTypeChecker();
  129 |     const enumValues = (node: ts.Node) => {
  130 |         const type = checker.getTypeAtLocation(node);
  131 |         const members = (type.isUnion() ? type.types : [type]).filter(
  132 |             (member) =>
  133 |                 !(member.flags & (ts.TypeFlags.Null | ts.TypeFlags.Undefined)),
  134 |         );
  135 |         return members.every((member) => member.isStringLiteral())
  136 |             ? members.map((member) => member.value)
  137 |             : [];
  138 |     };
  139 |     const labelCall = (node: ts.Node | undefined) =>
  140 |         !!node &&
  141 |         ts.isCallExpression(node) &&
  142 |         !!node.arguments[0] &&
  143 |         ts.isStringLiteralLike(node.arguments[0]);
  144 |     const found: string[] = [];
  145 |     for (const file of program.getSourceFiles()) {
  146 |         if (!files.includes(path.normalize(file.fileName))) continue;
  147 |         const report = (node: ts.Node, kind: string) =>
  148 |             found.push(
  149 |                 `${path.relative(web, file.fileName)}:${file.getLineAndCharacterOfPosition(node.getStart()).line + 1} ${kind}`,
  150 |             );
  151 |         const visit = (node: ts.Node): void => {
  152 |             if (
  153 |                 ts.isJsxExpression(node) &&
  154 |                 node.expression &&
  155 |                 !ts.isJsxAttribute(node.parent) &&
  156 |                 inOneGroup(enumValues(node.expression))
  157 |             )
  158 |                 report(node, "raw value");
  159 |             if (ts.isObjectLiteralExpression(node)) {
  160 |                 const names = node.properties.flatMap((property) =>
  161 |                     ts.isPropertyAssignment(property) &&
```