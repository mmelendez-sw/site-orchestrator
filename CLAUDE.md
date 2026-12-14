# site-orchestrator

## Verification

```
python -m pytest
```

---

## Code Review — Anti-Shortcut Rules

You cannot say any of the following without evidence:

- "code looks good" — review every changed file, every function
- "logic is correct" — trace execution with edge-case inputs (null, empty, max, negative)
- "tests are sufficient" — verify error paths are tested, not just the happy path
- "security is fine" — check for injection, auth bypass, and data exposure explicitly
- "performance is acceptable" — check for N+1 queries, unbounded loops, missing pagination
- Skip unchanged files in the diff — context matters (does the change break callers?)
- Rubber-stamp small changes — small bugs in small PRs cause large outages
- Review only the code, not the tests — tests are deliverables

## Code Review — Iron Questions

Ask these before approving any change:

1. If I give this function `None`, empty string, or `-1`, does it handle it?
2. If this runs 10,000 times concurrently, what happens?
3. If the database is down when this runs, what does the caller see?
4. Can one user access another user's data through this change?
5. Is there any hardcoded value here that should be configurable?
6. If I revert this commit alone, does the codebase still work?
7. Are there race conditions in any async code touched here?
8. Does this change require a documentation update that's missing?
9. Could a junior developer understand this code in six months?
10. What is the blast radius if this code is wrong?
