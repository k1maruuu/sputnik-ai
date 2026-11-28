from datetime import date,datetime,timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from app.domain.services import Services,DomainError,matches,local_dt,Accounts
from app.agent.tools import Registry,TOOLS
from app.integrations.diary import MockDiaryProvider
from app.integrations.rag import vector_literal,chunks_from_pdf
from app.domain.tutor import Lesson,Evaluation
from pydantic import ValidationError

@pytest.mark.parametrize('rule,day,expected', [('once',date(2026,11,30),True),('once',date(2026,12,1),False),('daily',date(2026,11,29),False),('daily',date(2026,12,1),True),('weekly',date(2026,12,7),True),('weekly',date(2026,12,1),False),('weekdays',date(2026,12,2),True)])
def test_recurrence(rule,day,expected):
    assert matches(SimpleNamespace(start_date=date(2026,11,30),recurrence=rule,weekdays=[0,2]),day)==expected

def test_timezone(): assert local_dt('2026-12-04T07:00','Asia/Yakutsk')==datetime(2026,12,3,22,tzinfo=timezone.utc)

def test_invalid_date():
    with pytest.raises(DomainError): local_dt('invalid','Asia/Yakutsk')

def svc(role='child'):
    return Services(AsyncMock(),SimpleNamespace(role=role,id=1,public_id='own',family_id=1),SimpleNamespace(id=1,timezone='Asia/Yakutsk'))

async def test_child_cannot_create_task():
    with pytest.raises(DomainError): await svc().create_task('x','2026-12-01','19:00')

async def test_child_cannot_impersonate_sibling():
    with pytest.raises(DomainError): await svc().target('other')

async def test_parent_cannot_mark_done():
    with pytest.raises(DomainError): await svc('parent').done(1)

async def test_cross_family_shopping():
    s=svc(); s.s.get.return_value=SimpleNamespace(family_id=2)
    with pytest.raises(DomainError): await s.change_item(1,'delete')

async def test_cross_family_event():
    s=svc(); s.s.get.return_value=SimpleNamespace(family_id=2)
    with pytest.raises(DomainError): await s.event_change(1,'cancel')

async def test_registry_role_checks():
    r=Registry(None,None)
    assert 'create_task' not in [t['function']['name'] for t in r.definitions('child')]
    with pytest.raises(DomainError): await r.execute(svc(),'create_task',{})

async def test_registry_rejects_injected_actor():
    with pytest.raises(ValidationError): await Registry(None,None).execute(svc(),'mark_task_done',{'oid':1,'actor_id':10})

async def test_unknown_tool():
    with pytest.raises(DomainError): await Registry(None,None).execute(svc(),'sql',{})

def test_all_tools_have_schema():
    for t in TOOLS.values(): assert t.definition()['function']['parameters']['type']=='object'

async def test_diary_marked_demo():
    data=await MockDiaryProvider().homework(date(2026,12,1),'математика'); assert len(data)==1 and 'Демонстрационный' in data[0]['source']

def test_vector_validation():
    assert vector_literal([1,2])=='[1.0,2.0]'
    with pytest.raises(DomainError): vector_literal([float('nan')])

def test_tutor_lesson_needs_two_questions():
    with pytest.raises(ValidationError): Lesson.model_validate({'explanation':'x','questions':[]})
