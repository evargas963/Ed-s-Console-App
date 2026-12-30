# Ed Console style standard

The one master copy of how every page looks and reads (operator 2026-12-26: "we need one master
document. the one source of truth"). No other document states a style; each points here. The values
live in one place in the code, named beside each line below, and a line with a check names it. A
page that differs from this page is a defect of the page.

**The reference page is the Gamma Exposure Heatmap** (operator 2026-12-26: "i like the gamma heatmap
and so we should use that as the standard for now. we can certainly refine it, but we must remain
consistent"). Where this page is silent, a new or changed view copies that heatmap. The app-wide
standard is developed from this page once the matrix is done; until then a change here is the
operator's.

## Type

- One face on every page: `--ed-sans` (`static/css/ed-tokens.css`): Bahnschrift, DIN Alternate,
  Barlow, Inter, then the system's. No font is fetched.
- Numbers in a column are tabular figures (`font-variant-numeric: tabular-nums`), so digits line up.
- A heat cell's number is weight 500; a strike and a column heading are weight 600.

## Numbers

Every number's text is written by one formatter, never by a view (AGENTS.md rules 4 and 13:
`static/js/ed-format.js` on the page, `numeric_contract` in the program until a value moves).

- **Two decimals on screen** (operator 2026-12-07, message 28). Every digit Schwab sent is kept;
  only the text rounds, a half away from zero.
- **Money** is compact with its unit and two decimals: `$1.23B`, `-$4.56M`, `$7.89K`; whole under a
  thousand: `$950` (`numeric_contract.dollars_text`).
- **Counts** are whole with thousands grouped: `136,249`.
- **A strike** shows as listed: whole with no decimals, its fraction when it has one.
- **The sign.** A change or a flow, a value that says which way, carries its sign: `+$53.00M`,
  `-$19.10M`, `+0.79%`. An amount or a level, a value that says how much stands, carries a minus
  only: `$63.71M`, `-$47.19M`. Exactly 0 has no sign. A change that rounds to zero keeps its
  direction: `-0.00`, never `+0.00` (operator 2026-11-30 and message 461: "a bank never shows a
  debit as +0.00"; `numeric_contract._signed`, and `signed` of `static/js/ed-format.js`).
- **Not known is "-"**, never a 0, a blank or a guess, and it is never shaded (AGENTS.md rule 5).
- **A time** is Central Time, written by the same one formatter.

## Colour

The colours are the tokens of `static/css/ed-tokens.css`, one meaning each, the same in both themes:

- Green is positive and red is negative, for a signed value alone.
- Blue is a size with no direction, and interaction (the selected cell, the price line).
- Amber is a warning or a value that stopped updating.
- A colour drawn as text takes its `-ink` grade.
- Text meets WCAG 2.2 AA contrast in both themes (`tests/e2e/console-contrast.spec.js`).

## Heat

One rule for every shaded table, the Gamma Exposure Heatmap's (`EdDraw.heatFill`, `EdDraw.heatInk`
in `static/js/ed-draw.js`):

- A cell's fill runs from the zero colour toward green or red (a signed value) or blue (a size), by
  the value's size against the largest shown in what it is compared with.
- The number is always printed, in black or white, whichever reads better on its fill.
- A 0 is drawn on the zero colour. A value not known is "-" on no fill.
- A legend names both ends of the scale: beside the table, or opened from a chip in its heading
  where the page keeps to one screen.

## Marks

- A value's source is tagged, one of four: `SCHWAB` (Schwab's field as sent), `MEASURED` (counted
  from Schwab's messages), `DERIVED` (computed from Schwab's fields by a stated formula, no model of
  ours), `EST.` (our estimate, with a dotted underline on its numbers).
- A value that stopped updating stays on screen, marked not live with its time and age (AGENTS.md
  rule 5). Where the number itself is read it is amber (`--ed-warn-ink`) and never shaded as heat,
  so it is told from a live one without a hover (operator 2026-12-26); a value that is partial or a
  prior says so in its own text.
- Every heading and every estimate says what it is and how it is computed in its hover.

## Not yet on this standard

Named so the list only shrinks; each is moved here in its own change:
