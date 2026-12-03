from unittest.mock import AsyncMock, MagicMock
from types import SimpleNamespace
import pytest
from app.agent.operations import operation_id, stable_id, Journal
from app.domain.services import DomainError


def test_canonical_operation_key():
    rid=stable_id(1,2,'telegram:1:10')
    assert operation_id(rid,'create_task',{'a':1,'b':2})==operation_id(rid,'create_task',{'b':2,'a':1})
    assert operation_id(rid,'create_task',{'a':1})!=operation_id(stable_id(1,2,'telegram:1:11'),'create_task',{'a':1})


async def test_replay_does_not_execute_again():
    s=MagicMock(); s.get=AsyncMock(return_value=SimpleNamespace(result={'id':42})); s.flush=AsyncMock()
    execute=AsyncMock()
    assert await Journal(None).mutate(s,'rid','create_task',{},execute)=={'id':42}
    execute.assert_not_awaited(); s.add.assert_not_called()


async def test_receipt_written_in_same_session():
    s=MagicMock(); s.get=AsyncMock(return_value=None); s.flush=AsyncMock()
    execute=AsyncMock(return_value={'id':42})
    assert await Journal(None).mutate(s,'rid','create_task',{},execute)=={'id':42}
    assert s.add.call_args.args[0].result=={'id':42}
    s.flush.assert_awaited_once()


async def test_failed_result_never_recorded_as_success():
    s=MagicMock(); s.get=AsyncMock(return_value=None); s.flush=AsyncMock()
    with pytest.raises(DomainError): await Journal(None).mutate(s,'rid','create_task',{},AsyncMock(return_value={'error':'failed'}))
    s.add.assert_not_called()
