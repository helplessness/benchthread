#!/usr/bin/env python3
"""Interactive multi-turn CLI for TCode agents."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import os
import shlex
import signal
import sys
import time
from pathlib import Path
from typing import Any, Iterator, Optional, TextIO

from . import __version__
from .cli_turn import CLIError, Turn, find_session, new_id, owner, session_info, sessions, validate_id
from .cli_question import terminal_question_handler
from .runtime.question_policy import normalize_question_policy
from .runtime.env_file import load_env_file


@contextlib.contextmanager
def _suppress_console_output() -> Iterator[None]:
    """Silence progress without buffering it; keep existing file logs intact."""
    with open(os.devnull, "w", encoding="utf-8") as sink:
        saved_fds: list[tuple[int, int]] = []
        try:
            for stream in (sys.stdout, sys.stderr):
                stream.flush()
            # Include native libraries, inherited child output, and logging
            # handlers that captured a console stream before this context.
            for fd in (1, 2):
                saved_fd = os.dup(fd)
                saved_fds.append((fd, saved_fd))
                os.dup2(sink.fileno(), fd)
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                yield
        finally:
            sink.flush()
            for fd, saved_fd in reversed(saved_fds):
                try:
                    os.dup2(saved_fd, fd)
                finally:
                    os.close(saved_fd)


def _load_env_file(env_file: str) -> None:
    if not env_file:
        return
    try:
        load_env_file(os.environ, env_file, protected_keys=set(os.environ) | {
            "TCODE_OWNER_FD", "TCODE_HOST_REGISTRY", "TCODE_AGUI_API_KEY",
        })
    except (OSError, UnicodeError) as exc:
        raise CLIError("invalid_env", f"无法加载配置文件 ({type(exc).__name__})。") from None


def _default_env_file(workdir: str) -> str:
    configured_root = str(os.environ.get("TCODE_CONFIG_ROOT", "") or "").strip()
    if configured_root:
        return os.path.join(
            os.path.abspath(os.path.expanduser(configured_root)),
            "config",
            "symphony_route.env",
        )
    return os.path.join(workdir, "config", "symphony_route.env")


def _default_config_root(workdir: str) -> str:
    """Prefer initialized private config when running the source CLI."""
    source_root = Path(__file__).resolve().parent.parent
    candidates = [
        Path(workdir) / ".tcode-local",
        source_root / ".tcode-local",
    ]
    for candidate in candidates:
        if (candidate / "tcode.json").is_file():
            return candidate.resolve().as_posix()
    # Installed/projectless usage keeps the documented directory-search
    # behavior and can still pin an external configuration explicitly.
    return os.path.abspath(workdir)


def _configure_environment(workdir: str) -> str:
    cwd = str(Path(workdir or os.getcwd()).resolve())
    if not os.path.isdir(cwd):
        raise CLIError("invalid_workdir", f"工作目录不存在: {cwd}")
    # A copied local.env may contain another machine's Python. Keep child
    # processes on the interpreter the caller has explicitly launched.
    os.environ["PYTHON_BIN"] = sys.executable
    os.environ["TCODE_WORKDIR"] = cwd
    if not os.environ.get("TCODE_CONFIG_ROOT"):
        os.environ["TCODE_CONFIG_ROOT"] = _default_config_root(cwd)
    else:
        os.environ["TCODE_CONFIG_ROOT"] = str(Path(os.environ["TCODE_CONFIG_ROOT"]).expanduser().resolve())
    env_file = os.environ.get("TCODE_ENV_FILE") or _default_env_file(cwd)
    _load_env_file(env_file)
    return cwd


def _shorten(text: str, limit: int = 80) -> str:
    value = " ".join(str(text or "").strip().split())
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 3)].rstrip() + "..."


def _format_ts(timestamp: float) -> str:
    if not timestamp:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(timestamp)))


def _print_agent_reply(agent_name: str, content: Any) -> None:
    """Render the final reply as a distinct block, separate from progress logs."""
    title = f"🤖 Agent 回复 · {str(agent_name or 'agent').strip() or 'agent'}"
    border = "─" * max(24, len(title) + 4)
    body = str(content or "")
    print(f"\n╭─ {title}")
    print(f"├{border}")
    print(body, end="" if body.endswith("\n") else "\n")
    print(f"╰{border}\n")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise CLIError("invalid_arguments", message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="benchthread", allow_abbrev=False,
        description="BenchThread / TCode agent. Commands: exec, acp, runtimes. Default: interactive chat.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s exec --json --prompt "总结项目"
  %(prog)s exec --output-format stream-json "总结项目"
  %(prog)s acp --workdir /path/to/project
  %(prog)s runtimes list --json
  %(prog)s --workdir /path/to/project
  %(prog)s --workdir /path/to/project --agent build
  %(prog)s --workdir /path/to/project --agent build --model provider/model
  %(prog)s --workdir /path/to/project --session-id abc123
  %(prog)s --workdir /path/to/project --prompt "总结当前项目" --once
  %(prog)s --workdir /path/to/project --prompt "总结当前项目" --result-only
        """,
    )
    parser.add_argument(
        "--cwd",
        "--workdir",
        dest="workdir",
        default=os.environ.get("TCODE_WORKDIR", os.getcwd()),
        help="Agent working directory (default: current directory)",
    )
    parser.add_argument(
        "--agent",
        default="",
        help="Agent name. Supports built-in agents and plugin-registered custom agents.",
    )
    parser.add_argument(
        "--model",
        default="",
        help="Optional model override in provider/model format.",
    )
    parser.add_argument(
        "--session-id",
        default="",
        help="Session ID to create or resume. If omitted, a new session is created.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Require --session-id to already exist.",
    )
    parser.add_argument(
        "--title",
        default="",
        help="Optional session title used when creating a new session.",
    )
    parser.add_argument(
        "--execution-profile",
        default=None,
        help="Optional execution profile, e.g. standard, read-only or orchestrated.",
    )
    parser.add_argument(
        "--reasoning-effort", choices=("minimal", "low", "medium", "high"),
        default=None,
        help="Optional reasoning effort, e.g. minimal / low / medium / high.",
    )
    parser.add_argument(
        "--scheduler-mode", choices=("supervisor", "chain", "swarm", "auto_swarm_builder"),
        default=None,
        help="Optional scheduler mode, e.g. supervisor / chain / swarm / auto_swarm_builder.",
    )
    parser.add_argument(
        "-p", "--prompt",
        default="",
        help="Optional first prompt. If stdin is piped, stdin is used when this is empty.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run only one turn, then exit.",
    )
    parser.add_argument(
        "--result-only",
        action="store_true",
        help="Run one turn and print only the final reply to stdout (implies --once). "
        "Suppress progress; questions and failures use stderr.",
    )
    parser.add_argument(
        "--question-policy",
        choices=("ask", "auto-confirm", "skip"),
        default="ask",
        help="Question handling: ask (default) or auto-confirm affirmative confirmations "
        "without interaction. skip is an alias for auto-confirm; tool permissions are unchanged.",
    )
    parser.add_argument(
        "--show-mcp-logs",
        action="store_true",
        help="Show detailed MCP/tool initialization logs. Hidden by default in normal CLI output.",
    )
    parser.add_argument(
        "--list-sessions",
        action="store_true",
        help="List recent sessions for the current workdir and exit.",
    )
    parser.add_argument(
        "--list-agents",
        action="store_true",
        help="List available agents for the current workdir and exit.",
    )
    parser.add_argument("--version", action="version", version=f"BenchThread {__version__}")
    parser.add_argument("--acp", action="store_true", help="Serve ACP over stdio (alias for acp).")
    parser.add_argument("--run-id", default="", help="Idempotent run key. Requires --session-id.")
    parser.add_argument("--lock-timeout", type=float, default=None, metavar="SECONDS",
                        help="Wait for an active local owner (default: 10s for exec/ACP, 0s for chat).")
    parser.add_argument("--gateway", default="", metavar="URL",
                        help="Explicit AG-UI server base URL. Requires TCODE_AGUI_API_KEY.")
    parser.add_argument("--workspace-id", default="", help="Authorized gateway workspace ID.")
    formats = parser.add_mutually_exclusive_group()
    formats.add_argument("--json", dest="output_format", action="store_const", const="json")
    formats.add_argument("--output-format", choices=("text", "json", "jsonl", "stream-json"),
                         help="Return one result or a JSON Lines event stream. JSON implies --once.")
    parser.add_argument("--maintenance-read-only", action="store_true")
    parser.add_argument("--snapshot")
    return parser


