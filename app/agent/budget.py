"""Quota/context policies. No assumptions about model-specific billing."""
from contextvars import ContextVar

# Set by the controller, never accepted as a tool argument from the LLM.
simple_tutor_context = ContextVar("simple_tutor_context", default=False)
HISTORY_TURNS = 8


def quota_mode(settings, quota):
    if quota is None:
        return 'unknown'
    tokens, requests = quota['remainingTokens'], quota['remaining']
    if min(tokens, requests) <= 0:
        return 'exhausted'
    ratios = [remaining / total for remaining, total in (
        (tokens, settings.quota_total_tokens), (requests, settings.quota_total_requests)
    ) if total > 0]
    if (ratios and min(ratios) < .20) or tokens <= settings.quota_warn_tokens or requests <= settings.quota_warn_requests:
        return 'critical'
    if (ratios and min(ratios) < .50) or tokens <= 2 * settings.quota_warn_tokens or requests <= 2 * settings.quota_warn_requests:
        return 'economy'
    return 'normal'


def compact_history(history, limit):
    """Retain complete recent messages, never cut a tool-call pair or user text."""
    result = []
    pairs = history[-2 * HISTORY_TURNS:]
    while len(pairs) >= 2:
        user, assistant = pairs[-2:]
        if not isinstance(user, dict) or not isinstance(assistant, dict): break
        if user.get('role')!='user' or assistant.get('role')!='assistant': break
        if any(not isinstance(m.get('content'),str) or 'tool_calls' in m for m in (user,assistant)): break
        size = len(user['content'])+len(assistant['content'])
        if size > limit: break
        result[0:0] = [{'role':m['role'],'content':m['content']} for m in (user,assistant)]
        limit -= size
        pairs = pairs[:-2]
    return result


def history_limit(settings, mode):
    return min(settings.agent_history_chars, {'critical': 2000, 'economy': 4000, 'unknown': 4000}.get(mode, settings.agent_history_chars))


def response_limit(settings, mode):
    return min(settings.agent_output_tokens, {'critical': 384, 'economy': 640, 'unknown': 640}.get(mode, settings.agent_output_tokens))
