# Decision: the final values are milder than the ones that passed

A finished session does not leave the values that passed on the cores. It sets each core
some counts milder, never above 0: the safety margin, a setting. The session keeps
working with the tested values, and the margin is taken off in one place, where a value
leaves it. So Validate, Both mode and a new session start from the tested values, and no
number of validations adds the margin up.

Why: an undervolted core does not fail always below a limit and never above it. It fails
by chance, more often with each count deeper. In a recorded session each count deeper
failed about 1.75 times as often, 1.5 to 2 fitting nearly as well. A value can pass every
test and still fail once in a few hours. The rule tests could not show this, since their
simulated cores have one sharp limit.

What was compared, on simulated CPUs of 8 cores that fail 1.75 times as often with each
count, always under a stress load:

| Change | Tuning time | Hours between errors |
|---|---|---|
| none | 25 h | 3 |
| every test four times as long | 79 h | 10 |
| a whole day of endurance | 245 h | 39 |
| 3 counts milder | 25 h | 14 |
| 5 counts milder | 25 h | 42 |
| 8 counts milder | 25 h | 205 |

Testing deep and setting milder gives more proof for each hour than longer tests, because
an hour without an error at a deeper value is worth many hours at a milder one. 5 counts
make the time between errors 16 times as long, from 2 or 3 hours to about 40: as much as a
whole day of endurance, for no time at all. That holds with 8 and with 16 cores, and for a
CPU limited by one core at a time as for one limited by all cores at once. With a factor of
1.5 the same 5 counts give 17 hours, with 3 about 1000. The hours compare the rows with
each other; they are no promise for a CPU.

A margin worked out from the session's own failures was tried too. It cost as many counts
and did worse on the weakest CPUs, since a session holds few failures for each core.

A session stored before the setting existed left its tested values on the cores, and reads
as one with a margin of 0. A session made from it, by Both mode, Continue or Restart, keeps
that 0; a new session has the margin.
