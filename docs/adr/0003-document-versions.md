# ADR 0003: Document versions

**Status:** Accepted

## Context
Policies change. Uploads used to be matched on content only, so an edited file became a second,
unrelated document: search returned both, and an answer could quote the outdated one.

## Options
1. Overwrite the document in place: simple, but no history, and a failed update loses the old text.
2. Ask callers to delete the old document first: leaves a gap, and people forget.
3. Keep versions, with one marked current.

## Decision
Option 3. Versions of one document share a `family_id`; one is `is_current`, and only its chunks
are searched.

* **Matching**: same filename means the same document. `replaces=<id>` links a renamed file;
  `new_document=true` keeps two documents that share a name apart. If a name matches several
  documents the upload gets a `409` with their ids, never a guess.
* **Switching**: the new version's chunks, its `ready` status and the current flag change in one
  transaction. Until then, or if processing fails, the old version keeps answering.
* **Ordering**: a version never replaces a newer one, so uploads may finish in any order.
* **Going back**: uploading earlier content again creates a new version with it.
* **Deleting** the current version deletes the whole document, so old content never comes back.
  Deleting any other version removes only that one.
* **Files without text** (such as scanned PDFs when OCR is off) now fail, instead of replacing a good version with nothing.

## Consequences
* (+) Answers follow the latest document, and `/versions` and `/text` show what it used to say.
* (+) The vector index is partial (`WHERE is_current`), so old versions don't crowd out results.
* (−) Old versions use storage until deleted. There is no automatic clean-up yet.
* (−) Unchanged chunks are embedded again with every version.
* **Upgrading**: `migrations/002_document_versions.sql` runs at start-up and rebuilds the vector
  index, which takes a while on large tables. Stop the old release first: it can't add documents
  to the new schema. Existing documents that share a filename stay separate; delete the outdated one.
