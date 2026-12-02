# AGENTS.md

PamuCode is a Python 3.13+ terminal coding-agent runtime (layered: CLI → agent loop → adapters/tools/features). The repository root is the install root, but the CLI treats **the current working directory as the workspace** and creates runtime state in `<cwd>/.pamu/`.

## Commands

- Setup: `uv sync` — installs the project plus the `dev` dependency group (pytest only).
- Full suite: `uv run pytest -q` — self-contained; uses fake model clients and temp dirs, no API key or network required.
- Focused run: `uv run pytest tests/test_cli_commands.py -q`; terminal/PTY check: `uv run pytest tests/test_cli_pty.py -q`.
- Try changes through the real command: `uv tool install --editable .` then `pamu` (README "开发" / README.en.md "Development"). Running the REPL inside this repo creates a local `.pamu/` state directory.
- There is no linter, formatter, or type-checker configuration in `pyproject.toml`, and no CI workflow in the repository. Do not assume lint/type-check gates exist.

## Repository structure

- `agent_app/cli.py:main` is the entry point (`python -m agent_app` delegates to it). Commands: `login`, `logout`, `status`, `use`; otherwise it starts the REPL.
- `agent_app/bootstrap.py` is the composition root (`build_default_runtime`) that wires config, adapters, tools, hooks, and features.
- `agent_app/core/` holds the agent loop, prompt/context, compaction, recovery. `agent_app/adapters/` holds provider/model adapters and provider specs. `agent_app/features/` holds stateful features (auth, memory, tasks, teams, scheduler, MCP, subagents, worktrees, todos). Memory is layered: `features/transcripts.py` (read-only past sessions, authored text and tool calls only, never tool output) → `features/memory.py` (agent-written notes via the `memory` tool, `MEMORY.md` index capped at 200 lines / 25 KB for injection) → `features/dreaming.py` (`/dream` and exit-time consolidation; backs up notes and restores them if the pass fails). There is no per-turn hidden model call for memory. `agent_app/tools/` holds tool schemas, registry, executor, hooks. `tools/visibility.py:offered_tools` leaves follow-up tools (team messaging, task/cron/worktree management) out of model requests while there is nothing for them to act on; `ToolRegistry.snapshot()` and the handlers still include them. `agent_app/terminal.py` is the prompt-toolkit UI. `core/loop.py:_run_tool_batch` dispatches one response's tool calls; consecutive `PARALLEL_TOOLS` (`read_file`, `glob`, `grep`) run on worker threads, so their handlers must stay free of prompts and unsynchronized shared state. Handler results that `tools/executor.py:is_error_output` recognizes (`Error…`, denials, `[exit code N]` suffix) are sent with `is_error`. `core/prompt.py:SystemPrompt` is a `str` that keeps `stable`/`dynamic` parts; with prompt caching (`PAMU_PROMPT_CACHE`), `adapters/anthropic.py:cached_payload` caches tools and the stable part and moves the dynamic part after the last cached message block. MCP servers are real stdio processes from `~/.pamu/mcp.json` (`features/mcp_stdio.py`); `features/mcp.py:MOCK_SERVERS` are in-process demo servers used only by tests that pass them to `MCPState(servers=...)`.
- `core/context.py:_project_rules` reads one `AGENTS.md` (else `CLAUDE.md`) per directory from the git root down to the workspace, never truncated; `core/repository.py` takes the git root and a startup snapshot once per process (stored on `runtime.repository`, never in session files). `agent_app/config.py` distinguishes `repo_root` (install root) from `workdir` (current directory) and derives all `.pamu/` state paths from the workspace.
- `eval_harness/` is the checkout-only evaluation harness (`uv run python -m eval_harness ...`) with its cases and fixtures in `eval_harness/suites/`. It is not packaged (`pyproject.toml` only includes `agent_app*`), the runtime never imports it, and its tests are `tests/test_eval_*.py`. When the workspace is the install root, confined mode write-protects it together with `agent_app/`.
- Safety guardrails: `agent_app/security/command_policy.py` classifies shell commands (allow / ask / deny) for `tools/hooks.py:make_permission_hook`; `security/policy.py:ExecutionPolicy` protects credential paths even without the sandbox (`state_roots` are the only `.pamu` exceptions); `core/turn_budget.py` pauses long interactive turns; `features/checkpoints.py` backs `/undo` and the file half of `/rewind` (`features/rewind.py`; each user message's `_pamu_id` is its turn id and names that turn's checkpoint directory); `features/skill_trust.py` gates workspace skills. `cli_progress.terminal_confirmation` refuses approvals from non-main threads — reuse it for any new confirmation.

