"""Strict argument types and machine-readable tool outcomes."""
import re
from datetime import date, datetime, time
from typing import Annotated, Literal
from pydantic import AfterValidator, BaseModel, ConfigDict, Field


def iso_day(value: str) -> str:
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValueError('YYYY-MM-DD')
    date.fromisoformat(value)
    return value


def clock(value: str) -> str:
    if not re.fullmatch(r'\d{2}:\d{2}', value):
        raise ValueError('HH:MM')
    time.fromisoformat(value)
    return value


def iso_datetime(value: str) -> str:
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:\d{2})?', value):
        raise ValueError('YYYY-MM-DDTHH:MM[+HH:MM]')
    datetime.fromisoformat(value)
    return value


def weekdays(value: list[int]) -> list[int]:
    if len(set(value)) != len(value):
        raise ValueError('Дни недели не должны повторяться')
    return value

Day = Annotated[str, Field(description='Дата YYYY-MM-DD в часовом поясе семьи'), AfterValidator(iso_day)]
Clock = Annotated[str, Field(description='Местное время HH:MM, 24-часовой формат'), AfterValidator(clock)]
Timestamp = Annotated[str, Field(description='Дата и время ISO 8601, с часовым поясом или местное'), AfterValidator(iso_datetime)]
Weekdays = Annotated[list[Annotated[int, Field(strict=True, ge=0, le=6)]], Field(min_length=1,max_length=7,description='0=понедельник, 6=воскресенье'), AfterValidator(weekdays)]
Status = Literal['success','clarification_required','confirmation_required','validation_error','forbidden','not_found','conflict','error']

class ToolResult(BaseModel):
    model_config = ConfigDict(extra='forbid')
    status: Status
    data: dict | list | None = None
    message: str | None = None


def result_contract(value):
    if isinstance(value,dict):
        if value.get('flow_status') in ('clarification_required','confirmation_required'):
            return ToolResult(status=value['flow_status'],data=value,message=value.get('message'))
        if 'error' in value:
            code=value.get('error_status','error')
            return ToolResult(status=code if code in ('validation_error','forbidden','not_found','conflict','error') else 'validation_error',message=str(value['error']))
        if value.get('pending_approval'):
            return ToolResult(status='confirmation_required',data=value)
        if value.get('deferred'):
            return ToolResult(status='conflict',data=value,message=value.get('message'))
        if value.get('status') in ('expired','stale','rejected'):
            return ToolResult(status='conflict' if value['status']!='rejected' else 'success',data=value)
    return ToolResult(status='success',data=value)
