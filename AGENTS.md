# Ed Console — rules for every change

**The goal.** A simple, dependable, accurate app: Schwab's data on Ed's screen, live, through one
correct producer, every record kept; every file, test, check and tool serves it or is deleted.

**Clean.** Three counts held at 0 by checks that fail the build (operator 2026-11-29): no wrong
number on a screen (the browser and data-path tests); no second producer or reader of a value
(`tools/check_one_reader.py`); no patch shape (`tools/check_end_to_end.py`, a rise refused).

**The order of every decision.** When two pull against each other, the higher wins:

1. **Best practice.** How the industry and the standard tools do it, the source named.
2. **Simple code.** The fewest files, functions and steps; a change deletes what it replaces.
3. **A wrong number is worse than "-".** Schwab's as sent or computed once; an unknown shows "-".
4. **Fix at the source, end to end.** The cause found to the line, fixed there; never a wrapper.
5. **Verify before saying done.** A test that failed passes after, CI green, the screen shows it.
6. **Ask before deciding for the operator.** What is his comes to him, sourced, and waits.

**The first rule: we wire up what Schwab gives us.** Schwab's value reaches the screen as sent, read
once, with nothing of ours between; only the math Schwab does not send is computed.

The operator's master copy of the shared rules (First gate, Standard of care, requirements) is
`docs/shared-rules.md`; his decisions are `docs/decisions.md`. Every path a governing document names
exists (`tests/test_governing_docs_v1.py`).

@docs/shared-rules.md

## The shape

- **Feed** (`feed/`): only it talks to Schwab, fields as sent; never computes or writes a database.
- **State** (`state/`): one in-memory store of the newest values and times; no second copy.
- **Calculators** (`calc/`): pure functions, each derived value computed once from inputs and `now`.
- **Push** (`push/`): one WebSocket to the page, a snapshot then changes; never a value State lacks.
- **Recorder** (`stream_spine.py`): the only writer of the databases; never read by a live screen.

**Locks.** `tools/check_locks.py` counts on the base and the head: a count at 0 is a ban, a finding
above 0 may not rise, and size is reported, never judged. `locks` is a required check on `main`, run
from the base (`pull_request_target`), so a change cannot edit its judge.

## The seven qualities

Every file has all seven, every word of each (program, page, tests, tools, hooks, rules, documents),
and each change keeps them (operator 2026-11-29, 2026-11-30); they cover ISO/IEC 25010's product
qualities that apply to a one-user app (`docs/SOURCES.md` iso-iec-25010).

1. **Maintainability.** Anyone new can read a file, see what it does and why, and change it safely:
   small functions with one job, plain names, no hidden side effect. Passes when a change to one
   feature touches only its files. Held by ruff and pyright strict (`locks`).
2. **Correctness.** Every value served is true, never made up or put in another's place: a reported
   0 is 0, a missing value "-", a failure shown where it happens. Passes when every number on screen
   traces to its source. Held by `tools/check_one_reader.py` and rules 2, 3, 5 and 15.
3. **Simplicity.** The smallest change that solves the stated problem, the machinery too: rules,
   hooks, checks, tests and tools sized to a one-user app, a change to them removing at least as
   much as it adds unless it closes a named gap. Passes when no part can go. Held by rule 1.
4. **Testability.** A change that can be tested carries its test; one that cannot says how to check
   it by hand. Passes when a reviewer can verify it from its pull request alone. Held by the
   required jobs and `locks`, which refuses an empty `## Proof` section.
5. **Consistency.** What the repository does one way in ten places it does that way in the eleventh.
   Passes when the change reads as if the rest's author wrote it. Held by ruff and import-linter.
6. **Security.** Rule 18.
7. **Reliability.** Rule 19, and timeliness: how promptly a live value reaches the screen is
   measured by the census's `--machine` rows (`tools/census/census.py`), never a gate.

## Rules and what enforces them

1. **Simple.** No patches: a defect is fixed where it is produced, never by a guard, wrapper, flag
   or special case. Enforced by: `tools/check_end_to_end.py` (locks); ruff `S110`, `BLE`, `TRY`.
2. **Schwab fields as sent.** Not a number: absent, -999, text, NaN, infinity, or what Schwab's own
   field definition excludes; all else as sent, each field on its own, a 0 is 0. Enforced by:
   `tests/test_schwab_fields_read_on_their_own_v1.py`, `tests/test_schwab_as_sent_v1.py`.
