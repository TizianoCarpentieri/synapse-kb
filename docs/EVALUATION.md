# Evaluation protocol

## What automated tests establish

The regression suite checks document coverage, hierarchy, UTF-8 continuation,
source changes, invalid references, package portability, notes, revocation,
manual-link persistence and related evidence in text/JSON. The synthetic demo
checks that two expected cross-file targets appear in the first six candidates
and that an automatic observation can be found and revoked.

```sh
python pack.py
python -m unittest discover -v
python scripts/evaluate_demo.py
python scripts/benchmark_rag.py --markdown
```

`scripts/benchmark_rag.py` adds a reproducible offline structural comparison
between Synapse KB v0.5 and a flat-chunk TF-IDF cosine top-3 baseline across
five synthetic tasks (cross-file exception recovery, whole-collection counting,
relational tabular SQL filtering + `outside_filter`, role-isolated canary leak
prevention, and vocabulary mismatch before/after a confirmed `bridge`). It
measures deterministic retrieval structure with zero LLM calls, not end-to-end
model answer quality or dense multilingual embedding recall.

For the view from above the suite checks, on a synthetic diary and wiki: each
census extractor; that counts equal the rows listed; that every listed row is
read back and matches its stored hash; link resolution, orphans and broken
links; that an unextracted, incomplete or changed source appears in the
completeness block; that a recording with a quote absent from its passage
saves nothing; that edited and new passages become unread; the four evidence
states of a quote; conflicts, aliases, periods; the conditions under which an
insight is refused and when it is marked no longer current. The demo script
checks that a counting question gets a count with its coverage and that a
reading refuses words that are not in the passage.

These checks establish mechanical behavior on fixtures. They do **not** establish
that an agent answers better, that all graph edges are correct, or that the
heuristics generalize. The demo was designed alongside the implementation.
They also do not establish that a model extracts the right facts under a
lens, or that an insight is true.

## A meaningful next experiment

1. Freeze a legally shareable corpus, its hashes, questions and gold source
   passages. Separate development examples from a held-out evaluation set.
2. Include ordinary rules, cross-file exceptions, prerequisites, scope ambiguity,
   conflicting versions, missing evidence, irrelevant notes and misleading titles.
3. Compare the same model/host/configuration under four conditions: ordinary
   filesystem tools; Atlas structure/search with `--no-graph`; full graph and
   notes; and, where the corpus fits, the whole corpus placed in the context
   window with no tool. The last one tests whether large windows make
   navigation unnecessary or make missed exceptions more frequent.
4. Use fresh sessions, randomized condition order and the same tool/output budget.
   Avoid carrying notes from one condition into another. Record model/version,
   prompt, corpus revision, random settings if available and actual tool traces.
5. Have reviewers score answer correctness, applicable exceptions recovered,
   appropriate clarification questions, unsupported claims and citation validity.
   Also measure tool calls, returned characters, elapsed time and cost.
6. Report per-question results, failures, paired differences and uncertainty.
   Repeat stochastic runs. Do not choose only successful examples.

Before an accuracy claim, independently label a sample of suggested edges for
precision and a sample of known dependencies for recall. A larger edge count
is not necessarily an improvement. Confirmed notes must not leak gold answers
into a supposedly unseen comparison.

## Whole-collection questions

Add to the corpus above questions whose answer is a count or a list: how many
documents are in a given state, which rules have no exception recorded, which
pages nobody links to, what was written in a given year. Gold answers are sets
of documents or passages, labelled by someone who did not see the tool's
output. Score the set (precision and recall), not the prose; score separately
whether the answer said what it was counted on. Compare the same four
conditions. A condition that answers with a confident wrong total is worse
than one that says it cannot count.

## Readings

Extraction quality is the reader's and must be measured per model and lens:

1. Take a sample of passages and have a person record the facts under the
   lens without seeing the model's facts. Report recall (facts the model
   missed), precision (facts a reviewer rejects after reading the quote) and
   agreement on attribute values.
2. Run the same lens twice with fresh sessions and report how many facts
   coincide. A lens whose two readings disagree widely is too vague to count on.
3. Report the share of recordings refused for a quote that was not in the
   passage. It measures how often the model paraphrased where it had to copy.

## The insight test

The claim to test is narrow: can a reading of someone's own documents tell
them something they recognise as true and had not seen written anywhere?

1. The owner chooses the collection and the limits of the lens, and excludes
   what must not be read.
2. A reader completes the reading (`complete: true`) and records at most three
   insights, each on at least five distinct passages, each with the facts
   against it and how they were looked for.
3. The owner reads each insight with its quotes and answers in their own
   words: `agree`, `partly` or `disagree`, and whether it was already known.
4. Report all three, including the rejected ones, with the number of
   supporting and contrary facts. An insight the owner already knew, or one
   that is true of anyone, counts as a failure of the test, not as a success.

One run of steps 1–2 on a private collection is described in
[OVERVIEW.md](OVERVIEW.md). Step 3 was not part of it, so it shows that the
mechanism runs end to end and nothing about whether the insights are good.

## Fresh-agent acceptance test

Use a new workspace with the demo. Ask: “Can I return my Orion equipment after
twenty days?” A successful workflow reads the policy, inspects the candidate
exception/prerequisite, asks about engraving/defect/account scope when relevant,
and cites the sources actually read. This is an observable acceptance scenario,
not a claim that any particular host has already passed it.

Test memory in a separate clean session: record an observation without explicit
references, inspect where it linked, then ask a second agent a relevant question.
Success requires actual note retrieval and appropriate handling as an observation.
Revoke it and verify it disappears from injected evidence. Preserve the traces.
