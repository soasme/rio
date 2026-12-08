"""Rio: run agent CLIs headless with Small Python codemode over MCP and ACP.

- ``rio.tools`` runs the Small Python codemode tool.
- ``rio.cmd`` runs asynchronous ``/rio/cmd/<id>`` command jobs.
- ``rio.shellenv`` filters environment variables passed to ``/rio/cmd/`` subprocesses.
- ``rio.hooks`` runs user-configured ``pre_cmd`` / ``post_cmd`` / ``pre_mcp`` / ``post_mcp`` hooks.
- ``rio.snapshots`` stores git-safe out-of-repo workspace snapshots with conflict-checked rollback.
- ``rio.inbox`` implements steering and live MCP events (``/rio/inbox/``, ``rio steer``).
- ``rio.extensions`` provides Rio's stable Extension API (v1) for workflows, tools, VFS, and hooks.
- ``rio.vfs`` backs ``open('/rio/...')`` progressive disclosure, async commands, and MCP RPC.
- ``rio.mcp`` serves codemode, MCP Tasks, and MCP Skills over stdio MCP.
- ``rio.mcp_client`` connects external stdio and Streamable HTTP MCP servers.
- ``rio.mcp_oauth`` implements MCP OAuth Client Credentials (including ``private_key_jwt``).
- ``rio.mcp_tasks`` implements the MCP Tasks extension (``io.modelcontextprotocol/tasks``).
- ``rio.mcp_skills`` implements the MCP Skills extension (``io.modelcontextprotocol/skills``).
- ``rio.acp`` serves Agent Client Protocol v1 over stdio JSON-RPC.
- ``rio.agents`` builds the headless command for each agent CLI.
- ``rio.cli`` runs tasks, serves MCP, and serves ACP.
"""