def _enable_readline_history(workdir: str):
    try:
        import readline  # type: ignore
    except Exception:
        return

    history_path = Path(workdir) / ".tcode" / "cli_history"
    history_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        readline.read_history_file(history_path.as_posix())
    except Exception:
        pass

    def _save_history() -> None:
        try:
            readline.write_history_file(history_path.as_posix())
        except Exception:
            pass

    return _save_history


async def _close_provider(provider: Any) -> None:
    if provider is None:
        return
    close_method = getattr(provider, "close", None)
    if not close_method:
        return
    try:
        maybe_coro = close_method()
        if asyncio.iscoroutine(maybe_coro):
            await maybe_coro
    except Exception:
        return


async def _ensure_config_loaded(workdir: str) -> None:
    from tcode_agent.config.manager import ConfigManager

    ConfigManager.clear()
    ConfigManager.load(workdir)


async def _ensure_plugins_loaded(workdir: str) -> None:
    from tcode_agent.plugins.manager import PluginManager

    await PluginManager.get_global(workdir)


def _resolve_agent_info(requested_name: str, workdir: str) -> tuple[Any, str, bool]:
    from tcode_agent.agent.agents import BuiltinAgents
    from tcode_agent.config.manager import ConfigManager

    requested = str(requested_name or "").strip()
    default_name = ConfigManager.get_default_agent() or "build"
    selector = requested or default_name
    initial_plan_mode = selector == "plan"

    effective_name = selector
    if initial_plan_mode:
        effective_name = default_name if default_name != "plan" else "build"

    agent_info = BuiltinAgents.get(effective_name)
    if not agent_info:
        raise ValueError(f"未知 agent: {requested_name or selector or effective_name}")

    agent_config = ConfigManager.get_agent(effective_name)
    mcp_agent_config = BuiltinAgents.get_agent_mcp_config(effective_name, workdir)
    agent_info = BuiltinAgents.apply_config(agent_info, agent_config, mcp_agent_config)

    return agent_info, selector or agent_info.name, initial_plan_mode


