"""
Acquill - Your AI Learning Companion CLI
Interactive chat + background git-diff monitoring
"""

import hashlib
from itertools import cycle
import os
import sys
import time
import threading
import subprocess

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import typer
from rich.console import Console
from rich.panel import Panel
from rich.markdown import Markdown

from acquill.utils.api import process_message, process_diff, check_and_send_reminders, generate_weekly_digest, analyze_learning_patterns
from acquill.config.auth import signup as auth_signup, signin as auth_signin, signout as auth_signout, get_current_user, restore_session, supabase, SESSION_FILE
from acquill.config import (
    config_exists,
    get_config,
    get_config_path,
    mask_credential,
    reset_config,
    run_init_wizard
)
from acquill.graphs.checkpoint import SessionLostError, init_session
from acquill.interface.ui_components import (
    render_startup_screen,
    render_welcome_panel,
    render_user_message,
    render_assistant_message,
    render_thinking_indicator,
    render_git_analysis,
    render_guide,
    render_tui_nudge,
    render_error_message,
    render_success_message,
    render_config_display,
    render_nudge_message,
    get_input_prompt
)

from dotenv import load_dotenv
load_dotenv()

CHECK_INTERVAL = int(os.getenv("GIT_CHECK_INTERVAL", "300"))
MAX_DIFF_CHARS = int(os.getenv("GIT_DIFF_MAX_CHARS", "3000"))

NUDGE_MESSAGES = (
    "👀 No code changes yet. What are you working on? Start coding and I'll pick it up.",
    "🤔 Still nothing to review. Make an edit in your editor and I'll analyse it.",
    "💤 Quiet in here. No diff found. Time to write some code!",
    "🚀 Nothing to track yet. Save a change and I'll be right on it.",
)

EMOJI_NUDGE = "😄 Emojis in your code? I guess you're enjoying coding."


def _has_emoji(text):
    """Rough emoji check for diffs (pictographs and symbol blocks)."""
    return any(
        ord(ch) >= 0x1F000 or 0x2600 <= ord(ch) <= 0x27BF
        for ch in text
    )

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

console = Console()

_stop_background = threading.Event()

app = typer.Typer(
    name="Acquill",
    help="AI Learning Companion - Chat and automatic code learning tracker",
    add_completion=False
)


GUIDELESS_COMMANDS = {"chat", "remind", "digest", "patterns", "guide", "tui"}


@app.callback(invoke_without_command=True)
def _startup(ctx: typer.Context):
    """Show the setup guide before every command except interaction ones."""
    if ctx.invoked_subcommand is None:
        return
    if ctx.invoked_subcommand in GUIDELESS_COMMANDS:
        return
    render_guide(console)



@app.command()
def init(
    non_interactive: bool = typer.Option(False, "--non-interactive", help="Skip interactive prompts"),
    force: bool = typer.Option(False, "--force", help="Overwrite existing configuration")
):
    """Initialize Acquill configuration"""
    success = run_init_wizard(interactive=not non_interactive, force=force)
    if not success:
        raise typer.Exit(code=1)


