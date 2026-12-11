# Native Capability Hooks Consolidation (D24) — Design

Date: 2026-12-11
Status: Approved (design); implementation complete and verified.
Roadmap: D24 — one native capability seam for tool hooks, tool error guarding,
reminders, and context-window recovery.
Depends on: `2026-11-20-compaction-design.md` (automatic compaction),
`2026-11-22-lsp-nonblocking-diagnostics-design.md` (reminders, LSP service),
`2026-11-22-agent-plugins-hooks-design.md` (`PluginHooks`).

## Goal

Consolidate the agent runtime's duplicated extension mechanisms onto the native
`AbstractCapability` hooks of pydantic-ai 2.69.0 so that the harness has exactly
one way to observe and modify a run: an ordered list of capabilities attached by
`build_agent`. Today four mechanisms bypass that seam:

- post-success tool hooks, run through a wrapper that the tool registry puts
  around each registered native tool (`tools/registry.py:71–104`),
- the `_guard_tool` function wrapper (`agent_factory.py:28–45`),
- reminders appended to the user prompt text (`SessionReminder`, `lsp_reminders`),
- a whole-run retry loop for context-window overflow (`run.py:147–183`).

After this change each is a capability, the wrappers and the retry loop are
deleted, and `EventBus` remains a transport-only fan-out with no behaviour.

## Current state

| Mechanism | Today's seam | Native seam after this change |
|---|---|---|
| Post-success tool hooks (`tools/registry.py:71–104`) | callable wrapper around each registered native tool when the registry has hooks; a hook receives a `ToolHookContext` after success and may return text that is appended to a string result | `after_tool_execute` |
| Tool error guard (`agent_factory.py:28–45`, applied at `:98`) | `_guard_tool` wrapper on native and subagent tools only; MCP tools unguarded. It re-raises a tool's own `ModelRetry` and wraps any other exception in `ModelRetry(f"{name} failed: {message}")` (`:38–43`), so a failure reaches the model as a retry request and never reaches a plugin `tool_error` hook | `on_tool_execute_error` with the same coverage and the same retry message |
| Reminders (`middleware.py:27` and `lsp/diagnostics.py:65` both define `SessionReminder`; four call sites pass `reminders=lsp_reminders()`) | reminder text appended to the user prompt sent to the model (`harness.py:192–208`) | `before_model_request` enqueueing a request-scoped `SystemPromptPart` |
| Context-window recovery (`run.py:147–183`, `middleware.py:38–40`, `harness.py:242`) | whole run re-run with the same prompt and a replacement `message_history`, at most once per run | `on_model_request_error` raising `RetryModelRequest`; `prepare_model_request` applies the replacement on `attempt > 1` |

Only `PluginHooks` (`agentbox_api/plugin_hooks.py`) already uses the native
seam; `build_agent` appends it after context editing
(`agent_factory.py:108–116`). Harness-side capabilities are added next to it in
a deliberate order.

The registry's hook parameter is filled at `skills.py:481` and `runtime.py:154`.
The four reminder call sites are `a2a_executor.py:178`, `acp_server.py:416`,
`routers/sessions.py:721`, and `subagent_sessions.py:539`. The two production
tool hooks are the LSP notify hook (`lsp/diagnostics.py:529`) and the
nested-instructions hook (`agentbox_api/project_instructions.py:375–380`).

## Native contracts relied on

Pinned by reading the installed `pydantic_ai` 2.69.0 sources
(`.venv/Lib/site-packages/pydantic_ai/`):

- Tool hooks are keyword-only after the run context. They take `call: ToolCallPart`,
  `tool_def`, and `args`, then `result` or `error`
  (`capabilities/abstract.py:1371–1379`, `:1414–1422`). `ValidatedToolArgs` is an
  alias of `dict[str, Any]` (`:106`).
- Dispatch order (`capabilities/combined.py`): `before_tool_execute` folds `args`
  in list order (`:905–908`); `after_tool_execute` folds `result` in reverse order,
  each hook's return value becoming the next hook's input (`:919–924`); error hooks
  run in reverse order; `wrap_tool_execute` builds its chain over the list in
  reverse (`:935–939`).
