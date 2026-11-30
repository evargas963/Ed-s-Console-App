---
paths:
  - "tests/**"
---

# Tests (enforced)

- Every test serves the app (AGENTS.md, the goal), in one of four tiers, the test pyramid (Martin
  Fowler, "TestPyramid"; Google Testing Blog, "Just Say No to More End-to-End Tests"): a
  Calculator's logic on captured Schwab data; the wiring, Schwab to program to page; the page
  drawing what it is served (Playwright, `tests/e2e/`); and the rails that guard production and the
  credentials, each such file marked `pytestmark = pytest.mark.rail`. A test file that is not a rail
  runs app code of its own, beyond what every test file runs. One whose subject no Schwab value
  reaches takes no captured data and is marked `pytestmark = pytest.mark.no_schwab_value`, listed by
  name in the census (AGENTS.md rule 9; one unmarked with no captured data is a census issue; that
  no Schwab value reaches it — the builder's audit, no machine check). Enforced by: coverage.py's
  per-test record in `linux-pytest` (`.github/workflows/pytest.yml`) and its check there.
- A behavior test exercises behavior through the real code. It never reads source text or puts a
  value into a private store past the code that fills it. It goes through a module's public
  functions where one does the job; checking a private function's answer, or reaching a private name
  to set the code up, reset it or drive it, is counted and reported, not an issue, and a private
  step is not made public only so a test can reach it (operator 2026-11-29). A test whose subject is
  deleted is deleted with it. Enforced by: the census's row of tests that write into a private store
  (`tools/census/census.py`, an issue each); reading source text and a deleted subject — no machine
  check, ENF-08.
- A code-rule check is the other kind: it holds a rule of AGENTS.md that no standard tool holds, by
  reading the code's syntax tree (`ast`), as ruff and import-linter do, never its text, and the rule
  or the data flow's entry names it (`tests/test_served_numbers_v1.py`, rule 13;
  `tests/test_last_print_one_reader_v1.py`, the last trade's one reader in `docs/DATA_FLOW.md`;
  `tests/test_gamma_flip_schwab_rate_v1.py`, the chain's dividend yield). One that mutmut's
  instrumented copy would mislead is left out of mutation testing (`pyproject.toml`, `[tool.mutmut]`
  `pytest_add_cli_args_test_selection`). Enforced by: the builder's audit (rule 14), no machine
  check, ENF-08.
- A test never patches the code it tests (monkeypatch, mocker, mock.patch, or assigning over a
  product name such as `calc.spot = ...`); it passes the value in. Enforced by:
  `tools/check_locks.py`, whose count of patching lines in tests may not rise (locks); an assignment
  over a product module's name, which that count does not see, by the census's count of tests that
  assign over one (`tools/census/census.py`, an issue each).
- A flaky test is fixed in app code with the test unchanged, or in the test with its assertions
  unchanged and evidence the timing can't occur in real use (the code that rules it out); loosened
  expectations, removed checks and retries are refused. Its report follows the `flaky-test-fix`
  skill. Enforced by: no machine check — ENF-12.
- A test shows that something is sent at once by its cause, the frame the change itself sends, never
  by a stopwatch bound a loaded machine can miss; how fast the screen is gets measured live
  (AGENTS.md rule 5) (operator 2026-11-25). Enforced by: a timer in a browser test — ESLint's
  `no-restricted-globals` (`setTimeout`) and `no-restricted-properties` (`waitForTimeout`) over
  `tests/e2e` (`tools/census/eslint.config.mjs`, a count in the census; a failing job with LINTERS);
  a stopwatch bound — no machine check, ENF-12.
- A Python test waits on its cause: the task, queue or event the code announces, or, for state no
  event announces, one poll with a deadline that fails saying what it waited for
  (`tests.shared_helpers.until`); never a fixed sleep (`docs/SOURCES.md` fowler-non-determinism: a
  callback or a poll with a time-out, never a bare sleep). A sleep stays only where its time is the
  condition tested (an idle connection, a slow consumer), labeled INDUCED. Enforced by: the census's
  count of fixed waits in tests, a sleep outside a poll's loop, read from the code
  (`tools/census/census.py`); a new one — the builder's audit (rule 14), no machine check.
