import json
import logging
import random
import time
import uuid
from typing import Any, Dict, Generator, List, Optional, Tuple, Union

from simpleeval import InvalidExpression, NameNotDefined, simple_eval

from ..utils.llm import llm_client_response
from .conversation import Conversation
from .expresion_evaluator import ExpressionEvaluator

log = logging.getLogger(__name__)


class CommandError(Exception):
    """Raised when a command fails execution."""

    pass


class ExecutionState:
    """Mutable container for the current execution flow."""

    def __init__(self, conversation: Conversation, commands: List[Union[str, dict]]):
        """
        Initialize the execution state.

        Args:
            conversation: The current conversation object
            commands: List of commands to execute
        """
        self.stack: List[Tuple] = []
        self.conversation = conversation
        self.commands = commands


def cmd_solve(
    args: List[str],
    ctx: Dict[str, Any],
    evaluator: ExpressionEvaluator,
    callback: callable,
) -> Generator[Dict[str, Any], Any, Dict[str, Any]]:
    """
    Jumps into a sub-conversation or a strategy.

    Modifies the ExecutionState to push the current context onto the stack.

    Args:
        args: Command arguments, expected: [strategy_name]
        ctx: Execution context containing 'state' with ExecutionState
        evaluator: Expression evaluator for variable resolution
        callback: Callback function for user interaction

    Returns:
        Generator yielding command status dictionaries

    Raises:
        CommandError: If strategy_name is missing or unknown
    """
    # Validate arguments
    if not args:
        raise CommandError("Solve command requires a strategy or conversation name.")

    if len(args) > 1:
        log.warning(
            f"cmd_solve expects 1 argument, but received {len(args)}. Extra arguments will be ignored."
        )

    strategy_name = args[0]

    # Extract what we need from ctx
    state: ExecutionState = ctx["state"]  # Our mutable state object
    strategies = state.conversation.strategies
    conversations = state.conversation.conversations

    # 1. Validation
    if strategy_name not in strategies and strategy_name not in conversations:
        raise CommandError(f"Unknown strategy or conversation: {strategy_name}")

    # 2. Flow Control Mutation
    if strategy_name in conversations:
        # Push CURRENT state to stack before jumping
        state.stack.append((state.conversation, state.commands))

        # Prepare new conversation, copying current slots
        conv_args = conversations[strategy_name].copy()
        conv_args["slots"] = dict(evaluator.slots)  # Get clean slots from evaluator

        state.conversation = Conversation(**conv_args)
        state.commands = list(state.conversation.commands)
        evaluator.set_scope(
            state.conversation._restricted_locals, state.conversation.slots
        )
    else:
        # It's a strategy
        state.stack.append((state.commands,))
        state.commands = list(strategies[strategy_name])

    # 3. Return status (yielded as the final value of the generator)
    yield from ()  # Yield once to maintain the Generator pattern
    return {"command": "solve", "ok": True}


def cmd_sleep(
    args: List[str],
    ctx: Dict[str, Any],
    evaluator: ExpressionEvaluator,
    callback: callable,
) -> Generator[Dict[str, Any], Any, Dict[str, Any]]:
    # Validate arguments
    if not args:
        yield from ()
        return {"command": "return", "ok": False, "error": "Missing number of seconds"}

    if len(args) > 1:
        log.warning(
            f"cmd_sleep expects 1 argument, but received {len(args)}. Extra arguments will be ignored."
        )

    seconds = int(args[0])

    time.sleep(seconds)

    yield from ()
    return {
        "command": "sleep",
        "variable": None,
        "value": seconds,
        "ok": True,
    }


