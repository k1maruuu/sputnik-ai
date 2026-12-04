"""Quota/context policies. No assumptions about model-specific billing."""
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


def history_limit(settings, mode):
    return min(settings.agent_history_chars, {'critical': 2000, 'economy': 4000, 'unknown': 4000}.get(mode, settings.agent_history_chars))
