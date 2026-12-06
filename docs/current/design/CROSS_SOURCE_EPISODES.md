# Cross-referencing the same happening across sources (proposal, 2026-12-06)

Status: **proposal, not built.** Owner request (2026-12-06): link the same event as told by
different sources (a German and an American account, a green book and the NARA document it cites,
a third author with no citations, a participant's memoir), using place, date, people and unit
correlation. The point is **not** to reconcile the accounts but to put them side by side so the
reader can.

## Open questions (owner)

1. **Name.** This proposal calls one real-world happening told by several sources an **episode**
   (`EpisodeID`). Another name?
   > **Answered 2026-12-06: yes, "episode".**
2. **Auto-link or review.** Proposed: a link backed by a citation chain, or by a strong
   place + date + unit match, is made automatically; a weaker match is a *candidate* shown to a
   person (Dedup Review style) before it appears on the site. OK?
   > **Answered 2026-12-06: yes.** An "undo" for a wrong link may be needed later (keep each
   > link's decision and evidence so it can be reversed).
3. **Grok confirmation.** Proposed: off by default. When on, Grok is asked "do these two passages
   describe the same happening? YES / NO / UNKNOWN" only for mid-score candidates (batched, one
   small call per pair, answer stored with its RequestID). Turn it on?
   > **Answered 2026-12-06: yes**, for mid-score candidates only. Each pair is asked once (batched,
   > BookID + RequestID echoed and verified like every book-bound request); YES links, NO rejects,
   > UNKNOWN stays a candidate for a person. The answer, model and RequestID are stored on the
   > episode's evidence.
4. **Perspective.** Proposed: each source states its side and its author's role in
   `config/source_labels.yaml` (`perspective: US | German | British | ...`,
   `author_role: participant | official_historian | historian`). Per-sub-event perspective (a US
   book quoting a German report) comes from the cited source. OK?
   > **Owner 2026-12-06: no; asked why it was suggested.** Open (see the reply of 2026-12-06):
   > dropped from the config; a perspective derived from the data needs no config at all.
5. **Chapter level.** Also link whole Events (two chapters about Cherbourg), or sub-events only?
   Proposed: sub-events only; an Event's episodes are the union of its sub-events'.
   > **Answered 2026-12-06: sub-events only.** A book dedicated to one happening is covered too:
   > each of its sub-events joins the episode.

## What it builds on (already in the data)

- Every sub-event lists the ids of every entity it mentions (D38): dates, places, people, units
  (`peoplegroups`), equipment, weather, casualties, citations.
- Every sub-event has a sourcing label and the sources it cites (D8/D9, `cited_sources`).
- Bibliography records know when a cited work is held in the corpus (`held_in_corpus`).

So a sub-event is already "one source's account of something, at a place, on a date, involving
these units and people". An episode groups accounts from **different** sources.

## The episode record (new entity, `output/episodes/<EpisodeID>.json`)

```json
{
  "EpisodeID": "01ULID...",
  "accounts": [
    {"EventID": "...", "Sub-eventID": "...", "BookID": "...", "book": "USA-E-XChannel",
     "source_label": "secondary_cited", "perspective": "US", "author_role": "official_historian"},
    {"EventID": "...", "Sub-eventID": "...", "book": "GER-KTB-709ID",
     "source_label": "primary", "perspective": "German", "author_role": "participant"}
  ],
  "evidence": [
    {"kind": "citation", "from": "<Sub-eventID>", "to": "<BibliographyID>"},
    {"kind": "shared", "dates": ["<DateID>"], "places": ["<PlaceID>"],
     "peoplegroups": ["<GroupID US>", "<GroupID DE>"], "score": 0.82}
  ],
  "status": "linked | candidate | rejected",
  "decided_by": "rule | person | grok",
  "_provenance": {"rule_version": "...", "created_at": "..."}
}
```

Each sub-event gets `EpisodeIDs: [...]` (events schema, forward-compatible). An episode never
merges, edits or ranks its accounts; disagreements stay visible.

## How accounts are matched (deterministic first, no Grok)

Only sub-events from **different sources** are compared. Strongest evidence first:

1. **Citation chain.** A sub-event cites a document (`cited_sources`) and that document is itself
   in the corpus (`held_in_corpus`, e.g. a NARA after-action report): the citing sub-event and the
   cited document's sub-events that share its date and place are the same episode. Auto-linked.
2. **Opposing units at one place and date.** A US unit and a German unit, mentioned in two
   sources' sub-events with an overlapping date (±1 day) and the same place (or one place inside
   the other, `containedInPlace`). This is the classic two-sides-of-one-fight case.
3. **Shared place + date + unit or person.** Same date window and place, plus at least one shared
   unit or person (same side: e.g. a green book and a memoir of the same regiment).
4. **Place + date only.** A candidate at best (too many things happen in Caen on 8 July).

A score from these signals (weights in config, not code) decides `linked` / `candidate` /
nothing. Every link stores the entities that matched, so the reader sees **why** two accounts are
grouped. Prefiltering is by date bucket, so the comparison stays near-linear as the corpus grows.

## What the reader gets

- A date query (e.g. 24 October 1944) returns the sub-events on that date, and through their
  episodes every other source's account of the same happening.
- An episode page shows the accounts side by side: source, label (primary, secondary cited, ...),
  perspective, author role, the quoted text (full text for public-domain sources, an excerpt for
  copyrighted ones), and each account's own citations.
- Units, places and people pages list the episodes they appear in.

## Cost

Matching is deterministic and runs once per new book (incremental: only the new book's
sub-events are compared against the corpus). Grok confirms mid-score candidates only (owner
2026-12-06), once per pair, batched; the count of pairs sent per book is logged and budget-gated
like every Grok submission.

## Order of work (when approved)

1. Perspective / author role per source (config) and on the sub-event labels.
2. Episode schema + `EpisodeIDs` on sub-events (forward-compatible).
3. Citation-chain linking (needs a second, cited source ingested, e.g. a NARA AAR or a KTB).
4. Score-based matching + candidate review queue.
5. Grok confirmation of mid-score candidates (approved 2026-12-06).