def cmd_return(
    args: List[str],
    ctx: Dict[str, Any],
    evaluator: ExpressionEvaluator,
    callback: callable,
) -> Generator[Dict[str, Any], Any, Dict[str, Any]]:
    """
    Saves a variable from the current slots into the conversation's 'return'
    dictionary so it can be passed back to the parent caller.

    Args:
        args: Command arguments, expected: [slot_name]
        ctx: Execution context containing 'state' with ExecutionState
        evaluator: Expression evaluator for variable resolution
        callback: Callback function for user interaction

    Returns:
        Generator yielding command status dictionaries
    """
    # Validate arguments
    if not args:
        yield from ()
        return {"command": "return", "ok": False, "error": "Missing slot name"}

    if len(args) > 1:
        log.warning(
            f"cmd_return expects 1 argument, but received {len(args)}. Extra arguments will be ignored."
        )

    slot_name = args[0]

    # 1. Check if the variable exists in the evaluator's slots
    if slot_name not in evaluator.slots:
        yield from ()
        # Note: ok=False triggers the interpreter to stop
        return {"command": "return", "value": slot_name, "ok": False}

    # 2. Get the value
    value = evaluator.slots[slot_name]

    # 3. Mutate the conversation state via the ctx dictionary
    ctx["state"].conversation.return_[slot_name] = value

    # 4. Yield to maintain generator protocol, then return the status
    yield from ()
    return {
        "command": "return",
        "variable": slot_name,
        "value": value,
        "ok": True,
    }


def _resolve_prompt_text(
    text: str, prompts: Dict[str, Any], evaluator: ExpressionEvaluator
) -> str:
    """
    Resolve a prompt key or raw text into its final formatted string.

    If `text` names an entry in the conversation's prompts (resources/prompts.yaml),
    that entry's text is used as an f-string template evaluated against the
    current slots. Otherwise `text` itself is treated as raw text and
    formatted against the slots directly.
    """
    if text in prompts or text in evaluator.slots:
        text = (prompts[text] if text in prompts else evaluator.slots[text]).strip()

    # Plain format_map only: slot values hold user input, so the result must
    # never be evaluated as code.
    try:
        return text.format_map(evaluator.slots)
    except (KeyError, ValueError, IndexError):
        return text  # Fallback if a slot is missing or braces are unbalanced


def cmd_llm(
    args: Union[List[str], Dict[str, Any]],
    ctx: Dict[str, Any],
    evaluator: ExpressionEvaluator,
    callback: callable,
) -> Generator[Dict[str, Any], Any, Dict[str, Any]]:
    """
    Resolves a prompt, sends it to the LLM client, and optionally saves the response to a slot.

    Accepts two forms:
      - Positional (text-line) form:
        `llm <prompt_key_or_text> [variable_name]`
      - Structured (YAML block) form::

            llm:
              system: <prompt_key_or_text>
              user: <prompt_key_or_text>
              output: <variable_name>

        `system` and `user` are each resolved exactly like the positional
        key -- looked up in the conversation's prompts first, falling back
        to formatting the raw text against the current slots -- and sent to
        the LLM client as an ordered `[system, user]` pair.

    Args:
        args: Command arguments; either a tuple of string tokens (positional
            form) or a dict with `system`/`user`/`output` keys (structured form)
        ctx: Execution context containing 'prompts', 'llm_client'
        evaluator: Expression evaluator for variable resolution
        callback: Callback function for user interaction

    Returns:
        Generator yielding command status dictionaries
    """
    prompts = ctx.get("prompts", {})
    variable: Optional[str]

    if isinstance(args, dict):
        system_text = args.get("system")
        user_text = args.get("user")
        variable = args.get("output")

        if not system_text and not user_text:
            yield from ()
            return {
                "command": "llm",
                "ok": False,
                "error": "Missing system/user prompt",
            }

        prompt: Any = [
            _resolve_prompt_text(system_text, prompts, evaluator)
            if system_text
            else None,
            _resolve_prompt_text(user_text, prompts, evaluator) if user_text else None,
        ]
    else:
        # Validate arguments
        if not args:
            yield from ()
            return {
                "command": "llm",
                "ok": False,
                "error": "Missing prompt key or text",
            }

        if len(args) > 2:
            log.warning(
                f"cmd_llm expects 1-2 arguments, but received {len(args)}. Extra arguments will be ignored."
            )

        prompt = _resolve_prompt_text(args[0], prompts, evaluator)
        variable = args[1] if len(args) >= 2 else None

    # Call the LLM (Extract client from context)
    llm_client = ctx.get("llm_client")
    if not llm_client:
        yield from ()
        return {
            "command": "llm",
            "ok": False,
            "error": "LLM Client not found in context",
        }

    response = llm_client_response(llm_client, prompt, history=ctx.get("history"))

    yield {"cmd": "llm", "args": [response]}

    if variable:
        # CRITICAL: Use update_slots() so the evaluator rebuilds its internal
        # simpleeval context.
        evaluator.update_slots({variable: response})
        return {
            "command": "llm",
            "variable": variable,
            "value": [response],
            "ok": True,
        }

    return {"command": "llm", "value": [response], "ok": True}


