# Writing and publishing guides

Guides are Markdoc files under `content/TR/tr/<slug>.md`, backed by [console rates](../docs/flows/publishing.md#market-rates), guide rules in `content/rules/TR/rules.json` and optional pictures in `content/media/`. Adding a guide needs no code changes. The authoring commands use `web/content-tools/`.

## Commands

```bash
npm --prefix web run content:build          # compile and write content/bundle.json
npm --prefix web run check:content          # run register, meta, Vale, lychee and Okunur checks
npm --prefix web run check:content -- --url http://127.0.0.1:3000
npm --prefix web run content:impact -- --source deviationDecision
npm --prefix web run check:content -- --help
```

Optional positional arguments: `[contentDir] [YYYY-MM-DD]` (defaults to `content/` and today in `Europe/Istanbul`).

## Frontmatter fields

| Field | Required | Notes |
| --- | --- | --- |
| `title`, `description` | Yes | Placeholders allowed; resolved in page, SEO, OG, JSON-LD, Atom feed and index. |
| `heading`, `headingAccent` | No | On-page heading and optional italic ending. |
| `market`, `language` | Yes | `"TR"` and `"tr"`. |
| `published`, `updated`, `checked` | Yes | Real `YYYY-MM-DD` dates not after today (`updated >= published`). |
| `sources` | Yes | Non-empty list of source keys from `content/rules/TR/rules.json`. |
| `cover` | No | `{ url, alt }`; `url` must exist in `/content-media/`, `/guides/` or `/identity/`. |
| `topic`, `questions` | No | Index grouping on `/tr/rehber/`; each question uses `anchor` or `href`, not both. |
| `next` | No | `{ question, href }` closing link. |
| `examples`, `observations` | No | Guide-local scalars, `{ value, unit }`, groups (`from`/`until` expose `.period`), `{ kind: "kupst", plant, plan, actual, ptf, smf }`, or `{ kind: "imbalance", sold, actual, ptf, smf, direction, group }`. |

## Body syntax, tags and placeholders

- **Structure**: Paragraphs before the first `##` form the lead answer. Only `##` headings are allowed; add `{% #section-id %}` (and `role="exercise"` on the lead exercise section). A `---` rule starts the closing notes.
- **Markdown**: Paragraphs, bullet/numbered lists, `**strong**`, `*emphasis*`, inline links `[text](href)` (`/path`, `#id`, `https://`, `mailto:`), GFM tables (`| --- | ---: |`), and standalone pictures `![alt](file.svg "optional caption")`.
- **Pictures (`content/media/`)**: Flat lowercase `.svg`, `.png`, `.webp`, `.jpg`, `.jpeg` filenames; intrinsic dimensions are read automatically.
- **Tags**:
  - `{% image src="file.svg" alt="..." width=800 height=420 caption="..." /%}` (`width`/`height` optional if readable).
  - `{% note text="..." /%}` — highlighted callout.
  - `{% source rule="rule.id" /%}` or `{% source doc="sourceKey" article="madde 1" /%}` — inside a `##` section.
  - `{% calc kind="kupst" title="..." plant="licensed"|"storage"|"unlicensedTransmission"|"unlicensedDistribution" plan=10 actual=8 ptf=600 smf=400 folded=false /%}`
  - `{% calc kind="imbalance" title="..." sold=10 actual=8 ptf=2450 smf=3200 direction="deficit"|"surplus"|"balanced" group="none"|"member" folded=false /%}`
  - Instrument slots use `{% kupst-instrument /%}`, `{% imbalance-instrument /%}` or `{% kgup-instrument /%}` in their guide. Deploy the renderer before publishing a new block.
  - `{% chart name="kupst.hour"|"kupst.floor"|"plan.window"|"imbalance.hour" /%}` — computed drawings only; use `content/media/` for other illustrations.
- **Placeholders**: `{rule:id}`, `{rule:id@YYYY-MM-DD}`, `{from:id}`, `{before:id}`, `{example:key}`, `{obs:key}`.
- **Rules & quarantine**: Any guide rule outside the console added to `content/rules/TR/rules.json` (`TL/MWh`, `TL`, `ratio`, `count`, `minutes`, `clockMinutes`, `hours`, `days`, `MWh`, `MW`, `kWh`, `kW`) works immediately. Adding `underReview: { since, gazetteUrl }` on a rule version shows a quarantine banner on affected guides, calculators, the Atom feed and `check:content`. Bare legal rates, legal `TL/MWh` limits, minute limits and fault counts fail validation with the suggested `{rule:id}`. Internal links, section anchors and images are checked by the compiler; lychee checks external `https://` URLs with `--online`.
