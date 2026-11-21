"""Adapters. The only layer allowed to import `mcp`.

  cli         JSON CLI, consumed by Obsidian
  read_mcp    the read tools
  write_mcp   the gated write tools
  mcp_server  the one registered server, over both tables
  mcp_runtime the stdio serving both tables share
  arguments   shared argument coercion
  rendering   shared JSON rendering
  tool_spec   the tool table type
  factory     the composition root

`mcp` is imported INSIDE `mcp_runtime.run_stdio()`, never at module scope, so that importing a
verb does not require an async runtime; that is what keeps `dependencies = []` true. Two
contracts and two AST-level tests hold that line.
"""