def cmd_llm_extract(
    args: Union[List[str], Dict[str, Any]],
    ctx: Dict[str, Any],
    evaluator: ExpressionEvaluator,
    callback: callable,
) -> Generator[Dict[str, Any], Any, Dict[str, Any]]:
    """
    Resolves a prompt that returns a structure, sends it to the LLM client, and optionally saves the response to a slot.

    Accepts two forms:
      - Positional (text-line) form:
        `llm_structure <prompt_key_or_text> [variable_name]`
      - Structured (YAML block) form::

            llm_structure:
              system: <prompt_key_or_text>
              user: <prompt_key_or_text>
              output: <variable_name>

        `system` and `user` are each resolved exactly like the positional
        key -- looked up in the conversation's prompts first, falling back
        to formatting the raw text against the current slots -- and sent to
        the LLM client as an ordered `[system, user]` pair.

    Args:
        args: Command arguments; either a tuple of string tokens (positional
            form) or a dict with `system`/`user`/`output` keys (structured form)
        ctx: Execution context containing 'prompts', 'llm_client'
        evaluator: Expression evaluator for variable resolution
        callback: Callback function for user interaction

    Returns:
        Generator yielding command status dictionaries
    """
    prompts = ctx.get("prompts", {})

    if isinstance(args, dict):
        system_text = args.get("system")
        user_text = args.get("user")
        variable = args.get("output")

        if not system_text and not user_text:
            yield from ()
            return {
                "command": "llm",
                "ok": False,
                "error": "Missing system/user prompt",
            }

        prompt: Any = [
            _resolve_prompt_text(system_text, prompts, evaluator)
            if system_text
            else None,
            _resolve_prompt_text(user_text, prompts, evaluator) if user_text else None,
        ]
    else:
        # Validate arguments
        if not args:
            yield from ()
            return {
                "command": "llm",
                "ok": False,
                "error": "Missing prompt key or text",
            }

        if len(args) > 2:
            log.warning(
                f"cmd_llm_extract expects 1-2 arguments, but received {len(args)}. Extra arguments will be ignored."
            )

        prompt = _resolve_prompt_text(args[0], prompts, evaluator)
        variable = args[1] if len(args) >= 2 else None

    # Call the LLM (Extract client from context)
    llm_client = ctx.get("llm_client")
    if not llm_client:
        yield from ()
        return {
            "command": "llm",
            "ok": False,
            "error": "LLM Client not found in context",
        }

    response = llm_client_response(
        llm_client, prompt, structured=True, history=ctx.get("history")
    )

    # An empty status ("nothing to extract") is a normal answer, not a crash.
    if response and response.get("status"):
        response = response["status"]
    else:
        yield from ()
        return {
            "command": "llm",
            "ok": False,
            "error": "Not response was extracted",
        }

    yield {"cmd": "llm", "args": [response]}

    # CRITICAL: Use update_slots() so the evaluator rebuilds its internal
    # simpleeval context.
    if "_level" not in response:
        if variable:
            # `output: <name>` was given: store the extraction under that
            # slot name rather than scattering the LLM's own JSON keys.
            # Unwrap a single-key dict so `while finished == true` works
            # directly, instead of comparing against a nested dict.
            value = next(iter(response.values())) if len(response) == 1 else response
            evaluator.update_slots({variable: value})
        else:
            for k, v in response.items():
                evaluator.update_slots({k: v})
            variable = k
            value = v
    else:
        evaluator.update_branch_slots(response["_data"], response["_level"])
        variable = None
        value = response["_data"]
    return {
        "command": "llm",
        "variable": variable,
        "value": [value],
        "ok": True,
    }


def _record_turn(context: Dict[str, Any], role: str, text: str) -> None:
    """
    Append a turn to the in-memory session history (ctx['history'], read by
    cmd_llm/cmd_llm_extract) and persist it via the conversation store.
    record_turn() itself no-ops when there's no conversation_log_id (e.g. the
    console transport, or a script with no resolvable Project row).
    """
    context.setdefault("history", []).append({"role": role, "text": text})

    store = context.get("conversation_store")
    if store is not None:
        store.record_turn(context.get("conversation_log_id"), role, text)


