# The view from above

Search starts from words and returns the places that hold them. That answers
"where is this said". It cannot answer "how many", "which ones", "all those
that", "when" or "what is missing": no passage holds the answer, because the
answer is a property of the whole collection. Asked "how many products have
exceptions" on the demo, 0.3 reported that no passage contained all the terms
and returned three partial candidates. That is the blind spot of retrieval,
and a better retriever does not remove it.

0.4 adds three layers that work on the whole. The engine still calls no model
and makes no network request: where reading is needed, the agent or the person
using the tool does it, and the engine checks what can be checked.

| Layer | What it holds | Who asserts what |
|---|---|---|
| Census | Every metadata field, link, date, capitalised name and relation cue written in the indexed text, with the byte range of the characters that state it | The engine: deterministic patterns; a count is a number of rows and every row can be read back |
| Readings | Facts a reader extracted under a lens, each quoting words of its passage | The reader states the fact. The engine checks the quote by equality, records which passages were read, and counts |
| Insights | Conclusions that cite facts, with the evidence for and against | The reader concludes. The engine checks the citations and shows the coverage then and now |

## The same rule, one level up

[EVOLUTION.md](EVOLUTION.md) places every layer on one of two sides: a layer
that asserts must be checkable by equality, a layer that proposes may be
heuristic and is labelled. A summary is where one expects that rule to break.
It does not have to:

- "14 men appear in this book" is not one claim. It is the number of rows of a
  list, and each row cites the words that make it a row. The number is checked
  by counting, each row by reading.
- What a row *says* ("this character is a man") is an interpretation. It is
  attributed to its reader, starts as proposed, and can be revoked.
- A count is credible only next to the part of the collection it was counted
  on. A retriever cannot say what it did not see; an index can.

So the levels of the map are not folder → document → heading. They are
passage → fact → inventory → conclusion, each made of statements that point
at the level below.

## Every number comes with what it was counted on

Each overview answer starts with a completeness block (`completeness` in
JSON, one sentence in text):

- sources in scope, and how many were read;
- sources that could not be extracted, by name;
- sources read with gaps (pages without text, unread parts, tracked changes);
- sources whose file changed since the index was built (size, time and hash
  are compared; skipped above 5,000 sources, and said so);
- `complete: true` only when all of the above are empty.

Files added after the last `update` are not seen and the sentence says it. For
a lens, a second block (`reading`) says how many passages of the lens scope
were read under it, how many the lens excludes, and whether the count is
PARTIAL.

## Census: what the documents state

Built with the index, one source at a time, from the normalized text; rebuilt
for a source when it changes. The first `update` after installing a new
release re-indexes every source and so builds the census. An index whose
census is missing or follows earlier census rules gets it from the stored
normalized text, without extracting the sources again.

| Facet | What is recorded | Exactness |
|---|---|---|
| `fields` | Front matter of Markdown and text files: `key: value`, `key: [a, b]`, `key:` followed by `- item`; inline `#tags` | Exact. Nested maps and multi-line values are skipped, never guessed |
| `links` | `[[wikilinks]]`, Markdown links, bare web addresses; whether each names exactly one indexed file | Exact. A name carried by several files resolves only to the one in the citing file's folder, otherwise it is ambiguous and reported |
| `dates` | Dates written in the text with their precision (day, month, year), English and Italian month names; dates in front matter are kept apart; a document date from front matter (`date`, `created`, …) or from the file name | Exact as patterns. `03/02/2024` is read day-first; a four-digit number between 1900 and 2099 counts as a year |
| `names` | Capitalised terms and short runs of them | Candidates. Listed when at least a quarter of the occurrences are inside a sentence; `--all` lists every one |
| `relations` | Sentences matching the exception, precondition, condition, scope and supersedes patterns, whether or not they produced a graph edge | Candidates: pattern matches |
| `sources` | Folders, documents, words, formats, what was not read | Exact |

Links also feed the graph: a wikilink is a reference the document states, like
a Markdown link. A link listed in front matter ranks below one written in a
sentence, and a link to a page leads to its text, not to its front matter.

