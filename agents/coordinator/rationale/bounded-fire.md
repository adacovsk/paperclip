# A fire is bounded

**Justifies:** *Steps 2b–2d are bounded, and nothing in a fire waits.* (Run step 2)

The run is killed at its adapter timeout, and a killed fire skips every step after the call it was in. The next fire starts cold, so the pipeline loses a whole beat.

The time goes to synchronous waits: the requeue, train-sync and merge-sweep scripts run back to back inside one Bash call, or a loop polls a publish process or a `verify-sem` slot for a single task. All of that work is retried by a later fire or the Dispatcher, so giving up on it costs little.