3. **One producer.** One producer per value, one module per Schwab field; a pushed field is never
   asked again. Every stored, served and record field carries Schwab's own name for a Schwab value
   or a name of `docs/derived_fields.csv` with its one source (operator 2026-12-06, message 23).
   Enforced by: `tools/check_one_reader.py`, `tests/test_data_path_rest_one_connection_v1.py`,
   `tests/test_page_one_faucet_v1.py`, `tests/test_field_names_v1.py` (each count only falls).
4. **The page draws; it computes nothing.** Every value it shows, a state's words too, is served by
   the one push, a time as its one number; the page turns a served value into its text the
   industry's way, in one module (`static/js/ed-format.js`, `Intl` in Central Time), and reads no
   clock (operator 2026-12-08, message 83). How every page looks and reads (type, number formats,
   signs, colour, heat) is `docs/STYLE.md`, the one style standard, stated nowhere else (operator
   2026-12-26). Enforced by: ESLint in `locks`, `tests/e2e/console-contrast.spec.js`.
5. **The numbers.** Every digit kept, rounded only on screen; each value shows its time, one that
   stops is marked not live with its age, and one never received shows "-". Enforced by:
   `tests/test_live_quote_and_order_flow_no_fallbacks_v1.py`.
6. **One program, one path.** Schwab → memory → page; the databases are history, never read by a
   live screen, but for this alone: at a start, the live program reads its own look-back checkpoints
   (the Recorder writes one each minute; a contract's seed only once a message of it is replayed)
   and replays the option messages recorded after them, then begins the stocks' records from the
   newest a checkpoint kept and replays the stock quotes recorded after it, the ET day's with none
   kept (operator 2026-12-14), through the one intake, each replay ended before a live version is
   taken; and the chain sweep takes each ticker's newest whole chain of the ET day from Schwab's
   answers as recorded, at its own time (`docs/decisions.md` 2026-12-30), nothing else; every
   statement is planned by SQLite on the Recorder's schema, none sorting its rows and each bound
   comparison an index search. Enforced by: `sqlite3` banned in `locks.ruff.toml`,
   `tests/test_memory_windows_cover_the_screen_v1.py`, `tests/test_sql_plans_v1.py`,
   `tests/test_look_back_restart_v1.py`, `tests/test_quote_flow_v1.py`,
   `tests/test_chain_history_v1.py`.
7. **All tickers.** Every watchlist ticker is treated the same, but the one a page shows is asked
   for first. Enforced by: `tests/test_option_contract_rule_v1.py`.
8. **Clocks.** Market logic in ET, the page in Central Time, sessions from Schwab's /markets
   answers. A value's time is Schwab's, and of two values for one thing the one Schwab timed newest
   is used; our clock only measures delay and ages, orders the record and paces our requests
   (operator, messages 584, 586, 587). Enforced by: `tests/test_time_et_authority.py`,
   `tests/test_markets_sessions_v1.py`, `tests/test_look_back_schwab_time_v1.py`,
   `tests/test_newest_schwab_time_wins_v1.py`, `tests/test_every_schwab_time_is_read_v1.py` (every
   time Schwab sends is read, or why not is written).
9. **Real data.** Tests run captured Schwab data (`tests/fixtures/`) through the real code,
   unpatched. Enforced by: `tools/check_locks.py` (patching lines may not rise), the census.
10. **Only Feed talks to Schwab.** Enforced by: import-linter (`locks.imports.toml`); `http.client`,
    `urllib.request` and `websockets` banned in `locks.ruff.toml`.
11. **Calculators are pure.** They take `now` and their inputs; only `time_et.py` reads the clock.
    Enforced by: `tests/test_one_clock_v1.py` (clock readers banned), import-linter.
12. **Typed records across boundaries.** A value crossing a module boundary is a dataclass, its
    states named constants. Enforced by: pyright over every tracked Python file, strict over the
    product and standard over the tools and tests, its errors per part a count in `locks` (0 in the
    product and the tools; the tests' may not rise), and mypy's stubtest (`hardening`).
13. **Python's guidelines.** PEP 8, 257 and 20 as ruff reads them; imports at the top (`PLC0415`).
    One formatter per format: a value's screen text by the page's `static/js/ed-format.js` (rule 4);
    until a value moves there (message 83), its text is served, a time by `time_et`, a number by
    `numeric_contract`, a signed change by `numeric_contract._signed`; what each writes is
    `docs/STYLE.md`. Enforced by: ruff, `tests/test_served_numbers_v1.py`,
    `tests/test_matrix_key_levels_v1.py`, `tests/test_watchlist_chg_pct_universality_v1.py`.
14. **The builder answers for the change.** It audits it end to end and deletes what it replaces; a
    construct a check refused is fixed, never reshaped. Every fix is at bedrock: its description's
    `## Bedrock` states the cause to the file and line (`path:line`), why the fix is at that source
    and not above it, and each other way measured or ruled out, with its numbers (operator
    2026-12-02). Enforced by: the test suites; `locks` and the agent's `gh pr create` refuse a
    Bedrock missing, empty or with no `path:line` (`tools/operator_law_guard.py` `body_faults`,
    `tests/test_operator_law_guard_action_bans_v1.py`); that the cause is the real one and the other
    ways were measured — the builder's audit, no machine check; `review`
    (`.github/workflows/review.yml`) once the operator requires it.
15. **Tests are not taken from.** No surviving test loses an assertion or is skipped, deferred or
    duplicated. Enforced by: `tools/check_integrity.py` (locks).
16. **An agent never changes repository settings.** Branch protection, rulesets and checks are the
    operator's. Enforced by: `tools/operator_law_guard.py` (`gh` by a list, `gh api` only reads).
17. **The industry's names and methods.** Every label and method carries the industry's name and
    definition, its source in `docs/SOURCES.md`. Enforced by: `tests/test_industry_names_v1.py`,
    `tests/test_level_names_one_list_v1.py`, `tests/test_source_register_v1.py`.
18. **Security.** A secret is read from the token file and environment alone, sent to Schwab alone;
    the program listens on 127.0.0.1; packages pinned with hashes; in SQL a name may be written in,
    a value is always bound. Enforced by: gitleaks and ruff `S608` (locks), pip-audit (hardening),
    `tests/test_data_path_startup_v1.py`, `tests/test_one_python_one_node_v1.py`.
19. **Reliability.** A dropped stream reconnects on `feed.connection.RECONNECT_BACKOFF_SEC`'s waits;
    a 429 is sent again on `feed.chain_sweep.REFUSED_WAITS_SEC`; after a 5xx or no answer the next
    request waits 1 s, doubled to 30 s. Enforced by: `tests/test_stream_unreadable_frame_v1.py`,
    `tests/test_data_path_rules_v1.py`.
20. **The page's guidelines.** Its JavaScript, HTML and CSS follow Google's style guides. Enforced
    by: ESLint (`tools/census/eslint.config.mjs`), html-validate, Stylelint and Prettier (locks).
21. **The Confluence matrix is protected.** A change may improve it, never remove or weaken a
    column, a reading, its words or its record (operator 2026-11-30). One that touches
    `static/js/ed-confluence.js`, `calc/confluence_composite.py`, `push/confluence.py` or their
    tests says so in its pull request and shows the matrix whole after. Enforced by:
    `tests/e2e/console-confluence.spec.js`, the builder's audit (rule 14).
22. **A check is never satisfied by changing what it measures.** When a test, a lock or a count
    fails, the code is fixed where the defect is produced; the test's expectation, a count, a
    fixture, or which code or data the test reads is never changed to make it pass, and no
    workaround stands in for the correct fix (operator 2026-12-08, message 70). An expectation moves
    only when a source says the new one is right: Schwab's document, a capture, or the operator's
    decision. Enforced by: `tools/check_integrity.py` (`locks`): each test file and fixture whose
    expectation a change moves is named in its description's `## Test changes` with that source, and
    every description has the section (`tools/operator_law_guard.py` `body_faults`); that the source
    is the real reason — the builder's audit (rule 14) and `review`.

## Fix what you find

- A defect found in any task is fixed in it or as the next pull request; "pre-existing", "out of
  scope" and "follow-up" are not dispositions. A tool's safe fix (`ruff format`, `ruff check --fix`)
  needs no yes, an unsafe one never (`tools/check_end_to_end.py`); source is edited by hand, never
  by sed (`tools/operator_law_guard.py`).
- **Everything is repo wide.** Every check covers every file, old and new, with no exception list or
  skipped path (`tests/test_every_checker_covers_every_file_v1.py`); at 0 findings a rule fails its
  job, and above 0 a finding may not rise.
- **A change never judges itself.** Every checker whose settings, ignore files or inline disables a
  change could edit runs in `locks` from the base, with the base's settings named outright: ruff and
  `ruff format` (`locks.ruff.toml` selects every rule `pyproject.toml` does), pyright, ESLint,
  Stylelint, html-validate, Prettier, gitleaks and `tools/check_one_reader.py`; `hardening` judges
  the change's own packages, and pyright reads the change's imports from the packages it pins,
  unpacked as files and never run. Enforced by: `tests/test_check_locks_v1.py` (INDUCED: a change's
  own settings lift neither a rule nor the layout; each other checker runs in `locks` with the
  base's settings, none in `hardening`; a change that adds a library is read with it).
- A change that fixes no defect (a wrong number, a refusal of what is allowed, a failure) deletes
  more lines than it adds, its added and deleted lines in its description; a defect fix carries the
  fewest lines and tests that prove it; an order of the operator's that names the work is the
  exception, quoted (operator 2026-11-30). Enforced by: no machine check, the builder's audit (rule
  14); `locks` reports the line counts of base and head.
- Size, length and complexity are census counts (`tools/census/census.py`), reported, never a gate;
  a function over complexity 10 is judged, its verdict in `tools/census/decisions.json`.

## Working

- Read first: the code a change touches and its parts of `docs/DATA_FLOW.md`,
  `docs/ARCHITECTURE.md`, `ACTIVE_PROGRAM.md` and `docs/SOURCES.md`.
- A claim about how things are now is CONFIRMED by command output in that reply, else NOT VERIFIED.
- Done: the result the operator agreed (his words, picture or list, quoted in the pull request) is
  met whole and shown to him item by item, each difference named and agreed by him before the merge,
  never recorded after it; then a test that failed before passes after, `pytest-full`,
  `pytest-windows`, `hardening` and `locks` green on the final commit, and the live screen checked
  for app code. Green checks alone are never done (operator 2026-12-13).
- All work runs at any hour until the project is done: tests, browser suites, pushes, pyright,
  merges and deploys (operator 2026-12-08, message 70: "we do all work at any time of the day until
  this project is done"). No guard reads the market's hours
  (`tests/test_operator_law_guard_action_bans_v1.py`, `tests/test_operator_yes_guard_v1.py`).
- A pull request's description fills `## Group`, `## Bedrock` (rule 14), `## Best practice` (the
  practice, its source and the measurement it rests on, never what is easiest to build: message
  606), `## Failure modes`, `## Proof` and `## Census before and after` (N -> M), and it merges on
  green CI; `locks` and the agent's `gh pr create` refuse one that misses any
  (`tools/operator_law_guard.py` `body_faults`).
- What is the operator's (what the screen shows, request rates, limits, settings, money) comes to
  him; his order is done, not chosen (`tools/wiring_rules.py`).
- Stop for his STOP, PAUSE, HANG IT UP, DO NOT CONTINUE or NO, a task marked AUDIT ONLY or DO NOT
  MERGE, a destructive data action, and a product decision code cannot settle.
- Nothing is deleted until shown it can be: nothing reads it, its content is in main's history or a
  proved copy, and it is no record of Schwab's or the operator's work (the `housekeeping` skill).
- A folder is cleared (`git worktree remove`, a recursive delete, `python -m venv` over it) only
  once no link in it leads outside it and no process runs from it or through a link to it: Git for
  Windows follows a junction and empties what it points to, and Windows refuses to delete a running
  program, so the clear stops halfway. Enforced by: `tools/operator_law_guard.py`, which names each
  link and process (`tests/test_operator_law_guard_action_bans_v1.py`); a clear inside a script file
  — no machine check.
- Never `git reset`, `git checkout --`, `git stash`, a force push, `--no-verify`, `git add -A`, or a
  delete or move in `data/` (`tools/process_lock_guard.py`, `tools/operator_law_guard.py`).
- The production checkout stays `main == origin/main`, moved only by fast-forward; the Stop hook
  `tools/keep_going.py` refuses a stop whose message does not begin `WAITING ON OPERATOR:`, and one
  while production is behind main, at any hour.
- A merge deploys when it lands, at any hour, with a notice and a clean stop (the `deploy` skill;
  operator 2026-12-08, message 70).
- The program's `.venv` holds exactly the pins: a deploy whose `requirements*.txt` changed rebuilds
  it (the `deploy` skill, New pins), a start never fast-forwards onto pins the `.venv` does not hold
  and names them (`launch.bring_to_origin_main`, `tests/test_launch_v1.py`), and the census's
  `--machine` row reports any drift.
- No credential or home path committed (gitleaks, `.gitleaks.toml`); text is LF (`.gitattributes`).
