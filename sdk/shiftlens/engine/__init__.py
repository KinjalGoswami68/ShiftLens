"""
The ShiftLens detection engine: the same code on the hosted server (Postgres) and, from 0.3.0,
in local mode on the developer's machine (SQLite). Importing it needs numpy; the base
`shiftlens` client does not import it.

  detector    kNN distance, threshold, CUSUMs, baseline stats
  learning    when a bot's baseline is ready
  quality     day-1 checks (no baseline needed)
  versions    the group check for a new prompt_version / model_version
  incidents   the incident state machine (one incident per problem, at most 3 messages)
  pipeline    one answer, start to finish, through a storage interface
"""