- `after_tool_execute` must return the result it wants to keep: the default is
  `return result` (`capabilities/abstract.py:1390`).
- An error hook that does not handle an error must raise it. Any `return` ends
  the error chain, whatever its value (`capabilities/combined.py:956–958` for
  tools, `:814–816` for model requests). An exception raised by a hook, the original
  error included, is handed to the next hook as the error (`:959–960`,
  `:822–823`), and the error is raised after the last hook (`:961`, `:824`). The
  documented default is `raise error` (`capabilities/abstract.py:1238`,
  `:1447–1451`).
- `on_tool_execute_error` contract (`capabilities/abstract.py:1428–1431`): raise the
  original error to propagate it, return a value to use it as the tool result, or
  raise `ModelRetry` to ask the model to redo the call. The hook is not called for a
  retry signal, such as the `ToolRetryError` a tool's own `ModelRetry` becomes
  (`:1436–1445`).
- `on_model_request_error` takes keyword-only `request_context` and `error` and
  is declared to return a `ModelResponse` (`capabilities/abstract.py:1212–1218`).
  Raise to propagate, return a response to replace the failed call, or raise
  `RetryModelRequest` to make another attempt (`:1227–1233`). The dispatcher
  re-raises `RetryModelRequest` out of the chain (`capabilities/combined.py:817–821`).
- `before_model_request(self, ctx, request_context)` takes the request context
  positionally and returns it (`capabilities/abstract.py:1117–1121`).
- `RunContext.messages` is the persistent history, a plain list
  (`_run_context.py:262–263`). Assigning or slicing it is the documented way to
  rewrite persistent history; `ModelRequestContext.messages` is request-only
  (`capabilities/abstract.py:1124`, `models/__init__.py:608`), and its messages
  may share part objects with persistent history, so in-place mutation of a
  part is not request-only (`models/__init__.py:621–623`).
- By the time `on_model_request_error` runs, `request_context.messages` no
  longer holds the request as the before-chain left it: each attempt rewrites
  it into the model-prepared form, merging consecutive requests and inlining
  system prompts (`_agent_graph.py:3341–3355`), without changing the stored
  history. A hook that rebuilds a request therefore reads `ctx.messages`.
- Content enqueued in `before_model_request` is added as its own `ModelRequest`
  after the request being prepared and is mirrored into the persistent history
  (`_agent_graph.py:3092–3100`). When a request is rendered, every
  request-scoped part of the current request is moved to the end of its last
  request (`models/__init__.py:4623–4665`), so where such a part sits in the
  history does not change what the model reads.
- The graph mirrors before-chain appends to `request_context.messages` back into
  persistent history only for the before-chain; `wrap` and `after` hooks see a
  request-only list (`_agent_graph.py:3081–3090`). It snapshots the final
  request into `request_context.messages` as a plain list (`:3105`).
- Retry contract (`exceptions.py:246–270`): after `RetryModelRequest` only
  `prepare_model_request` is re-run per attempt; `on_model_request_error`
  receives `request_context.attempt`; `before_model_request` and
  `wrap_model_request` are not re-run. Per attempt the graph restores the
  attempt baseline into `request_context` (`_agent_graph.py:3457`) and then
  prepares the attempt (`:3280`).
- `ModelContextWindowExceededError` is a `ModelRequestRejectedError`
  (`exceptions.py:836`) raised before any model output exists
  (`_agent_graph.py:3443–3453`). Attempts are capped at
  `MAX_MODEL_REQUEST_ATTEMPTS = 100` (`:449–450`); exceeding the cap raises
  `UserError` (`:3551`).
- `ProcessHistory`, the capability that runs history processors, implements only
  `before_model_request` (`capabilities/process_history.py:26–31`).
- There is no native `on_context_overflow` hook upstream; the only recovery
  entry point for a context-window error is `on_model_request_error`.
- Compaction-like rewrites belong in `prepare_model_request`; injected
  messages belong in `before_model_request`.
- `RunContext.enqueue(*content, priority='asap')` (`_run_context.py:985–989`) is
  the supported way to add parts from a capability hook. Content enqueued in
  `before_model_request` is delivered in the current request and kept in the
  message history (`_agent_graph.py:3092–3097`). Appending to
  `request_context.messages` by hand is a deprecated write-back
  (`_history_mirroring.py:1–64`).