def cmd_say(
    args: List[str],
    context: Dict[str, Any],
    evaluator: ExpressionEvaluator,
    callback: callable,
) -> Generator[Dict[str, Any], Any, Dict[str, Any]]:
    """
    Outputs text to the user, either from a template or directly.

    Args:
        args: Command arguments, expected: [template_key] or [text]
        context: Execution context containing 'templates', 'is_continuation', 'prev_status'
        evaluator: Expression evaluator for variable resolution
        callback: Callback function for user interaction

    Returns:
        Generator yielding command status dictionaries
    """
    texts = None

    # Validate arguments
    if not args and not context.get("is_continuation"):
        yield from ()
        return {"command": "say", "ok": False, "error": "Missing template key or text"}

    if len(args) > 1:
        log.warning(
            f"cmd_say expects 0-1 arguments, but received {len(args)}. Extra arguments will be ignored."
        )

    if len(args) == 0 and context["is_continuation"]:
        # A failed command (e.g. `llm` with no client) has no value: say nothing.
        texts = context["prev_status"].get("value")
        if texts is None:
            log.warning(f"say: piped command gave no value: {context['prev_status']}")
        elif not isinstance(texts, list):
            texts = [texts]  # a plugin's plain string, not one message per char
    elif len(args) == 1:
        key = args[0]
        if key in context["templates"]:
            texts = resolve_template(key, context, evaluator)
        else:
            try:
                texts = [key.format_map(evaluator.slots)]
            except (KeyError, ValueError, IndexError):
                texts = [key]  # unset slot or literal braces: show the raw text

    if texts:
        _record_turn(context, "assistant", "\n".join(str(t) for t in texts))

    yield {"cmd": "say", "args": texts}
    return {"command": "say", "value": texts, "ok": True}


def cmd_listen(
    args: List[str],
    context: Dict[str, Any],
    evaluator: ExpressionEvaluator,
    callback: callable,
) -> Generator[Dict[str, Any], Any, Dict[str, Any]]:
    """
    Listens for user input and stores it in a variable.

    Args:
        args: Command arguments, expected: [variable_name]
        context: Execution context
        evaluator: Expression evaluator for variable resolution
        callback: Callback function for user interaction

    Returns:
        Generator yielding command status dictionaries

    Raises:
        CommandError: If variable name is missing
    """
    # Validate arguments
    if not args:
        raise CommandError("Listen command requires a variable name.")

    if len(args) > 1:
        log.warning(
            f"cmd_listen expects 1 argument, but received {len(args)}. Extra arguments will be ignored."
        )

    variable = str(args[0])
    yield {"cmd": "listen"}
    user_input = callback()
    # update_slots, not slots[...]: `exec` reads the rebuilt context.
    evaluator.update_slots({variable: user_input or ""})
    _record_turn(context, "user", user_input or "")
    return {
        "command": "listen",
        "value": user_input or "",
        "variable": variable,
        "ok": True,
    }


def cmd_set(
    args: List[str],
    context: Dict[str, Any],
    evaluator: ExpressionEvaluator,
    callback: callable,
) -> Generator[Dict[str, Any], Any, Dict[str, Any]]:
    """
    Sets a variable to a specific value.

    Args:
        args: Command arguments, expected: [variable_name] or [variable_name, value...]
        context: Execution context containing 'is_continuation', 'prev_status'
        evaluator: Expression evaluator for variable resolution
        callback: Callback function for user interaction

    Returns:
        Generator yielding command status dictionaries
    """
    # Validate arguments
    if not args:
        yield from ()
        return {"command": "set", "ok": False, "error": "Missing variable name"}

    variable = str(args[0])
    if len(args) == 1 and context["is_continuation"]:
        value = context["prev_status"].get("value")
    else:
        if len(args) < 2:
            yield from ()
            return {
                "command": "set",
                "ok": False,
                "error": "Missing value for variable",
            }
        # A single value is stored as a scalar (so it compares correctly in
        # `while`/`if` conditions); multiple values are stored as a list.
        value = args[1] if len(args) == 2 else list(args[1:])

    evaluator.update_slots({variable: value})
    yield from ()
    return {"command": "set", "value": value, "variable": variable, "ok": True}


