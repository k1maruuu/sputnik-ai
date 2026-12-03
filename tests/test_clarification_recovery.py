"""Regression: executor omits known parameters when asking for a deadline."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from app.agent.clarification import recover_explicit_slots
from app.config import Settings
from test_stage2 import fake_row, fixture, TODAY

SOURCE='надо васе сделать дз по математике к завтрашнему дню, напомни ему'


def model(result):
    return SimpleNamespace(settings=Settings(_env_file=None),json=AsyncMock(return_value=result))


async def test_recover_before_first_question_and_resume_only_once():
    llm=model({'description':'сделать дз по математике','day':'к завтрашнему дню'})
    args=await recover_explicit_slots(llm,'create_task',{'reminder':15},'clock',SOURCE,TODAY)
    assert args=={'description':'сделать дз по математике','day':'2026-12-02','reminder':15}
    rows=[]; svc,flows,registry=fixture(rows); flows.llm=llm
    original_create=flows.create.side_effect
    async def create(*a):
        row=await original_create(*a); rows.append(row); return row
    flows.create.side_effect=create
    pending,validated=await flows.prepare(svc,'create_task',args,forced='clock',source=SOURCE)
    assert validated is None and rows[0].payload['source']==SOURCE
    assert rows[0].payload['args']['description']=='сделать дз по математике'
    assert 'времени' in pending['message']
    result=await flows.intercept(svc,'10:30','r1')
    assert result['final_status']=='completed'
    assert registry.execute.await_count==1
    assert registry.execute.await_args.args[2]['clock']=='10:30'
    assert registry.execute.await_args.args[2]['description']=='сделать дз по математике'
    assert registry.execute.await_args.args[2]['reminder']==15
    assert llm.json.await_count==1


async def test_recovery_does_not_invent_or_override_values_or_forced_field():
    llm=model({'description':'выдуманная работа','day':'сегодня','clock':'10:30','child_id':'foreign','reminder':0})
    args={'day':'2026-12-02','reminder':15}
    assert await recover_explicit_slots(llm,'create_task',args,'clock',SOURCE,TODAY)==args


async def test_no_extra_call_when_all_other_required_fields_known():
    llm=model({})
    args={'description':'ДЗ','day':'2026-12-02'}
    assert await recover_explicit_slots(llm,'create_task',args,'clock',SOURCE,TODAY)==args
    llm.json.assert_not_awaited()


async def test_unavailable_extraction_leaves_missing_parameters():
    from app.integrations.llm import LLMError
    llm=model({}); llm.json.side_effect=LLMError('unavailable')
    assert await recover_explicit_slots(llm,'create_task',{'day':'2026-12-02'},'clock',SOURCE,TODAY)=={'day':'2026-12-02'}


async def test_repeating_original_request_recovers_description_of_old_draft():
    row=fake_row()
    row.created_at=None
    row.payload={**row.payload,'field':'description','source':SOURCE,
                 'args':{'day':'2026-12-02','clock':'10:30','reminder':15}}
    svc,flows,registry=fixture([row])
    flows.llm=model({'description':'сделать дз по математике'})
    result=await flows.intercept(svc,SOURCE,'repeat')
    assert result['final_status']=='completed'
    assert registry.execute.await_args.args[2]['description']=='сделать дз по математике'
    assert registry.execute.await_args.args[2]['clock']=='10:30'
    registry.execute.assert_awaited_once()
