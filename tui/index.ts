import {
  BoxRenderable,
  InputRenderable,
  InputRenderableEvents,
  ScrollBoxRenderable,
  TextRenderable,
  bold,
  createCliRenderer,
  fg,
  t,
} from "@opentui/core";
import { join } from "node:path";
import { getAssistantReply, getDiffReply } from "./assistant.js";

const PROJECT_ROOT = join(import.meta.dir, "..");

const USER_COLOR = "#7aa2f7";
const DIM_COLOR = "#666666";
const INPUT_BG = "#1a1a2e";
const SCREEN_BG = "#16140F";
// User chat bubble (picture style): warm gray fill on the dark screen.
const USER_BUBBLE_BG = "#2E2B26";
// Left-bar colors for message rows.
const USER_BAR = "#6C9EF8";
const AI_BAR = "#FFFFFF";

const BANNER_TEXT = [
  "  ██╮     ████╮   ██╮   ██╮ ██╮ ██████╮ ██╮     ██╮",
  "██╭─██╮ ██╭───╯ ██╭─██╮ ██│ ██│ ╰─██╭─╯ ██│     ██│",
  "██████│ ██│     ██│ ██│ ██│ ██│   ██│   ██│     ██│",
  "██╭─██│ ██│     ████╭─╯ ██│ ██│   ██│   ██│     ██│",
  "    ██│ ██│ ╰─████╮ ╰─████╮ ██████│ ██████╮ ██████╮ ██████╮",
  "    ╰─╯ ╰─╯   ╰───╯   ╰───╯ ╰─────╯ ╰─────╯ ╰─────╯ ╰─────╯",
].join("\n");

const renderer = await createCliRenderer({ exitOnCtrlC: true, backgroundColor: SCREEN_BG });

const header = new TextRenderable(renderer, {
  width: "100%",
  textAlign: "center",
  content: BANNER_TEXT.replace(/[^\n]/g, " "),
  fg: "#FFFFFF",
  flexShrink: 0,
  paddingTop: 1,
});

{
  // Type-in reveal (ascii.rest banner `type` effect): letters appear
  // left to right, unrevealed cells stay blank. Same text, size,
  // colour and font — only the animation design changed.
  const TYPE_FRAMES = 12;
  const TYPE_MS = 70;
  const chars = BANNER_TEXT.split("");
  const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));
  void (async () => {
    for (let step = 1; step < TYPE_FRAMES; step++) {
      await sleep(TYPE_MS);
      const revealCount = Math.floor((chars.length * step) / TYPE_FRAMES);
      let out = "";
      for (let i = 0; i < chars.length; i++) {
        const ch = chars[i];
        out += ch === "\n" || i < revealCount ? ch : " ";
      }
      header.content = out;
    }
    await sleep(TYPE_MS);
    header.content = BANNER_TEXT;
  })();
}

const messages = new ScrollBoxRenderable(renderer, {
  width: "100%",
  flexGrow: 1,
  minHeight: 0,
  stickyScroll: true,
  stickyStart: "bottom",
  contentOptions: { layoutMode: "list" },
});

const inputRow = new BoxRenderable(renderer, {
  width: "100%",
  height: 3,
  border: true,
  borderColor: DIM_COLOR,
  paddingLeft: 1,
  paddingRight: 1,
  justifyContent: "center",
  flexShrink: 0,
});
const input = new InputRenderable(renderer, {
  width: "100%",
  placeholder: "What are you learning? Struggling with? Recently solved?",
  backgroundColor: "transparent",
  focusedBackgroundColor: INPUT_BG,
  textColor: "#FFFFFF",
  cursorColor: "#00FF00",
});
inputRow.add(input);

// Git monitoring: ON only inside a git work tree, else OFF.
// Matches the CLI check (git rev-parse --is-inside-work-tree).
const GIT_CHECK_MS = 300000;
const GIT_DIFF_MAX_CHARS = 3000;
let gitMonitoring = false;
let lastDiffDigest = "";

async function isGitRepo(): Promise<boolean> {
  try {
    const proc = Bun.spawn(["git", "rev-parse", "--is-inside-work-tree"], {
      cwd: process.cwd(),
      stdout: "pipe",
      stderr: "pipe",
    });
    const [out, _err, exitCode] = await Promise.all([
      new Response(proc.stdout).text(),
      new Response(proc.stderr).text(),
      proc.exited,
    ]);
    return exitCode === 0 && out.trim() === "true";
  } catch {
    return false;
  }
}

