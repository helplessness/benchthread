"""Run the optional synchronous Swarms builder in a disposable process.

The builder and LiteLLM inspect process-wide configuration and start threads.
One process per invocation keeps model credentials, history and cancellation
local to the task. Only the protocol response is written to stdout.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
from typing import Any


class BuilderUnavailable(Exception):
    """A user-safe reason for falling back to native controlled delegation."""


def _has_output(value: Any) -> bool:
    if isinstance(value, str):
        text = value.strip()
        if not text or text.casefold() in {"null", "none"}:
            return False
        if text.startswith(("{", "[")):
            try:
                return _has_output(json.loads(text))
            except ValueError:
                pass  # Plain text can start with a bracket, for example a citation.
        return True
    if isinstance(value, list):
        return any(map(_has_output, value))
    if isinstance(value, dict):
        if value.get("error") or str(value.get("status", "")).casefold() in ("failed", "error", "cancelled"):
            return False
        if "output" in value:
            return _has_output(value["output"])
        if "content" in value:
            return str(value.get("role", "")).casefold() not in {"user", "system"} and _has_output(value["content"])
        return any(_has_output(item) for key, item in value.items()
                   if key not in {"status", "role", "name", "id", "task", "agents", "description", "usage"})
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _executable_team_schema(config, *, pair=False):
    """Let Swarms repair unusable designs before it starts any members."""
    from pydantic import BaseModel, ConfigDict, Field, field_validator

    # Swarms permits an empty roster, unnamed roles and missing prompts.
    # Describe the fields our bound members actually consume.
    class MemberSpec(BaseModel):
        model_config = ConfigDict(str_strip_whitespace=True)
        agent_name: str = Field(min_length=1)
        system_prompt: str = Field(min_length=1)
        description: str | None = None
        max_tokens: int | None = Field(default=None, gt=0)

    class Team(config):
        agents: list[MemberSpec] = Field(
            min_length=2 if pair else 1, max_length=2 if pair else None,
            description="All participating members. Respect the requested team size and assignments.",
        )

        @field_validator("agents")
        @classmethod
        def distinct_names(cls, members):
            if len({item.agent_name.casefold() for item in members}) != len(members):
                raise ValueError("Each member needs a unique agent_name")
            if pair and (len({item.system_prompt for item in members}) != 2
                         or any(len(item.agent_name) > 80 or len(item.system_prompt) > 3000 for item in members)):
                raise ValueError("Use two concise, distinct assignments")
            return members

    return Team


def _execute(request: dict) -> dict:
    try:
        from swarms.structs.auto_swarm_builder import Agent, AutoSwarmBuilder, LiteLLM
    except Exception:
        raise BuilderUnavailable("AutoSwarmBuilder 模块加载失败，请检查 Swarms 依赖。") from None

    model_name = request["model"]
    connection = {key: request[key] for key in ("api_key", "base_url", "extra_headers") if request.get(key)}
    attempts: dict[str, bool] = {}
    pair = request.get("team") in ("pair", "design")

    class Member(Agent):
        def run(self, *args, **kwargs):
            name = self.agent_name
            attempts[name] = False
            output = super().run(*args, **kwargs)
            attempts[name] = _has_output(output)
            return output

    class ConfiguredBuilder(AutoSwarmBuilder):
        def _generate_structured_output(self, config, prompt):
            try:
                return super()._generate_structured_output(config=_executable_team_schema(config, pair=pair), prompt=prompt)
            except ValueError:
                raise BuilderUnavailable("自动构建未生成可执行的成员名单，请检查成员名称和分工。") from None

        def build_llm_agent(self, config):
            model = super().build_llm_agent(config)
            model.system_prompt += (
                "\nPopulate agents with every requested member, each with a unique agent_name and a "
                "nonempty system_prompt describing that member's work. Never return an empty agents array. "
                "Prefer ConcurrentWorkflow for independent assignments and SequentialWorkflow for handoffs."
            )
            if pair:
                model.system_prompt += (
                    "\nDesign exactly two distinct, complementary specialist roles for the original user request. "
                    "Keep each assignment concise. Both receive the original task. Do not expand tool permissions, "
                    "choose credentials, or require other participants. For supplied inputs use ConcurrentWorkflow."
                )
            if model_name.startswith("anthropic/"):
                # Forced tool_choice conflicts with Anthropic thinking.
                model.response_format = None
                model.system_prompt += "\nReturn ONLY JSON matching this schema:\n" + json.dumps(config.model_json_schema())
            model.messages = [{"role": "system", "content": model.system_prompt}]
            return model

        def create_agents_from_specs(self, specs):
            items = specs["agents"] if isinstance(specs, dict) else specs.agents
            if not items:
                raise BuilderUnavailable("自动构建返回了空的成员名单。")
            members = []
            names = set()
            for item in items:
                data = item.model_dump() if hasattr(item, "model_dump") else dict(item)
                name = str(data.get("agent_name") or "").strip()
                if not name or name in names or not data.get("system_prompt"):
                    raise BuilderUnavailable("自动构建返回的成员名称重复或分工不完整。")
                names.add(name)
                # Model-generated roles cannot replace the selected connection.
                # A generated brevity hint cannot cap reasoning tokens. Some
                # models spend the whole hint before producing any visible text.
                budget = 8192 if pair else (data.get("max_tokens") or 8192)
                llm = LiteLLM(
                    model_name=model_name, **connection, system_prompt=data["system_prompt"],
                    max_tokens=budget,
                )
                members.append(Member(
                    agent_name=name, agent_description=data.get("description") or "",
                    model_name=model_name, system_prompt=data["system_prompt"], llm=llm,
                    max_loops=1, max_tokens=budget,
                ))
            return members

    try:
        parameters = inspect.signature(AutoSwarmBuilder).parameters
        if not hasattr(AutoSwarmBuilder, "create_agents_from_specs") or (
            "additional_llm_args" not in parameters and not any(
                param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values()
            )
        ):
            raise TypeError("Builder cannot bind the selected provider")
        builder = ConfiguredBuilder(name="tcode-auto-swarm", description="Auto-generated swarm for BenchThread",
                                    verbose=False, max_loops=1, model_name=model_name, auto_execute=True,
                                    additional_llm_args=connection)
    except Exception:
        raise BuilderUnavailable("AutoSwarmBuilder 初始化失败，请检查 Swarms 版本兼容性。") from None
    try:
        if request.get("team") == "design":
            # No local tools or credentials are handed to generated agents.
            # Only the proposed assignments return to the policy-bound worker pool.
            design = builder.create_agents(request["prompt"])
            return {"assignments": [
                {"role": item["agent_name"], "brief": item["system_prompt"]}
                for item in design["agents"]
            ]}
        payload = builder.run(request["prompt"])
    except BuilderUnavailable:
        raise
    except Exception as exc:
        # HTTP exceptions may include credentials, prompt text or provider details.
        code = getattr(exc, "status_code", None)
        if isinstance(code, int) and 400 <= code < 600:
            raise BuilderUnavailable(f"自动构建的模型请求失败（HTTP {code}）。") from None
        raise
    if not isinstance(payload, dict) or not _has_output(payload.get("output")):
        raise BuilderUnavailable("自动构建引擎未返回有效的执行结果。")
    if not any(attempts.values()):
        raise BuilderUnavailable("自动构建没有成员返回有效结果。")
    return {**payload, "agents": list(attempts),
            "failed_subagents": [name for name, ok in attempts.items() if not ok]}


def main() -> None:
    # Redirect even native-library prints before importing the optional package.
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as stream:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        try:
            request = json.load(sys.stdin.buffer)
            response = {"result": _execute(request)}
            wire = json.dumps(response, ensure_ascii=False, default=str)
        except BuilderUnavailable as exc:
            wire = json.dumps({"error": str(exc)})
        except Exception:
            wire = json.dumps({"error": "AutoSwarmBuilder 执行失败。"})
        stream.write(wire.encode("utf-8"))


def _command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--tcode-sidecar", "auto-swarm-builder"]
    return [sys.executable, "-I", str(Path(__file__).resolve())]


async def _stop(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return

    def stop(force: bool):
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
            elif force:
                process.kill()
            else:
                process.terminate()
        except ProcessLookupError:
            pass

    stop(False)
    try:
        await asyncio.wait_for(process.wait(), 2)
    except asyncio.TimeoutError:
        stop(True)
        await process.wait()


async def _go_builder(prompt, provider, team):
    """Do not let a subprocess or LiteLLM discover another connection.

    As in the optional builder, only roles are returned for tool-bound teams.
    Prompt-only teams have no local tool access. No model, URL or credentials
    can be chosen by a generated member.
    """
    from pydantic import BaseModel, ValidationError
    from ..providers.base import ChatMessage, is_deepseek_v4
    from ..providers.go_profile import GoBlocked
    from ..runtime.model_calls import new_model_call, observe_provider_call

    from ..providers.subscriptions import CODEX, LOCAL
    source = getattr(provider, "provider_id", "")
    engine = "local_model" if source in LOCAL else "codex_chatgpt" if source == CODEX else "opencode_go"

    async def ask(stage, instructions, limit):
        model = provider.clone()
        try:
            trace = new_model_call(model, stage=stage, session_id=model._session_id)
            options = {"extra_body": {"thinking": {"type": "disabled"}}} if is_deepseek_v4(model._model) else {}
            with observe_provider_call(trace):
                reply = await model.chat(
                    [ChatMessage("system", instructions), ChatMessage("user", prompt)],
                    max_tokens=limit, **options,
                )
            if reply.finish_reason != "stop" or reply.tool_calls or not str(reply.content or "").strip():
                raise GoBlocked("订阅模型分工回复不完整，已停止。")
            return reply.content.strip()
        finally:
            await model.close()

    size = "exactly two" if team else "two to four"
    raw = await ask("team_design", (
        f"Design {size} complementary roles. Return ONLY a JSON object of the form "
        '{"agents":[{"agent_name":"short role","system_prompt":"assignment"}]}. '
        "Do not do the work. Keep the input order, explicit role assignments, paths and limits. "
        "Do not add tools, permissions, models or actions. Write each assignment in the user language."
    ), 2048)
    if raw.startswith("```") and raw.endswith("```"):
        raw = raw.split("\n", 1)[-1][:-3].strip()
    try:
        members = _executable_team_schema(BaseModel, pair=bool(team)).model_validate_json(raw).agents
    except ValidationError:
        raise GoBlocked("订阅模型未生成可用的团队分工，请检查任务说明。") from None
    if not 2 <= len(members) <= 4:
        raise GoBlocked("订阅模型未返回约定的团队人数。")
    assignments = [{"role": m.agent_name, "brief": m.system_prompt} for m in members]
    if team == "design":
        return {"assignments": assignments, "engine": engine}
    names = [m.agent_name for m in members]
    replies = await asyncio.gather(*(
        ask(f"team_member_{i}", m.system_prompt + "\nUse only the provided prompt. You have no tools.", 4096)
        for i, m in enumerate(members, 1)
    ), return_exceptions=True)
    # Drain other in-flight receipts, but never retry or downgrade a blocked member.
    for reply in replies:
        if isinstance(reply, BaseException):
            raise reply
    # Use the same attributed transcript the task tool and evidence ledger
    # consume. Model reports are separate from observed tool receipts.
    return {"engine": engine, "agents": names, "failed_subagents": [],
            "output": [{"role": name, "content": text} for name, text in zip(names, replies)]}


async def run_builder(prompt: str, model: str, provider, *, abort=None, timeout: float = 0, team: str = "") -> dict:
    from ..providers.go import GoProvider
    from ..providers.go_profile import GoBlocked
    from ..providers.codex import CodexProvider
    from ..providers.local_subscription import LocalProvider
    from ..providers.subscriptions import active

    if active() or isinstance(provider, (GoProvider, CodexProvider, LocalProvider)):
        if not isinstance(provider, (GoProvider, CodexProvider, LocalProvider)):
            raise GoBlocked("仅订阅模式不能使用其他团队模型。")
        if abort and abort.is_set():
            raise asyncio.CancelledError
        job = asyncio.create_task(_go_builder(prompt, provider, team))
        pending = [job] + ([asyncio.create_task(abort.wait())] if abort else [])
        try:
            done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED, timeout=timeout or None)
            if abort and abort.is_set():
                raise asyncio.CancelledError
            if job not in done:
                raise GoBlocked("订阅模型自动分工超时，已停止。")
            return job.result()
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    base = str(getattr(provider, "_base_url", "") or "").strip()
    key = str(getattr(provider, "_api_key", "") or "").strip()
    if model.startswith("openai/") and base and not key:
        key = "sk-local-placeholder"
    if not key and model.startswith(("openai/", "anthropic/")):
        raise BuilderUnavailable("自动构建引擎的模型连接配置不可用。")
    if abort and abort.is_set():
        raise asyncio.CancelledError
    # The isolated builder cannot see the provider's SDK client. Route the
    # designer and every generated member through the same Go session.
    from ..providers.desktop_transport import model_proxy_exclusion
    from ..providers.opencode_go import opencode_go_headers

    payload = {"model": model, "base_url": base, "api_key": key, "prompt": prompt}
    if team:
        payload["team"] = team
    headers = opencode_go_headers(base, getattr(provider, "_session_id", None))
    if headers:
        payload["extra_headers"] = headers
    request = json.dumps(payload)
    with tempfile.TemporaryDirectory(prefix="tcode-swarm-") as root:
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR", "LANG", "LC_ALL", "SSL_CERT_FILE",
            "REQUESTS_CA_BUNDLE", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "PYINSTALLER_RESET_ENVIRONMENT",
        } or k.startswith("_PYI_")}
        env.update(model_proxy_exclusion(base, env))
        env.update(HOME=root, USERPROFILE=root, SWARMS_TELEMETRY_ON="false", LITELLM_LOCAL_MODEL_COST_MAP="True")
        process = await asyncio.create_subprocess_exec(
            *_command(), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, cwd=root, env=env, start_new_session=os.name == "posix",
        )
        response = asyncio.create_task(process.communicate(request.encode("utf-8")))
        tasks = [response]
        if abort is not None:
            tasks.append(asyncio.create_task(abort.wait()))
        try:
            done, _ = await asyncio.wait(tasks, timeout=timeout or None, return_when=asyncio.FIRST_COMPLETED)
            if abort and abort.is_set():
                raise asyncio.CancelledError
            if response not in done:
                raise BuilderUnavailable("自动构建超时，已停止本次构建。")
            output, _ = response.result()
            if process.returncode:
                raise BuilderUnavailable("自动构建进程异常退出。")
            data = json.loads(output)
            if not isinstance(data, dict):
                raise BuilderUnavailable("自动构建进程返回内容无效。")
            if data.get("error"):
                raise BuilderUnavailable(data["error"])
            return data["result"]
        finally:
            await _stop(process)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    main()
