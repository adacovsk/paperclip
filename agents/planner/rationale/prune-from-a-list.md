# Why the prune starts from a list

**Justifies:** *Start from the list, not from the index* (Run step 7)

The prune used to be "read each front and look at its paths' history", over a couple of hundred
fronts. Fires did a part of it and moved on. A count after one of them found sixteen fronts
still indexed although a PR with the front's own title had merged before that fire's prune.

The operator also lands work directly: one branch that fixes a dozen issues, with no task and no
section number. Most of one intake batch was fixed that way within hours of being written
up, and stayed on the roadmap as open work.

Both leave a mark that a script can read: the PR's title, or the issue closed as completed. An
issue is the weaker mark. One issue can feed two fronts and be closed with the first, which is why
those fronts are listed as `CHECK` and not `LANDED`.
