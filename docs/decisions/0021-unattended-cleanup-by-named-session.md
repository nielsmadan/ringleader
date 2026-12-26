# 0021: Clean up unattended only the sessions the caller names

## Context

A program that starts agent sessions wants to clean up after itself daily, with nobody watching.
Its sessions share a store with the user's own, often in the same project folders. The existing
paths assume a person: `rl triage` scans every transcript, the skill asks about each session, and
`rl roundup` deletes tiny and stale sessions wherever they are.

## Decision

- **The caller passes exact session IDs.** `rl cleanup` has no selector for a project, folder or
  age, and an unusable list is an error. A session that is not listed is not opened, so the normal
  scan cannot be used: sources implement `NamedDiscoverySource` and find a session by file name.
- **An outcome belongs to exact content.** It is stored on the thread with the fingerprint of the
  file that was read (device, inode, size, mtime and ctime). Any later write voids it.
- **Judging and acting are separate commands.** An agent or a person judges with `read` and
  `record`; `apply` needs neither a model nor the session text. Actions go through
  `decisions.execute`, with a `guard` that repeats every check inside the registry transaction.
- **Deleting is a separate switch, off by default,** and archive purges, compaction and handoff
  exports are out of reach of this mode.
- **An unknown answer means leave it.** That covers presence, a second file with the same ID and a
  symbolic link. Cursor's hooks do not report every open session, so its silence proves nothing.
- **Exclusion is a separate, global list matched by path.** A session's own header cannot say it
  is excluded, because reading it is what must not happen. The registry adds what it
  knows without opening anything: which sessions are forks of an excluded one, where an archived
  session came from, and which file holds a session whose name shows another ID. The format is
  shared with Slimetrail and Slugline so one file can serve all three.

## Consequences

- A caller must know the IDs of the sessions it started.
- An outcome does not survive a copy or a restore of the file, and the session is judged again.
- Forks and children with their own ID must be named in either list, except that a fork ringleader
  made of an excluded session is excluded with it.
- Features that hand whole stores to another tool pass the expanded exclusion list (`exclusions.full_list()`,
  widened with `exclusions.expand_for_tool()` where the tool does not derive subagent folders or UUID refs
  from `.jsonl` paths) and refuse older tool versions that do not support it. Slimetrail 0.5.0+ takes the
  list via `--exclude-file` on every search, detached index build and `forget` run, so transcript search
  and `rl resume --content` work while a list is in use.

## Alternatives considered

- **Matching by project or folder.** It would catch the user's own sessions in the same checkout.
- **Extending `rl roundup` with a filter.** It scans everything first and deletes by design.
