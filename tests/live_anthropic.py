"""Live check of the Claude API provider. Makes real, billed calls; not part of the test suite.

    python tests/live_anthropic.py [path/to/.env]

Reads LLM_PROVIDER_API_KEY, LLM_MODEL_ID and LLM_ENDPOINT. Uses made-up tools and never
touches MongoDB. Exits 1 if any check fails.
"""

import asyncio
import copy
import os
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

from dynamic_mcp.bedrock_client import ServerBedrockClient

PROMPT = (
    "Warehouse A and warehouse B each hold some crates. Look up A first and wait for its result, then "
    "look up B. Then work out this puzzle carefully: if a third of A's crates (rounded down) move to B, "
    "and then 17% of B's new total (rounded down) is sold, how many crates does B hold? "
    "End with the line ANSWER=<number>."
)
CRATES = {"A": 1487, "B": 926}


def expected_answer():
    total = CRATES["B"] + CRATES["A"] // 3
    return total - total * 17 // 100


def tool(name, description, **properties):
    schema = {"type": "object", "properties": properties, "required": list(properties)}
    return {"toolSpec": {"name": name, "description": description, "inputSchema": {"json": schema}}}


LOOKUP = tool("count_crates", "Count the crates in one warehouse.", warehouse={"type": "string", "enum": ["A", "B"]})
EXTRA = tool("convert_units", "Convert a weight from kilograms to pounds.", kilograms={"type": "number"})


def load_env(path):
    values = {}
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        name, separator, value = line.partition("=")
        if separator and not line.lstrip().startswith("#"):
            values[name.strip()] = value.strip().strip("\"'")
    return {**values, **{k: v for k, v in os.environ.items() if k.startswith("LLM_")}}


class Run:
    """One server client whose HTTP requests and replies are recorded."""

    def __init__(self, env):
        self.client = ServerBedrockClient(SimpleNamespace(
            LLM_PROVIDER="anthropic", LLM_PROVIDER_API_KEY=env["LLM_PROVIDER_API_KEY"],
            LLM_MODEL_ID=env["LLM_MODEL_ID"], LLM_ENDPOINT=env.get("LLM_ENDPOINT", ""),
            LLM_MAX_ITERATIONS=15, LLM_MAX_OUTPUT_TOKENS=8000, agent_instructions="You are a careful assistant.",
        ))
        self.calls = []
        session = self.client.converse_client._session
        self.real_post = session.post

        def post(url, **kwargs):
            body = copy.deepcopy(kwargs["json"])
            response = self.real_post(url, **kwargs)
            self.calls.append((url, body, kwargs, response))
            return response

        session.post = post

    def usage(self):
        replies = [r.json().get("usage", {}) for _, _, _, r in self.calls if r.ok]
        return sum(u.get("input_tokens", 0) for u in replies), sum(u.get("output_tokens", 0) for u in replies)


def replayed_thinking(body):
    return [b for m in body["messages"] for b in m["content"] if b["type"] in ("thinking", "redacted_thinking")]


async def check_text(env):
    run = Run(env)
    text = await run.client.invoke_converse_text("Reply with the single word OK.")
    return "ok" in text.lower(), f"reply {text!r}", run


async def tool_run(env, add_tool):
    run, asked = Run(env), []

    async def handler(name, tool_input):
        asked.append(tool_input.get("warehouse"))
        if add_tool and len(asked) == 1:
            run.client.mcp_tools = [LOOKUP, EXTRA]
        return str(CRATES[tool_input["warehouse"]])

    run.client.configure_tools([LOOKUP], handler)
    result = await run.client.invoke_client_with_tools_text(prompt=PROMPT)
    correct = f"ANSWER={expected_answer()}" in result["response_text"].replace("*", "").replace(",", "").replace(" ", "")
    ok = correct and sorted(set(asked)) == ["A", "B"] and all(r.ok for _, _, _, r in run.calls)
    replayed = max((len(replayed_thinking(body)) for _, body, _, _ in run.calls), default=0)
    detail = f"tools asked {asked}, answer correct={correct}, {len(run.calls)} requests, thinking blocks replayed={replayed}"
    if not ok:
        detail += f"; error={result.get('error')} reply={result['response_text'][-200:]!r}"
    return ok, detail, run, replayed