async function readGitDiff(): Promise<{ diff: string; files: string } | null> {
  try {
    const diffProc = Bun.spawn(["git", "diff"], {
      cwd: process.cwd(),
      stdout: "pipe",
      stderr: "pipe",
    });
    const [diffOut, _e1, diffCode] = await Promise.all([
      new Response(diffProc.stdout).text(),
      new Response(diffProc.stderr).text(),
      diffProc.exited,
    ]);
    if (diffCode !== 0) return null;
    const diff = (diffOut || "").trim();
    if (!diff) return null;

    const filesProc = Bun.spawn(["git", "diff", "--name-only"], {
      cwd: process.cwd(),
      stdout: "pipe",
      stderr: "pipe",
    });
    const [filesOut, _e2, filesCode] = await Promise.all([
      new Response(filesProc.stdout).text(),
      new Response(filesProc.stderr).text(),
      filesProc.exited,
    ]);
    if (filesCode !== 0) return null;
    const files = (filesOut || "").split("\n").map((s) => s.trim()).filter(Boolean);
    if (!files.length) return null;
    const summary = files.slice(0, 5).join(", ") + (files.length > 5 ? ` and ${files.length - 5} more` : "");
    return { diff, files: summary };
  } catch {
    return null;
  }
}

const gitStatus = new TextRenderable(renderer, {
  width: "100%",
  textAlign: "center",
  content: t`${fg(DIM_COLOR)("Git monitoring: checking...")}`,
  flexShrink: 0,
});

const MODE_DEFAULT = "Remembers struggles · Warns on weak basics · Warm-ups from your mistakes";

const modeLine = new TextRenderable(renderer, {
  width: "100%",
  textAlign: "center",
  content: t`${fg(DIM_COLOR)(MODE_DEFAULT)}`,
  flexShrink: 0,
});
const footer = new TextRenderable(renderer, {
  width: "100%",
  textAlign: "center",
  content: t`${fg(DIM_COLOR)("Enter: send   |   Ctrl+C: quit")}`,
  height: 1,
  flexShrink: 0,
});

renderer.root.add(header);
renderer.root.add(gitStatus);
renderer.root.add(messages);
renderer.root.add(inputRow);
renderer.root.add(modeLine);
renderer.root.add(footer);

input.focus();

const AI_LABEL_COLOR = "#E5A94B";
function addMessage(who: "you" | "acquill", text: string) {
  const isYou = who === "you";
  // Full-width rows with a thin left bar, like the picture:
  // filled block + blue bar for you, plain text + white bar for Acquill.
  const row = new BoxRenderable(renderer, {
    width: "100%",
    backgroundColor: isYou ? USER_BUBBLE_BG : "transparent",
    flexDirection: "row",
    paddingTop: 1,
    paddingBottom: 1,
    paddingRight: 1,
    flexShrink: 0,
    marginBottom: 1,
  });
  const bar = new BoxRenderable(renderer, {
    width: 1,
    backgroundColor: isYou ? USER_BAR : AI_BAR,
    flexShrink: 0,
  });
  const col = new BoxRenderable(renderer, {
    flexGrow: 1,
    flexDirection: "column",
    justifyContent: "center",
    paddingLeft: 2,
  });
  col.add(
    new TextRenderable(renderer, {
      content: isYou ? t`${text}` : t`${bold(fg(AI_LABEL_COLOR)("▸"))} ${text}`,
      wrapMode: "word",
    }),
  );
  row.add(bar);
  row.add(col);
  messages.add(row);
}

// Small thinking indicator, same text size as chat messages.
// Cycles while Acquill's reply is on its way,
// removed the moment the reply arrives.
const THINKING_FRAMES: string[] = [
  "Acquill is thinking",
  "Acquill is thinking.",
  "Acquill is thinking..",
  "Acquill is thinking...",
];

// Thinking tag lives below the input box (on the status line),
// like the picture — not inside the messages.
function startThinking(): () => void {
  let frame = 0;
  modeLine.content = t`${fg(DIM_COLOR)(THINKING_FRAMES[0])}`;
  const timer = setInterval(() => {
    frame = (frame + 1) % THINKING_FRAMES.length;
    modeLine.content = t`${fg(DIM_COLOR)(THINKING_FRAMES[frame])}`;
  }, 400);
  return () => {
    clearInterval(timer);
    modeLine.content = t`${fg(DIM_COLOR)(MODE_DEFAULT)}`;
  };
}

// Onboarding: state what Acquill is built for, then collect
// learning + struggles + solved step by step. Each answer still
// goes through getAssistantReply so it gets stored (topic/event
// -> topics + history) and powers warnings/warm-ups/digest.
// Backend prompt untouched.
let onboardingStep = 0;

// Git check: ON only inside a git work tree, else OFF.
// A repo with zero commits tracks nothing, so that gets its own
// reminder before the first chat message. The result sets the
// label and the first Acquill message.
async function hasCommit(): Promise<boolean> {
  try {
    const rev = Bun.spawn(["git", "rev-parse", "HEAD"], {
      cwd: process.cwd(),
      stdout: "pipe",
      stderr: "pipe",
    });
    const [revOut, _revErr, revCode] = await Promise.all([
      new Response(rev.stdout).text(),
      new Response(rev.stderr).text(),
      rev.exited,
    ]);
    if (revCode !== 0 || !revOut.trim()) return false;
    const ls = Bun.spawn(["git", "ls-files"], {
      cwd: process.cwd(),
      stdout: "pipe",
      stderr: "pipe",
    });
    const [lsOut, _lsErr, lsCode] = await Promise.all([
      new Response(ls.stdout).text(),
      new Response(ls.stderr).text(),
      ls.exited,
    ]);
    return lsCode === 0 && lsOut.trim().length > 0;
  } catch {
    return false;
  }
}

