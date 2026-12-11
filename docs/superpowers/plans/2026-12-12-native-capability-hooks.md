# Native Capability Hooks Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

Status: Implemented and verified (harness, API, models and providers suites green; Ruff and ty clean apart from two pre-existing ty diagnostics in agentbox-models). Where the installed pydantic-ai behaved differently from this plan's text, the implementation and the spec follow the library; the spec records each case.

**Goal:** Consolidate the harness's four extension mechanisms (post-success tool hooks, the tool error guard, reminders, and context-window recovery) onto pydantic-ai 2.69 capability hooks, and delete the wrappers and the whole-run retry loop.

**Architecture:** Four small `AbstractCapability` subclasses in one harness module, placed by `build_agent` in one ordered list after `ProcessHistory` and `PluginHooks`. The tool registry stores tool definitions only. `PluginHooks` re-raises a `ModelRetry` it receives as an error. Design: `docs/superpowers/specs/2026-12-11-native-capability-hooks-design.md`. Line pins in this plan refer to the code as it is before the plan starts.

**Tech Stack:** Python 3.11+, pydantic-ai 2.69 (`AbstractCapability`, `ModelRequestContext`, `RetryModelRequest`, `SystemPromptPart`, `FunctionModel(stream_function=)`), pytest/pytest-asyncio, loguru.

## Global Constraints

- Python line length 100; Ruff target py311; Google-style docstrings for production modules, classes, and public functions.
- Do **not** commit unless the user explicitly asks.
- Do not bump pydantic-ai; rely only on the contracts pinned in the design.
- Replace, don't layer: no alias, re-export, or compatibility path for `_guard_tool`, `make_lsp_hook`, the registry `hooks=` parameter, `on_context_overflow=`, `effective_prompt`, or `RunMiddleware.recover`.
- An error hook that does not handle an error raises it; it never returns.
- Backend tests: run one package per invocation. Checks: `uv run ruff check --fix packages`, `uv run ty check packages`.
- After every task: `uv run pytest packages/agentbox-harness -q` is green, and `uv run pytest packages/agentbox-api -q` is green when the task touches that package.
- If a proof in Task 1 contradicts the design, stop and report it before changing production code.

---

### Task 1: Prove the native hook contracts on the installed pydantic-ai

**Files:**
- Create: `packages/agentbox-harness/tests/test_capability_contracts.py`

**Interfaces:**
- Consumes: `pydantic_ai.Agent`, `pydantic_ai.models.function.FunctionModel`, `pydantic_ai.capabilities.AbstractCapability`, `pydantic_ai.messages` (`ModelRequest`, `RetryPromptPart`, `SystemPromptPart`, `UserPromptPart`), `pydantic_ai.exceptions` (`ModelContextWindowExceededError`, `ModelRetry`, `RetryModelRequest`).
- Produces: tests only; no production code changes.

- [x] **Step 1: Write tool-error hook tests**

Create `test_capability_contracts.py` with a `FunctionModel` whose stream function returns one tool call and then a final answer, a tool that can raise, and two recording capabilities passed in the order `inner`, then `outer`, the way `build_agent` builds its list (`agent_factory.py:117` onward). Each test pins what the installed library does:

```python
class Recorder(AbstractCapability):
    def __init__(self, name: str, behaviour: str) -> None:
        self.name, self.behaviour, self.seen = name, behaviour, []

    async def on_tool_execute_error(
        self, ctx, *, call, tool_def, args, error
    ) -> Any:
        self.seen.append(type(error).__name__)
        if self.behaviour == "return":
            return None
        if self.behaviour == "retry":
            raise ModelRetry(f"{tool_def.name} failed: {error}")
        if self.behaviour == "value":
            return "fallback"
        raise error
```

- `test_returned_value_is_the_tool_result`: `inner` uses `"value"`; the run succeeds, the tool result is `"fallback"`, and `outer.seen == []`.
- `test_return_ends_the_error_chain`: `inner` uses `"return"`; `outer.seen == []`.
- `test_raised_error_reaches_the_next_hook`: `inner` uses `"raise"`; `outer.seen == ["ValueError"]` and the run raises `ValueError`.
- `test_hook_model_retry_reaches_the_model`: `inner` uses `"retry"`; `outer.seen == ["ModelRetry"]` and the run's messages hold a `RetryPromptPart` containing `"failed:"`.
- `test_tool_model_retry_skips_the_error_hook`: the tool raises `ModelRetry("again")`; `inner.seen == []`.

- [x] **Step 2: Write model-request and reminder tests**