- `SystemPromptPart.scope` is `'conversation'`, the default, or `'request'`
  (`messages.py:269–283`). A request-scoped part stays in the message history
  like any other part but is shown only in the request it belongs to.
- `FunctionModel(stream_function=)` can raise on chosen calls, which lets tests
  drive overflow deterministically.

## Decisions

- **One seam.** Every harness-side extension is an `AbstractCapability`
  subclass placed by `build_agent` in one deliberate, ordered capability list.
  No tool-function wrapper and no harness-level run loop survives the change.
- **The registry stores tool definitions only.** The post-success hook seam of
  `ToolRegistry` (`tools/registry.py:71–104`) is deleted, not wrapped.
- **Raw `args` and `result`, after success only.** The tool-hook capability
  reproduces the registry's contract: a hook sees the arguments the tool was
  called with, as a mapping, and the raw Python return value of the tool
  function, and only when the call succeeded. It does not see the final
  `ToolReturnPart` content, and a failing hook is logged and never fails the
  tool call.
- **The guard is a capability and keeps its contract.** `_guard_tool` is
  replaced by an `on_tool_execute_error` capability that logs the tool name and
  error as today and raises `ModelRetry(f"{name} failed: {message}")`, so the
  model is asked to retry exactly as today. A tool's own `ModelRetry` is not
  logged as a failure, as today. The guard raises in every branch, whether it
  converts the error or passes it on, because a returned value replaces the
  result and a bare `return` ends the error chain (see "Tool error guard
  capability").
- **The guard keeps today's coverage.** It applies to the tools `build_agent`
  registers, which are the tools `_guard_tool` wraps today. MCP tools are left
  to the plugin `tool_error` hooks and the library's default handling, as today.
  The covered set is a constructor argument, so widening it later is a small,
  separately tested change.
- **A retry request is not a tool error.** The library hands an exception raised
  by one error hook to the next hook, so the `ModelRetry` the guard raises would
  otherwise reach `PluginHooks` and run plugin `tool_error` hooks
  (`agentbox_api/plugin_hooks.py:742–789`) for a failure that has already become
  a retry request. `PluginHooks.on_tool_execute_error` therefore re-raises a
  `ModelRetry` it receives as the error, without running plugin hooks, matching
  the library's own rule that retry signals are not tool errors
  (`capabilities/abstract.py:1436–1445`). Plugin hooks keep seeing every other
  failure exactly as today.
- **Reminders are request-scoped system prompt parts.** A reminder is added to
  each model request by `before_model_request` through `ctx.enqueue` as a
  `SystemPromptPart` with `scope='request'`. The prompt is never modified and
  the persisted user turn stays the user's text. Like any request-scoped part,
  the reminder is part of the run's message history, but history is rebuilt
  from session turns for every run (`harness.py:190`), so it is not carried
  into a later run.
- **Recovery happens inside the run.** A context-window error raised before any
  model output triggers compaction inside the same run: the recovery
  capability raises `RetryModelRequest` once, and `prepare_model_request`
  substitutes the compacted history on the retry attempt. The whole-run
  re-run loop in `run.py` and every `on_context_overflow=` parameter are
  deleted.
- **At most one recovery per run.** A second context-window error in the same
  run is not recovered; it propagates as today.
- **The compaction summary is persisted on both paths.** The pre-run
  `compact()` path and the in-run recovery path both write the summary turn
  through `CompactionMiddleware`, so an in-run recovery is visible in session
  history and in the UI.
- **`PluginHooks` stays the plugin seam; harness code is separate
  capabilities.** `PluginHooks.on_tool_execute_error` is left for plugin
  authors apart from the `ModelRetry` pass-through above. Harness
  infrastructure lives in its own capabilities and is placed
  deliberately by `build_agent`, so ordering between reminders, recovery and
  plugin hooks is explicit rather than inherited from an override.
- **`EventBus` stays transport-only.** No behaviour moves to the bus; the bus
  keeps publishing the same events from the same places.
- **No new setting and no version drift.** The design relies only on the
  contracts above, all pinned against pydantic-ai 2.69.0. The pinned version
  is not bumped by this work.
- **Replace, don't layer.** `make_lsp_hook`, `_guard_tool`, the registry hook
  parameter, the `on_context_overflow=` parameter, `RunMiddleware.recover` and
  the prompt-suffixing code are deleted, the duplicate `SessionReminder`
  definition is removed, and every call site and test is updated. No alias,
  re-export or compatibility path is kept.

## Capability model

### Tool hook capability

A small harness capability holds an ordered list of post-success tool hooks
and exposes them through the native after hook:

```python
class ToolHookCapability(AbstractCapability):
    def __init__(self, hooks: Sequence[ToolHook], *, covered: frozenset[str]) -> None: ...

    async def after_tool_execute(
        self, ctx: RunContext[AgentDeps], *, call: ToolCallPart, tool_def: ToolDefinition,  # noqa: E501
        args: dict[str, Any], result: Any,
    ) -> Any:
        if tool_def.name not in self.covered:  # not a native tool: MCP or subagent session
            return result
        extras: list[str] = []
        for hook in self.hooks:
            try:
                extra = await hook(
                    ToolHookContext(tool_name=tool_def.name, args=args, result=result)
                )
            except Exception:
                logger.exception("tool hook failed tool={}", tool_def.name)
                continue
            if extra:
                extras.append(extra)
        if extras and isinstance(result, str):
            return "\n\n".join([result, *extras])
        return result
```

- The hook callable keeps the shape the registry seam uses today
  (`hook(ctx: ToolHookContext) -> str | None`), so existing hooks are moved, not
  rewritten. Every hook is offered every successful call of a native tool and
  decides by tool name whether it applies, as the LSP notify hook does
  (`lsp/diagnostics.py:545`). That rule is not widened: subagent-session tools
  and MCP tools are not offered, as today. ``covered`` holds the names of the
  native tools selected for the run, derived the way the guard derives its own
  set; the call of any other tool is returned untouched.
- `ToolHookContext` moves next to the capability and loses `root`, which no
  production hook reads (`lsp/diagnostics.py:544–551`,
  `agentbox_api/project_instructions.py:375–380`).
- The registry's rebinding of positional arguments to parameter names
  (`tools/registry.py:78–83`) is deleted with the wrapper: the native hook
  already receives the arguments as a mapping.
- `before_tool_execute`, `on_tool_execute_error` and `wrap_tool_execute` are
  not implemented by this capability. The hooks do not mutate `args`.
- Hook exceptions are caught, logged through `loguru.logger`, and swallowed, as
  the registry does today (`tools/registry.py:95–97`).
- The LSP notify hook (`make_lsp_notify_hook`, `lsp/diagnostics.py:529`) is
  unchanged and is one of the hook callables the capability is given.
  `make_lsp_hook` (`lsp/hooks.py:44`), which has no caller outside tests, is
  deleted together with the registry hook parameter.

### Tool error guard capability

```python
class ToolErrorGuard(AbstractCapability):
    def __init__(self, covered: frozenset[str]) -> None: ...

    async def on_tool_execute_error(
        self, ctx: RunContext[AgentDeps], *, call: ToolCallPart, tool_def: ToolDefinition,  # noqa: E501
        args: dict[str, Any], error: Exception,
    ) -> Any:
        if tool_def.name not in self.covered:
            raise error  # a return would end the error chain
        message = str(error) or type(error).__name__
        logger.warning("tool failed name={} error={}", tool_def.name, message)
        raise ModelRetry(f"{tool_def.name} failed: {message}") from error
```

- `covered` holds the names of the native and subagent-session tools that
  `build_agent` registers, the tools `_guard_tool` wraps today
  (`agent_factory.py:90–98`). A tool outside the set is passed on with
  `raise error`, so an MCP tool failure keeps reaching plugin `tool_error`
  hooks.
- The log line carries the same two fields as today's (`agent_factory.py:42`).
  An error with empty text is described by its class name, as today (`:41`).
- A tool's own `ModelRetry` never reaches the hook
  (`capabilities/abstract.py:1440–1441`), so it reaches the model as is and is
  not logged, as today (`agent_factory.py:38–39`).
- Error hooks run in reverse capability-list order, so the guard is placed
  last in the list and runs first, before any plugin hook.
- The plan's first task proves on the installed sources, with tests written
  before the wrapper is removed, that a value returned by an error hook becomes
  the tool result, that a raised exception reaches the next hook, that the
  guard's `ModelRetry` reaches the model as a retry request, and that plugin
  `tool_error` hooks do not run for it.

### Reminder capability

Reminder providers are configured exactly as today: the four call sites that
pass `reminders=lsp_reminders()` hand providers to the harness, which calls each
provider once per run and skips one that fails (`harness.py:192–202`). The
resulting texts are handed to a capability instead of being appended to the
prompt text.

```python
class ReminderCapability(AbstractCapability):
    def __init__(self, reminders: Sequence[str]) -> None: ...

    async def before_model_request(
        self, ctx: RunContext[AgentDeps], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        for text in self.reminders:
            ctx.enqueue(SystemPromptPart(content=text, scope='request'))
        return request_context
```

- One `SystemPromptPart` is enqueued per reminder text on every model request
  of the run. Today's appended text stays in the first request for the whole
  run, so the model sees the reminders as often as before.
- `scope='request'` is passed explicitly because the default is `'conversation'`
  (`messages.py:269`).
- `SessionReminder` is defined once, in a new `agentbox_harness/reminders.py`
  that `middleware.py`, `lsp/diagnostics.py`, and `lsp_runtime.py:14` import. The
  duplicate definition in `lsp/diagnostics.py:65` is deleted.
- The prompt passed to the run manager is the user's text or the structured
  parts without any reminder (`harness.py:203–208`). The prompt-suffixing code
  is deleted.
- The capability implements no other hook. It only calls `ctx.enqueue`; it
  never assigns to `ctx.messages` or `request_context.messages`.

### Context-window recovery capability

`CompactionMiddleware` stays the owner of compaction policy and persistence:
`on_context_overflow()` (`compaction.py:116–130`) summarizes older turns,
inserts the summary turn, and returns replacement messages or `None`. Today
`RunMiddleware.recover` (`middleware.py:58–74`) fans that method out to the
middleware items and the run manager restarts the run on the result. A
capability binds the method to the native retry loop instead:

```python
class ContextRecoveryCapability(AbstractCapability):
    def __init__(
        self,
        compact: Callable[[], Awaitable[list[ModelMessage] | None]],
        *,
        user_turn_recorded: bool,
    ) -> None: ...

    async def on_model_request_error(
        self, ctx: RunContext[AgentDeps], *, request_context: ModelRequestContext, error: Exception,
    ) -> ModelResponse:
        if self._recovered or not isinstance(error, ModelContextWindowExceededError):
            raise error
        retry = await self._build_retry(ctx)  # None when compaction cannot help
        if retry is None:
            raise error
        self._recovered = True
        self._retry_messages = retry
        self._failed_request = request_context
        ctx.messages[:] = retry  # later request steps of this run start from the compacted history
        raise RetryModelRequest()

    async def prepare_model_request(
        self, ctx: RunContext[AgentDeps], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        if (  # a later attempt of the request that overflowed, never another request step
            self._retry_messages is not None
            and request_context is self._failed_request
            and request_context.attempt > 1
        ):
            request_context.messages[:] = self._retry_messages
        return request_context
```

- Every branch that does not recover re-raises with `raise error`. Returning is
  not an option: the dispatcher returns whatever the first hook returns
  (`capabilities/combined.py:814–816`), which would end the error chain before
  any plugin hook that handles model request errors sees the error.
- `compact` is the compaction middleware's `on_context_overflow` with the
  run's harness `RunContext` already applied (`functools.partial`): that method
  takes the harness `RunContext`, not the pydantic-ai one the hook receives.
  `user_turn_recorded` says whether the harness recorded the current turn
  before the run (`harness.py:180–190`).

`_build_retry` returns the retry request:

```text
[*compacted_prefix, ModelRequest(user-prompt parts), ModelRequest(request-scoped parts)]
```

- `turn_tail` is copied from the end of the run's persistent history
  (`ctx.messages`), which still holds the request as the before-chain left it;
  `request_context.messages` has already been rewritten into the model-prepared
  form when the error hook runs. The tail is a new `ModelRequest` holding only
  the user-prompt parts of the last request that contains a `UserPromptPart`,
  followed, when there are any, by the request-scoped system prompt parts,
  which carry the reminders. Rendering moves every request-scoped part of the
  current request to the end of its last request, so their place in the tail
  does not change what the model reads. Partial model responses and tool
  returns produced earlier in the run are dropped, as in today's re-run, where
  the model plans again from the user turn.
- `compacted_prefix` is the replacement history returned by compaction. When
  the harness has already recorded the current turn in the session
  (`user_turn_recorded`), that history ends with a request holding the turn
  (`harness.py:180–190`, `messages.py:27–29`) and that trailing request is
  dropped, so the retry request carries the turn once. Today's attempts pass
  the rebuilt history together with the prompt (`run.py:133–139`).
- Reminders are carried explicitly because `before_model_request`, which
  enqueues them, is not re-run for the retried attempt; replacing
  `request_context.messages` wholesale would otherwise drop them. Only the
  request-scoped parts enqueued after the latest model response are carried,
  so parts kept for an earlier request of the run are not repeated.
- If the overflowing request holds no user prompt, or compaction returns
  nothing (nothing to compact), the capability re-raises and the error
  propagates as today.
- `self._retry_messages` is applied whenever `prepare_model_request` runs for a
  later attempt of the request that overflowed. The graph restores the attempt
  baseline into `request_context` before each attempt, so the replacement has
  to be re-applied on every later attempt, not only on the second one.
- The replacement must never touch a later request step of the same run (one
  built after the retry succeeded, which holds new tool returns). On the
  installed graph a new request step is a new request context with
  `attempt == 1` (pinned by `test_capability_contracts.py`), and a retry that
  another capability asks for at that step is a later attempt of that other
  context. The replacement is therefore applied only when
  `request_context.attempt > 1` and `request_context is self._failed_request`,
  the context object the graph reuses for every attempt of the overflowed
  request.
- At most one recovery happens per run: `self._recovered` is run-scoped. A
  second overflow error in the same run propagates, exactly like today. The
  capability is created by `build_agent`, which the harness calls for every
  run (`harness.py:221`), so the flag is never carried from one run to the
  next.
- Context editing is not re-applied to the retry request: `ProcessHistory`
  runs in `before_model_request` (`capabilities/process_history.py:31`), which
  is not re-run for the retried attempt. Later request steps of the run are
  processed as usual. The task that introduces the capability pins the retry
  request with a test that has context editing enabled.
- A retry that overflows again because compaction could not free enough room
  is covered by the rule above: the error propagates and the run fails as
  today.

### Capability ordering

`build_agent` (`agent_factory.py`) builds one explicit, ordered list. The
order is part of the design because the library runs `before` and `prepare`
hooks in list order and `after` and error hooks in reverse order.

```text
[ProcessHistory (when context editing is enabled), PluginHooks (when enabled),
 ReminderCapability, ToolHookCapability, ContextRecoveryCapability, ToolErrorGuard]
```

- `ProcessHistory` and `PluginHooks` keep the positions they have today: context
  editing first, when enabled, then plugin hooks (`agent_factory.py:108–116`).
- Plugin hooks therefore run their `before` hooks before any harness hook and
  their `after` and error hooks after it.
- The guard is last, so it is the first error hook to run.
- `ContextRecoveryCapability` is the only harness capability with a model-request
  error hook, so it sees a context-window error before any plugin hook. When it
  does not recover it re-raises, and plugin hooks that handle model request
  errors still receive the error.
- The four harness capabilities implement disjoint hooks, so their relative order
  does not change what runs.
- `run.py` no longer takes `on_context_overflow`, and the parameter is
  removed from every caller rather than kept as an unused option.
- Capabilities are passed to the agent constructor, one per mechanism, with no
  wrapper class that bundles them and no class that implements several
  mechanisms at once.

### Event bus

`EventBus` stays a transport for what the run emits. It does not call plugins
and plugins do not subscribe to it. This design does not add or remove any
event.

## Testing

Tests live in `packages/agentbox-harness/tests/`, except the plugin-hook test.

- **Native contracts** (`test_capability_contracts.py`, written before any
  production change): on the installed pydantic-ai, a value returned by an
  error hook becomes the tool result, a raised exception is handed to the next
  hook, a `return` ends the error chain, a `ModelRetry` raised by an error hook
  reaches the model as a retry, a tool's own `ModelRetry` does not reach the
  hook, and `RetryModelRequest` leads to a second attempt on which
  `prepare_model_request` sees `attempt == 2`.
- **Tool hooks** (`test_tool_hooks.py`, replacing the hook tests of
  `test_tool_registry.py` at `:39`, `:50`, `:63`, and `:92`): a hook receives the
  tool name, the arguments, and the result; returned text is appended to a
  string result; a non-string result is returned unchanged; a failing hook is
  logged and swallowed; a call of a tool outside the covered set is not offered.
- **Tool error guard** (`test_tool_errors.py`): a failing covered tool yields a
  retry prompt containing `"<name> failed: <message>"`; an error with empty text
  uses the class name; a tool's own `ModelRetry` is passed on unchanged and is
  not logged; a failure of an uncovered tool propagates. Plugin `tool_error`
  hooks do not run for the guard's retry request
  (`packages/agentbox-api/tests/test_plugin_hooks_capability.py`).
- **Reminders** (`test_harness_reminders.py`): every model request of the run
  carries one `SystemPromptPart` per reminder with `scope='request'`; the prompt
  and the persisted user turn contain no reminder text; a failing provider is
  skipped.
- **Recovery** (`test_run_retry.py`): with a `FunctionModel(stream_function=)`
  that raises `ModelContextWindowExceededError`, the run makes a second attempt
  on a compacted request that carries the user turn once and the reminders; the
  summary turn is persisted; a second overflow propagates; attempt numbering
  restarts at 1 for a later request step; a later request step keeps its own
  tool returns; and a run with context editing enabled sends the retry request
  defined above.
- **Ordering** (`test_agent_factory.py`): the capability list is the one this
  design defines, with context editing first and the guard last.
- **Regression sweep**: `uv run pytest packages/agentbox-harness -q` and
  `uv run pytest packages/agentbox-api -q` pass after every task, and
  `git grep` for `_guard_tool`, `make_lsp_hook`, `effective_prompt`, and
  `RunMiddleware.recover` under `packages/*/src` finds nothing.

## Out of scope

- Widening the guard to MCP tools or to tools a plugin registers.
- Changing which events plugin hooks receive, beyond the `ModelRetry`
  pass-through described above.
- Persisting reminders as session turns, or changing how the UI shows system
  prompt parts.
- Bumping pydantic-ai, or adding an upstream `on_context_overflow` hook.
- The current turn being present both in the rebuilt history and in the prompt
  of today's attempts when the harness records it (`harness.py:180–190`,
  `run.py:133–139`); only the retry request is defined here.

## References

- Installed contracts: `.venv/Lib/site-packages/pydantic_ai/capabilities/abstract.py`,
  `capabilities/combined.py`, `capabilities/process_history.py`, `messages.py`,
  `_run_context.py`, `exceptions.py`, `_agent_graph.py`.
- Code this design replaces: `tools/registry.py:71–104`, `agent_factory.py:28–45`
  and `:90–116`, `lsp/diagnostics.py:65` and `:529–551`, `lsp/hooks.py:44`,
  `middleware.py:27–30` and `:38–74`, `harness.py:192–208` and `:242`,
  `run.py:108–183`, `agentbox_api/plugin_hooks.py:742–789`.
- Related designs: `2026-11-20-compaction-design.md`,
  `2026-11-22-lsp-nonblocking-diagnostics-design.md`,
  `2026-11-22-agent-plugins-hooks-design.md`.
- Implementation plan: `docs/superpowers/plans/2026-12-12-native-capability-hooks.md`.
- Tests of the replaced mechanisms: `test_tool_registry.py`, `test_lsp_hook.py`,
  `test_lsp_real.py`, `test_harness_reminders.py`, `test_run_retry.py`,
  `test_compaction.py`, `test_middleware.py`.
