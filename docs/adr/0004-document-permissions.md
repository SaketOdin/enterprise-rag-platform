# ADR 0004: Document permissions

**Status:** Accepted

## Context
Everyone in a company could see every document. Salary bands and team notes need fewer readers, and a
language model repeats whatever search gives it.

## Decision
* A document lists the groups that may read it; `everyone` is the default. Groups come from the sign-in
  token or API key, never from the request.
* The groups are copied to each chunk and **filtered inside the search query**, for vectors and keywords.
  Filtering afterwards could leave too few results, and one forgotten check would leak.
* The answer cache key includes the caller's groups, so two people share an answer only if they can read
  the same documents.
* All versions of a document share its readers. A new version inherits them; asking for different ones is
  refused, and only admins can change them.
* A document you can't read looks like one that doesn't exist: `404`, and uploads never match it.

## Consequences
* (+) The evaluation asks confidential questions as someone without access and fails on any leak.
* (−) Changing readers rewrites the document's chunks.
* (−) Vector search has to walk further when a user can read little. pgvector 0.8 does this by itself
  (`hnsw.iterative_scan`), but such searches are slower.
* (−) No rules for single users, and no "deny": use a group.
