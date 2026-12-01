import argparse
import asyncio
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Dict, Tuple
import asyncpg
from dotenv import load_dotenv

load_dotenv()

LOCAL_HOST_OVERRIDES = {
    "postgres_00": ("127.0.0.1", 5430),
    "postgres_01": ("127.0.0.1", 5431),
    "postgres_02": ("127.0.0.1", 5432),
    "postgres_03": ("127.0.0.1", 15433),
}


def load_mapping(mapping_path: str) -> Dict[str, dict]:
    with open(mapping_path, "r", encoding="utf-8") as f:
        return json.load(f)


def build_dsn(cfg: dict, user: str, password: str, use_localhost: bool) -> str:
    host = cfg["host"]
    port = cfg["port"]
    if use_localhost and host in LOCAL_HOST_OVERRIDES:
        host, port = LOCAL_HOST_OVERRIDES[host]
    return f"postgresql://{user}:{password}@{host}:{port}/{cfg['database']}"


async def prepare_on_shard(
    shard_name: str, dsn: str, sql_script: str, tx_id: str, semaphore: asyncio.Semaphore
) -> Tuple[str, asyncpg.Connection, str]:
    conn = None
    async with semaphore:
        try:
            conn = await asyncpg.connect(dsn=dsn, timeout=10.0)
            await conn.execute("BEGIN;")
            await conn.execute(sql_script)
            await conn.execute(f"PREPARE TRANSACTION '{tx_id}';")
            print(f"  [PREPARE OK]   {shard_name} (tx: {tx_id})")
            return shard_name, conn, tx_id
        except Exception as e:
            print(f"  [PREPARE FAIL] {shard_name}: {type(e).__name__}: {e}", file=sys.stderr)
            if conn:
                try:
                    await conn.execute("ROLLBACK;")
                except Exception:
                    pass
                await conn.close()
            raise


async def commit_prepared_on_shard(shard_name: str, conn: asyncpg.Connection, tx_id: str):
    """Фаза 2 (Commit): фіксує підготовлену транзакцію."""
    try:
        await conn.execute(f"COMMIT PREPARED '{tx_id}';")
        print(f"  [COMMIT OK]    {shard_name}")
    finally:
        await conn.close()


async def rollback_prepared_on_shard(shard_name: str, dsn: str, tx_id: str):
    """Відкат підготовленої транзакції, якщо на іншому шарді сталася помилка."""
    conn = None
    try:
        conn = await asyncpg.connect(dsn=dsn)
        await conn.execute(f"ROLLBACK PREPARED '{tx_id}';")
        print(f"  [ROLLBACK OK]  {shard_name}")
    except Exception:
        # Транзакція на цьому шарді не дійшла до стану PREPARE — ігноруємо
        pass
    finally:
        if conn:
            await conn.close()


async def run_distributed_migration(
    sql_file: Path, mapping_path: str, user: str, password: str, use_localhost: bool
) -> int:
    if not sql_file.exists() or not sql_file.is_file():
        print(f"Помилка: файл '{sql_file}' не знайдено.", file=sys.stderr)
        return 1

    sql_script = sql_file.read_text(encoding="utf-8").strip()
    if not sql_script:
        print("Помилка: SQL-файл порожній.", file=sys.stderr)
        return 1

    mapping = load_mapping(mapping_path)
    dsns = {
        shard: build_dsn(cfg, user, password, use_localhost)
        for shard, cfg in mapping.items()
    }

    base_tx_id = f"migrate_{uuid.uuid4().hex[:16]}"
    shard_tx_ids = {shard: f"{base_tx_id}_{shard}" for shard in dsns}

    print(f"Запуск розподіленої транзакції (2PC) Batch ID: {base_tx_id}")
    print(f"Файл міграції: {sql_file} | Кількість шардів: {len(dsns)}\n")
    print("--- Фаза 1: Виконання скрипту та підготовка (PREPARE TRANSACTION) ---")
    
    semaphore = asyncio.Semaphore(4)
    tasks = [
        prepare_on_shard(shard, dsn, sql_script, shard_tx_ids[shard], semaphore)
        for shard, dsn in dsns.items()
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    failed = [res for res in results if isinstance(res, Exception)]
    successful_conns = [res for res in results if not isinstance(res, Exception)]

    if failed:
        print(
            f"\n[!] Помилка на {len(failed)} із {len(dsns)} шардів. "
            "Виконується глобальний відкат (ROLLBACK PREPARED) на всіх базах...",
            file=sys.stderr,
        )
        for _, conn, _ in successful_conns:
            await conn.close()

        await asyncio.gather(
            *(
                rollback_prepared_on_shard(shard, dsn, shard_tx_ids[shard])
                for shard, dsn in dsns.items()
            )
        )
        print("\nМіграцію скасовано. Жодна з 16 БД не була змінена.")
        return 1

    print("\n--- Фаза 2: Підтвердження на всіх 16 шардах (COMMIT PREPARED) ---")
    await asyncio.gather(
        *(
            commit_prepared_on_shard(shard, conn, tx_id)
            for shard, conn, tx_id in successful_conns
        )
    )
    print("\nУспіх: скрипт атомарно застосовано до всіх 16 баз даних!")
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="CLI-інструмент для атомарного застосування DDL/DML скриптів на 16 шардах PostgreSQL (2PC)."
    )
    parser.add_argument(
        "file",
        type=Path,
        help="Шлях до .sql файлу з DDL або DML запитами",
    )
    parser.add_argument(
        "--mapping",
        default=os.getenv("MAPPING_PATH", "mapping.json"),
        help="Шлях до mapping.json (за замовчуванням: mapping.json)",
    )
    parser.add_argument(
        "--docker-network",
        action="store_true",
        help="Використовувати внутрішні Docker-хости (postgres_00..03) замість localhost портів 5430, 5431, 5432, 15433",
    )
    args = parser.parse_args()

    db_user = os.getenv("DB_USER", "postgres")
    db_password = os.getenv("DB_PASSWORD", "postgres")

    exit_code = asyncio.run(
        run_distributed_migration(
            sql_file=args.file,
            mapping_path=args.mapping,
            user=db_user,
            password=db_password,
            use_localhost=not args.docker_network,
        )
    )
    sys.exit(exit_code)


if __name__ == "__main__":
    main()