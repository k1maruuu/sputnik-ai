from sqlalchemy import text


TRACE = """
    SELECT created_at, user_id, family_id, status, trace,
           coalesce((trace->>'tokens_used')::bigint, 0) AS tokens,
           coalesce((trace->>'requests')::int, 0) AS calls,
           coalesce((trace->>'unknown_usage')::int, 0) AS unknown_usage
    FROM agent_requests WHERE created_at >= :since
"""


async def rows(session, sql, **params):
    result = await session.execute(text(sql), params)
    return [dict(row) for row in result.mappings()]


async def overview(session, since, zone):
    summary, = await rows(session, f"""
        WITH runs AS ({TRACE})
        SELECT count(*) AS runs, coalesce(sum(tokens), 0)::bigint AS tokens,
               coalesce(sum(calls), 0)::bigint AS calls, coalesce(sum(unknown_usage), 0)::bigint AS unknown_usage,
               count(*) FILTER (WHERE status IN ('failed', 'partial')) AS issues,
               (SELECT count(*) FROM families) AS families,
               (SELECT count(*) FROM users WHERE role = 'child') AS students
        FROM runs
    """, since=since)
    daily = await rows(session, f"""
        WITH runs AS ({TRACE})
        SELECT CAST(timezone(CAST(:zone AS text), created_at) AS date) AS day,
               sum(tokens)::bigint AS tokens, count(*) AS runs
        FROM runs GROUP BY day ORDER BY day
    """, since=since, zone=zone)
    models = await rows(session, f"""
        WITH runs AS ({TRACE})
        SELECT model.name, sum((model.usage->>'tokens')::bigint)::bigint AS tokens,
               sum((model.usage->>'requests')::bigint)::bigint AS calls,
               sum((model.usage->>'prompt_tokens')::bigint)::bigint AS input_tokens,
               sum((model.usage->>'completion_tokens')::bigint)::bigint AS output_tokens,
               sum((model.usage->>'split_calls')::bigint)::bigint AS split_calls
        FROM runs CROSS JOIN LATERAL json_each(
            CASE WHEN json_typeof(trace->'model_usage') = 'object'
                 THEN trace->'model_usage' ELSE '{{}}'::json END
        ) AS model(name, usage)
        GROUP BY model.name ORDER BY tokens DESC NULLS LAST, model.name
    """, since=since)
    largest = await rows(session, f"""
        WITH runs AS ({TRACE})
        SELECT created_at, family_id, status, tokens, calls, unknown_usage,
               trace->'route'->>'scenario' AS scenario, trace->'agents' AS agents
        FROM runs WHERE calls > 0 ORDER BY tokens DESC, created_at DESC LIMIT 10
    """, since=since)
    return {'summary': summary, 'daily': daily, 'models': models, 'largest': largest}


async def groups(session, since, offset, limit):
    return await rows(session, f"""
        WITH member_counts AS (
            SELECT family_id, count(*) FILTER (WHERE role = 'parent') AS parents,
                   count(*) FILTER (WHERE role = 'child') AS students
            FROM users GROUP BY family_id
        ), activity AS (
            SELECT family_id, count(*) AS runs, sum(tokens)::bigint AS tokens, max(created_at) AS last_active
            FROM ({TRACE}) AS runs GROUP BY family_id
        )
        SELECT f.id, f.is_demo, coalesce(m.parents, 0) AS parents, coalesce(m.students, 0) AS students,
               coalesce(a.runs, 0) AS runs, coalesce(a.tokens, 0) AS tokens, a.last_active
        FROM families AS f LEFT JOIN member_counts AS m ON m.family_id = f.id
        LEFT JOIN activity AS a ON a.family_id = f.id
        ORDER BY a.last_active DESC NULLS LAST, f.id LIMIT :limit OFFSET :offset
    """, since=since, limit=limit, offset=offset)


async def students(session, since, family_id, offset, limit):
    return await rows(session, f"""
        WITH activity AS (
            SELECT user_id, family_id, count(*) AS runs, sum(tokens)::bigint AS tokens, max(created_at) AS last_active
            FROM ({TRACE}) AS runs GROUP BY user_id, family_id
        ), lessons AS (
            SELECT child_id, count(*) AS completed_lessons FROM homework_sessions
            WHERE completed_at >= :since GROUP BY child_id
        )
        SELECT left(u.public_id, 8) AS student, u.family_id, u.grade,
               coalesce(a.runs, 0) AS runs, coalesce(a.tokens, 0) AS tokens,
               coalesce(l.completed_lessons, 0) AS completed_lessons, a.last_active
        FROM users AS u LEFT JOIN activity AS a ON a.user_id = u.id AND a.family_id = u.family_id
        LEFT JOIN lessons AS l ON l.child_id = u.id
        WHERE u.role = 'child' AND (CAST(:family_id AS integer) IS NULL OR u.family_id = :family_id)
        ORDER BY a.last_active DESC NULLS LAST, u.family_id, u.public_id LIMIT :limit OFFSET :offset
    """, since=since, family_id=family_id, limit=limit, offset=offset)