## Configuration and credentials

Priority order (README "配置" / README.en.md "Configuration"): process environment > `<workspace>/.pamu/.settings` > `~/.pamu/.settings` > `~/.pamu/credentials.json`.

- `.settings.example` is the committed template; keep its values empty. `.env` is legacy and is not migrated automatically.
- Credentials live in `~/.pamu/credentials.json` with owner-only permissions; API keys are masked during input and excluded from input history and logs. Never read, print, or commit real values.
- `MODEL_ID` is required unless a logged-in provider supplies a model; a missing configuration exits with status 2 rather than crashing.

## Tests

- `tests/conftest.py` holds two autouse fixtures: one points `agent_app.config.USER_HOME` at a temp dir, so the developer's `~/.claude/skills`, `~/.agents/skills`, `~/.pamu/skills` and `~/.pamu/mcp.json` never leak into tests; the other removes provider keys/base URLs, `MODEL_ID`, `FALLBACK_MODEL_ID`, `LOG_LEVEL` and every `PAMU_*` variable from the environment and points `bootstrap.GLOBAL_SETTINGS_PATH` at a temp path (mark a test `real_global_settings_path` to keep the real constant). Other helpers such as `tests/agent_app_fakes.py` and fixtures are defined per file. Tests set `MODEL_ID` via `monkeypatch.setenv` where needed.
- Tests that build a runtime or call `cli.main` inject `credentials_path=...` or monkeypatch `bootstrap.CREDENTIALS_PATH`. Follow that pattern — the default `auth.CREDENTIALS_PATH` points at the developer's real home directory.
- `cli.main`'s keyword injection surface (`runtime_factory`, `run_turn`, `start_threads`, `stop_threads`, `ui`, `credentials_path`, `configuration_check`) is exercised by tests; keep it compatible.
- `tests/test_cli_pty.py` drives a real PTY (`pty`, `termios`, `fcntl`) and cannot run on Windows.
- Terminal styling (`agent_app/theme.py`, `agent_app/rendering.py`) only applies when stdout is a TTY; captured output stays plain, so most tests are unaffected. PTY tests set `NO_COLOR=1` for exact-byte assertions and wait for the `❯` prompt marker (the welcome panel also draws `─`). pytest re-captures `sys.stdout` per test phase, so patch it inside the test body, not in a fixture. Tool call lines (`agent_app/tool_display.py`) hang off the `ToolStart`/`ToolResult` hook events, which only the main loop (`core/loop.py`) fires — subagents and teammates never trigger them.
- Tests assert exact user-facing strings. CLI/REPL output is written in Chinese (`agent_app/cli.py`, `agent_app/branding.py`, `agent_app/onboarding.py`); change messages and their assertions together.

## Generated and untracked files

- `.pamu/` (runtime state, has its own `.gitignore` ignoring everything except itself), `.venv/`, `__pycache__/`, `.pytest_cache/`, `.ruff_cache/`, `*.egg-info/`, `.settings`, `.env` are generated or ignored — do not edit or commit them.
- `docs/` is ignored by `.gitignore` (`git ls-files docs` is empty), including the local acceptance matrix `docs/ACCEPTANCE.md`. Anything written under `docs/` is not tracked; tracked documentation belongs in `README.md` (Chinese, primary) and `README.en.md` (English); keep the two in sync.

## Completion criteria

- `uv run pytest -q` passes.
- Inspect the staged diff and confirm no credential values, `.settings`/`.env` files, or `.pamu/` state are included, per README "安全" / README.en.md "Security".
