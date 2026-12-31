# Developing CoreCycler

## Quick Start

### NixOS (recommended)

```bash
git clone https://github.com/Daaboulex/linux-corecycler.git
cd linux-corecycler
nix develop                  # ruff, nixfmt, pre-commit hooks
ruff check src/              # the Python lint gate

# The suite runs in the package build's own environment (the dev shell has no Python):
nix develop '.#packages.x86_64-linux.default' --command python scripts/fit.py -- -m 'not slow'
```

### Other Distros

```bash
git clone https://github.com/Daaboulex/linux-corecycler.git
cd linux-corecycler
python3 -m venv .venv && source .venv/bin/activate   # PEP 668: system pip is managed
pip install -e ".[dev]" pytest-cov pytest-xdist
python scripts/fit.py -- tests/ -v
```

`pip install -e ".[dev]"` installs PySide6, pytest, ruff and hypothesis. The `dev` extra
lacks pytest-cov and pytest-xdist, which the gate below needs, so they are installed by name.
bubblewrap comes from the distribution's packages.

## Testing

### Running Tests

Prefix each with `nix develop '.#packages.x86_64-linux.default' --command` on NixOS.

```bash
# Everything the gate runs
python scripts/fit.py -- -m "not slow" --cov=corecycler --cov-report=term --cov-fail-under=100

# Specific module
python scripts/fit.py -- tests/test_smu_commands.py -v

# What is missing coverage
python scripts/fit.py -- -m "not slow" --cov=corecycler --cov-report=term-missing
```

The suite runs only inside a cell (`scripts/cell.py`): a bubblewrap sandbox with its own PID
namespace, a read-only root, a fresh home, no `/sys`, a minimal `/dev`, no network and nothing
the user reaches through a group, such as the SMU mailbox, the sysrq trigger or i2c. `fit.py`
starts every step in one; `pytest` started any other way refuses to run and names what it can
still reach. A contract test (`-m contract`) names the grants it needs, and a cell runs it only
when given every one, so a test that needs real hardware never runs among the others, and a cell
given grants runs nothing but those contract tests:

```bash
# Probes of this machine: /sys read-only, the SMU mailbox the driver opens read-only
python scripts/fit.py --grant sys --grant smu -- -m contract tests/test_hardware_contracts.py

# The packaged stress tools, on one worker under the shared heavy-test lock it takes itself
python scripts/fit.py --grant tools -- -m contract
```

The containment, MSR and dmidecode probes need the session's systemd, raw MSR access or root,
which no cell gives, so they do not run.

**Line coverage may never drop below 100%** -- the package build enforces it, so a new
branch without a test fails the build, not review.

### Test Requirements

- **All new code must have tests.** No exceptions.
- **All existing tests must pass.** Run the full suite before submitting.
- **Test the behavior, not the implementation.** Assert outcomes, not internal state.
- **Use existing fixtures.** See `tests/conftest.py` for topology
  builders, mock SMU sysfs, and backend mocks.

### Proving a change

A change to what the tool does is proven in four steps:

- **The rule is written down.** `tests/requirements.toml` holds every rule of the tool as
  one sentence with an id. A test names the rule it proves with `@pytest.mark.req("ID")`.
  A commit message may name rules on a `Req:` line, and the `commit-req` hook refuses an id
  the list does not hold.
- **The new test fails first.** It is run against the code before the change and has to
  fail there. A test that passes on the old code proves nothing about the new.
- **A wrong version is caught.** `python scripts/mutate.py --staged` changes each line
  added since its last passing run a little and reports every change no test notices. A
  run takes about a day, so `testing` takes commits without one, and `main` moves only
  with one: the `mutation-stamp` hook refuses a push to `main` that changes Python under
  `src/` or `scripts/` without a passing run for exactly the pushed tree. pre-commit
  checks one branch of a push, so `main` is pushed by itself. A line that survives gets
  a test, or goes when nothing needs it. A change that no test could ever tell from the
  line is marked there with the reason, in the form `python scripts/mutate.py --help`
  shows. Named with `--tests`, every test file but `tests/test_tuner_futures.py` spares
  its long walks before the first line is judged. The result is only stricter: what the
  walks alone would notice survives and gets a test of its own. A test of `scripts/fit.py`,
  its plugin or `scripts/mutate.py` loads the script by its path under its own name: the
  runner has its own copy loaded, and with that one every changed line would survive.
- **Nothing else moved.** The whole suite runs before and after the change and the two
  results are compared test by test. The only differences allowed are the new tests.

A decision that shapes the tool gets a short file `docs/decision-*.md` that says what was
decided and why.

### PySide6 in the suite

The GUI tests import `PySide6.QtWidgets` and need the real package, a dependency that
`pip install -e ".[dev]"` installs.

### Property-Based Tests (Hypothesis)