@app.command(name="config")
def config_cmd(
    action: str = typer.Argument(..., help="Action: show, update, or reset")
):
    """Manage Acquill configuration (show, update, reset)"""
    
    if action == "show":
        if not config_exists():
            console.print("[yellow]⚠️  No configuration found. Run 'acquill init' first.[/yellow]\n")
            raise typer.Exit(code=1)
        
        try:
            config = get_config()
            
            display_config = {
                'providers': {
                    'groq': {
                        'api_key': mask_credential(config['providers']['groq']['api_key']),
                        'model': config['providers']['groq']['model']
                    },
                    'jina': {
                        'api_key': mask_credential(config['providers']['jina']['api_key']),
                        'model': config['providers']['jina']['model']
                    }
                },
                'database': {
                    'supabase_url': config['database']['supabase_url'],
                    'supabase_key': mask_credential(config['database']['supabase_key']),
                    'checkpoint_db_url': config['database'].get('checkpoint_db_url') or 'in-memory sessions (not used)'
                }
            }
            
            render_config_display(console, display_config)
        
        except Exception as e:
            render_error_message(console, "Configuration Error", str(e))
            raise typer.Exit(code=1)
    
    elif action == "update":
        if not config_exists():
            console.print("[yellow]⚠️  No configuration found. Run 'acquill init' first.[/yellow]\n")
            raise typer.Exit(code=1)
        
        try:
            from acquill.config.validators import validate_groq_key, validate_jina_key
            config = get_config()
            
            console.print("\n[bold cyan]Update Acquill Configuration[/bold cyan]\n")
            console.print("What would you like to update?")
            console.print("  1. Groq API Key")
            console.print("  2. Jina AI API Key")
            console.print("  3. Database credentials")
            console.print("  0. Cancel\n")
            
            choice = console.input("[cyan]Enter choice (0-3):[/cyan] ").strip()
            
            if choice == "0":
                console.print("[dim]Update cancelled.[/dim]\n")
                return
            
            elif choice == "1":
                new_key = console.input("[cyan]New Groq API Key:[/cyan] ", password=True).strip()
                if new_key:
                    console.print("[dim]Validating...[/dim]")
                    valid, message = validate_groq_key(new_key)
                    if valid:
                        config["providers"]["groq"]["api_key"] = new_key
                        from acquill.config.settings import save_config
                        save_config(config)
                        render_success_message(console, "Groq API key updated", message)
                    else:
                        render_error_message(console, "Validation Failed", message)
            
            elif choice == "2":
                new_key = console.input("[cyan]New Jina AI API Key:[/cyan] ", password=True).strip()
                if new_key:
                    console.print("[dim]Validating...[/dim]")
                    valid, message = validate_jina_key(new_key)
                    if valid:
                        config["providers"]["jina"]["api_key"] = new_key
                        from acquill.config.settings import save_config
                        save_config(config)
                        render_success_message(console, "Jina AI API key updated", message)
                    else:
                        render_error_message(console, "Validation Failed", message)
            
            elif choice == "3":
                console.print("\n[bold]Update Database Credentials[/bold]\n")
                supabase_url = console.input(f"[cyan]Supabase URL [{config['database']['supabase_url']}]:[/cyan] ").strip()
                supabase_key = console.input("[cyan]Supabase Key:[/cyan] ", password=True).strip()
                checkpoint_url = console.input(f"[cyan]Checkpoint DB URL:[/cyan] ", password=True).strip()
                
                if supabase_url:
                    config["database"]["supabase_url"] = supabase_url
                if supabase_key:
                    config["database"]["supabase_key"] = supabase_key
                if checkpoint_url:
                    config["database"]["checkpoint_db_url"] = checkpoint_url
                
                from acquill.config.settings import save_config
                save_config(config)
                render_success_message(console, "Database credentials updated")
            
            else:
                console.print("[red]Invalid choice[/red]\n")
        
        except Exception as e:
            render_error_message(console, "Update Failed", str(e))
            raise typer.Exit(code=1)
    
    elif action == "reset":
        if not config_exists():
            console.print("[yellow]⚠️  No configuration found.[/yellow]\n")
            return
        
        console.print("\n[bold red]⚠️  Reset Configuration[/bold red]\n")
        console.print("[yellow]This will delete your configuration file.[/yellow]")
        console.print("[dim]You can run 'acquill init' again to reconfigure.[/dim]\n")
        
        confirm = console.input("[cyan]Are you sure? Type 'yes' to confirm:[/cyan] ").strip()
        
        if confirm.lower() == "yes":
            reset_config()
            console.print(f"[green]✓ Configuration deleted: {get_config_path()}[/green]\n")
        else:
            console.print("[dim]Reset cancelled.[/dim]\n")
    
    else:
        console.print(f"[red]✗ Unknown action '{action}'. Use: show, update, or reset[/red]\n")
        raise typer.Exit(code=1)




def _require_session():
    """Restore the saved login into the in-memory client, or exit cleanly."""
    if not restore_session():
        if SESSION_FILE.exists():
            console.print("[yellow]Session expired. Run `acquill login` again.[/yellow]")
            console.print("[dim]Your Groq/Jina keys are still saved - you won't be asked for them again.[/dim]")
        else:
            console.print("[yellow]Not logged in. Run `acquill login` first.[/yellow]")
            console.print("[dim]New here? Run `acquill init` for API keys, then `acquill signup`.[/dim]")
        raise typer.Exit()