## Asking

`consult` stays the entry point for a question about a topic. When the words
of the question ask about the whole ("how many", "which", "all", "never",
`quanti`, `quali`, `tutti`, `mai`, …) and name something the census or a lens
holds, the answer opens with a VIEW FROM ABOVE block: the count, what it was
counted on, and the command that lists its rows. The passages that follow are
then labelled as examples.

`overview` answers directly:

```sh
python atlas.py overview                        # the map of the collection
python atlas.py overview fields                 # every field the documents state
python atlas.py overview fields status          # its values, and the documents that lack it
python atlas.py overview fields status=draft    # the rows: path, line, reference, bytes, hash
python atlas.py overview links --orphans        # documents nobody links to
python atlas.py overview links --broken         # links that name no file, or several
python atlas.py overview dates 2025
python atlas.py overview names "Marco"
python atlas.py overview relations exception
python atlas.py overview LENS KIND --by ATTRIBUTE
```

`--scope PATH` counts on one folder, document or section. Rows are read back
from the indexed text and compared with a stored hash each time they are
listed. The map is also written to `_atlas/panorama.md` at every update.

## Readings: what no document states in so many words

"How many characters are men" needs someone to read the book. A **lens** says
what to extract:

```json
{"purpose": "Who appears in the journal and how the writer feels.",
 "scope": ["journal"], "exclude": ["journal/private"],
 "kinds": {"person": {"description": "A person the writer mentions.",
                      "attributes": {"gender": ["male", "female", "unknown"], "role": null}},
           "mood": {"attributes": {"about": {"values": ["work", "family"], "multiple": true}}}},
 "instructions": "Record every person once per entry.",
 "boundaries": "Do not interpret health conditions.",
 "order": "time", "min_support": 3}
```

An attribute is free text (`null`), one of a list, or `{"values": …,
"multiple": true}` when a subject may have several values. `order: "time"`
serves documents oldest first by their document date. Samples are in
[examples/lenses](../examples/lenses).

The loop:

1. `study LENS` returns the next unread passages in order, with what to
   extract, the limits of the lens and the subjects already recorded.
2. The reader records what the passages say:
   `study LENS --record FILE.json --author NAME`, with
   `{"read": [references], "facts": [{"kind", "subject", "statement",
   "attributes", "time", "quotes": [{"ref", "quote"}]}]}`.
3. Repeat until nothing is left.

What the engine checks, all or nothing for one recording:

- every quote is in the passage it cites, the same characters, whitespace
  aside. The stored quote is the source's own text with its byte range;
- kinds, attributes and values are those the lens declares;
- recording the same fact twice adds nothing.

What the engine remembers:

- which passages were declared read, by path and hash of their text. An
  edited passage and a new document are unread again, and only those;
- under which definition of the lens. Rewording a description or removing a
  kind keeps the readings; adding a kind or an attribute asks for a new
  reading, because nobody looked for it;
- where each quote is now, found by reading the indexed text again every time
  a fact is counted. `exact`: the same file, and the recorded bytes still hold
  the words. `relocated`: the same words under the same headings, in a new
  revision or in text another extractor produced from the same file. `moved`:
  the same words under other headings. `lost`: the words are gone, or the text
  that holds them no longer matches the index. A fact with no `exact` or
  `relocated` quote leaves the counts until its passage is read again.

Counting: `overview LENS` lists kinds; `overview LENS KIND` lists subjects
with first and last time; `--by ATTRIBUTE` counts subjects by value;
`--timeline` sorts them by last time, earliest first, so whoever or whatever
went quiet comes first; `--all` lists every fact with its number. Two values
of an attribute that admits one are reported as a conflict and counted under
neither. Two names for one subject are joined with
`study LENS --alias "OTHER=SUBJECT" --kind KIND`. A fact's time is the one the
reader stated, otherwise the date of its document.

## Insights