The explorer in `tests/test_tuner_futures.py` drives the tuner's state machine
(`tuner/machine/`) against the fake world in `tests/_tuner_world.py`. It walks every
future of a small CPU within a fault budget, and random futures that
[Hypothesis](https://hypothesis.readthedocs.io/) generates. After every step the world
checks its rules, among them:

- A CO write lands on a core the session owns, inside `[max_offset, 0]`
- No core is tested at or past its fail bound, and a fail bound never loosens
- A test runs only on the setup the session started on
- A completed session's values pass together, and no core sits past its true edge
- Every future comes to rest

The explorer's model of the program matches the live code exactly. Its model of the hardware
is a hypothesis: measurements widen it, and it is never fitted to one CPU.

To run: `python scripts/fit.py -- tests/test_tuner_futures.py -m "not slow" -v`. Without the marker filter
the deeper fault budget runs too, sized by `TUNER_FUTURES_FAULTS` and `TUNER_FUTURES_CAP`.
`TUNER_FUZZ_EXAMPLES` sets how many random futures run. `TUNER_WALK_PROCESSES` sets how many
processes one walk spreads over; walks share the cores in slots of that size, so a lower number
runs more walks side by side.

### Adding Tests for New CPU Generations

1. Add a mock `/proc/cpuinfo` string to `tests/conftest.py` using `_gen_cpuinfo()`
2. Add generation detection test to `tests/test_smu_commands.py::TestDetectGeneration`
3. Add CO encoding round-trip test if the generation has CO support
4. If the generation has unique behavior (different SMU addresses,
   harvested cores), add a dedicated test

## Code Style

### Python

- **Python 3.14+** required
- **Ruff** lints and formats, configured in `pyproject.toml`. The pre-commit hooks run
  `ruff check --fix` and `ruff format`
- Line length: 120 characters
- Type hints on function signatures. Ruff does not check them, and some older functions
  lack them
- Dataclasses with `slots=True` for data structures
- `StrEnum` where the value is stored or compared as a string (tuner phases, outcomes);
  plain `Enum` elsewhere
- No comments unless explaining *why* (not *what*)

### Nix

- `nixfmt` for formatting (enforced by pre-commit)
- `lib.mkOption` not `with lib;`
- Flake check must pass: `nix flake check`

## Adding a Stress Test Backend

CoreCycler uses a backend registry. Adding a new backend is 6 steps:

1. Create `src/corecycler/engine/backends/<name>.py`
2. Subclass `StressBackend` from `base.py` and implement:
   - `get_command(config, work_dir) -> list[str]` — build the
     command line (`self.require_binary()` gives the resolved path)
   - `findings(output, work_dir) -> tuple[LaneSignal, ...]`: map the tool's own text
     (its output, plus any results file it keeps in `work_dir`) to typed `Outcome`s
     through a `FindingTable` and `scan()`. Exit statuses, CPU time, kernel events and
     the final verdict are the Supervisor's job, never the backend's
   - `get_supported_modes() -> list[StressMode]` — SSE, AVX, AVX2, etc.
3. Add `@register_backend("display-name")` decorator
4. Import the module in `load_all()` in `src/corecycler/engine/backends/__init__.py`.
   Nothing else imports it, so without this line it never registers
5. Add a matching `ExternalTool` entry to `TOOLS` in `src/corecycler/config/tools.py`, the
   one place a binary is located ([why](installation.md#where-corecycler-looks-for-a-backend))
6. Add the key to the backend set pinned in `_pin_external_tool_discovery()` in
   `tests/contract_inventory.py`. The `external-tool-discovery` contract fails until the
   registry, `TOOLS` and that set agree

Once `load_all()` registers it, the GUI's backend lists show it. No GUI file changes.

See `src/corecycler/engine/backends/mprime.py` for a reference implementation.

## Hardware

The rules for hardware-touching code are in [CONTRIBUTING.md](../CONTRIBUTING.md#hardware-code).

### Driver pins

Each out-of-tree driver is pinned in its recipe under `nix/` (`rev` and `hash`), and both the
NixOS drivers module and the other-distro steps in the install guide build that commit. A pin
moves to a newer upstream commit only when the change between them is small, keeps the
driver's behaviour, and adds safety or stability. Before it lands, the x86 `kernel-modules`
check builds it against nixpkgs' default and latest kernels.

### Adding Support for a New CPU

1. Add `CPUGeneration` enum value in `src/corecycler/smu/commands.py`
2. Add `SMUCommandSet` entry in `COMMAND_SETS` with correct opcodes
3. Add its family and model range to `_MODEL_TABLE`. Only a name-based adjustment goes in
   `detect_generation()`
4. Add test fixture in `tests/conftest.py`
5. Add parametrized detection test in `tests/test_smu_commands.py`
6. If encoding differs, update `encode_co_arg()` / `decode_co_arg()`

### Adding a Super I/O Chip

1. A Nuvoton (`nct6`) or ITE (`it8`) chip is read already. Add a new Super I/O family's name
   prefix to `SUPERIO_FAMILIES` in `src/corecycler/monitor/hwmon.py`, and a board chip that
   is not Super I/O (an embedded controller, a WMI interface) to `BOARD_CHIPS`
2. If the Vcore input is not `in0`, the label-scanning code handles it automatically
3. If the chip needs a new kernel module, add its switch to `nix/drivers.nix`: loaded by name
   for an in-tree one, built from a pinned recipe under `nix/` for an out-of-tree one
4. Add a test in `tests/test_sensors.py`
