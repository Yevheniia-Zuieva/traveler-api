import asyncio
import json
import os
import uuid
from typing import Dict
import asyncpg


class ShardManager:
    def __init__(self, mapping_path: str, db_user: str, db_password: str):
        self.mapping_path = mapping_path
        self.db_user = db_user
        self.db_password = db_password
        self.pools: Dict[str, asyncpg.Pool] = {}
        self.mapping: Dict[str, dict] = {}
        self._reload_lock = asyncio.Lock()

    def _load_mapping_file(self) -> Dict[str, dict]:
        with open(self.mapping_path, "r", encoding="utf-8") as f:
            return json.load(f)

    async def init_pools(self):
        self.mapping = self._load_mapping_file()
        tasks = []
        shard_names = []
        for shard_name, cfg in self.mapping.items():
            dsn = f"postgresql://{self.db_user}:{self.db_password}@{cfg['host']}:{cfg['port']}/{cfg['database']}"
            shard_names.append(shard_name)
            tasks.append(asyncpg.create_pool(dsn=dsn, min_size=1, max_size=5))

        created_pools = await asyncio.gather(*tasks)
        self.pools = dict(zip(shard_names, created_pools))

    async def reload_mapping(self):
        """Гаряче перечитування mapping.json та оновлення змінених пулів (для ребалансування)."""
        async with self._reload_lock:
            new_mapping = self._load_mapping_file()
            for shard_name, new_cfg in new_mapping.items():
                old_cfg = self.mapping.get(shard_name)
                if old_cfg != new_cfg:
                    old_pool = self.pools.get(shard_name)
                    dsn = f"postgresql://{self.db_user}:{self.db_password}@{new_cfg['host']}:{new_cfg['port']}/{new_cfg['database']}"
                    new_pool = await asyncpg.create_pool(dsn=dsn, min_size=1, max_size=5)
                    self.pools[shard_name] = new_pool
                    self.mapping[shard_name] = new_cfg
                    if old_pool:
                        await old_pool.close()

    async def close_pools(self):
        await asyncio.gather(*(pool.close() for pool in self.pools.values()), return_exceptions=True)
        self.pools.clear()

    @staticmethod
    def get_shard_name(entity_id: uuid.UUID) -> str:
        last_hex_char = str(entity_id)[-1].lower()
        return f"db_{last_hex_char}"

    def get_pool(self, entity_id: uuid.UUID) -> asyncpg.Pool:
        shard_name = self.get_shard_name(entity_id)
        return self.pools[shard_name]

    def all_pools(self) -> Dict[str, asyncpg.Pool]:
        return self.pools