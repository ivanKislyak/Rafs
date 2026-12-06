# Fill universes ("From the same universe")

`fill_universes` fills the universes (`Collection.kind = universe`) shown as
"From the same universe" under "Other parts" on the title page.
Apply migration `0063_title_universes` first.

```bash
python manage.py fill_universes --dry-run   # everything except database writes
python manage.py fill_universes
```

## What becomes a universe

Rules and their reasons: `movies/services/title_universes.py`.

- **Linked titles.** Wikidata links between two of our titles: P155/P156
  (follows / followed by), P144/P4969 (based on / derivative work). Linked titles
  form one universe (a connected component). An adaptation link between titles
  without a common country is a foreign remake and is dropped; a title without
  countries keeps its links.
- **Big components.** A component of more than 40 titles (Silly Symphonies) is
  stored as its P155/P156 pairs: a title shows only its direct neighbours.
- **Franchises.** Our titles with the same P8345 form a separate universe, never
  merged with others. Only franchises of 2..40 of our titles whose P31 is a
  franchise or a universe (media franchise, media mix, fictional universe, ...).
- A universe that lies inside a bigger one is not stored: it adds nothing.
- Only RAFS titles; there are no missing parts in universes.

The page joins every visible universe of the title, drops the titles already in
"Other parts", sorts by year and shows 12 cards with "Show all (N)" for the rest.

## Writes

Only after all network work, under the importers' PostgreSQL advisory lock:

- each universe in its own transaction; universes of linked titles are found
  again by their titles (≥ 50 % the same), franchises by QID;
- then the universes this command made earlier and no longer finds are deleted.
  If that is more than 20 % of them, nothing is deleted and the run says so
  (a broken answer is more likely than such a change); repeat with
  `--allow-mass-delete` after checking.

Staff control in the admin (filter "Kind"):

- **hide** a universe (`is_visible` off): the command never changes or deletes it;
- **freeze** a universe after editing its titles: set its source to "Manual";
- **make** a universe by hand (JoJo has no Wikidata links): kind "From the same
  universe", source "Manual".

Series (`kind = series`) are never read or written by this command, and
`fill_collections` never touches universes.

## Interrupting and repeating

`Ctrl+C` is safe at any point: network answers are cached in `--state-dir`
(default: the `fill_collections` directory, `<BASE_DIR>/.rafs_import/collections`;
the two commands share its lock, so they never run together), every universe is
written in its own transaction, and the same command finishes the job. Answers
older than `--max-age-days` (7) are requested again.

About 210 SPARQL queries of 250 titles each (P155/P156/P144/P4969/P8345), then
2 for franchise types and names; the SPARQL pause is 5 s.
