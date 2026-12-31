# Decision: no tuning without write permission

The tuning driver refuses every command at once when it is not given `--write`. It opens
nothing and says that nothing was read, written or started.

Why: a session that runs without writing tests the values the BIOS set and stores the
results as proof of values it never applied. Every pass after that is false.

A trial run stays possible as its own mode, `--simulate`. It reads the SMU and never
writes it, keeps its database in a temporary directory that is deleted at the end and
labels every line simulated, so nothing it stores can be taken for a real result.
