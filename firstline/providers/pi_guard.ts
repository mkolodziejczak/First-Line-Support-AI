/**
 * Swarm Studio → Pi: the limits Claude Code, Codex and Copilot apply themselves, applied to Pi.
 *
 * Pi runs every tool call without asking, so this extension checks each one against the
 * session's rules (JSON in FIRSTLINE_PI_GUARD, written by the engine) and blocks what the agent
 * may not do:
 *
 * - tools: only the ones the agent has (Pi's default tool set does not slip past it);
 * - shell: "any", "none", or "prefixes": only commands starting with an allowed prefix
 *   (`Bash(swarm:*)` → `swarm`), and nothing chained, piped, substituted or redirected,
 *   so `swarm … && rm -rf …` is blocked as a whole;
 * - writes: write and edit only inside the allowed folders (workspace, home, run folder).
 *
 * A blocked call reaches the model as an error with the reason, as a refused permission
 * does on the other coding agents.
 */
import { readFileSync } from "node:fs";
import { isAbsolute, relative, resolve } from "node:path";

type Guard = {
	tools?: string[] | null; // Pi tool names allowed (null = no limit)
	shell?: "any" | "none" | "prefixes";
	prefixes?: string[];
	write_roots?: string[] | null; // null = anywhere
};

function load(): Guard | null {
	const raw = process.env.FIRSTLINE_PI_GUARD;
	if (!raw) return null;
	try {
		return JSON.parse(raw.trim().startsWith("{") ? raw : readFileSync(raw, "utf-8"));
	} catch {
		return { tools: [], shell: "none", write_roots: [] }; // unreadable rules: allow nothing
	}
}

/** Shell operators outside quotes: anything that could run a second command or write a file. */
function chained(command: string): boolean {
	let quote: string | null = null;
	for (let i = 0; i < command.length; i++) {
		const c = command[i];
		if (quote) {
			if (c === quote) quote = null;
			else if (quote === '"' && (c === "`" || (c === "$" && command[i + 1] === "("))) return true;
			continue;
		}
		if (c === "'" || c === '"') quote = c;
		else if (";&|<>`\n\r".includes(c) || (c === "$" && command[i + 1] === "(")) return true;
	}
	return false;
}

function inside(path: string, roots: string[], cwd: string): boolean {
	const target = resolve(cwd, path);
	const norm = (p: string) => (process.platform === "win32" ? p.toLowerCase() : p);
	return roots.some((root) => {
		const rel = relative(norm(resolve(root)), norm(target));
		return rel === "" || (!rel.startsWith("..") && !isAbsolute(rel));
	});
}

export default function (pi: any) {
	const guard = load();
	if (!guard) return;
	pi.on("tool_call", async (event: any, ctx: any) => {
		const tool = String(event.toolName ?? "");
		const input = event.input ?? {};
		const cwd = ctx?.cwd ?? process.cwd();
		const builtin = ["read", "bash", "edit", "write", "grep", "find", "ls"].includes(tool);
		if (builtin && guard.tools && !guard.tools.includes(tool)) {
			return { block: true, reason: `Permission denied: this agent may not use ${tool}.` };
		}
		if (tool === "bash") {
			const command = String(input.command ?? "").trim();
			if (guard.shell === "none") return { block: true, reason: "Permission denied: this agent has no shell." };
			if (guard.shell === "prefixes") {
				const ok = (guard.prefixes ?? []).some((p) => command === p || command.startsWith(p + " "));
				if (!ok || chained(command)) {
					return { block: true, reason: `Permission denied: this agent's shell runs only ${(guard.prefixes ?? []).map((p) => `\`${p} …\``).join(", ")}, one command at a time.` };
				}
			}
		}
		if ((tool === "write" || tool === "edit") && guard.write_roots) {
			const path = String(input.path ?? input.file_path ?? "");
			if (!path || !inside(path, guard.write_roots, cwd)) {
				return { block: true, reason: `Permission denied: ${path || "that file"} is outside the folders this agent may write.` };
			}
		}
		return undefined;
	});
}