def cmd_exec(
    args: List[str],
    ctx: Dict[str, Any],
    evaluator: ExpressionEvaluator,
    callback: callable,
) -> Generator[Dict[str, Any], Any, Dict[str, Any]]:
    """
    Evaluates arguments safely, finds a restricted function, and executes it.

    Args:
        args: Command arguments, expected: [function_name, arg1, arg2, ...]
        ctx: Execution context containing 'is_continuation', 'prev_status'
        evaluator: Expression evaluator for variable resolution
        callback: Callback function for user interaction

    Returns:
        Generator yielding command status dictionaries

    Raises:
        CommandError: If function name is missing, undefined, or execution fails
    """
    # Validate arguments
    if not args:
        yield from ()
        return {"command": "exec", "ok": False, "error": "Missing function name"}

    func_name = args[0]

    # 1. Evaluate the arguments passed to the function
    try:
        evaluated_args = [evaluator.eval_expression(arg) for arg in args[1:]]
    except Exception as e:
        raise CommandError(f"Exec argument evaluation failed for '{func_name}': {e}")

    # 2. Handle 'continuation' (piping the previous command's output into this one)
    if ctx.get("is_continuation"):
        prev_value = ctx.get("prev_status", {}).get("value")
        evaluated_args.append(prev_value)

    # 3. Verify the function actually exists in our safe context
    if func_name not in evaluator.context:
        raise CommandError(f"Exec function '{func_name}' is not defined.")

    # 4. Execute the restricted function safely
    try:
        output = evaluator.context[func_name](*evaluated_args)
        yield from ()  # Maintain generator protocol
        return {"command": "exec", "value": output, "ok": True}
    except Exception as e:
        raise CommandError(f"Exec function '{func_name}' crashed: {e}")


def cmd_remember(
    args: List[str],
    ctx: Dict[str, Any],
    evaluator: ExpressionEvaluator,
    callback: callable,
) -> Generator[Dict[str, Any], Any, Dict[str, Any]]:
    """
    Saves a variable to memory (slots) and persists it to the database via the MemoryStore.

    Args:
        args: Command arguments, expected: [variable_name, value] or [variable_name] (with continuation)
        ctx: Execution context containing 'is_continuation', 'prev_status', 'memory_store'
        evaluator: Expression evaluator for variable resolution
        callback: Callback function for user interaction

    Returns:
        Generator yielding command status dictionaries

    Raises:
        CommandError: If variable or value is missing, or database operation fails
    """
    is_continuation = ctx.get("is_continuation")
    prev_status = ctx.get("prev_status", {})

    # 1. Resolve variable and value based on arguments and continuation state
    if len(args) >= 2:
        variable, value = str(args[0]), args[1]
    elif len(args) == 1:
        variable = str(args[0])
        value = prev_status.get("value") if is_continuation else None
    else:
        variable = prev_status.get("variable")
        value = prev_status.get("value")

    # 2. Validation
    if not variable or value is None:
        yield from ()
        return {
            "command": "remember",
            "ok": False,
            "error": "Missing variable or value",
        }

    # 3. Update the Evaluator's state (which updates slots)
    evaluator.update_slots({variable: value})

    # 4. Persist to Database via injected MemoryStore
    store = ctx.get("memory_store")
    if not store:
        raise CommandError("MemoryStore is not configured in context.")

    # Grab user/project info from the active conversation state
    conversation = ctx["state"].conversation

    try:
        store.remember(
            user_id=conversation.user_id,
            project_path=conversation.kb_key,
            variable=variable,
            value=value,
        )
    except Exception as e:
        raise CommandError(f"Database remember failed for '{variable}': {e}")

    yield from ()
    return {"command": "remember", "value": value, "variable": variable, "ok": True}