async def _persist_session(
    session: Any,
    agent: Any,
    *,
    last_user_message: str = "",
    mark_status: Optional[str] = None,
) -> Any:
    from tcode_agent.session.manager import SessionManager

    metadata = dict(getattr(session, "metadata", {}) or {})
    metadata["cli_chat"] = True
    metadata["cli_requested_agent"] = str(
        metadata.get("cli_requested_agent") or agent.agent_info.name
    ).strip() or agent.agent_info.name
    if getattr(agent, "_execution_profile", None):
        metadata["execution_profile"] = agent._execution_profile
    if getattr(agent, "_reasoning_effort", None):
        metadata["reasoning_effort"] = agent._reasoning_effort
    if getattr(agent, "_scheduler_mode", None):
        metadata["scheduler_mode"] = agent._scheduler_mode

    title = str(getattr(session, "title", "") or "").strip()
    if not title and last_user_message.strip():
        title = _shorten(last_user_message, 60)

    updated = await SessionManager.update(
        session.id, **owner(), isolate=True,
        metadata_keys={"cli_chat", "cli_requested_agent", "execution_profile",
                       "reasoning_effort", "scheduler_mode"},
        title=title,
        agent_name=agent.agent_info.name,
        workdir=agent.workdir,
        metadata=metadata,
        messages=list(agent.messages),
        status=mark_status or "active",
        last_active_at=time.time(),
    )
    if not updated:
        raise RuntimeError("会话保存失败。")
    return await find_session(agent.workdir, session.id, required=True)


async def _open_agent_session(
    *,
    workdir: str,
    session_id: str,
    requested_agent_name: str,
    model_ref: str,
    title: str,
    execution_profile: Optional[str],
    reasoning_effort: Optional[str],
    scheduler_mode: Optional[str],
    resume_required: bool,
    question_policy: str = "ask",
) -> tuple[Any, Any, str, Any]:
    from tcode_agent.agent.agent import Agent
    from tcode_agent.providers import create_provider
    from tcode_agent.session.manager import SessionManager

    question_policy = normalize_question_policy(question_policy)
    normalized_session_id = session_id.strip() or new_id()
    existing_session = await find_session(workdir, normalized_session_id, required=resume_required)

    preferred_agent_name = str(requested_agent_name or "").strip()
    if not preferred_agent_name and existing_session is not None:
        metadata = dict(existing_session.metadata or {})
        preferred_agent_name = str(
            metadata.get("cli_requested_agent") or existing_session.agent_name or ""
        ).strip()

    from .runtime.execution_profile import is_known_execution_profile

    try:
        agent_info, selector, initial_plan_mode = _resolve_agent_info(preferred_agent_name, workdir)
        if execution_profile is not None and not is_known_execution_profile(execution_profile):
            raise ValueError(f"未知 execution profile: {execution_profile}")
    except ValueError as exc:
        raise CLIError("invalid_agent_config", str(exc)) from None

    metadata = dict(existing_session.metadata or {}) if existing_session else {}
    effective_model_ref = str(model_ref or "").strip()
    if not effective_model_ref:
        effective_model_ref = str(metadata.get("cli_model_ref") or "").strip()
    metadata["cli_chat"] = True
    metadata["cli_requested_agent"] = selector
    if effective_model_ref:
        metadata["cli_model_ref"] = effective_model_ref
    if execution_profile is not None:
        metadata["execution_profile"] = execution_profile
    if reasoning_effort is not None:
        metadata["reasoning_effort"] = reasoning_effort
    if scheduler_mode is not None:
        metadata["scheduler_mode"] = scheduler_mode
    if initial_plan_mode and not bool(metadata.get("plan_mode")):
        metadata["plan_mode"] = True
        metadata["plan_mode_source"] = agent_info.name or "build"

    # Validate the provider before creating a session or changing a resumed one.
    from .providers.base import ProviderRequestError

    try:
        provider = create_provider(workdir=workdir, model_ref=effective_model_ref or None,
                                   session_id=normalized_session_id)
    except (ValueError, ProviderRequestError) as exc:
        from .runtime.telemetry import redact_telemetry_text

        raise CLIError("model_configuration", redact_telemetry_text(str(exc), limit=500), "failed") from None
    except Exception as exc:
        # SDK constructors can reject missing credentials before a session exists.
        if type(exc).__module__.split(".")[0] not in {"openai", "anthropic", "httpx"}:
            raise
        raise CLIError("model_configuration", "无法初始化模型客户端，请核对服务地址和凭据。", "failed") from None
    try:
        if existing_session is None:
            existing_session = await SessionManager.create(
                session_id=normalized_session_id, title=title.strip(), agent_name=agent_info.name,
                workdir=workdir, metadata=metadata, **owner(),
            )
        else:
            updated = await SessionManager.update(
                existing_session.id, **owner(), isolate=True,
                title=title.strip() or existing_session.title, agent_name=agent_info.name,
                metadata=metadata, metadata_keys={"cli_chat", "cli_requested_agent", "cli_model_ref",
                    "execution_profile", "reasoning_effort", "scheduler_mode", "plan_mode", "plan_mode_source"},
                status="active", last_active_at=time.time(),
            )
            if not updated:
                raise RuntimeError("无法打开会话。")
            existing_session = await find_session(workdir, normalized_session_id, required=True)
        agent = Agent(
            agent_info=agent_info, provider=provider, session_id=existing_session.id, workdir=workdir,
            existing_session=existing_session, question_policy=question_policy,
        )
        if metadata.get("execution_profile"):
            agent.set_execution_profile(metadata["execution_profile"])
        if metadata.get("reasoning_effort"):
            agent.set_reasoning_effort(metadata["reasoning_effort"])
        if metadata.get("scheduler_mode"):
            agent.set_scheduler_mode(metadata["scheduler_mode"])
        if initial_plan_mode:
            agent._plan_mode = True
            agent._plan_mode_source = agent_info.name or "build"
        return agent, existing_session, selector, provider
    except BaseException as exc:
        await _complete(_close_provider(provider))
        if isinstance(exc, asyncio.CancelledError):
            # create/update may already have committed before cancellation
            # reached the caller, but there's no opened agent to close yet.
            await _complete(_end_active_session(normalized_session_id, "cancelled"))
        raise


