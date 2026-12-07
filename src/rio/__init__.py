"""Rio: run agent CLIs headless with Small Python codemode over MCP and ACP.

- ``rio.tools`` runs the Small Python codemode tool.
- ``rio.mcp`` serves it over stdio MCP.
- ``rio.mcp_client`` connects external stdio and Streamable HTTP MCP servers.
- ``rio.acp`` serves Agent Client Protocol v1 over stdio JSON-RPC.
- ``rio.agents`` builds the headless command for each agent CLI.
- ``rio.cli`` runs tasks, serves MCP, and serves ACP.
"""
