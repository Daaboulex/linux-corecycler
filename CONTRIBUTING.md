# Contributing

These hold for everyone working on this project, people and AI assistants alike. This project's own
rules follow at the end.

## Report a bug or ask for something

Open an issue with the bug, request or task form.

## Track work

- An open task is an issue in the repo it belongs to. Nothing else is a task list: no notes file,
  no assistant memory or queue, no session.
- Before opening an issue, search the open ones. What an existing issue covers is added to it: one
  matter is one issue.
- An assistant opens an issue in two cases only: the person it works for asked for something that
  is not finished when work ends, or it verified a defect.
- An idea, a maybe or a question is said once and dropped. It becomes an issue, with `later`, only
  when that person says keep it.
- An issue's title starts with the part it concerns and a colon, the scope a commit for it would
  carry. A matter that sits in another project carries that project's name.
- An issue has one type, which its form sets. Add `later` to an idea nobody owes, `waiting` to one
  blocked on a person, a delivery or a decision, and `upstream` to one that needs another project
  to change first. An issue we want nothing from, that is answered or no longer true, is closed
  with one sentence saying why.
- An issue's goal stays in the words it was opened with. Later work ticks its "Done when" list and
  comments; it does not rewrite the goal.
- Never record state, such as what was exported, what runs where or what was done: that is read at
  its source. Record only what someone must still act on. A one-off, such as a file exported for a
  meeting, is not recorded.
- Before starting work, read the repo's open issues. When work ends, close what is done, and open
  an issue for what was asked and is not finished.

## Make a change

- Read the code the change touches first.
- Run `nix flake check` before you commit. A red `main` is fixed before anything else.
- Commit from the dev shell (`nix develop -c git commit`), so the hook tool keeps its state in
  `.devshell/`.
- The commit message says why the change was made. A decision that shapes the project also gets
  one short file in `docs/`.
- A fix names the cause it removes. When a later fix names another cause for the same failure, the
  earlier fix comes out in that change unless it is proven on its own. Unmeasured is not proven.
- A package is fully self-contained and packages all features of its program.
- A package fixes all its warnings, at build and at run time; one only upstream can fix is traced
  to the upstream fix and named in the design notes.
- What differs from one delivery, machine or target to the next is declared once as data, or read
  from the machine where it can be. The code that uses it is written once for any value and names
  none.
- A test that uses one shared thing, such as a device, a lock or a fixed path or port, runs alone
  behind a lock. Every other test runs on as many workers as the free cores and memory allow, and
  a parallel run counts only once it gave the same result as the sequential one.
- A doc says only what the code cannot: a decision, a fact about an outside system, or a trap no
  check catches. It never repeats what the code, a check's message or a command's usage says, and
  never copies state such as counts, versions or what runs where: that is read at its source. A
  wrong line is deleted or fixed when seen.
- A limit goes into the docs only after it was tried on a real machine and failed, with what was
  tried; a limit nobody tried is work, not documentation.
- An open point is written as the question that is open, never as an errand: no line about a person
  asking, waiting on or confirming something with someone else.
- Nothing that exists only on your own machine goes into the project, or into an issue, a pull
  request or a comment on one: no personal names, addresses, machines, hardware, paths, tools or
  habits.
- Never hide an error. Read a result from the check's own exit code.
- Scratch work goes in `.devshell/work/`, one folder per job, removed when the work lands.

## Improve these rules

These rules grow with the work. A rule for this project goes under This project below. A rule for
every repo goes to `Daaboulex/nix-packaging-standard` as an issue or a change, and reaches each
repo with the next release.

## This project

The dev shell, the test suite, the code style and the steps for a new backend, CPU or sensor chip
are in [docs/development.md](docs/development.md).

### Workflow

1. Fork the repo and create a feature branch (`feat/my-feature` or `fix/my-bug`)
2. Make your changes
3. Run the full test suite (see [Testing](docs/development.md#testing)) -- coverage must stay at 100%
4. Run linting: `ruff check src/`
5. Run flake check: `nix flake check` (needs Nix)
6. Submit a PR against `main`

### Hardware code

Hardware-touching code (SMU driver, hwmon, topology) has higher review standards:

- **Test with mock sysfs.** Unit tests never need real hardware. Only the Ring B contract
  tests (`-m contract`, above) touch it
- **Range-check all SMU arguments** — CO values, PBO limits
- **Log every SMU write** — debug logging for hardware operations
- **Document the source** — cite ZenStates-Core, kernel driver docs, or AMD documentation
- **Safety: all SMU writes are volatile** — never modify BIOS/UEFI

### Commit Messages

Use [Conventional Commits](https://www.conventionalcommits.org/):

```text
feat(hwmon): add NCT6687 Super I/O support
fix(smu): correct slot mapping for harvested cores
docs: update hardware support table
test(tuner): add crash-during-hardening gap test
```

The scope names the area touched -- e.g. `tuner`, `smu`, `gui`, `engine`,
`backends`, `history`, `topology`, `tests`, `ci`, `nix`.

### Review Process

- Maintainer reviews all PRs
- Pre-commit hooks must pass (format, lint, markdown, spelling)
- All tests must pass in CI
- Hardware changes need mock sysfs tests — never "works on my machine"
- Safety-critical code (SMU writes, process management) gets extra scrutiny

## Project Rules

Rules no check catches. The decisions that shape the tuner, its recorded data and the GUI
are in [docs/design-rules.md](docs/design-rules.md).

### Changes

- The git history is edited, never removed. Work on the next version goes on the `testing`
  branch, and `main` stays the released line.
- A change gets one review, after the build.
- An architecture choice comes as two independent designs, the session's and a blind
  agent's, side by side in one report. The owner picks one or a merge, and the build
  follows that report.
- Fix what hardware proves, scoped to the die with evidence, or a defect that would hand
  the owner a wrong value, or an outcome class the engine does not capture. Every undervolt
  or clock limit the tuner applies is backed by a measurement.

### Tests

- A test that waits for another process waits on a marker that process writes, never on a
  time.
- A test reading CPU time from `/proc` allows a margin of several clock ticks: readings
  land a tick or two under the time used.
- A test that probes real hardware or the OS is safe by construction, never by trusting
  the test to behave.
- `sqlite3.Row` has no `.get`, and `in row` tests values, not keys. Ruff's unsafe fix for
  [SIM118](https://docs.astral.sh/ruff/rules/in-dict-keys/) therefore silently breaks Row
  code, and SIM401 after it writes `row.get`, which raises. SIM910 leaves a Row alone.

### Runs on a Test Machine

- A load run happens only on a machine where every hang kind resets itself.
- Before a run, save the full baseline, put the fast-failing checks first, and record what
  runs beside the test.
- Runs under an unstable PBO use their own home directory and database and never count as
  tuned values.
- A paused run resumes rather than restarts.
- After a freeze, read the previous boot's journal and the watchdog state before resuming.
- Every crash becomes engine resilience with a failing test first, in `src/` and
  `nix/module.nix`, never a script.