async def _list_agents(workdir: str) -> None:
    from tcode_agent.agent.agents import BuiltinAgents

    agents = [
        item for item in BuiltinAgents.list() if not bool(getattr(item, "hidden", False))
    ]
    if not agents:
        print("当前没有可用 agent。")
        return

    print(f"工作目录: {workdir}")
    print("可用 agents:")
    for item in sorted(agents, key=lambda agent: agent.name):
        description = _shorten(item.description or "", 70)
        print(f"- {item.name} ({item.mode.value}) {description}")


def _print_welcome(
    *,
    workdir: str,
    agent: Any,
    session: Any,
    selector: str,
    model_ref: str,
) -> None:
    print("=" * 72)
    print("TCode CLI Chat")
    print("=" * 72)
    print(f"workdir : {workdir}")
    print(f"agent   : {agent.agent_info.name}")
    if model_ref:
        print(f"model   : {model_ref}")
    if selector != agent.agent_info.name:
        print(f"selector: {selector}")
    print(f"session : {session.id}")
    if getattr(session, "title", ""):
        print(f"title   : {session.title}")
    print("输入 /help 查看命令，输入 /exit 退出。")
    print("=" * 72)


def _print_help() -> None:
    print(
        "\n".join(
            [
                "可用命令：",
                "  /help                 显示帮助",
                "  /exit 或 /quit        退出 CLI",
                "  /session              显示当前会话信息",
                "  /sessions [limit]     列出最近会话",
                "  /agents               列出可用 agents",
                "  /new [agent]          新建会话，可选切换到另一个 agent",
                "  /resume <session_id>  恢复已有会话",
                "  /title <text>         修改当前会话标题",
                "",
                "直接输入普通文本即可向当前 agent 发送消息。",
            ]
        )
    )


