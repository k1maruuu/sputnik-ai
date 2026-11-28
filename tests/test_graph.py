import pytest
pytest.importorskip('langgraph')
from types import SimpleNamespace
from unittest.mock import AsyncMock
from app.agent.graph import Agent

async def test_no_tools_answer():
    llm=SimpleNamespace(settings=SimpleNamespace(max_tool_rounds=5),chat=AsyncMock(return_value=SimpleNamespace(tool_calls=[],content='Привет!')))
    agent=Agent(llm,SimpleNamespace(definitions=lambda role:[]),None)
    assert await agent.run(SimpleNamespace(role='child',grade=6),SimpleNamespace(timezone='Asia/Yakutsk',city='Якутск'),'Привет',[])=='Привет!'
