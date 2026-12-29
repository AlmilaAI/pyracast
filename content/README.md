# Writing and publishing guides

Guides are Markdoc files under `content/TR/tr/<slug>.md`, backed by [console rates](../docs/flows/publishing.md#market-rates), guide rules in `content/rules/TR/rules.json` and optional images in `content/media/`. Adding a guide needs no code changes.

## Where

- `web/content-tools/frontmatter.ts`, `web/content-tools/blocks-schema.ts`, `web/content-tools/rules-schema.ts` — frontmatter, tag and rule schemas.
- `web/content-tools/package.ts`, `web/content-tools/cli.ts` — compilation, media checks and CLI commands.
- `web/src/lib/content/blocks.ts`, `web/src/lib/content/paths.ts`, `web/src/features/public-site/guide-blocks.tsx` — block types, paths and runtime renderers.

## Commands

```bash
npm --prefix web run content:build          # compile content/bundle.json
npm --prefix web run check:content          # register, meta, Vale, lychee and Okunur checks
npm --prefix web run check:content -- --url http://127.0.0.1:3000
npm --prefix web run content:impact -- --source deviationDecision
npm --prefix web run check:content -- --help
```

Optional positional arguments: `[contentDir] [YYYY-MM-DD]` (defaults: `content/` and today in `Europe/Istanbul`).

## Frontmatter

| Field | Required | Notes |
| --- | --- | --- |
| `title`, `description` | Yes | Placeholders allowed; resolved in page, SEO, OG, JSON-LD, Atom feed and index. |
| `heading`, `headingAccent` | No | On-page heading and optional italic ending. |
| `market`, `language` | Yes | `"TR"` and `"tr"`. |
| `published`, `updated`, `checked` | Yes | Valid `YYYY-MM-DD` dates not after today (`updated >= published`). |
| `sources` | Yes | Non-empty list of keys in `content/rules/TR/rules.json`. |
| `cover` | No | `{ url, alt }`; `url` must exist under `/content-media/<file>` (from `content/media/`) or as a `/`-rooted file under `web/public/`. |
| `topic`, `questions` | No | `/tr/rehber/` index grouping: `topic: { id, title }`; each question needs `{ question, type }` plus optional `anchor` or `href` (not both). |
| `next` | No | `{ question, href }` closing link. |
| `examples`, `observations` | No | Local scalars, `{ value, unit }`, groups (`from`/`until` expose `.period`), `{ kind: "kupst", plant, plan, actual, ptf, smf }`, or `{ kind: "imbalance", sold, actual, ptf, smf, direction, group }`. |

## Body syntax, tags and rules

- **Structure**: Paragraphs before the first `##` are the lead answer. Only `##` headings are allowed, with `{% #section-id %}` (and `role="exercise"` on the lead exercise). `---` starts closing notes.
- **Markdown**: Paragraphs, lists, `**strong**`, `*emphasis*`, links (`/path`, `#id`, `https://`, `mailto:`), GFM tables and standalone images `![alt](file.svg "optional caption")`.
- **Media (`content/media/`)**: Flat lowercase `.svg`, `.png`, `.webp`, `.jpg`, `.jpeg`; dimensions are read automatically.
- **Tags**:
  - `{% image src="file.svg" alt="..." width=800 height=420 caption="..." /%}` (`width`/`height` optional if readable).
  - `{% note text="..." /%}` — callout.
  - `{% source rule="rule.id" /%}` or `{% source doc="sourceKey" article="madde 1" /%}` — inside a `##` section.
  - `{% calc kind="kupst" title="..." plant="licensed"|"storage"|"unlicensedTransmission"|"unlicensedDistribution" plan=10 actual=8 ptf=600 smf=400 folded=false /%}`
  - `{% calc kind="imbalance" title="..." sold=10 actual=8 ptf=2450 smf=3200 direction="deficit"|"surplus"|"balanced" group="none"|"member" folded=false /%}`
  - `{% kupst-instrument /%}`, `{% imbalance-instrument /%}`, `{% kgup-instrument /%}` — deploy the renderer before publishing a new block.
  - `{% chart name="kupst.hour"|"kupst.floor"|"plan.window"|"imbalance.hour" /%}` — computed drawings only; use `content/media/` for illustrations.
- **Placeholders**: `{rule:id}`, `{rule:id@YYYY-MM-DD}`, `{from:id}`, `{before:id}`, `{example:key}`, `{obs:key}`.
- **Rules & quarantine**:
  - Non-console rules added to `content/rules/TR/rules.json` (`TL/MWh`, `TL`, `ratio`, `count`, `minutes`, `clockMinutes`, `hours`, `days`, `MWh`, `MW`, `kWh`, `kW`) work immediately.
  - `underReview: { since, gazetteUrl, note? }` on a rule version shows a quarantine banner on affected guides, calculators, Atom feed and `check:content`.
  - Bare legal rates, `TL/MWh` limits, minute limits and fault counts fail validation with the suggested `{rule:id}`.
  - The compiler checks internal links, anchors and images; `--online` runs lychee on external `https://` URLs.