A conclusion that cites facts:
`insight --add FILE.json` with `{"lens", "title", "statement", "supports":
[fact numbers], "contradicts": [fact numbers], "counter_search": "…"}`.

It is refused unless:

- the supporting facts still have their words in the source and cite at least
  `min_support` distinct passages (default 3). One passage read several ways
  is one piece of evidence;
- `counter_search` says how the contrary was looked for.

It is stored as proposed, with the coverage of the lens at that moment. Shown
later, it says who read, when, on how much of the scope, how many supporting
facts still stand and how many passages are unread now; it is marked NO LONGER
CURRENT when either changed for the worse. The person it concerns answers
with `insight ID --react "their words" --verdict agree|partly|disagree
--author NAME`; the answer stays with the insight and sets its status
(`confirmed` or `contested`). Agents do not answer for people.

## What can go wrong, and what the tool does about it

| Risk | What is built in | What is not |
|---|---|---|
| A flattering or plausible portrait: with enough pages any thesis finds quotes | Several distinct passages required; contrary facts and the search for them are part of the record and are shown with the insight | Nothing verifies that the search was made as stated, or that the conclusion follows |
| The map becomes the territory | Every insight is "as read by X on a date"; it goes stale when its evidence or coverage changes; the owner's answer is kept beside it | Whether the reader re-reads |
| A reader interprets what it should not (health, legal, clinical matters) | The lens states its limits; they are printed with every batch. RULES.md holds the owner's rules | Nothing forces a model to respect them |
| Private text reaches a model provider | The engine is local. A lens can exclude paths; excluded passages are never served and are declared in every count | The reading agent sends what it reads to its provider: choose the model and the scope knowingly |
| A reader misses facts or records wrong ones | Quotes are checked; coverage is counted; facts are attributed and revocable | Recall and correctness of extraction are the reader's. Two readers can disagree |

A reading of a diary, of a patient file or of a contract is not advice from a
professional. The tool records who said what on which words; it does not make
the saying right.

## What was observed on a real collection

One private collection: 55 sources (51 Markdown pages with front matter and
wikilinks, 4 Word documents), 211,071 words, 3,616 passages. Figures describe
this collection only.

- The page that maintained the collection's own metrics listed its counts as
  unknown and its hand-written index listed 4 pages in a given state. The
  front matter states 6, listed with file and line. `consult` in 0.3 returned
  the hand-written table.
- 985 stated links: 961 resolve to documents, 5 name files that are not in the
  collection, 19 are external. 4 documents are linked by none. 0.3 produced 19
  reference edges from the same text; 0.4 produces 551.
- One lens with 8 kinds over two folders, 10 documents excluded and declared:
  317 passages read in 8 batches, 189 facts with 257 quotes, none refused.
  Thirty-one facts record places where two pages disagree or a figure does not
  add up; the collection's own review page listed none.
- Three insights were recorded, each on 9 to 18 facts from 11 to 30 distinct
  passages, each with 5 contrary facts. Whether they tell the owner something
  true and new is the owner's judgement and is not established here.
- Reading through the tool exposed defects that were fixed before release:
  double-bracket code in Word files counted as links; ordinary words listed as
  names; dates in file names found only at the start of the name; a reworded
  lens asking for everything to be read again; an attribute with several
  values reported as a conflict; a period of time sorted as text.

## Limits

- Patterns are English and Italian. A sentence broken across lines is read
  line by line, so a cue split by a line break is missed. Capitalisation marks
  names only in languages where it does.
- Front matter is read without a YAML parser: scalars and flat lists only.
- A quote of a fact is searched in the normalized text of its file; in a
  normalized text above 64 MiB a quote that moved is reported lost.
- The reading ledger records a declaration. Nothing proves a passage was read
  with attention.
- Two agents asking `study` at the same moment receive the same batch.
- Readings can be exported (`_atlas/letture.json`); importing them into
  another workspace is not implemented.
- No measurement exists of extraction quality or of answer quality with and
  without these layers. See [EVALUATION.md](EVALUATION.md).