async def _handle_command(
    raw: str,
    *,
    workdir: str,
    state: dict[str, Any],
) -> bool:
    from tcode_agent.session.manager import SessionManager

    try:
        parts = shlex.split(raw)
    except ValueError as exc:
        print(f"命令解析失败: {exc}")
        return True

    if not parts:
        return True

    command = parts[0].lower()
    if command in {"/exit", "/quit"}:
        state["should_exit"] = True
        return False

    if command == "/help":
        _print_help()
        return True

    if command == "/session":
        session = state["session"]
        agent = state["agent"]
        selector = state["selector"]
        print(f"session : {session.id}")
        print(f"agent   : {agent.agent_info.name}")
        model_ref = str(state.get("model_ref") or "").strip()
        if model_ref:
            print(f"model   : {model_ref}")
        if selector != agent.agent_info.name:
            print(f"selector: {selector}")
        print(f"title   : {session.title or '(无标题)'}")
        print(f"status  : {session.status}")
        print(f"updated : {_format_ts(session.last_active_at)}")
        print(f"messages: {len(getattr(session, 'messages', []) or [])}")
        return True

    if command == "/sessions":
        limit = 20
        if len(parts) > 1:
            try:
                limit = max(1, min(100, int(parts[1])))
            except ValueError:
                print("用法: /sessions [limit]")
                return True
        rows = await sessions(workdir)
        if not rows:
            print("当前没有会话。")
            return True
        for session in rows[:limit]:
            print(
                f"- {session.id} | agent={session.agent_name} | "
                f"updated={_format_ts(session.last_active_at)} | "
                f"title={_shorten(session.title or '(无标题)', 36)}"
            )
        return True

    if command == "/agents":
        await _list_agents(workdir)
        return True

    if command == "/title":
        if len(parts) < 2:
            print("用法: /title <text>")
            return True
        session = state["session"]
        await SessionManager.update(
            session.id, **owner(), isolate=True, mark_user_title=True,
            title=" ".join(parts[1:]).strip(),
            last_active_at=time.time(),
        )
        refreshed = await SessionManager.get(session.id, **owner())
        state["session"] = refreshed or session
        print(f"已更新标题: {state['session'].title}")
        return True

    if command in {"/new", "/resume"}:
        resume = command == "/resume"
        if (resume and len(parts) != 2) or len(parts) > 2:
            print("用法: /resume <session_id>" if resume else "用法: /new [agent]")
            return True
        if resume and parts[1] == state["session"].id:
            print("已经在该会话中。")
            return True
        try:
            opened = await _open_agent_session(
                workdir=workdir, session_id=parts[1] if resume else "",
                requested_agent_name="" if resume else (parts[1] if len(parts) == 2 else state["selector"]),
                model_ref="" if resume else state["model_ref"], title="",
                execution_profile=None if resume else state["execution_profile"],
                reasoning_effort=None if resume else state["reasoning_effort"],
                scheduler_mode=None if resume else state["scheduler_mode"],
                resume_required=resume, question_policy=state["question_policy"],
            )
        except CLIError as exc:
            print(str(exc))
            return True
        old = dict(state)
        state.update(_session_state(opened))
        await _complete(_close_session(old))
        print(f"已{'恢复' if resume else '创建'}会话: {state['session'].id}")
        return True

    print(f"未知命令: {raw}")
    print("输入 /help 查看可用命令。")
    return True


def _session_state(opened: tuple[Any, Any, str, Any]) -> dict[str, Any]:
    agent, session, selector, _ = opened
    return {
        "agent": agent, "session": session, "selector": selector,
        "model_ref": (session.metadata or {}).get("cli_model_ref", ""),
        "execution_profile": getattr(agent, "_execution_profile", None),
        "reasoning_effort": getattr(agent, "_reasoning_effort", None),
        "scheduler_mode": getattr(agent, "_scheduler_mode", None),
    }


async def _end_active_session(sid: str, status: str) -> None:
    from .session.manager import SessionManager

    current = await SessionManager.get(sid, **owner())
    if current and current.status == "active":
        await SessionManager.update(sid, **owner(), status=status, isolate=True)


async def _close_session(state: dict[str, Any]) -> None:
    try:
        await state["agent"].close(close_shared_mcp=False)
    finally:
        await _end_active_session(state["session"].id, "idle")


async def _complete(action):
    """Let an in-flight write or cleanup finish before releasing the workspace."""
    task = asyncio.create_task(action)
    interrupted = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            interrupted = exc
    result = task.result()
    if interrupted is not None:
        raise interrupted
    return result


async def _turn(state: dict[str, Any], turn: Turn, prompt: str, handler: Any,
                receipt: Any = None) -> dict[str, Any]:
    if receipt:
        receipt.begin()
    result = await turn.run(state["agent"], prompt, handler)
    result["agent"] = state["agent"].agent_info.name

    async def commit():
        status = result["status"]
        state["session"] = await _persist_session(
            state["session"], state["agent"], last_user_message=prompt,
            mark_status={"completed": "idle", "permission_denied": "blocked"}.get(status, status),
        )
        if receipt:
            receipt.commit(result)

    await _complete(commit())
    return result


async def _interactive_loop(args: argparse.Namespace, state: dict[str, Any], handler: Any) -> int:
    if args.prompt:
        print(f"\n你> {args.prompt}\n")
        result = await _turn(state, Turn(state["session"].id, new_id()), args.prompt, handler)
        _render_text(result, state["agent"].agent_info.name)
        if result["status"] == "cancelled":
            return 130
    save_history = _enable_readline_history(args.workdir)
    _print_welcome(workdir=args.workdir, agent=state["agent"], session=state["session"],
                   selector=state["selector"], model_ref=state["model_ref"])
    while True:
        try:
            args.reading_terminal = True
            raw = input("\n你> ").strip()
            if save_history:
                save_history()
        except EOFError:
            break
        finally:
            args.reading_terminal = False
        if not raw:
            continue
        if raw.startswith("/"):
            if not await _handle_command(raw, workdir=args.workdir, state=state):
                break
            continue
        result = await _turn(state, Turn(state["session"].id, new_id()), raw, handler)
        _render_text(result, state["agent"].agent_info.name)
        if result["status"] == "cancelled":
            return 130
    return 0