gitMonitoring = await isGitRepo();
const committed = gitMonitoring ? await hasCommit() : false;
let gitNote: string;
if (!gitMonitoring) {
  gitStatus.content = t`${bold(fg("#EAB308")("Git monitoring: OFF - after git init, run git add -A and git commit \"initial commit\", then relaunch the TUI"))}`;
  gitNote =
    "Git monitoring: OFF — this folder isn't a git repo yet. Run git init here — then these two are compulsory, at least once: git add -A && git commit -m \"initial commit\". Do the same for every file/folder you create, and push to GitHub — only committed files can be tracked, and that's how I track all your code changes and help you grow.";
} else if (!committed) {
  gitStatus.content = t`${bold(fg("#EAB308")("Git monitoring: ON (no commits yet - commit once, then relaunch the TUI)"))}`;
  gitNote =
    "Git monitoring is ready but idle — this repo has no commits yet. These two are compulsory, at least once: git add -A && git commit -m \"initial commit\" — and repeat for every new file/folder you create, so I can track code changes across all your files.";
} else {
  gitStatus.content = t`${fg(DIM_COLOR)("Git monitoring: ON (every 5m) — code changes tracked")}`;
  gitNote = "Git monitoring: ON — I'll also track code changes here.";
}

addMessage(
  "acquill",
  `Hey! I'm Acquill, your placement DSA buddy. I remember what you learn, struggle with, and solve — so I can warn about weak basics, give warm-ups from your mistakes, and remind before topics fade. ${gitNote} Let's set you up: 1) What are you learning right now?`,
);

// Background code tracking, same idea as the CLI: every 5 minutes,
// read git diff, skip empty/unchanged, analyse via the Python agent.
if (gitMonitoring) {
  async function checkGitOnce() {
    const found = await readGitDiff();
    if (!found) return;
    let trimmed = found.diff;
    if (trimmed.length > GIT_DIFF_MAX_CHARS) {
      trimmed = trimmed.slice(0, GIT_DIFF_MAX_CHARS) + "\n... [diff truncated to fit the model]";
    }
    // Simple change check: skip if the diff text is unchanged.
    const digest = `${trimmed.length}:${trimmed.slice(0, 200)}:${found.files}`;
    if (digest === lastDiffDigest) return;
    lastDiffDigest = digest;
    const result = await getDiffReply(trimmed, found.files);
    if (result.kind === "reply") {
      addMessage("acquill", `Tracked code change (${found.files}): ${result.text}`);
    }
    // "skip" (neutral diff) and "error" stay silent on the loop
    // to avoid nagging every 5 minutes.
  }
  setInterval(checkGitOnce, GIT_CHECK_MS);
}

input.on(InputRenderableEvents.ENTER, async (value: string) => {
  const text = value.trim();
  if (text.length === 0) return;
  input.value = "";
  addMessage("you", text);
  const stopThinking = startThinking();
  let reply: string;
  try {
    reply = await getAssistantReply(text);
  } finally {
    stopThinking();
  }
  // Step through onboarding inside the same single reply.
  // Keep it natural: backend already helped, so just nudge once
  // and note auto-tracking covers the rest.
  // Error replies come from the plumbing (spawn/agent/parse failures),
  // not from Acquill — show them as-is, no nudge, no step advance.
  const isErrorReply =
    reply.startsWith("I couldn't start the Python agent") ||
    reply.startsWith("The agent crashed") ||
    reply.startsWith("Acquill ran into a problem") ||
    reply.startsWith("Acquill finished without an answer") ||
    reply.startsWith("I got an unreadable answer");
  let followUp = "";
  if (!isErrorReply) {
    if (onboardingStep === 0) {
    onboardingStep = 1;
    followUp = gitMonitoring
      ? "\n\nGot it. No need to list everything — I'll also spot struggles from your code. Anything else tripping you up? If none, just say so."
      : "\n\nGot it. Anything else tripping you up? If none, just say so.";
  } else if (onboardingStep === 1) {
    onboardingStep = 2;
    followUp = gitMonitoring
      ? "\n\nHope that helps clear it. No need to reply to everything — my monitoring will keep checking your code for struggles. One last thing: what did you recently solve?"
      : "\n\nHope that helps clear it. One last thing: what did you recently solve or get working?";
  } else if (onboardingStep === 2) {
    onboardingStep = 3;
    followUp = gitMonitoring
      ? "\n\nLocked in. I'll warn on weak basics and quiz from mistakes — keep coding, I'll track from here."
      : "\n\nLocked in. I'll warn on weak basics, quiz from mistakes, and remind before fade. Ask me anything.";
  }
  }
  addMessage("acquill", reply + followUp);
});