def cmd_save_document(
    args: Union[List[str], Dict[str, Any]],
    ctx: Dict[str, Any],
    evaluator: ExpressionEvaluator,
    callback: callable,
) -> Generator[Dict[str, Any], Any, Dict[str, Any]]:
    """
    Attaches a document (e.g. an LLM-generated analysis) to the conversation.
    Typically used in a `cleanup` script, after `llm`/`llm_extract` has
    computed the content into a slot.

    Accepts two forms:
      - Positional (text-line) form:
        `save_document <title> <kind> [variable] [tag1] [tag2] ...`
        If `variable` is omitted, the content is taken from the previous
        piped command's output, e.g. `llm "Resume esto" | save_document
        "Resumen" resumen`. Extra tokens after `variable` are tags -- so
        tags require an explicit `variable` (no piping into a tagged call).
      - Structured (YAML block) form::

            save_document:
              title: <title>
              kind: <kind>
              variable: <variable_name>
              tags: [tag1, tag2]   # optional

        `variable` is required here (structured commands don't support `|`).

    Args:
        args: Command arguments; either a tuple of string tokens (positional
            form) or a dict with `title`/`kind`/`variable`/`tags` keys
        ctx: Execution context containing 'is_continuation', 'prev_status',
            'conversation_log_id', 'conversation_store'
        evaluator: Expression evaluator for variable resolution
        callback: Callback function for user interaction

    Returns:
        Generator yielding command status dictionaries

    Raises:
        CommandError: If ConversationLogStore isn't configured in context
    """
    tags: List[str] = []

    if isinstance(args, dict):
        title = args.get("title")
        kind = args.get("kind")
        variable = args.get("variable")
        tags = [str(t) for t in (args.get("tags") or [])]

        if not title or not kind:
            yield from ()
            return {
                "command": "save_document",
                "ok": False,
                "error": "Missing title/kind",
            }
        if not variable:
            yield from ()
            return {
                "command": "save_document",
                "ok": False,
                "error": "Missing variable (structured form doesn't support piping)",
            }

        title, kind = str(title), str(kind)
        content = evaluator.resolve_value(variable)
    else:
        if len(args) < 2:
            yield from ()
            return {
                "command": "save_document",
                "ok": False,
                "error": "Missing title and/or kind",
            }

        title = str(args[0])
        kind = str(args[1])

        if len(args) >= 3:
            content = evaluator.resolve_value(args[2])
            tags = [str(t) for t in args[3:]]
        elif ctx.get("is_continuation"):
            content = ctx.get("prev_status", {}).get("value")
            # `llm`/`llm_extract` wrap their return value as [response]; unwrap
            # so the document content isn't a stringified single-item list.
            if isinstance(content, list) and len(content) == 1:
                content = content[0]
        else:
            content = None

    if content is None:
        yield from ()
        return {
            "command": "save_document",
            "ok": False,
            "error": "Missing content (pass a variable, or pipe a previous command's output)",
        }

    content_str = (
        content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    )

    conversation_store = ctx.get("conversation_store")
    if not conversation_store:
        raise CommandError("ConversationLogStore is not configured in context.")

    conversation_store.save_document(
        ctx.get("conversation_log_id"),
        title=title,
        kind=kind,
        content=content_str,
        tags=tags,
    )

    yield from ()
    return {"command": "save_document", "value": content_str, "ok": True}


def cmd_list_documents(
    args: List[str],
    ctx: Dict[str, Any],
    evaluator: ExpressionEvaluator,
    callback: callable,
) -> Generator[Dict[str, Any], Any, Dict[str, Any]]:
    """
    Lists documents attached via `save_document` across every one of this
    user's runs of the current script (not just this session), newest-updated
    first. Each entry has `uuid`, `title`, `created_at`, `updated_at` -- not
    `content`, use `load_document` to fetch a specific document's content.

    Args:
        args: Command arguments, expected: [] or [variable_name]
        ctx: Execution context containing 'state', 'project_name', 'conversation_store'
        evaluator: Expression evaluator for variable resolution
        callback: Callback function for user interaction

    Returns:
        Generator yielding command status dictionaries

    Raises:
        CommandError: If ConversationLogStore isn't configured in context
    """
    if len(args) > 1:
        log.warning(
            f"cmd_list_documents expects 0-1 arguments, but received {len(args)}. Extra arguments will be ignored."
        )

    variable = str(args[0]) if args else None

    conversation_store = ctx.get("conversation_store")
    if not conversation_store:
        raise CommandError("ConversationLogStore is not configured in context.")

    conversation = ctx["state"].conversation
    documents = conversation_store.list_documents(
        user_id=conversation.user_id,
        script_name=ctx.get("project_name", ""),
        project_id=ctx.get("project_id"),
    )

    # Listing is metadata-only (no content) -- already newest-updated first.
    listing = [
        {
            "uuid": doc["uuid"],
            "title": doc["title"],
            "created_at": doc["created_at"],
            "updated_at": doc["updated_at"],
        }
        for doc in documents
    ]

    if variable:
        evaluator.update_slots({variable: listing})

    yield from ()
    return {
        "command": "list_documents",
        "variable": variable,
        "value": listing,
        "ok": True,
    }


