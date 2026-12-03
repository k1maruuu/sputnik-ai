"""Explicit, quota-conscious GigaChat smoke test; synthetic data only."""

import argparse
import asyncio

from app.config import Settings
from app.integrations.llm import LLM, UsageTrace, trace_context
from scripts.check_api import clarification_probe, domain_probe, round_trip


async def fresh_quota(llm, min_tokens, min_requests):
    data = await llm.usage(force=True)
    if not llm.quota_fresh or data is None or data["remainingTokens"] < min_tokens or data["remaining"] < min_requests:
        raise RuntimeError("Insufficient or unverified quota; no further model probes")
    return data.copy()


async def run(audio=False, min_tokens=10000):
    settings = Settings(llm_retries=0, large_model_enabled=False, agent_max_llm_requests=10)
    if not settings.team_key.get_secret_value():
        print("BLOCKED: TEAM_KEY missing")
        return 2
    llm = LLM(settings)
    trace = UsageTrace()
    token = trace_context.set(trace)
    before = None
    failed = False
    try:
        probes = []
        for model in dict.fromkeys([settings.router_model, settings.agent_model]):
            probes.append((f"{model} tool round-trip", 2, lambda m=model: round_trip(llm, m)))
            probes.append((f"{model} clarification", 1, lambda m=model: clarification_probe(llm, m)))

        async def calendar():
            await domain_probe(
                llm,
                settings.agent_model,
                "get_calendar_events",
                "Покажи семейный календарь на 2030-01-02.",
                {"day": "2030-01-02", "calendar": "family"},
                {"probe_marker": "STAGE11_CALENDAR", "synthetic": True},
            )

        async def embeddings():
            rows = await llm.embed(["Обыкновенные дроби"])
            if len(rows) != 1 or not rows[0]:
                raise ValueError("Invalid embeddings")

        async def speech():
            wav = await llm.speech("Проверка голосового режима.")
            if not (await llm.transcribe(wav)).strip():
                raise ValueError("Empty transcription")

        async def structured():
            value = await llm.json(
                [{"role": "user", "content": 'Верни только JSON: {"check": "ok"}'}],
                model=settings.agent_model,
                max_tokens=64,
            )
            if value != {"check": "ok"}:
                raise ValueError("Invalid structured response")

        probes.extend(
            [("Domain calendar contract", 2, calendar), ("Embeddings", 1, embeddings), ("JSON", 1, structured)]
        )
        if audio:
            # Keep the optional TTS/STT round-trip within 10 requests by replacing
            # the two-call calendar probe (run the default check separately).
            probes = [p for p in probes if p[0] != "Domain calendar contract"]
            probes.append(("TTS/STT", 2, speech))
        else:
            print("Audio: NOT RUN (opt in with --audio)")
        before = await fresh_quota(llm, min_tokens, sum(p[1] for p in probes))
        for label, count, probe in probes:
            await fresh_quota(llm, min_tokens, count)
            try:
                await probe()
            except Exception as exc:
                print(label, "FAIL", type(exc).__name__)
                failed = True
                break  # do not spend more quota after a failure
            print(label, "PASS")
    except Exception as exc:
        print("BLOCKED/FAIL:", type(exc).__name__)
        failed = True
    finally:
        if before is not None:
            try:
                after = await fresh_quota(llm, 0, 0)
                print("Quota delta tokens:", before["remainingTokens"] - after["remainingTokens"])
                print("Quota delta requests:", before["remaining"] - after["remaining"])
            except Exception as exc:
                print("Final quota unverified:", type(exc).__name__)
                failed = True
        print(
            "Model attempts:", trace.requests, "reported tokens:", trace.tokens, "unknown usage:", trace.unknown_usage
        )
        trace_context.reset(token)
        await llm.client.aclose()
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="Explicitly spend contest quota")
    parser.add_argument("--audio", action="store_true", help="Replace calendar probe with TTS/STT")
    parser.add_argument("--min-remaining-tokens", type=int, default=10000)
    args = parser.parse_args()
    if args.min_remaining_tokens < 1:
        parser.error("--min-remaining-tokens must be positive")
    return asyncio.run(run(args.audio, args.min_remaining_tokens))


if __name__ == "__main__":
    raise SystemExit(main())
