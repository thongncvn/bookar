/**
 * pi extension for the convert step: the agent's only tools, and they all act inside the book's sandbox container.
 *
 *   BOOKAR_SANDBOX=<container> pi --no-extensions -e bookar/pi_sandbox.ts --tools sandbox_read,sandbox_write,sandbox_edit,sandbox_bash
 *
 * pi runs on the host with the book's directory as its cwd; that directory is mounted at /work in the container.
 * Paths under the cwd are mapped to /work; any other path is looked up in the container, where nothing of the host
 * exists. The tools have their own names so that if this file failed to load, no host tool would take their place.
 */
import { spawn } from "node:child_process";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { createBashTool, createEditTool, createReadTool, createWriteTool } from "@earendil-works/pi-coding-agent";

const BOX = process.env.BOOKAR_SANDBOX;
if (!BOX) throw new Error("BOOKAR_SANDBOX is not set");
const HOST = process.cwd();
const WORK = "/work";
const inBox = (p: string) => (p === HOST ? WORK : p.startsWith(HOST + "/") ? WORK + p.slice(HOST.length) : p);

function docker(args: string[], input?: string | Buffer): Promise<Buffer> {
	return new Promise((resolve, reject) => {
		const child = spawn("docker", args, { stdio: [input === undefined ? "ignore" : "pipe", "pipe", "pipe"] });
		const out: Buffer[] = [];
		const err: Buffer[] = [];
		child.stdout.on("data", (d) => out.push(d));
		child.stderr.on("data", (d) => err.push(d));
		child.on("error", reject);
		child.on("close", (code) =>
			code === 0 ? resolve(Buffer.concat(out)) : reject(new Error(Buffer.concat(err).toString().trim() || `exit ${code}`)),
		);
		if (input !== undefined) child.stdin!.end(input);
	});
}

const readFile = (p: string) => docker(["exec", BOX, "cat", "--", inBox(p)]);
const access = (p: string) => docker(["exec", BOX, "test", "-r", inBox(p)]).then(() => {});
const writeFile = (p: string, content: string) =>
	docker(["exec", "-i", BOX, "sh", "-c", 'cat > "$1"', "sh", inBox(p)], content).then(() => {});
const mkdir = (dir: string) => docker(["exec", BOX, "mkdir", "-p", "--", inBox(dir)]).then(() => {});

const bashOps = {
	exec: (command: string, cwd: string, { onData, signal, timeout }: any) =>
		new Promise<{ exitCode: number | null }>((resolve, reject) => {
			const limit = timeout ? ["timeout", "-s", "KILL", String(timeout)] : [];
			const child = spawn("docker", ["exec", "-w", inBox(cwd), BOX, ...limit, "sh", "-c", command], {
				stdio: ["ignore", "pipe", "pipe"],
			});
			child.stdout.on("data", onData);
			child.stderr.on("data", onData);
			const onAbort = () => child.kill();
			signal?.addEventListener("abort", onAbort, { once: true });
			child.on("error", reject);
			child.on("close", (code) => {
				signal?.removeEventListener("abort", onAbort);
				if (signal?.aborted) reject(new Error("aborted"));
				else if (timeout && code === 137) reject(new Error(`timeout:${timeout}`));
				else resolve({ exitCode: code });
			});
		}),
};

export default function (pi: ExtensionAPI) {
	const tools = {
		sandbox_read: createReadTool(HOST, { operations: { readFile, access, detectImageMimeType: async () => null } }),
		sandbox_write: createWriteTool(HOST, { operations: { writeFile, mkdir } }),
		sandbox_edit: createEditTool(HOST, { operations: { readFile, access, writeFile } }),
		sandbox_bash: createBashTool(HOST, { operations: bashOps, exposeSessionEnvironment: false }),
	};
	for (const [name, tool] of Object.entries(tools)) pi.registerTool({ ...(tool as any), name, label: name });
	pi.on("before_agent_start", async (event) => ({ systemPrompt: event.systemPrompt.replaceAll(HOST, WORK) }));
}
