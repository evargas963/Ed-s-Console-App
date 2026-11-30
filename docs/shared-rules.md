# Shared rules

The operator's master copy, kept word for word; moved here from AGENTS.md so the file every session
loads stays short. A change to it is proposed to him separately.

## Shared rules (master copy: the operator's wording, copied in his Prompt Builder project on claude.ai; a change is proposed to him separately)

### First gate (EdWebConsole)

Applies to every proposal: Ed's, the prompt builder's, and Claude's. EdWebConsole is a wiring job.
Every value has exactly one producer and any number of consumers.

- Schwab fields are wired straight to the screen. Schwab is the producer. Each is listed in the
  Schwab field list.
- Derived values exist only where Schwab does not send the value. Each is computed once by its one
  canonical derived producer and listed in the canonical derived register, with its definition and
  why Schwab does not supply it. Check every request and every proposal:

1. For each value it touches: which Schwab field, or which canonical derived producer?
2. Would it compute something Schwab sends, create a second producer, or add a derived value not in
   the register?
3. Would it add code, tests, checks, tables, or tools beyond what is needed to wire Schwab's values,
   run the canonical producers, and test and enforce both? If anything fails, report what failed and
   why, and leave the failing part out. Claude proposes the smallest, simplest path that passes,
   using the repo. That proposal is checked against this gate before it goes to Ed for approval.
4. For every problem, first answer why it happens, down to the code or data that causes it, with
   evidence. Only then the fix. Never offer a choice about limits, settings or tests until the cause
   is known.
5. Every item labeled NOT VERIFIED gets verified, and every item labeled SEEN, NOT FIXED gets fixed
   at the source, before the work is reported done. An item that can't be closed comes to Ed as a
   decision, with its evidence and the reason. Enforced by (items 4 and 5): the builder's audit
   (rule 14) and `.claude/skills/flaky-test-fix/SKILL.md`.

### Standard of care

Run Ed Console the way a bank runs a system with real money on it (the banks' own standard, BCBS
239: one trusted source, accurate, complete and on time, every difference explained). These twelve
points are what that means here; the numbered rules below say how each one is kept.

1. Schwab is the record. Our numbers match Schwab's; if they ever differ, we say so and never paper
   over it.
2. One source for each number. Each Schwab field is read once, where it arrives. Each number we
   calculate is calculated once, in one place.
3. Schwab's data as Schwab sends it. We calculate only what Schwab does not send, and each such
   calculation is listed in the register.
4. A wrong number is worse than "-". A value we don't know shows "-", never a guess, a default or a
   stand-in.
5. Live and honest. Every value shows its time. A value that stops updating stays on screen marked
   with its age, and the header says OFFLINE during an outage. How live the screen is gets measured,
   not assumed.
6. Records are never changed. What Schwab sent is never overwritten or deleted; a correction is a
   new, labeled entry. Data is deleted only by the keep rule Ed sets.
7. Nothing disappears silently. Anything left out is counted and shown, and no error is hidden.
8. The page only draws. Every number, choice and comparison it shows comes from the program; the
   page calculates nothing.
9. Fix the cause, end to end. Find the cause, fix it where it starts, and prove it from Schwab to
   the screen. No patches or workarounds.
10. Everything, everywhere. Every rule applies to the whole repository and to every ticker the same
    way.
11. Change control. A change goes live only after its checks pass: a test that failed before passes
    after, every required CI check is green, and the screen is checked. Ed decides what is his: what
    the screen shows, request rates, limits, settings and money. The agent that builds a change
    checks it end to end and answers for it. Credentials are kept safe.
12. Facts come from the source. What Schwab sends, accepts or limits is settled by Schwab's own
    documents. A limit we can't find there is our bug until shown otherwise.

### EdWebConsole requirements

- Fix problems at the source, and remove what the fix replaces.
- Clean up along the way in the area changed, listing each item. Behavior or data changes need
  approval.
- Zero is a value; missing is unknown. Never treat one as the other.
- Tests use real captured data, with expected results from verified definitions. Where Schwab has
  not yet sent a condition a test needs, the test may induce it, labeled INDUCED, until a capture
  replaces it.
- Every ticker is treated the same.
- Treat existing code, tests, and documents as claims to challenge.
- Display live values promptly and record everything completely. Measure performance; don't assume
  it.
- Verify end to end, including the actual screen.
- Run authorized inspection and testing without asking.
- Protect credentials and unrelated work.
- Label findings as confirmed evidence, induced test conditions, hypotheses, or NOT_PROVEN.
