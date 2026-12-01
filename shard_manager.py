import json
import uuid
from typing import Dict
import asyncpg


class ShardManager:
    def __init__(self, mapping_path: str, db_user: str, db_password: str):
        self.mapping_path = mapping_path
        self.db_user = db_user
        self.db_password = db_password
        self.mapping: Dict[str, dict] = {}
        self.pools: Dict[str, asyncpg.Pool] = {}
        self._load_mapping()

    def _load_mapping(self):
        with open(self.mapping_path, "r", encoding="utf-8") as f:
            self.mapping = json.load(f)

    def get_shard_name(self, entity_id: uuid.UUID) -> str:
        last_hex = str(entity_id).replace("-", "")[-1].lower()
        return f"db_{last_hex}"

    async def init_pools(self):
        """Ініціалізує пули з'єднань для всіх 16 шардів."""
        for shard_name, cfg in self.mapping.items():
            dsn = (
                f"postgresql://{self.db_user}:{self.db_password}"
                f"@{cfg['host']}:{cfg['port']}/{cfg['database']}"
            )
            self.pools[shard_name] = await asyncpg.create_pool(
                dsn=dsn, min_size=1, max_size=5
            )

    async def close_pools(self):
        """Закриває всі активні пули."""
        for pool in self.pools.values():
            await pool.close()
        self.pools.clear()

    def get_pool(self, entity_id: uuid.UUID) -> asyncpg.Pool:
        """Синхронно повертає пул для потрібного шарду за UUID."""
        shard_name = self.get_shard_name(entity_id)
        return self.pools[shard_name]

    def all_pools(self) -> Dict[str, asyncpg.Pool]:
        """Повертає словник усіх активних пулів для scatter-gather запитів."""
        return self.pools

    async def reload_mapping(self):
        """Перечитує mapping.json та перестворює пули лише для змінених вузлів."""
        print("[ShardManager] Виявлено зміну конфігурації шардів! Перечитування mapping.json...")
        old_mapping = self.mapping.copy()
        self._load_mapping()

        for shard_name, new_cfg in self.mapping.items():
            old_cfg = old_mapping.get(shard_name)
            if old_cfg != new_cfg:
                print(
                    f"[ShardManager] Перемикання {shard_name}: "
                    f"{old_cfg['host'] if old_cfg else '?'} -> {new_cfg['host']}"
                )
                old_pool = self.pools.pop(shard_name, None)
                if old_pool:
                    await old_pool.close()

                dsn = (
                    f"postgresql://{self.db_user}:{self.db_password}"
                    f"@{new_cfg['host']}:{new_cfg['port']}/{new_cfg['database']}"
                )
                self.pools[shard_name] = await asyncpg.create_pool(
                    dsn=dsn, min_size=1, max_size=5
                )