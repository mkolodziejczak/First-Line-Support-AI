/**
 * Swarm Studio → Pi: the team's roles as subagents, under the same rules as the session.
 *
 * The engine writes the team to a JSON file named in FIRSTLINE_PI_TEAM (each role's brief, its
 * Pi tools and its guard rules). The `subagent` tool runs a role as its own `pi` process,
 * started like the session itself: no other extensions, the guard (pi_guard.ts) with the
 * role's rules, and the agent's connectors when the role's tools reach them. Several roles
 * run at once with `tasks`.
 */
import { spawn } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, join } from "node:path";

type Role = { description?: string; instructions?: string; tools: string[]; guard: unknown; mcp: boolean };
type Team = { roles: Record<string, Role>; model?: string; extensions: { guard: string; mcp?: string } };
type Outcome = { agent: string; ok: boolean; text: string };

function loadTeam(): Team | null {
	const path = process.env.FIRSTLINE_PI_TEAM;
	if (!path || !existsSync(path)) return null;
	return JSON.parse(readFileSync(path, "utf-8"));
}

/** The same `pi` this session runs on (Windows: node + the CLI script). */
function piCommand(args: string[]): { command: string; args: string[] } {
	const script = process.argv[1];
	if (script && existsSync(script)) return { command: process.execPath, args: [script, ...args] };
	if (!/^(node|bun)(\.exe)?$/i.test(basename(process.execPath))) return { command: process.execPath, args };
	return { command: "pi", args };
}

function lastText(messages: any[]): string {
	for (let i = messages.length - 1; i >= 0; i--) {
		const m = messages[i];
		if (m?.role !== "assistant") continue;
		for (const part of m.content ?? []) if (part?.type === "text" && part.text) return part.text;
	}
	return "";
}

async function runRole(team: Team, id: string, task: string, cwd: string, signal?: AbortSignal): Promise<Outcome> {
	const role = team.roles[id];
	if (!role) return { agent: id, ok: false, text: `Unknown role "${id}". Roles: ${Object.keys(team.roles).join(", ")}.` };
	const dir = mkdtempSync(join(tmpdir(), "swarm-pi-role-"));
	const prompt = join(dir, "brief.md");
	writeFileSync(prompt, role.instructions ?? "", "utf-8");
	const args = ["--mode", "json", "-p", "--no-session", "--no-extensions", "-e", team.extensions.guard];
	if (role.mcp && team.extensions.mcp) args.push("-e", "builtin:mcp", "-e", team.extensions.mcp);
	if (team.model) args.push("--model", team.model);
	args.push(...(role.tools.length ? ["--tools", role.tools.join(",")] : ["--no-tools"]));
	args.push("--append-system-prompt", prompt, `Task: ${task}`);
	const env = { ...process.env, FIRSTLINE_PI_GUARD: JSON.stringify(role.guard) };
	if (!role.mcp) delete env.FIRSTLINE_PI_MCP;
	const messages: any[] = [];
	let stopError = "";
	try {
		const code = await new Promise<number>((resolve) => {
			const inv = piCommand(args);
			const proc = spawn(inv.command, inv.args, { cwd, env, shell: false, stdio: ["ignore", "pipe", "pipe"] });
			let buf = "";
			const line = (l: string) => {
				if (!l.trim()) return;
				let ev: any;
				try { ev = JSON.parse(l); } catch { return; }
				if (ev.type === "message_end" && ev.message) {
					messages.push(ev.message);
					if (ev.message.stopReason === "error") stopError = ev.message.errorMessage || "the model call failed";
				}
			};
			proc.stdout.on("data", (d) => { buf += d.toString(); const ls = buf.split("\n"); buf = ls.pop() ?? ""; ls.forEach(line); });
			proc.on("close", (c) => { if (buf.trim()) line(buf); resolve(c ?? 0); });
			proc.on("error", () => resolve(1));
			signal?.addEventListener("abort", () => proc.kill(), { once: true });
		});
		const text = stopError || lastText(messages) || "(no answer)";
		return { agent: id, ok: code === 0 && !stopError, text };
	} finally {
		rmSync(dir, { recursive: true, force: true });
	}
}

export default function (pi: any) {
	const team = loadTeam();
	if (!team || !Object.keys(team.roles).length) return;
	const names = Object.entries(team.roles).map(([id, r]) => `${id}${r.description ? ` (${r.description})` : ""}`).join("; ");
	pi.registerTool({
		name: "subagent",
		label: "Subagent",
		description: `Hand a task to one of your team's roles, which works on it on its own and returns its answer. Roles: ${names}. ` +
			"Give `agent` and `task`, or `tasks: [{agent, task}, …]` to run several roles at once.",
		parameters: {
			type: "object",
			properties: {
				agent: { type: "string", description: "The role's id" },
				task: { type: "string", description: "What the role should do and what to return" },
				tasks: { type: "array", items: { type: "object", properties: { agent: { type: "string" }, task: { type: "string" } }, required: ["agent", "task"] } },
			},
		},
		async execute(_id: string, params: any, signal: AbortSignal | undefined, _onUpdate: unknown, ctx: any) {
			const cwd = ctx?.cwd ?? process.cwd();
			const jobs: { agent: string; task: string }[] = Array.isArray(params?.tasks) && params.tasks.length
				? params.tasks : params?.agent ? [{ agent: params.agent, task: params.task ?? "" }] : [];
			if (!jobs.length) throw new Error("Give `agent` and `task`, or `tasks`.");
			const results = await Promise.all(jobs.map((j) => runRole(team, String(j.agent), String(j.task), cwd, signal)));
			const text = results.length === 1 ? results[0].text : results.map((r) => `## ${r.agent}${r.ok ? "" : " (failed)"}\n${r.text}`).join("\n\n");
			if (results.every((r) => !r.ok)) throw new Error(text);
			return { content: [{ type: "text", text }], details: { results } };
		},
	});
}
