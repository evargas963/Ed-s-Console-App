# Change

## Group

<!-- what this finishes whole (a census category, an operator's order), or his override quoted -->

## On screen

<!-- what the operator sees change -->

Schwab → screen:

<!-- the path this change sits on, end to end -->

Deleted:

<!-- what this replaces, removed in this PR -->

End-to-end test:

<!-- the test that failed on the old code
(AGENTS.md, Working: a fix's test failed before it) -->

## Bedrock

<!-- the cause to the file and line (path:line), with its evidence; why the fix is at that source
and not above it; each other way, measured or ruled out, with its numbers -->

## Best practice

<!-- the practice the change follows and its source (a link or its docs/SOURCES.md id); the
measurement it rests on, with its numbers (what Schwab sends, how much repeats, how big) -->

## Failure modes

<!-- each way it can fail in real use (block, stall, crash, restart halfway, late, twice, never,
slow screen) and the test that forces it -->

## Values touched

<!-- each value → source, its one producer, live and stored consumers, what each shows when it
is missing; hops named -->

## Closed

<!-- changed plan or behavior → affected docs, tests, checks and callers updated; superseded
statements removed; ACTIVE_PROGRAM rows finished or changed; paths without proof on the final
commit listed NOT_PROVEN -->

## Proof

<!-- commands + exit codes + output, each with its tier (unit, integration, browser, deployed
app, live market); a check shown failing on the old code; for what no test checks, how to check
it by hand: what to run, what to look at, what correct looks like (AGENTS.md, Testability) -->

## Test changes

<!-- each test file and fixture whose expectation this change moves (an assertion changed or gone,
an expected value or count changed, a kept fixture changed), one line each, with the source that
says the new expectation is right: the operator's message N, a link, docs/..., tests/fixtures/...;
or "none". A check is never satisfied by changing what it measures (AGENTS.md rule 22) -->

## Screen check

<!-- after deploy: production commit, restart, what was looked at on real data -->

## Census before and after

<!-- measured, never estimated: each count that moved as `name: N -> M` (census, patch shapes,
lines from git diff --shortstat), and why -->