def _remind_about_keys():
    """Remind the user to add Groq/Jina keys if they are missing."""
    try:
        config = get_config()
        providers = config.get("providers", {})
        groq_ok = bool(providers.get("groq", {}).get("api_key"))
        jina_ok = bool(providers.get("jina", {}).get("api_key"))
    except Exception:
        groq_ok = jina_ok = False
    if not (groq_ok and jina_ok):
        console.print("[yellow]Heads up: chat also needs your Groq + Jina API keys.[/yellow]")
        console.print("[dim]Run `acquill init` to add them (before or after logging in).[/dim]\n")


def _in_git_repo():
    """True when cwd is inside a git working tree. Never raises."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=os.getcwd(),
        )
        return result.returncode == 0 and result.stdout.strip() == "true"
    except Exception:
        return False


def _has_commit():
    """True when the repo has at least one commit with tracked files.

    `git diff` only sees tracked files, so a fresh `git init` with no
    commit leaves monitoring blind. Never raises.
    """
    try:
        rev = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=os.getcwd(),
        )
        if rev.returncode != 0 or not rev.stdout.strip():
            return False
        tracked = subprocess.run(
            ["git", "ls-files"],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=os.getcwd(),
        )
        return tracked.returncode == 0 and bool(tracked.stdout.strip())
    except Exception:
        return False


def background_git_checker():
    """
    Background thread that periodically checks git diff and processes changes.
    Runs every CHECK_INTERVAL seconds until _stop_background is set.
    """
    
    last_seen = {}
    idle_ticks = 0
    nudges = cycle(NUDGE_MESSAGES)
    while not _stop_background.is_set():
        try:
            for _ in range(CHECK_INTERVAL):
                if _stop_background.is_set():
                    return
                time.sleep(1)
            
            result = subprocess.run(
                ["git", "diff"],
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                cwd=os.getcwd()
            )
            
            diff_output = result.stdout.strip() if result.stdout else ""
            
            if not diff_output:
                if idle_ticks % 4 == 0:
                    render_nudge_message(console, next(nudges))
                idle_ticks += 1
                continue
            idle_ticks = 0
            
            files_result = subprocess.run(
                ["git", "diff", "--name-only"],
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                cwd=os.getcwd()
            )
            
            changed_files = files_result.stdout.strip().split("\n") if files_result.stdout else []
            
            changed_files = [f for f in changed_files if f]
            
            if not changed_files:
                continue
            
            if _has_emoji(diff_output):
                render_nudge_message(console, EMOJI_NUDGE)
            
            diff_digest = hashlib.sha1(diff_output.encode("utf-8", "replace")).hexdigest()
            
            if last_seen.get("__all__") == diff_digest:
                continue
            
            files_summary = ", ".join(changed_files[:5])
            if len(changed_files) > 5:
                files_summary += f" and {len(changed_files) - 5} more"
            
            try:
                trimmed = diff_output
                if len(trimmed) > MAX_DIFF_CHARS:
                    trimmed = trimmed[:MAX_DIFF_CHARS] + "\n... [diff truncated to fit the model]"
                response = process_diff(trimmed, files_summary)
                last_seen["__all__"] = diff_digest
                
                if response.get("reply"):
                    render_git_analysis(
                        console,
                        files_changed=len(changed_files),
                        files_summary=files_summary,
                        topic=response.get('topic', 'unknown'),
                        event_type=response.get('event_type', 'unknown'),
                        analysis=response.get('reply', 'No analysis')
                    )
            except Exception as e:
                render_nudge_message(
                    console, 
                    "I noticed some code changes but had trouble analyzing them. "
                    "No worries though. Keep coding! Your placement prep is what matters most. 🚀"
                )
                last_seen["__all__"] = diff_digest
        except SessionLostError:
            _stop_background.set()
            return

        except Exception as e:
            continue


@app.command()
def chat(
    git: bool = typer.Option(None, "--git/--no-git", help="Auto-analyse code changes in the background (default: on, per config)")
):
    """
    Start interactive chat with Acquill.
    Also starts background git-diff monitoring in a separate thread (unless --no-git or not in a git repo).
    """
    _require_session()
    init_session()

    try:
        from acquill.config import get_config
        git_enabled = get_config().get("git_monitoring", True)
    except Exception:
        git_enabled = True
    if git is not None:
        git_enabled = git
    in_repo = _in_git_repo()
    monitoring_active = git_enabled and in_repo

    render_startup_screen(console)
    time.sleep(1)
    console.clear()
    
    render_welcome_panel(console, CHECK_INTERVAL, git_enabled=monitoring_active)
    render_tui_nudge(console)
    if git_enabled and not in_repo:
        console.print("[yellow]⚠ Not a git repo — run `git init` here. Then these two are compulsory, at least once: `git add -A && git commit -m \"initial commit\"` (repeat for every new file/folder), and push to GitHub. Only committed files can be tracked.[/yellow]\n")
    elif monitoring_active and not _has_commit():
        console.print("[yellow]⚠ Repo has no commits yet — run `git add -A && git commit -m \"initial commit\"` (compulsory at least once; repeat for every new file/folder), or Acquill can't track them.[/yellow]\n")

    _stop_background.clear()
    if monitoring_active:
        bg_thread = threading.Thread(target=background_git_checker, daemon=True)
        bg_thread.start()
    
    while True:
        try:
            user_input = console.input(get_input_prompt()).strip()
            
            if not user_input:
                continue
            
            if user_input.lower() in ["exit", "quit", "q"]:
                console.print("\n[yellow]👋 See you next time! Keep learning![/yellow]\n")
                _stop_background.set()
                break
            
            render_user_message(console, user_input)
            
            render_thinking_indicator(console)
            
            response = process_message(user_input)
            
            console.print("\033[A\033[K", end="")
            
            if response.get("error"):
                render_error_message(console, "Processing Error", response['error'])
            elif response.get("reply"):
                render_assistant_message(console, response['reply'])
            else:
                console.print("[dim]Message received (no reply generated)[/dim]\n")
        
        except KeyboardInterrupt:
            console.print("\n[yellow]👋 Interrupted. Goodbye![/yellow]\n")
            _stop_background.set()
            break
        except SessionLostError as e:
            render_error_message(console, "Session Lost", str(e))
            _stop_background.set()
            break
        except Exception as e:
            render_error_message(console, "Unexpected Error", str(e))


@app.command()
def guide():
    """Show setup order + TUI best-experience tips"""
    render_guide(console)


@app.command()
def tui():
    """Launch the Acquill chat TUI from your current folder."""
    import shutil
    from pathlib import Path
    import acquill as acquill_pkg

    if shutil.which("bun") is None:
        console.print("[yellow]Bun is required for the TUI.[/yellow]")
        console.print("[dim]1. Open https://bun.sh and click Install (top right).[/dim]")
        console.print("[dim]2. Install with npm for a smooth setup: npm install -g bun[/dim]")
        console.print("[dim]3. Then run acquill tui again.[/dim]")
        raise typer.Exit(code=1)

    entry = Path(acquill_pkg.__file__).resolve().parent.parent / "tui" / "index.ts"
    if not entry.is_file():
        # pip installs don't ship the TUI, so fetch it once into the
        # user's home folder and reuse it on every later run.
        home_repo = Path.home() / ".acquill" / "repo"
        entry = home_repo / "tui" / "index.ts"
        if not entry.is_file():
            # Clear any half-finished fetch so a retry starts clean.
            shutil.rmtree(home_repo, ignore_errors=True)
            if shutil.which("git") is None:
                console.print("[yellow]Git is required to fetch the TUI on first run. Install git, then run acquill tui again.[/yellow]")
                raise typer.Exit(code=1)
            console.print("[dim]First run: fetching the TUI (one-time setup)...[/dim]")
            try:
                subprocess.run(
                    ["git", "clone", "--depth", "1",
                     "https://github.com/Sivam-dev/Acquill", str(home_repo)],
                    check=True,
                )
                subprocess.run(
                    ["bun", "install"],
                    cwd=str(home_repo / "tui"),
                    shell=(os.name == "nt"),
                    check=True,
                )
            except Exception:
                shutil.rmtree(home_repo, ignore_errors=True)
                console.print("[yellow]Couldn't fetch the TUI automatically. Do it manually:[/yellow]")
                console.print("[dim]git clone https://github.com/Sivam-dev/Acquill[/dim]")
                console.print("[dim]cd Acquill/tui && bun install, exit the folder, then acquill tui from your code[/dim]\n")
                raise typer.Exit(code=1)

    console.print("[dim]Launching TUI — it watches this folder for git changes.[/dim]\n")
    # NOTE: shell=True on Windows because Bun is usually an npm .cmd
    # shim, which CreateProcess can't start directly.
    # Pass our own interpreter down so the TUI spawns the right Python
    # on any machine (assistant.ts reads ACQUILL_PYTHON, no hardcoding).
    subprocess.run(
        ["bun", str(entry)],
        cwd=os.getcwd(),
        shell=(os.name == "nt"),
        env={**os.environ, "ACQUILL_PYTHON": sys.executable},
    )


@app.command()
def remind():
    """Check for overdue review reminders"""
    _require_session()

    console.print("\n⏰ [bold]Checking for overdue reviews...[/bold]\n")
    
    reminder = check_and_send_reminders()
    
    if reminder:
        console.print(Panel(Markdown(reminder), border_style="yellow"))
    else:
        console.print("[green]✅ All caught up! No reviews due right now.[/green]\n")


@app.command()
def digest(
    days: int = typer.Option(7, "--days", "-d", help="Number of days to include in digest")
):
    """Generate a progress digest for the last N days"""
    _require_session()

    console.print(f"\n📊 [bold]Generating {days}-day digest...[/bold]\n")
    
    digest_text = generate_weekly_digest(days)
    
    if digest_text:
        console.print(Panel(Markdown(digest_text), border_style="blue"))
    else:
        console.print("[yellow]No learning activity found in this period.[/yellow]\n")


@app.command()
def patterns():
    """Analyze recurring learning patterns"""
    _require_session()

    console.print("\n🔍 [bold]Analyzing learning patterns...[/bold]\n")
    
    insights = analyze_learning_patterns()
    
    if insights:
        console.print(Panel(Markdown(insights), border_style="magenta"))
    else:
        console.print("[yellow]Not enough data for pattern analysis yet.[/yellow]\n")


@app.command()
def signup():
    """Create a new Acquill account"""
    console.print("\n[bold cyan]📝 Sign Up for Acquill[/bold cyan]\n")
    _remind_about_keys()
    
    email = console.input("[cyan]Email:[/cyan] ").strip()
    
    if not email:
        render_error_message(console, "Email is required")
        return
    
    password = console.input("[cyan]Password:[/cyan] ", password=True).strip()
    
    if not password:
        render_error_message(console, "Password is required")
        return
    
    try:
        result = auth_signup(email, password)
        render_success_message(
            console,
            "Account created successfully!",
            "Check your inbox and click the confirmation link, then run acquill login."
        )
    except Exception as e:
        render_error_message(console, "Signup failed", str(e))


@app.command()
def login():
    """Login to your Acquill account"""
    console.print("\n[bold cyan]🔐 Login to Acquill[/bold cyan]\n")
    _remind_about_keys()
    
    email = console.input("[cyan]Email:[/cyan] ").strip()
    
    if not email:
        render_error_message(console, "Email is required")
        return
    
    password = console.input("[cyan]Password:[/cyan] ", password=True).strip()
    
    if not password:
        render_error_message(console, "Password is required")
        return
    
    try:
        result = auth_signin(email, password)
        render_success_message(
            console,
            "Login successful!",
            "Welcome back! You can now use all Acquill features."
        )
        console.print("[dim]Your session stays saved across restarts - no need to log in or re-enter keys again.[/dim]\n")
    except Exception as e:
        render_error_message(console, "Login failed", str(e))


@app.command()
def logout():
    """Logout from your Acquill account"""
    console.print("\n[bold cyan]👋 Logout from Acquill[/bold cyan]\n")
    
    try:
        auth_signout()
        render_success_message(console, "Logged out successfully")
    except Exception as e:
        render_error_message(console, "Logout failed", str(e))


@app.command()
def whoami():
    """Show current logged in user"""
    _require_session()
    console.print("\n[bold cyan]👤 Current User[/bold cyan]\n")
    
    try:
        user = get_current_user()
        if user and user.user:
            console.print(f"[green]Email:[/green] {user.user.email}")
            console.print(f"[dim]User ID: {user.user.id}[/dim]\n")
        else:
            console.print("[yellow]⚠️  Not logged in[/yellow]\n")
    except Exception as e:
        render_error_message(console, "Error retrieving user info", str(e))


@app.command()
def reset_password():
    """Send password reset email"""
    console.print("\n[bold cyan]🔑 Reset Password[/bold cyan]\n")
    
    email = console.input("[cyan]Email:[/cyan] ").strip()
    
    if not email:
        render_error_message(console, "Email is required")
        return
    
    try:
        supabase.auth.reset_password_email(email)
        render_success_message(
            console,
            "Password reset email sent!",
            "Check your email for the reset link."
        )
    except Exception as e:
        render_error_message(console, "Failed to send reset email", str(e))


if __name__ == "__main__":
    app()