def cmd_load_document(
    args: List[str],
    ctx: Dict[str, Any],
    evaluator: ExpressionEvaluator,
    callback: callable,
) -> Generator[Dict[str, Any], Any, Dict[str, Any]]:
    """
    Loads a document previously attached via `save_document`. The lookup
    strategy is auto-detected from the first argument: if it parses as a
    uuid, the document with that exact uuid is loaded; otherwise it's
    treated as a title, and the most recently updated document with that
    title (across this user's runs of the current script) is loaded.

    Args:
        args: Command arguments, expected: [uuid_or_title] or
            [uuid_or_title, variable_name]
        ctx: Execution context containing 'state', 'project_name', 'conversation_store'
        evaluator: Expression evaluator for variable resolution
        callback: Callback function for user interaction

    Returns:
        Generator yielding command status dictionaries

    Raises:
        CommandError: If ConversationLogStore isn't configured in context
    """
    if not args:
        yield from ()
        return {
            "command": "load_document",
            "ok": False,
            "error": "Missing document uuid or title",
        }

    if len(args) > 2:
        log.warning(
            f"cmd_load_document expects 1-2 arguments, but received {len(args)}. Extra arguments will be ignored."
        )

    identifier = str(args[0])
    variable = str(args[1]) if len(args) >= 2 else None

    conversation_store = ctx.get("conversation_store")
    if not conversation_store:
        raise CommandError("ConversationLogStore is not configured in context.")

    conversation = ctx["state"].conversation
    user_id = conversation.user_id
    script_name = ctx.get("project_name", "")

    try:
        document_uuid: Optional[uuid.UUID] = uuid.UUID(identifier)
    except ValueError:
        document_uuid = None

    if document_uuid is not None:
        document = conversation_store.get_document_by_uuid(user_id, document_uuid)
    else:
        document = conversation_store.get_latest_document_by_title(
            user_id, script_name, identifier, project_id=ctx.get("project_id")
        )

    if document is None:
        yield from ()
        return {
            "command": "load_document",
            "ok": False,
            "error": f"No document found for '{identifier}'",
        }

    if variable:
        evaluator.update_slots({variable: document})

    yield from ()
    return {
        "command": "load_document",
        "variable": variable,
        "value": document,
        "ok": True,
    }


def cmd_tag_conversation(
    args: List[str],
    ctx: Dict[str, Any],
    evaluator: ExpressionEvaluator,
    callback: callable,
) -> Generator[Dict[str, Any], Any, Dict[str, Any]]:
    """
    Adds one or more whole-conversation tags, persisted directly on the
    ConversationLog row. Distinct from the `tag` command, which tags
    turns/segments *within* a running conversation and isn't persisted.

    Args:
        args: [tag1, tag2, ...]
        ctx: Execution context containing 'conversation_log_id', 'conversation_store'
        evaluator: Expression evaluator for variable resolution
        callback: Callback function for user interaction

    Returns:
        Generator yielding command status dictionaries

    Raises:
        CommandError: If ConversationLogStore isn't configured in context
    """
    if not args:
        yield from ()
        return {"command": "tag_conversation", "ok": False, "error": "Missing tag(s)"}

    conversation_store = ctx.get("conversation_store")
    if not conversation_store:
        raise CommandError("ConversationLogStore is not configured in context.")

    tags = [str(t) for t in args]
    conversation_store.add_conversation_tags(ctx.get("conversation_log_id"), tags)

    yield from ()
    return {"command": "tag_conversation", "value": tags, "ok": True}


