# FluffOS support

## Goal

Q, 2026-12-27: "Plase plan, implement, pr and merge full FluffOS support".
Done = planned, implemented, PR opened, CI green, merged to master in
`ctoth/area_reader`. Not included: a package release, posts anywhere else.

## State

- Worktree `C:/Users/Q/code/area_reader-fluffos`, branch `feat/fluffos` from origin/master.
- Upstream source is in `~/src` (Q: "put it in ~/src ... we put most source code
  there that isn't ours"): `fluffos` (driver), `fluffos-dead-souls`,
  `fluffos-lima`, `fluffos-nightmare3`, `fluffos-lpc-test`, `fluffos-xkx100`,
  `nightmare-residuum`, `DikuMud-to-Dead-Souls-Port`; `discworld-mudlib` is
  readable through `git show` only; `oxidus-mudlib` is not usable on Windows.
- Lexer, parser, evaluator, reader and writer work on six mudlib families; the checklist says what is open.
- The check scripts (`corpus.py`, `areas.py`, `prof.py`, `edits.py`) are in the session scratchpad, not the repo.

Plan: "Plase plan, implement, pr and merge full FluffOS support"

- [x] Lexer and preprocessor, `area_reader/lpc/lexer.py`, as `src/compiler/internal/lexer.l` scans. `python corpus.py ~/src/fluffos-xkx100/d`. Done when real mudlibs tokenize | Evidence: 8973 XKX files, 0 failures.
- [x] Parser for all of `grammar.y`, `area_reader/lpc/parser.py`. `python corpus.py ~/src/<mudlib>`. Done when the only refused files are broken LPC | Evidence: Lima 2 of 1095 and Nightmare 3 2 of 822, each a broken file.
- [x] Evaluator for `create()`/`setup()`/`reset()`, `area_reader/lpc/evaluate.py`; reader, models and writer, `area_reader/dialects/fluffos.py`. `python areas.py <area>`. Done when four mudlib families read and write back byte for byte | Evidence: Praxis, Residuum, Baihuagu, Lima std, 0 files differ.
- [x] Include paths and speed. `python prof.py ~/src/fluffos-lima/lib/domains/std/attic`. Done when Residuum's exits resolve and Lima std reads in a few seconds. | Evidence: 369 of 373 Residuum exits lead to a file of the mudlib; Lima std reads in 2 s.
- [x] Edits read back the same in every family. `python edits.py`. Done when changing each field of real objects either round-trips or raises NativeWriteError, with no other error. | Evidence: 25 objects in each of 5 areas, every field: no other error.
- [x] Compare with the driver. `docker run ghcr.io/fluffos/fluffos:master lpcc --tokens --json`. Done when token streams of real files match and written files compile. | Evidence: 49 of 50 Nightmare 3 and 27 of 27 Dead Souls token streams equal (the other file has a stray `#`, which the driver calls an invalid token too); 353 and 233 edited objects compiled with no new failure. Lima does not boot on the stock image.
- [x] CLI `--type fluffos` and detection, `area_reader/cli.py`, exports, README. `uv run --frozen --extra test pytest test_cli.py`. Done when files and directories are detected. | Evidence: test_cli.py and the detection tests in test_fluffos.py pass.
- [x] Tests with real mudlib files, `test_fluffos.py`, `test_lpc.py`. `uv run --frozen --extra test pytest test_fluffos.py test_lpc.py`. Done when green. | Evidence: both files pass locally.
- [ ] Push, open the PR, `gh pr checks <n> --watch`. Done when CI is green on 3.10 to 3.13.
- [ ] Merge the PR and remove the worktree. `gh pr view <n> --json state`. Done when GitHub shows MERGED.

## Decisions and why

- Setters are read by vocabulary, not by one mudlib: Dead Souls `SetShort`,
  Nightmare `set_short`, Lima `set_brief`, ES2/XKX `set("short", ...)`,
  Discworld `add_exit`. The driver defines none of these; mudlibs do.
- The writer edits the original source in place and then reads its own output
  back; if that does not equal the model it raises. LPC objects are programs, so
  regenerating a file from the model would lose code. Unedited files come back
  byte for byte.
- `clonep()` is 0 while evaluating: ES2 objects put their data in the `else` of
  `if (clonep())`, and loading a file makes the blueprint.
- `atlas`, `lint` and `walk` work on integer vnums and Diku resets; like
  CoffeeMud, FluffOS areas are not covered by them.
- Not covered: `.o` save files (saved state, not area source) and rooms a
  daemon makes at run time (`compile_object`), which have no file.

- The writer adds a setter only when something the object inherits defines it
  (`Mudlib.declares`): Nightmare 3 has `set_items` for rooms alone, and the driver
  refused the monsters it was added to.
- Doors are programs: Dead Souls `SetShort(side, text)` on a door is another
  function than an item's `SetShort(text)`. Programs keep their setup calls.

## Surprises

- Discworld area rooms run `setup()` from `create()` under a counter that the
  library declares (`do_setup++; ::create(); do_setup--; if (!do_setup) ...`).
  The evaluator counts such a variable from 0.
- Discworld's `d/learning/help_topics/error_messages` holds files that are
  wrong on purpose; they show up as failures and should.

- FluffOS sources use `.lpc` as well as `.c`; several mudlibs have no `.c` at all.
- Turning off git's Windows filename protection to check out Oxidus was denied
  by the permission check; Oxidus is left out.
- The main checkout's local master has two unpushed commits: the agent-notes
  move and the world-theory/Evennia files, which were sitting uncommitted there.
  Neither belongs to this branch.

## Next step

The first open step of the checklist.
