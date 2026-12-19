"""L4 真实大模型闭环：OpenAI 兼容接口、工具 Schema、自动计费。

默认跳过；设置 ``DSH_LIVE_E2E=1`` 且配置好 ``DSH_LLM_API_KEY`` 后运行。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

from common.env import load_env_file
from modules.bot_core.cost.tracker import CostTracker
from modules.bot_core.llm_client import LLMClient

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
async def test_live_llm_tool_call_and_billing(tmp_path: Path) -> None:
    if os.environ.get("DSH_LIVE_E2E") != "1":
        pytest.skip("设置 DSH_LIVE_E2E=1 后运行真实大模型验收")
    load_env_file(ROOT / ".env")
    config = yaml.safe_load((ROOT / "config" / "system.yaml").read_text(encoding="utf-8"))
    llm_config = config["llm"]
    api_key = os.environ.get(str(llm_config.get("api_key_env", "DSH_LLM_API_KEY")))
    if not api_key:
        pytest.skip("缺少 DSH_LLM_API_KEY")
    costs = CostTracker(tmp_path / "costs.db", dict(llm_config.get("pricing") or {}))
    client = LLMClient(
        str(llm_config["base_url"]),
        main_model=str(llm_config.get("main_model") or llm_config["model"]),
        light_model=str(llm_config.get("light_model") or llm_config["model"]),
        api_key=api_key,
        timeout=120.0,
        max_retries=2,
        budget_tracker=costs,
    )
    try:
        response = await client.chat(
            [
                {
                    "role": "user",
                    "content": "请必须调用 say 工具，参数 channel_ref='1001'、self_id='2001'、text='live-ok'。",
                }
            ],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "say",
                        "description": "向 QQ 会话发送文本消息。",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "channel_ref": {"type": "string", "description": "私聊为对方 QQ 号，群聊为群号。"},
                                "self_id": {"type": "string", "description": "机器人 QQ 号。"},
                                "text": {"type": "string", "description": "要发送的文本。"},
                            },
                            "required": ["channel_ref", "self_id", "text"],
                        },
                    },
                }
            ],
            scene="external_message",
            ref="live-e2e",
        )
    finally:
        await client.aclose()
    assert response.tool_calls, response.content
    assert response.tool_calls[0]["name"] == "say"
    assert response.tool_calls[0]["arguments"]["text"]
    summary = costs.query(scene="external_message")["summary"]
    assert summary["count"] == 1
    assert summary["input_tokens"] > 0 and summary["output_tokens"] > 0
