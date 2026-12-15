# Style

How ocrwiki looks and talks. Rough principles, not a full design system. Read this
before building or restyling any screen.

## The brief

**A careful mechanic's records, not a software product.**

ocrwiki turns paperwork into records, so its look comes from the paperwork that
already keeps a house and its vehicles in order:

- **The service tag on a furnace or water heater:** initials, a date and "replaced
  igniter" in ballpoint, one entry under the last.
- **The stamped maintenance booklet in a car's glovebox:** a printed grid, dealer
  stamps, handwritten mileage.
- **Carbon-copy invoices:** white, canary and pink copies; the copy you keep is
  not the original.
- **A green columnar ledger book:** ruled lines, right-aligned figures, a total at
  the bottom.

The test for any screen: would it look at home in the folder of receipts in the
kitchen drawer?

## Structure: rules, not cards

- Hairline rules and tables carry the layout. Tables are the main form, not an
  afterthought.
- No shadows, no gradients, corners of 2px at most, no boxes nested in boxes.
- Dense is fine. A ledger page is dense, and people come here to look things up.

## Type: two voices

- **Facts** (dates, amounts, mileage, part numbers, counts) are set in a
  monospace with tabular figures, like a typewriter or a date stamp. Figures
  align right.
- **Narrative** (wiki pages, notes) is set in a sturdy reading serif. Charter is
  free and not overused.
- The split mirrors the data model: the ledger holds the facts, the wiki holds
  the story.

## Color: paper, ink, one stamp

- **Paper:** a cool, pale ledger-stock background; forms and filed records sit
  on white.
- **Ledger green:** the masthead band, page titles and column headings, as on a
  green columnar ledger book.
- **Ink:** blue-black for text and rules. Body text is full-contrast ink, never
  gray on gray.
- **Stamp:** one rubber-stamp red, kept for things that need attention: "Not
  backed up", stale, new subject, errors. If everything is red, nothing is.
- **Carbon copy:** a pending proposal sits on canary yellow; once approved it
  becomes part of the record, on white paper. Color marks state, never
  decoration. Pending items are canary wherever they are listed: the Review
  list, Ingest results, and the Review row on the start page when work waits.

## Voice: the clerk, not the marketer

- Plain nouns, past tense, exact figures: "Replaced front brake pads. $412.80.
  84,210 mi."
- No exclamation points, no emoji, no "AI-powered", "magic" or "smart".
- The AI stays mostly out of sight. What you review is a *proposal*, not an "AI
  suggestion".
- Labels are nouns: Ledger, Review, Not backed up.
- Empty states say what to do next: "No documents yet. Upload a receipt or type
  a note."

## Banned

The default look of generated UI, as catalogued by
[Slopstrap](https://slopstrap.mikelacher.com/):

- Inter, or a serif italic on one word of a heading
- Purple or cyan gradients, gradient text, blurred glowing blobs, grid backdrops
- Glass or frosted cards, cards in cards, glowing card borders
- Thick colored left-border stripes on callouts
- Pill badges and eyebrow pills ("New", "Most popular")
- Emoji anywhere in the UI
- Shimmer, glow or animated borders on hover; blinking status dots; counting-up
  numbers
- Three-card feature grids and bento grids
- Low-contrast gray body text
- "It's not just X, it's Y" and other marketing copy

## Implementation

- Style the HTML elements directly in one small stylesheet of our own, with a
  handful of CSS variables (paper, ink, stamp, canary, the two font stacks). No
  framework, no build step.
- Drop Pico. Its classless defaults (shadowed `<article>` cards, rounded
  corners, blue buttons) are the generic look this guide avoids, and undoing
  them would take more CSS than writing our own.