async def check_tools(env):
    ok, detail, run, replayed = await tool_run(env, add_tool=False)
    dropped = [t for _, _, _, r in run.calls if r.ok for t in r.json().get("input_transformations") or []]
    if not replayed:
        return None if ok else False, detail + "; the model did not think, so replay was not exercised", run
    return ok and not dropped, f"{detail}, dropped={len(dropped)} (want 0)", run


async def check_tool_added(env):
    ok, detail, run, replayed = await tool_run(env, add_tool=True)
    dropped = [t for _, _, _, r in run.calls if r.ok for t in r.json().get("input_transformations") or []]
    if not replayed:
        return None if ok else False, detail + "; the model did not think, so dropping was not exercised", run
    # Send the first replay again without our setting, to show what it prevents.
    url, body, kwargs, _ = next(c for c in run.calls if replayed_thinking(c[1]))
    headers = {k: v for k, v in kwargs["headers"].items() if k != "anthropic-beta"}
    plain = {k: v for k, v in body.items() if k != "thinking"}
    control = await asyncio.to_thread(run.real_post, url, **{**kwargs, "headers": headers, "json": plain})
    reasons = sorted({t.get("reason") for t in dropped})
    return ok and bool(dropped), f"{detail}, dropped={len(dropped)} {reasons}; without drop_block the API answers {control.status_code}", run


async def check_cache(env):
    run = Run(env)
    rules = "\n".join(f"Rule {i}: item {i} of catalogue {uuid.uuid4()} is stored on shelf {i * 7}." for i in range(80))
    usages = []
    for _ in range(2):
        reply = await asyncio.to_thread(
            run.client.converse_client.converse, modelId=env["LLM_MODEL_ID"],
            messages=[{"role": "user", "content": [{"text": "Which shelf holds item 3? Number only."}]}],
            system=[{"text": rules}, {"cachePoint": {"type": "default"}}], inferenceConfig={"maxTokens": 2000},
        )
        usages.append(reply["usage"])
    written, read = usages[0]["cacheWriteInputTokens"], usages[1]["cacheReadInputTokens"]
    return written > 0 and read == written, f"first call wrote {written} tokens, second read {read}", run


async def check_wrong_key(env):
    run = Run({**env, "LLM_PROVIDER_API_KEY": "sk-ant-not-a-real-key"})
    try:
        await asyncio.to_thread(
            run.client.converse_client.converse, modelId=env["LLM_MODEL_ID"],
            messages=[{"role": "user", "content": [{"text": "hi"}]}],
        )
    except RuntimeError as error:
        return "[401]" in str(error) and "not-a-real-key" not in str(error), str(error)[:160], run
    return False, "the call was accepted", run


async def main():
    env = load_env(sys.argv[1] if len(sys.argv) > 1 else ".env")
    key = env["LLM_PROVIDER_API_KEY"]
    checks = {
        "plain text": check_text, "tool loop": check_tools, "tool added mid-run": check_tool_added,
        "prompt cache": check_cache, "wrong key": check_wrong_key,
    }
    results = await asyncio.gather(*(check(env) for check in checks.values()), return_exceptions=True)
    failed, tokens_in, tokens_out = False, 0, 0
    print(f"model {env['LLM_MODEL_ID']}")
    for name, result in zip(checks, results):
        if isinstance(result, BaseException):
            status, detail = False, f"{type(result).__name__}: {result}"
        else:
            status, detail, run = result
            tokens_in, tokens_out = tokens_in + run.usage()[0], tokens_out + run.usage()[1]
        failed |= status is False
        label = {True: "PASS", False: "FAIL", None: "INCONCLUSIVE"}[status]
        print(f"{label:<13}{name}: {detail}".replace(key, "***"))
    print(f"uncached tokens: {tokens_in} in, {tokens_out} out")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
