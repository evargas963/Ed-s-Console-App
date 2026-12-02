---
name: deploy
description:
  Use to start, stop, restart or deploy the production capture daemon and console (the EdWebConsole
  checkout). Runs each step and shows its output; a merged PR is deployed only after these steps.
---

# Deploy

Production is the `EdWebConsole` checkout: `start_ed_console.cmd` runs `launch.py`, which brings the
checkout to `origin/main` and starts Ed Console, one program, in its own window: the capture daemon,
which serves the console's pages on port 8000 itself. An error while it loads shows in that window,
and its requests and answers can be watched there. Closing the window ends the daemon without its
clean stop, and the rows held for the next write are lost; step 3's `launch.py stop` is the stop.
The Python `.python-version` pins, in the project `.venv`; live needs `schwab_token.json`
(`python reauth_schwab.py`). Probe `127.0.0.1`, never `localhost` (Windows tries IPv6 first, about 2
s per probe). `ed.db` is delete-protected: `evarg:(DENY)(DE)` on it, `(DENY)(DC)` on its folder (a
folder's Full control overrides the file's deny); the agent never lifts it
(`tools/operator_law_guard.py` refuses it on a file; on `data/` itself, ENF-13). To move one aside,
both stopped, Ed runs `icacls <file> /remove:d evarg`, moves it with its `-wal` and `-shm`, then
`icacls <file> /deny "evarg:(DE)"` on the moved file and its replacement and
`icacls <new folder> /deny "evarg:(DC)"`.

1. Post a notice in chat that production restarts now; no yes is needed. In market hours
   (`time_et.market_hours`, served on `/api/health`) production is not restarted: the day's product
   merges deploy after the close in one restart. The one exception is a fix for something broken on
   Ed's screen, deployed at once: end the stop and the start commands with
   `# live fault: <what is broken>`, which `tools/operator_yes_guard.py` reads (docs/decisions.md).
2. Before: `git -C <production> log --oneline -1` and
   `git -C <production> fetch -q && git -C <production> log --oneline -1 origin/main` — what will
   deploy. Then `git -C <production> diff --quiet HEAD origin/main -- "requirements*.txt"`: a
   difference (exit 1) makes this a deploy of new pins (below).
3. Stop it: `.venv/Scripts/python.exe launch.py stop` in the production checkout; show its output.
4. Start it from outside this session, so an app restart cannot end it:
   `explorer.exe start_ed_console.cmd` in the production checkout.
5. Confirm it came back and runs the merge commit: one program (`Get-CimInstance Win32_Process` with
   `capture_main` in the command line: the venv's launcher and its interpreter child), the ports it
   holds (`program_lock.program_ports()`), `curl -s http://127.0.0.1:8000/api/health` (its
   `capabilities` say `"schwab":"AVAILABLE"`), and `curl -s http://127.0.0.1:8000/api/build`: its
   `running_commit`, the code the running program loaded, equals
   `git -C <production> rev-parse origin/main`, and its `checkout_commit` equals it too (`differ` is
   false), and its `python_version` equals the checkout's `.python-version`. Show each output.
6. Deployed means step 5 passed and the screen was checked during market hours. Until then report
   the change as on disk, not deployed.

## New pins

The program's `.venv` holds exactly the pins. When a `requirements*.txt` differs between the running
commit and the one deployed, the `.venv` is built again from them, with the market closed unless the
change cannot wait; between such deploys, the census's `--machine` row reports any package off its
pin. A start without this step stays at the running commit and names the changed pins ("Commit
check: refused: origin/main changes the pins the .venv holds"). Tell the sessions running tests that
their runs pause, as for a new Python.

1. Steps 1 to 3 above, then `git -C <production> merge --ff-only origin/main`.
2. Step 3 of A new Python: the `.venv` built again from the pins, in one command.
3. Steps 4 and 5 above.

## A new Python

A change of `.python-version` runs in CI first; production takes it after its pull request merges,
as a deploy of its own, with the market closed. Worktrees' `.venv` are junctions to production's, so
first tell the sessions running tests that their runs pause, and again when it is done.

1. Steps 1 to 3 above.
2. Install the pinned version from python.org's Windows installer, over the per-user install the
   `.venv`'s `pyvenv.cfg` names as `home` (a patch of the same line installs in place). An installer
   that asks for an administrator's click or a password is Ed's to answer.
3. Build the `.venv` again from the pins alone, in the production checkout:
   `<home>\python.exe -m venv --clear <production>\.venv`, then
   `.venv\Scripts\python.exe -m pip install --require-hashes --only-binary :all: -r requirements.txt -r requirements-dev.txt`
   and `.venv\Scripts\python.exe -m pip check`. The hooks run from this `.venv`: do it in one
   command. Name the `.venv` by its full path: a worktree's `.venv` is a junction to it, and a venv
   built through a link is refused. Windows refuses to delete a running program, so a clear stops
   halfway while any process runs from the `.venv`: `tools/operator_law_guard.py` refuses the
   rebuild until none does, through a worktree's junction too, and names each (the production
   program, a session's tests), the hook's own process left out.
4. Steps 4 and 5 above; `python_version` is the new pin.