Reuse the recorder pattern with `on_model_request_error(self, ctx, *, request_context, error)` and `prepare_model_request(self, ctx, request_context)`, and a `FunctionModel(stream_function=...)` that raises `ModelContextWindowExceededError("test", "too long")` on a chosen call, as `tests/test_run_retry.py:22` does.

- `test_retry_model_request_runs_prepare_on_attempt_two`: the error hook raises `RetryModelRequest`; `prepare_model_request` records `[1, 2]` and the run succeeds on the second attempt.
- `test_request_error_hook_raise_keeps_the_chain`: `inner` re-raises; `outer.seen == ["ModelContextWindowExceededError"]` and the run raises.
- `test_request_error_hook_return_ends_the_chain`: `inner` returns `None`; `outer.seen == []`.
- `test_attempts_restart_for_a_new_request_step`: the first request is retried, then a tool call leads to a second request step; the attempts recorded for that step start at `1`.
- `test_request_scoped_system_prompt_is_in_every_request`: a capability's `before_model_request(self, ctx, request_context)` calls `ctx.enqueue(SystemPromptPart(content="note", scope='request'))` and returns `request_context`; with a tool call between two requests, the messages the model receives in each request contain the part, and `result.all_messages()` contains it too.

- [x] **Step 3: Run the proofs**

**Run:** `uv run pytest packages/agentbox-harness/tests/test_capability_contracts.py -q`
**Expected:** all pass. A failure means a contract pinned in the design does not hold on the installed version: stop and report it before Task 2.

---

### Task 2: Tool error guard capability

**Files:**
- Create: `packages/agentbox-harness/src/agentbox_harness/capabilities.py`
- Modify: `packages/agentbox-harness/src/agentbox_harness/agent_factory.py` (delete `_guard_tool` at `:28–45` and its use at `:96–98`; extend the capability list at `:108–116`)
- Modify: `packages/agentbox-api/src/agentbox_api/plugin_hooks.py` (`on_tool_execute_error`, `:742–789`)
- Test: `packages/agentbox-harness/tests/test_tool_errors.py`, `packages/agentbox-api/tests/test_plugin_hooks_capability.py`

**Interfaces:**
- Produces: `ToolErrorGuard(covered: frozenset[str])`, an `AbstractCapability` that implements `on_tool_execute_error` only.
- Consumes: `pydantic_ai.exceptions.ModelRetry`, `loguru.logger`.

- [x] **Step 1: Write failing guard tests**

Extend `test_tool_errors.py`. Drive `build_agent` with a `FunctionModel` that calls a tool and then answers; capture `loguru` output where a log line is asserted.

- A registered tool that raises `ValueError("boom")` gives a `RetryPromptPart` whose content contains `"<tool name> failed: boom"`, and the warning `tool failed name=<tool name> error=boom` is logged once.
- A tool that raises `ValueError()` (empty text) gives `"<tool name> failed: ValueError"`.
- A tool that raises `ModelRetry("again")` gives a `RetryPromptPart` containing `"again"` and no `tool failed` warning.
- In a test agent whose list is `[recorder, ToolErrorGuard(covered=frozenset())]`, the recorder receives the original error, which is the path an MCP tool failure takes.

**Run:** `uv run pytest packages/agentbox-harness/tests/test_tool_errors.py -q`
**Expected:** the new tests fail on import, because `ToolErrorGuard` does not exist yet.

- [x] **Step 2: Implement the guard**

Add `ToolErrorGuard` to `capabilities.py` with the behaviour of the design's sketch: `raise error` for a tool whose `tool_def.name` is not in `covered`; otherwise log `tool failed name={} error={}` and `raise ModelRetry(f"{tool_def.name} failed: {message}") from error`, where `message` is `str(error) or type(error).__name__`.

- [x] **Step 3: Wire it and delete the wrapper**

- In `build_agent`, build `covered` from the function names of the selected native and subagent-session tools, the attribute `_guard_tool` reads (`agent_factory.py:29`), and append `ToolErrorGuard(covered=covered)` to the capability list, last.
- Delete `_guard_tool` (`:28–45`), the comment and the wrapping at `:96–98`, and update the docstring sentence that describes the wrapping (`:63`).
- Update the `plugin_hooks` argument description of the docstring (`:77`) to name the harness capabilities added after it.

- [x] **Step 4: Make `PluginHooks` pass a `ModelRetry` through**

