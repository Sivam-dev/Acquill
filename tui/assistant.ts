import { join } from "node:path";

const PROJECT_ROOT = join(import.meta.dir, "..");

// The `acquill tui` command tells us which Python to use (the same
// interpreter acquill itself runs on) via the ACQUILL_PYTHON env var.
// Fall back to plain `python` so `bun start` still works standalone.
const PYTHON_BIN = process.env.ACQUILL_PYTHON || "python";

const AGENT_SCRIPT = [
  "import json, sys",
  "from acquill.config.auth import restore_session",
  "restore_session()",
  "from acquill.utils.api import process_message",
  "result = process_message(sys.argv[1])",
  "print(json.dumps({'reply': result.get('reply'), 'error': result.get('error')}))",
].join("\n");

const DIFF_SCRIPT = [
  "import json, sys",
  "from acquill.config.auth import restore_session",
  "restore_session()",
  "from acquill.utils.api import process_diff",
  "result = process_diff(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else 'unknown')",
  "print(json.dumps({'reply': result.get('reply'), 'topic': result.get('topic'), 'event_type': result.get('event_type'), 'error': result.get('error')}))",
].join("\n");

export async function getAssistantReply(userMessage: string): Promise<string> {
  let proc;
  try {
    proc = Bun.spawn([PYTHON_BIN, "-c", AGENT_SCRIPT, userMessage], {
      cwd: PROJECT_ROOT,
      stdout: "pipe",
      stderr: "pipe",
    });
  } catch {
    return "I couldn't start the Python agent. Check that ACQUILL_PYTHON points at a working Python, or that 'python' is on your PATH.";
  }

  const [out, errText, exitCode] = await Promise.all([
    new Response(proc.stdout).text(),
    new Response(proc.stderr).text(),
    proc.exited,
  ]);

  if (exitCode !== 0) {
    const detail = errText.trim().split("\n").pop() || "unknown error";
    return `The agent crashed before answering (${detail}). Is your Python environment set up with 'acquill login'?`;
  }

  try {
    const parsed = JSON.parse(out.trim()) as { reply?: string | null; error?: string | null };
    if (parsed.error) return `Acquill ran into a problem: ${parsed.error}`;
    if (parsed.reply) return parsed.reply;
    return "Acquill finished without an answer. Try asking again.";
  } catch {
    return "I got an unreadable answer from the agent. Try again, or check the Python side.";
  }
}

// Code tracking: send a git diff through the Python diff path.
// Stays in assistant.ts so index.ts never talks to Python directly.
// Result kinds: "reply" (post the card), "skip" (backend deliberately
// stayed silent, e.g. neutral docs/config diff), "error" (it crashed).
export type DiffResult =
  | { kind: "reply"; text: string }
  | { kind: "skip"; topic: string | null }
  | { kind: "error" };

export async function getDiffReply(diff: string, filepath: string): Promise<DiffResult> {
  let proc;
  try {
    proc = Bun.spawn([PYTHON_BIN, "-c", DIFF_SCRIPT, diff, filepath], {
      cwd: PROJECT_ROOT,
      stdout: "pipe",
      stderr: "pipe",
    });
  } catch {
    return { kind: "error" };
  }

  const [out, _errText, exitCode] = await Promise.all([
    new Response(proc.stdout).text(),
    new Response(proc.stderr).text(),
    proc.exited,
  ]);

  if (exitCode !== 0) return { kind: "error" };

  try {
    const parsed = JSON.parse(out.trim()) as {
      reply?: string | null;
      topic?: string | null;
      event_type?: string | null;
      error?: string | null;
    };
    if (parsed.error) return { kind: "error" };
    if (parsed.reply) return { kind: "reply", text: parsed.reply };
    // No reply + no error = backend chose silence (neutral diff).
    return { kind: "skip", topic: parsed.topic ?? null };
  } catch {
    return { kind: "error" };
  }
}