def _admission_error(reason: str) -> CLIError:
    hints = {
        "owner_busy": "工作目录正被占用。可使用 --lock-timeout 等待，或通过 --gateway 连接已有服务。",
        "reservation_conflict": "运行目录或配置与另一个实例重叠。请为各工作树使用独立的配置、环境文件和 MCP 路径。",
        "configuration_changed": "已登记的配置路径发生变化。请使用原配置启动或按维护流程迁移。",
        "unclean_shutdown": "上次运行未正常收尾。请按维护流程检查和恢复，不要删除登记或锁。",
        "approval_missing": "已有运行数据缺少本机登记。请按维护流程核实来源后恢复。",
    }
    return CLIError(reason, f"{reason} · {hints.get(reason, '当前运行目录未获准启动。')}", "conflict")


async def _close_local_services(previous: set) -> None:
    from .mcp.manager_auto import MCPManager
    from .plugins.manager import PluginManager
    from .session.manager import SessionManager
    from .skill.manager import SkillManager

    # PluginManager shields its own loading task. Join it even if the client
    # cancelled during startup, before surrendering the workspace lease.
    async with contextlib.AsyncExitStack() as closing:
        closing.callback(SessionManager.clear_projection_cache)
        closing.callback(SkillManager.clear)
        managers = {key: manager for key, manager in PluginManager._instances.items() if key not in previous}
        for key, manager in managers.items():
            closing.callback(PluginManager._instances.pop, key, None)
            closing.push_async_callback(manager.unload_all, shutdown=True)
        # Dispatch mcp.disconnect before unloading its listeners.
        closing.push_async_callback(MCPManager.close)
        for manager in managers.values():
            for task in (manager._load_task, manager._ensure_task):
                if task is not None:
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)


@contextlib.asynccontextmanager
async def local_runtime(args: argparse.Namespace):
    """One lifespan at a time. Retry admission only, never retry the operation."""
    from .maintenance import runtime
    from .maintenance.paths import Blocked

    deadline = time.monotonic() + args.lock_timeout
    with contextlib.ExitStack() as stack:
        while True:
            try:
                stack.enter_context(runtime.running(args.workdir))
                break
            except Blocked as exc:
                remaining = deadline - time.monotonic()
                if str(exc) != "owner_busy" or remaining <= 0:
                    raise _admission_error(str(exc)) from None
                await asyncio.sleep(min(0.2, remaining))
        # A controlled failure exits runtime.running normally. Storage errors,
        # failed cleanup and unexpected exceptions keep the recovery guard.
        error = None
        try:
            if not runtime.foreground_allowed() or not runtime.background_allowed():
                raise CLIError("admission_closed", "当前实例未开放本地 Agent 调用。", "conflict")
            from .session.manager import SessionManager
            from .runtime.workspace_registry import registry_workspace
            from .plugins.manager import PluginManager

            with registry_workspace(args.workdir):
                previous = set(PluginManager._instances)
                SessionManager.clear_projection_cache()
                try:
                    yield
                finally:
                    await _complete(_close_local_services(previous))
        except (CLIError, asyncio.CancelledError, KeyboardInterrupt) as exc:
            if isinstance(exc, asyncio.CancelledError) and isinstance(exc.__cause__, Exception):
                # A cancelled storage transaction can carry its failed write as cause.
                raise exc.__cause__
            error = exc
    if error is not None:
        raise error


async def _setup(workdir: str) -> None:
    from .providers.base import ProviderRequestError

    try:
        await _ensure_config_loaded(workdir)
        await _ensure_plugins_loaded(workdir)
    except (ValueError, ProviderRequestError) as exc:
        raise CLIError("configuration_error", f"配置加载失败 ({type(exc).__name__})。", "failed") from None


async def local_chat(args: argparse.Namespace, turn: Turn, handler: Any, *,
                     create_only: bool = False) -> dict[str, Any]:
    """Caller owns local_runtime. ACP also opens a real, persisted empty session."""
    from .cli_turn import RunReceipt

    existing = await find_session(args.workdir, turn.session_id,
                                  required=args.resume, cli_only=args.acp)
    if create_only and existing:
        raise CLIError("session_conflict", "会话已存在。", "conflict")
    receipt = RunReceipt(args, turn) if args.run_id else None
    if receipt:
        saved = receipt.lookup()
        if saved is not None:
            if existing is None:
                raise CLIError("session_not_found", "原会话不存在，无法回放。")
            return saved
    await _setup(args.workdir)
    opened = await _open_agent_session(
        workdir=args.workdir, session_id=turn.session_id, requested_agent_name=args.agent,
        model_ref=args.model, title=args.title, execution_profile=args.execution_profile,
        reasoning_effort=args.reasoning_effort, scheduler_mode=args.scheduler_mode,
        resume_required=args.resume, question_policy=args.question_policy,
    )
    state = _session_state(opened)
    state["question_policy"] = args.question_policy
    try:
        if create_only:
            return session_info(state["session"])
        if not args.once:
            code = await _interactive_loop(args, state, handler)
            return turn.finish("cancelled" if code else "completed")
        result = await _turn(state, turn, args.prompt, handler, receipt)
        return result
    finally:
        await _complete(_close_session(state))