In `plugin_hooks.py`, at the top of `on_tool_execute_error` (`:742`), re-raise a `ModelRetry` unchanged before any plugin hook runs, and describe it in the docstring (`:751–766`). Add a test to `test_plugin_hooks_capability.py`: with a `ModelRetry` as `error`, no plugin `tool_error` hook runs and the same exception is re-raised; with any other error, hooks run as before.

- [x] **Step 5: Verify**

**Run:** `uv run pytest packages/agentbox-harness -q`, then `uv run pytest packages/agentbox-api -q`, then `uv run ruff check --fix packages` and `uv run ty check packages`.
**Expected:** all green.

---

### Task 3: Tool hook capability and registry seam removal

**Files:**
- Modify: `packages/agentbox-harness/src/agentbox_harness/capabilities.py` (add `ToolHookCapability`; move `ToolHookContext` here)
- Modify: `packages/agentbox-harness/src/agentbox_harness/tools/registry.py` (delete the wrapper and the `hooks` and `root` parameters, `:56–105`)
- Modify: `packages/agentbox-harness/src/agentbox_harness/agent_factory.py` (accept `tool_hooks`; add the capability)
- Modify: `packages/agentbox-harness/src/agentbox_harness/harness.py` (pass the hook callables to `build_agent`)
- Modify: `packages/agentbox-harness/src/agentbox_harness/lsp/hooks.py` (delete `make_lsp_hook`, `:44`)
- Modify: `packages/agentbox-api/src/agentbox_api/runtime.py:154` and `packages/agentbox-api/src/agentbox_api/skills.py:481` (stop passing `hooks=` to the registry; route the hook callables to the path that reaches `build_agent`)
- Test: `packages/agentbox-harness/tests/test_tool_hooks.py` (create), `test_tool_registry.py`, `test_lsp_hook.py`, `test_lsp_real.py`

**Interfaces:**
- Produces: `ToolHookCapability(hooks: Sequence[ToolHook])` and `ToolHookContext(tool_name, args, result)`.
- Removes: the `hooks=` and `root=` parameters of `ToolRegistry`, `make_lsp_hook`, and `ToolHookContext.root`.

- [x] **Step 1: Write failing capability tests**

Create `test_tool_hooks.py` with an agent whose capability list holds a `ToolHookCapability`, built the way `build_agent` builds its list.

- A hook receives the tool name, the arguments, and the result of the call.
- A hook that returns text, with a string result, gives `"<result>\n\n<text>"`; the same hook with a dict result leaves the result unchanged.
- A hook that raises does not fail the call and logs `tool hook failed tool=<name>`.
- Two hooks run in registration order.

**Run:** `uv run pytest packages/agentbox-harness/tests/test_tool_hooks.py -q`
**Expected:** fails on import.

- [x] **Step 2: Implement the capability and wire it**

Add `ToolHookCapability` and `ToolHookContext` (without `root`) to `capabilities.py`, and import `ToolHookContext` from there everywhere it is used. Add `tool_hooks: Sequence[ToolHook] | None = None` to `build_agent` and place `ToolHookCapability(tool_hooks)` after `PluginHooks` when hooks are given. Have the harness pass its hook callables there.

- [x] **Step 3: Delete the registry seam**

Delete the wrapper, the `hooks` and `root` constructor parameters, and the hook paragraph of the `register` docstring (`tools/registry.py:56–105`), keeping `_Entry` and its `raw` field. Update `runtime.py:154` and `skills.py:481` so that the hook callables travel to `build_agent` instead of the registry. Delete `make_lsp_hook` and every import of it.

- [x] **Step 4: Migrate the tests**

- `test_tool_registry.py`: delete the four hook tests (`:39`, `:50`, `:63`, `:92`); `test_tool_hooks.py` now covers them.
- `test_lsp_hook.py`: rewrite the three tests that call `make_lsp_hook` (`:32`, `:46`, `:58`) against a hook callable driven through `ToolHookCapability`, or delete them with the helper if they only exercise the helper itself.
- `test_lsp_real.py`: replace the two `make_lsp_hook` uses (`:73`, `:134`) with `make_lsp_notify_hook` and assert the write notification.

- [x] **Step 5: Verify**

**Run:** `uv run pytest packages/agentbox-harness -q`, then `uv run pytest packages/agentbox-api -q`, then the Ruff and `ty` checks.
**Expected:** all green, and `git grep -n -E "_guard_tool|make_lsp_hook" -- "packages/*/src/*.py"` prints nothing.

---

### Task 4: Reminder capability

