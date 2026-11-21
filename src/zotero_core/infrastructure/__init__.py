"""The adapters: the sqlite and HTTP reads, the two write transports, the journal and the Zotero
probe.

Read sources, in the order they are trusted:
  sqlite    items, duplicates, annotations, collections, libraries, search -- the catalogue itself
  http      bridge (live window state), bbt (citekeys), papers (paper metadata from the web)

Every sqlite read opens the database read-only and REPORTS WHICH MODE SERVED IT
(`sqlite.connect.open_readonly`): with Zotero running, `mode=ro` can fail on Zotero's
lock and `immutable=1` answers from the main file alone, without the WAL, instead. A
caller that cannot tell those apart cannot know whether it just read the present or the
recent past.
"""