async def _main_async(args: argparse.Namespace, turn: Turn, handler: Any) -> dict[str, Any]:
    if args.gateway:
        from .cli_gateway import Gateway

        async with Gateway(args) as gateway:
            if args.list_sessions:
                return {"type": "sessions", "sessions": await gateway.list_sessions(), "exit_code": 0}
            await gateway.check()
            if args.resume:
                await gateway.get_session(turn.session_id)
            return await gateway.run(turn, args.prompt, handler)

    args.workdir = _configure_environment(args.workdir)
    os.environ["TCODE_CLI_SHOW_TOOL_INIT_LOGS"] = "1" if args.show_mcp_logs else "0"
    async with local_runtime(args):
        if args.list_sessions:
            return {"type": "sessions", "sessions": [
                session_info(row) for row in await sessions(args.workdir)
            ], "exit_code": 0}
        if args.list_agents:
            await _setup(args.workdir)
            from .agent.agents import BuiltinAgents

            return {"type": "agents", "agents": [
                {"name": item.name, "mode": item.mode.value, "description": item.description}
                for item in BuiltinAgents.list() if not item.hidden
            ], "exit_code": 0}
        return await local_chat(args, turn, handler)


def _render_text(result: dict[str, Any], agent: str = "agent", *, plain: bool = False) -> None:
    if result["type"] == "sessions":
        if not result["sessions"]:
            print("当前 workdir 下还没有会话。")
        for row in result["sessions"][:20]:
            print(f"- {row['session_id']} | agent={row['agent']} | status={row['status']} | "
                  f"updated={_format_ts(row['updated_at'])} | title={_shorten(row['title'], 36)}")
        return
    if result["type"] == "agents":
        for row in sorted(result["agents"], key=lambda row: row["name"]):
            print(f"- {row['name']} ({row['mode']}) {_shorten(row['description'], 70)}")
        return
    content = result.get("content", "")
    if content and not (plain and result.get("error")):
        if plain:
            print(content, end="" if content.endswith("\n") else "\n")
        else:
            _print_agent_reply(result.get("agent", agent), content)
    if result.get("error"):
        print(result["error"], file=sys.stderr)
    elif result["exit_code"]:
        print(f"{result['status']} · session={result['session_id']}", file=sys.stderr)


@contextlib.contextmanager
def _protocol_output() -> Iterator[TextIO]:
    """Only our writer inherits the original stdout, including across native calls."""
    with contextlib.ExitStack() as stack:
        try:
            fd = os.dup(sys.stdout.fileno())
        except (AttributeError, OSError, ValueError):
            output = sys.stdout
        else:
            output = stack.enter_context(os.fdopen(fd, "w", encoding="utf-8", newline="\n"))
        with _suppress_console_output():
            yield output


def write_json(output: TextIO, value: dict[str, Any]) -> None:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    try:
        text.encode(getattr(output, "encoding", None) or "utf-8")
    except UnicodeEncodeError:
        text = json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    print(text, file=output, flush=True)


def _read_prompt() -> str:
    # A host accidentally launching the default entry must not send the
    # initialization frame to a model, even when it keeps stdin open.
    first = sys.stdin.readline()
    while first and not first.strip():
        first = sys.stdin.readline()
    if first.lstrip().startswith("{"):
        try:
            obj = json.loads(first)
        except (ValueError, RecursionError):
            pass
        else:
            if isinstance(obj, dict) and obj.get("jsonrpc") == "2.0" and "method" in obj:
                raise CLIError("acp_required", "收到 JSON-RPC 请求，请使用 benchthread acp。")
    return (first + sys.stdin.read()).strip()


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = _build_parser()
    cmd = argv[0] if argv and argv[0] in {"exec", "acp"} else ""
    if cmd == "exec":
        parser.add_argument("text", nargs="?", help="Prompt text. Omit to read from stdin.")
    args = parser.parse_args(argv[1:] if cmd else argv)
    args.acp = args.acp or cmd == "acp"
    args.machine = args.output_format in {"json", "stream-json", "jsonl"}
    args.once = bool(cmd == "exec" or args.once or args.result_only or args.machine)
    if not args.acp and not args.prompt and not sys.stdin.isatty() and not (
        args.list_sessions or args.list_agents or args.maintenance_read_only
    ):
        args.once = True
    args.reading_terminal = False
    args.interrupted = 0
    args.workdir = os.path.abspath(os.path.expanduser(args.workdir))
    listed = args.list_sessions or args.list_agents
    if args.lock_timeout is None:
        args.lock_timeout = 10.0 if args.once or args.acp else 0.0
    if not math.isfinite(args.lock_timeout) or args.lock_timeout < 0:
        parser.error("--lock-timeout 需要非负秒数。")
    if len(args.agent) > 200 or len(args.model) > 300:
        parser.error("--agent 最长 200 字符，--model 最长 300 字符。")
    if args.snapshot and not args.maintenance_read_only:
        parser.error("--snapshot 仅用于 --maintenance-read-only。")
    if args.maintenance_read_only and (args.acp or args.once or args.gateway or listed or args.prompt):
        parser.error("维护检查不能与聊天、网关或列表命令一起使用。")
    if args.acp and (args.once or args.prompt or args.session_id or args.run_id or args.resume
                     or args.title or listed or args.output_format or args.question_policy != "ask"):
        parser.error("acp 通过标准输入输出管理会话和交互，不接受单轮、自动确认或列表选项。")
    if args.result_only and (args.machine or listed):
        parser.error("--result-only 不能与 JSON 或列表一起使用。")
    if listed and (cmd == "exec" or args.prompt or args.run_id or args.resume
                   or (args.list_sessions and args.list_agents)):
        parser.error("列表不能与执行请求一起使用。")
    if (args.resume or args.run_id) and not args.session_id:
        parser.error("--resume 和 --run-id 需要 --session-id。")
    if args.run_id and not args.once:
        parser.error("--run-id 仅适用于单轮命令。")
    if args.session_id:
        validate_id(args.session_id)
    if args.run_id:
        validate_id(args.run_id, "runId")
    if bool(args.gateway) != bool(args.workspace_id):
        parser.error("--gateway 和 --workspace-id 必须同时指定。")
    if args.gateway:
        if not (args.acp or args.once or args.list_sessions) or args.list_agents:
            parser.error("网关支持 acp、单轮命令和 --list-sessions。")
        if (args.agent not in {"", "build"} or args.title or args.question_policy != "ask"
                or args.execution_profile not in {None, "fast", "standard", "deep", "orchestrated"}):
            parser.error("网关仅支持默认 build、交互式问题策略和网关声明的执行配置。")
    if args.maintenance_read_only or args.acp or listed:
        return args
    if getattr(args, "text", None) is not None:
        if args.prompt:
            parser.error("请只提供一个提示词。")
        args.prompt = args.text
    args.prompt = args.prompt.strip()
    if not args.prompt and not sys.stdin.isatty():
        args.prompt = _read_prompt()
    if args.once and not args.prompt:
        parser.error("单轮命令需要 --prompt、exec 提示词或非空管道输入。")
    return args


