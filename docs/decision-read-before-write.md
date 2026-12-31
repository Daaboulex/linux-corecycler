# Decision: no Curve Optimizer write without a read

On every CPU generation the driver reads a core before it writes it, and writes nothing
to a core that gives no reading. An answer outside the range the firmware accepts is not
a reading. When the driver starts it reads the lowest core once; if that read fails,
per-core Curve Optimizer is refused with the reason, and the core map stays for the
sensors.

One write needs no reading first: sending a core back, to the value it held before the
tool touched it or to 0. No reading could change what goes back, and leaving a tested
value on a core that has stopped answering is the worse outcome. That write is proven
after it instead: it counts only when the core then reads the value. A core that does not
is reported with its value unknown, never as put back.

A write to all cores is proven the same way, on every core the topology names. One core
that reads another value, or gives no reading, makes the whole write unproven and is
named, whatever the SMU acknowledged.

The Curve Shaper follows the same rule as one table. It is read before a table is
written, and a Curve Shaper that gives no reading gets no write. Sending it back, to the
table it held before the tool touched it or to 0 on every band, needs no reading first
and counts only when it then reads that table.

Why: two reported machines answer every read with a value no offset can hold (600 in
PR #21, 525 in issue #25) while they accept writes. A tool that cannot read back cannot
tell what it set, whether the value held, or what to put back. The first version of this
guard was a switch for one generation, and the next odd firmware turned up on another.
One rule for every generation needs no list of exceptions.