def cmd_info(
    args: List[str],
    ctx: Dict[str, Any],
    evaluator: ExpressionEvaluator,
    callback: callable,
) -> Generator[Dict[str, Any], Any, Dict[str, Any]]:
    """
    Formats and yields requested diagnostic information (slots, name, status).

    Args:
        args: Command arguments, expected: [info_type1, info_type2, ...]
               Valid info_types: "slots", "name", "strategies", "status"
        ctx: Execution context containing 'state', 'prev_status'
        evaluator: Expression evaluator for variable resolution
        callback: Callback function for user interaction

    Returns:
        Generator yielding command status dictionaries
    """
    info_data = []

    # Validate arguments
    if not args:
        yield from ()
        return {"command": "info", "ok": False, "error": "Missing info type(s)"}

    # Iterate through requested info types
    for raw_type in args:
        info_type = str(raw_type).replace(",", "")

        if info_type == "slots":
            info_data.append(("slots", evaluator.slots))
        elif info_type == "name":
            state = ctx.get("state")
            info_data.append(("name", state.conversation.name if state else "unknown"))
        elif info_type == "strategies":
            state = ctx.get("state")
            info_data.append(
                (
                    "strategies",
                    list(state.conversation.strategies.keys()) if state else [],
                )
            )
        elif info_type == "status":
            info_data.append(("status", ctx.get("prev_status", {})))
        else:
            log.warning(f"Unknown info type requested: {info_type}")

    # Yield the actual payload to the UI/callback stream
    yield {"cmd": "info", "args": info_data}

    # Return the internal status tracker
    return {
        "command": "info",
        "value": info_data[-1] if info_data else [],
        "ok": bool(info_data),
    }


def cmd_tag(
    args: List[str],
    ctx: Dict[str, Any],
    evaluator: ExpressionEvaluator,
    callback: callable,
) -> Generator[Dict[str, Any], Any, Dict[str, Any]]:
    """
    Adds a tag to the conversation flow intended to analyze segments of the conversations.

    Args:
        args: Command arguments, expected: [tag1, tag2, ...]
        ctx: Execution context
        evaluator: Expression evaluator for variable resolution
        callback: Callback function for user interaction

    Returns:
        Generator yielding command status dictionaries
    """
    # Validate arguments
    if not args:
        yield from ()
        return {"command": "tag", "ok": False, "error": "Missing tag(s)"}

    # Yield the actual payload to the UI/callback stream
    yield {"cmd": "tag", "args": args}

    # Return the internal status tracker
    return {
        "command": "tag",
        "value": args[-1],
        "ok": True,
    }


def resolve_template(
    name: str, ctx: Dict[str, Any], evaluator: ExpressionEvaluator
) -> List[str]:
    """
    Resolves a template by name and returns a list of formatted strings.

    Args:
        name: Template name to resolve
        ctx: Execution context containing 'templates'
        evaluator: Expression evaluator for variable resolution

    Returns:
        List of formatted strings from the template
    """
    t = ctx["templates"][name]

    try:
        if "CASES" in t:
            val = simple_eval(t["SLOT"], names=evaluator.slots)
            for case in t["CASES"]:
                if val in case["VALS"]:
                    res = random.choice(case["MSGS"])
                    break
            else:
                res = random.choice(t["CASES"][-1]["MSGS"])  # Fallback to last case
        else:
            res = random.choice(t)

        # repr() quotes the text safely, so `"` or `"""` in a message can't
        # break the f-string source.
        return [
            simple_eval("f" + repr(m["TEXT"].strip()), names=evaluator.slots)
            for m in res["MSG"]
        ]

    except (NameNotDefined, InvalidExpression, KeyError, SyntaxError) as e:
        log.error(f"Failed to resolve template {name}: {e}")
        return [f"[Error resolving template {name}]"]


# Every script command, by name. `.name` is shorthand for `exec name`.
COMMANDS = {
    "say": cmd_say,
    "listen": cmd_listen,
    "set": cmd_set,
    "solve": cmd_solve,
    "tag": cmd_tag,
    "return": cmd_return,
    "llm": cmd_llm,
    "llm_extract": cmd_llm_extract,
    "exec": cmd_exec,
    "remember": cmd_remember,
    "info": cmd_info,
    "sleep": cmd_sleep,
    "save_document": cmd_save_document,
    "tag_conversation": cmd_tag_conversation,
    "list_documents": cmd_list_documents,
    "load_document": cmd_load_document,
}
