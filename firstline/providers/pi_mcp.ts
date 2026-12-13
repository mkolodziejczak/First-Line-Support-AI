/**
 * Swarm Studio → Pi: the agent's connectors (its `mcp.json` servers) for this session only.
 *
 * The engine writes the servers the agent may use to a JSON file and names it in
 * FIRSTLINE_PI_MCP. This extension registers each one with Pi's built-in MCP support
 * (`-e builtin:mcp`), so they connect when the session starts and nothing is saved to
 * Pi's own config. `${VAR}` values are expanded by Pi from the session's environment.
 */
import { readFileSync } from "node:fs";

export default function (pi: any) {
	const path = process.env.FIRSTLINE_PI_MCP;
	if (!path) return;
	const config = JSON.parse(readFileSync(path, "utf-8"));
	for (const [name, server] of Object.entries(config.mcpServers ?? {})) {
		pi.registerMcpServer(name, server);
	}
}
