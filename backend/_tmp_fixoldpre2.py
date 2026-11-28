p = "tests/db/test_preprocess.py"
s = open(p, encoding="utf-8").read()
s = s.replace(
    "async def _insert_queued_event(migration_engine: Any) -> Any:",
    "async def _insert_queued_event(migration_engine: Any, payload: str = '{}') -> Any:",
)
# update the SQL to use payload param
s = s.replace(
    "'0000000000000000000000000000000000000000000000000000000000000000', \"\n                    \"'{}'::jsonb, '1.0', 'QUEUED', 'api') RETURNING id\"",
    "'0000000000000000000000000000000000000000000000000000000000000000', \"\n                    \"CAST(:p AS jsonb), '1.0', 'QUEUED', 'api') RETURNING id\"",
)
# add params
s = s.replace(
    "                )\n            )\n        ).scalar_one()\n    return event_id",
    "                ),\n                {\"p\": payload},\n            )\n        ).scalar_one()\n    return event_id",
)
open(p, "w", encoding="utf-8").write(s)
print("done")