async def _dispatch(args: argparse.Namespace, turn: Turn, handler: Any, output: TextIO) -> dict[str, Any]:
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    previous = {}

    def interrupt(number, _frame):
        if args.interrupted:
            return
        args.interrupted = 128 + number
        if args.reading_terminal:
            raise KeyboardInterrupt
        loop.call_soon_threadsafe(task.cancel)

    try:
        for number in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(ValueError):
                previous[number] = signal.signal(number, interrupt)
        if args.acp:
            from .acp.server import serve

            await serve(args, output)
            return turn.finish()
        return await _main_async(args, turn, handler)
    except (KeyboardInterrupt, asyncio.CancelledError):
        return turn.finish("cancelled")
    finally:
        for number, old in previous.items():
            signal.signal(number, old)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "runtimes":
        from .external_harness.cli import main as runtimes_main

        return runtimes_main(argv[1:])
    args = None
    turn = Turn("", "")
    try:
        args = _parse(argv)
        if args.maintenance_read_only:
            from .maintenance import runtime
            runtime.inspection(args.workdir, args.snapshot)
            return 0
        turn = Turn(args.session_id or new_id(), args.run_id or new_id())
        quiet = args.result_only or args.machine or args.acp
        interactive = not (args.machine or args.acp or args.list_agents or args.list_sessions)
        with (terminal_question_handler() if interactive else contextlib.nullcontext()) as handler, (
            _protocol_output() if quiet else contextlib.nullcontext(sys.stdout)
        ) as output:
            if args.output_format in {"stream-json", "jsonl"}:
                turn.emit = lambda event: write_json(output, event)
            result = asyncio.run(_dispatch(args, turn, handler, output))
    except CLIError as exc:
        result = turn.fail(exc)
    except (KeyboardInterrupt, asyncio.CancelledError):
        result = turn.finish("cancelled")
    except FileNotFoundError:
        result = turn.finish("invalid_request", code="not_found", error="工作目录或所需文件不存在。")
    except Exception as exc:
        from .maintenance.paths import Blocked
        if isinstance(exc, Blocked):
            result = turn.fail(_admission_error(str(exc)))
        else:
            result = turn.finish("failed", code="startup_error",
                                 error=f"BenchThread 启动或收尾失败 ({type(exc).__name__})。")
    if args and args.interrupted and result.get("status") not in {"failed", "conflict", "invalid_request"}:
        result = turn.finish("cancelled", exit_code=args.interrupted)
    acp = args.acp if args else (argv[:1] == ["acp"] or "--acp" in argv)
    machine = args.machine if args else (
        "--json" in argv or any(v in {"json", "stream-json", "jsonl"}
            for i, v in enumerate(argv) if i > 0 and argv[i-1] == "--output-format")
        or any(v in {"--output-format=json", "--output-format=jsonl", "--output-format=stream-json"}
               for v in argv)
    )
    if acp:
        if result.get("error"):
            print(result["error"], file=sys.stderr)
    elif machine:
        write_json(sys.stdout, result)
    elif not args or args.once or args.list_agents or args.list_sessions or result["exit_code"]:
        _render_text(result, plain=bool(args and args.result_only))
    return result["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