**Files:**
- Create: `packages/agentbox-harness/src/agentbox_harness/reminders.py` (`SessionReminder`)
- Modify: `packages/agentbox-harness/src/agentbox_harness/capabilities.py` (add `ReminderCapability`)
- Modify: `packages/agentbox-harness/src/agentbox_harness/middleware.py` (import `SessionReminder` from `reminders.py`; delete the definition at `:27–30`)
- Modify: `packages/agentbox-harness/src/agentbox_harness/lsp/diagnostics.py` (import it; delete the duplicate at `:65`)
- Modify: `packages/agentbox-api/src/agentbox_api/lsp_runtime.py:14` (import from `reminders.py`)
- Modify: `packages/agentbox-harness/src/agentbox_harness/harness.py` (hand the reminder texts to `build_agent`; delete the suffixing at `:202–208`; pass `user_message` and `prompt_override` at `:236` and `:241`)
- Modify: `packages/agentbox-harness/src/agentbox_harness/agent_factory.py` (accept `reminders`; add the capability)
- Test: `packages/agentbox-harness/tests/test_harness_reminders.py`

**Interfaces:**
- Produces: `agentbox_harness.reminders.SessionReminder` and `ReminderCapability(reminders: Sequence[str])`.
- Removes: the `SessionReminder` definitions in `middleware.py` and `lsp/diagnostics.py`, `effective_prompt`, and `effective_override`.

- [x] **Step 1: Rewrite the reminder tests**

Rewrite `test_harness_reminders.py` (its `_harness` helper at `:46–51` and the join test at `:81`) against a `FunctionModel` that records the messages of each request. Assert that:

- every model request of a run holds one `SystemPromptPart` per reminder text, in order, each with `scope == 'request'`;
- neither the `UserPromptPart` sent to the model nor the persisted user turn contains reminder text;
- a provider whose `reminder()` raises is skipped and the other reminders are still enqueued;
- the structured-prompt path (`prompt_override`) gets the parts too, with no reminder among its prompt parts.

**Run:** `uv run pytest packages/agentbox-harness/tests/test_harness_reminders.py -q`
**Expected:** fails, because reminders are still appended to the prompt.

- [x] **Step 2: Implement and wire**

- Create `reminders.py` with the `SessionReminder` protocol exactly as `middleware.py:27–30` defines it, and switch the three importers to it.
- Add `ReminderCapability` to `capabilities.py` with the design's sketch: in `before_model_request`, enqueue one `SystemPromptPart(content=text, scope='request')` per text and return the request context.
- In the harness, keep the provider loop (`harness.py:192–202`) but collect the texts into a list; delete the join and the suffixing (`:202–208`); pass the texts to `build_agent` as `reminders`, and pass `user_message` and `prompt_override` to the run manager.
- In `build_agent`, add `reminders: Sequence[str] | None = None` and place `ReminderCapability(reminders)` after `PluginHooks`, before the tool hook capability.

- [x] **Step 3: Verify**

**Run:** `uv run pytest packages/agentbox-harness -q`, then `uv run pytest packages/agentbox-api -q`, then the Ruff and `ty` checks.
**Expected:** all green, and `git grep -n "effective_prompt" -- "packages/*/src/*.py"` prints nothing.

---

### Task 5: Context-window recovery capability

**Files:**
- Modify: `packages/agentbox-harness/src/agentbox_harness/capabilities.py` (add `ContextRecoveryCapability`)
- Modify: `packages/agentbox-harness/src/agentbox_harness/run.py` (delete the `on_context_overflow` parameter and its docstrings at `:70`, `:84`, `:103`, `:118`, and `:123`, and the retry loop at `:147–183`; keep one attempt per run)
- Modify: `packages/agentbox-harness/src/agentbox_harness/harness.py` (delete the argument at `:242`; pass the compaction method and `record_user_turn` to `build_agent`)
- Modify: `packages/agentbox-harness/src/agentbox_harness/middleware.py` (delete `RunMiddleware.on_context_overflow` at `:38–40` and `recover` at `:58–74`)
- Modify: `packages/agentbox-harness/src/agentbox_harness/agent_factory.py` (accept the recovery inputs; add the capability)
- Modify: `packages/agentbox-harness/src/agentbox_harness/compaction.py:84` (docstring mention of the old callback name)
- Test: `packages/agentbox-harness/tests/test_run_retry.py`, `test_compaction.py`, `test_middleware.py`

**Interfaces:**
- Produces: `ContextRecoveryCapability(compact, *, user_turn_recorded)`, implementing `on_model_request_error` and `prepare_model_request`.
- Removes: the `on_context_overflow=` parameter of the run manager and `RunMiddleware.recover`.

