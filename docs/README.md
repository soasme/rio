# Rio documentation

Rio runs coding agent CLIs headless with Small Python codemode over MCP, official MCP extensions (`ext-auth`, `ext-tasks`, `ext-skills`), and an ACP v1 server for editors.

Published site: [soasme.github.io/rio](https://soasme.github.io/rio/)

## Tutorials

- [Run your first task](tutorials/first-task.md)

## Reference

- [Command-line interface](reference/cli.md)
- [Agent CLIs](reference/agents.md)
- [Configuration](reference/configuration.md)

## Protocols

- [Open Agent File System (OAFS v1)](protocols/oafs.md)
- [Small Python codemode](protocols/codemode.md)
- [MCP extensions](protocols/mcp-extensions.md)
- [ACP v1 (Editors)](protocols/acp.md)
- [Extensions API (v1)](protocols/extensions.md)

## Explanation & Verification

- [Architecture](explanation/architecture.md)
- [Formal verification (Temporal Typing & Lean 4)](verification/formal.md)
- [Evaluations](../evals/README.md)

## Packages

- [rio.cli](../src/rio/cli/README.md): task startup, MCP/ACP serving, and command dispatch.
