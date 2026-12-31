# Decision: a core another program wrote is not overwritten

The tuner reads every core's Curve Optimizer value when a test starts, when it ends and
before it writes the final values. A value it did not write, or a core it cannot read,
pauses the session at once. A test it turns up in is not judged and stays owed; no bound,
best value or count moves and nothing is retried.

When the tuner puts cores back by itself, at a pause, a close or a database failure, it
reads each core first and writes only the cores that read as they should: the value the
tool last wrote there in this boot, in any session, or, where it wrote none, the first
one the session read there in this boot. A core that holds another value is left as found
and recorded.

Why: a pass or a fail counts for the value under test only while that value is on the
core. A value from somewhere else proves nothing about the session's own. Writing over it
would also destroy the one piece of evidence that shows what happened, and undo a change
the user may have made on purpose.

Going on is the user's call. Resume in the tab asks first, and
`corecycler resume SESSION_ID --take-back` does the same headless; both write the
session's values again and run the owed test. They work only in the boot the session
wrote its values in, because after a reboot the BIOS values are back and nothing of the
session is left to take back. Continue under a changed setup asks the same way when
another program wrote a core, and Validate asks before it writes over a value its
completed session did not leave on a core.

A machine check counts by who put its value on the core. Where the tuner's journal shows
its own value there at that moment, it fails that value, in the same boot and after a
restart, whatever another program wrote later. Where the tuner had read another value
there, another program's or the one the BIOS set, it fails none and the log names it as
not judged. In the same boot that record pauses nothing by itself: the other program's
write does, for as long as it stands. After a restart the session pauses and names the
core. The number alone decides nothing: a value another program wrote is not the tuner's
because the tuner once tested the same number. A machine check on a core the session does
not tune pauses the session whatever value that core holds, because the tuner watches for
no other program's writes there.

When the database fails, the tuner sends its cores to stock and notes in a small file
when, and after the write back which cores it read back at stock. A core the CPU refused,
one whose write was acknowledged and could not be read back and one another program had
written are not in that note, so in the same boot a machine check there counts against
the value the journal last holds. A Resume asked while the database still cannot be
written does nothing: it says the session is not resumed and why, and the cores, the note
and the stored session stay as they were. That holds for every Resume, the re-engage of a
quarantined session and one that ends the session after repeated crashes included: it
reads everything first, decides once and stores that before it writes a core. Only the
resume an Abort runs is different, since an Abort must reach the cores without the
database: it sends every core that still holds the tuner's value to stock. A Resume used
to send the cores to stock again and write a new note, which forgot a failed test after a
reboot and wrote 0 over values the BIOS had set in a later boot. A Resume that cannot
read the session, its CO journal or the note does nothing either: without them it does not
know whose value a core holds. A later failure before the session is stored again writes a
new note with its own time and cores; that a test had failed carries over into it. Open: the note holds one boot and one time. A machine check from between two such
failures counts against the value the journal last holds, and when a reboot lies between
them the next resume does not read that a test had failed, so that
value is tested again; a refused Resume writes no note, so this needs an Abort whose own
store fails. An Abort whose
resume could not be stored ends the session without a failed test at stock the database had
lost, in the same boot too: no event tells of it, and a later Resume tests that core at
stock again. Open: a value the
tuner read while the database was down is kept
only by the running process. When that process ends before the database is back, a machine
check from that time is placed as if that reading had never been taken: at the value the
journal last holds, or at stock. Open: after a restart, every machine check of a boot
whose database had failed counts as one at stock, also one at the tuner's own value from
before the failure or on a core whose write back was refused.

This holds for the machine checks the tuner reads from the kernel log between tests and
at a resume. One that a test's own report carries is judged at the value the test ran
its core at. Open: in the first minutes after a start, such a record on a core that is
not under test is judged at stock, though the value the BIOS had set may have caused it.

The kernel can log a machine check up to one poll interval after it happened. Where the
core held more than one value in that span, the latest one off stock takes the check,
whoever wrote it. A write the tuner never read is invisible to it, so a machine check
logged before the tuner first read another program's value counts against the tuner's
own. That can cost a tuning step and cannot credit a value. After a restart, a machine
check with no known moment on a core that held another program's value when its boot
ended is not judged either.

A suspend can reset the CPU. A core that afterwards reads the value the boot set, or 0,
was reset by it, and the tuner writes that core again. Any other value is another
program's, as without a suspend.

A write of the tuner's own that the CPU refused or stored as another value leaves nothing
of another program's there, so that core is written back.

The Curve Shaper of a session that proves CO and Shaper together follows the same rules.
A table that is neither the session's own nor 0 is left as found and recorded, and the
session stays paused until the Shaper is put back or the user continues. An abort the
user asks for writes 0 over it, as it writes every owned core.

A core that cannot be read at a pause gets its boot value written back: nothing shows
another program touched it, and the boot value is the safe side. The driver sends that
write without a reading first, the one case
[it allows](decision-read-before-write.md), and the core counts as put back only when it
then reads the boot value. Otherwise the session records that the core could not be
written back and that its value is unknown.

The two readings are a limit, not a proof: a value another program changes and puts back
while a test runs is in neither reading and is not seen. A result therefore counts on the
condition that nothing else writes Curve Optimizer values while a session runs.