- [x] **Step 1: Rewrite the recovery tests**

Rewrite `test_run_retry.py` around the harness and a `FunctionModel(stream_function=)` that raises `ModelContextWindowExceededError` on the first model call of the run. Assert that:

- the run succeeds after exactly one retry and no second run is started;
- the second request the model receives starts with the compaction summary request and holds exactly one request with the user prompt, followed by the reminder parts when reminders are configured;
- a summary turn is persisted in the session;
- a second overflow raises `ModelContextWindowExceededError` and no third attempt is made;
- attempt numbering restarts at 1 for a later request step, and that step's request keeps its own tool returns;
- with context editing enabled, the retry request is the one the design defines.

Update `test_compaction.py:93` to call `CompactionMiddleware.on_context_overflow` the way the capability calls it, and delete the fake `on_context_overflow` and the `recover` assertion in `test_middleware.py` (`:31`, `:48`).

**Run:** `uv run pytest packages/agentbox-harness/tests/test_run_retry.py -q`
**Expected:** fails, because the capability does not exist.

- [x] **Step 2: Implement and wire**

- Add `ContextRecoveryCapability` to `capabilities.py` following the design's sketch: every branch that does not recover re-raises; the recovering branch sets the run-scoped flag, rewrites `ctx.messages`, and raises `RetryModelRequest`; `prepare_model_request` reapplies the stored retry request when `attempt > 1`.
- Implement `_build_retry` as the design defines: drop the trailing copy of a recorded user turn from the compacted history, then append the request-scoped reminder parts and a new request holding the user-prompt parts.
- Before touching the retry loop, read it for any event it publishes on a successful recovery (`run.py:151–173`). If it publishes one, the capability must trigger the same event once per recovery through a callback, so that no event is added or removed.
- `build_agent` takes the compaction callable and `user_turn_recorded` and places the capability after the tool hook capability and before the guard.

- [x] **Step 3: Delete the run loop and the middleware fan-out**

Reduce `run.py` to a single attempt that still publishes the normalized error event before re-raising (`:174–183`). Delete `on_context_overflow` from `run_manager.start` and from its docstrings, the `lambda` in `harness.py`, and the two middleware members.

- [x] **Step 4: Verify**

**Run:** `uv run pytest packages/agentbox-harness -q`, then `uv run pytest packages/agentbox-api -q`, then the Ruff and `ty` checks.
**Expected:** all green, and `git grep -n -E "on_context_overflow=|middleware\.recover" -- "packages/*/src/*.py"` prints nothing.

---

### Task 6: Lock the capability order and finish the documentation

**Files:**
- Modify: `packages/agentbox-harness/tests/test_agent_factory.py`
- Modify: `docs/architecture/03-backend.md`, `docs/architecture/04-harness-runtime.md`, `docs/ROADMAP.md`

- [x] **Step 1: Lock the order**

Add a test to `test_agent_factory.py` that builds an agent with context editing, plugin hooks, tool hooks, reminders, and recovery configured and asserts that the capability list is exactly:

```text
[ProcessHistory, PluginHooks, ReminderCapability, ToolHookCapability,
 ContextRecoveryCapability, ToolErrorGuard]
```

Add a second test asserting that a build without the optional inputs adds only the guard.

- [x] **Step 2: Final sweep**

**Run:** `uv run pytest packages/agentbox-harness -q`, then `uv run pytest packages/agentbox-api -q`, `uv run pytest packages/agentbox-models -q`, and `uv run pytest packages/agentbox-providers -q`, one package per invocation; then `uv run ruff check --fix packages` and `uv run ty check packages`.
**Expected:** all green, and `git grep -n -E "_guard_tool|make_lsp_hook|effective_prompt|middleware\.recover|on_context_overflow=" -- "packages/*/src/*.py"` prints nothing.

- [x] **Step 3: Update the documentation**

Replace the two "Planned, D24" notes with descriptions of the implemented behaviour:

- `docs/architecture/03-backend.md`, step 3 of the request flow: the registry holds native tools, post-tool hooks are a capability the agent factory adds, and the subagent session runner is unchanged.
- `docs/architecture/04-harness-runtime.md`, the run recovery paragraph: a context-window error triggers compaction and a retry of the same request inside the run, at most once; tool hooks, the tool error guard and reminders are capabilities.
- `docs/ROADMAP.md`: row 47 stays; follow the roadmap's convention for marking the row once the implementation is verified.