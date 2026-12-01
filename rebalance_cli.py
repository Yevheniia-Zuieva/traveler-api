import argparse
import asyncio
import json
import os
from pathlib import Path
from typing import Dict
import asyncpg
from dotenv import load_dotenv

load_dotenv()

LOCAL_HOST_OVERRIDES = {
    "postgres_00": ("127.0.0.1", 5430),
    "postgres_01": ("127.0.0.1", 5431),
    "postgres_02": ("127.0.0.1", 5432),
    "postgres_03": ("127.0.0.1", 15433),
}

INTERNAL_HOSTS = {
    "postgres_00": ("postgres_00", 5432),
    "postgres_01": ("postgres_01", 5432),
    "postgres_02": ("postgres_02", 5432),
    "postgres_03": ("postgres_03", 5432),
}


def load_mapping(path: str) -> Dict[str, dict]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_mapping(path: str, data: Dict[str, dict]):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def get_dsn(service_name: str, db_name: str, user: str, password: str, local: bool = True) -> str:
    host, port = LOCAL_HOST_OVERRIDES[service_name] if local else INTERNAL_HOSTS[service_name]
    return f"postgresql://{user}:{password}@{host}:{port}/{db_name}"


async def ensure_target_database_and_schema(
    target_service: str,
    db_name: str,
    user: str,
    password: str,
    schema_path: Path = Path("docs/schema.sql"),
):
    """Перестворює чисту цільову БД на новому вузлі та накатує актуальну схему з docs/schema.sql."""
    admin_dsn = get_dsn(target_service, "postgres", user, password, local=True)
    admin_conn = await asyncpg.connect(dsn=admin_dsn)
    try:
        # Завершуємо активні сесії до старої копії бази на цільовому сервері (якщо залишилися після збою)
        await admin_conn.execute(
            """
            SELECT pg_terminate_backend(pid)
            FROM pg_stat_activity
            WHERE datname = $1 AND pid <> pg_backend_pid();
            """,
            db_name,
        )
        await admin_conn.execute(f'DROP DATABASE IF EXISTS "{db_name}";')
        await admin_conn.execute(f'CREATE DATABASE "{db_name}";')
        print(f"  [+] Створено чисту базу даних {db_name} на {target_service}")
    finally:
        await admin_conn.close()

    if not schema_path.exists():
        raise FileNotFoundError(f"Файл схеми '{schema_path}' не знайдено.")

    schema_sql = schema_path.read_text(encoding="utf-8")
    tgt_dsn = get_dsn(target_service, db_name, user, password, local=True)
    tgt_conn = await asyncpg.connect(dsn=tgt_dsn)
    try:
        await tgt_conn.execute(schema_sql)
        print(f"  [+] Схему таблиць із {schema_path} на {target_service}/{db_name} підготовлено.")
    finally:
        await tgt_conn.close()


async def wait_for_sync(tgt_conn: asyncpg.Connection, sub_name: str, timeout_sec: int = 15):
    """Крок 2: Очікування завершення початкової синхронізації (srsubstate = 'r')."""
    print("  [...] Очікування завершення синхронізації реплікації...")
    for _ in range(timeout_sec * 2):
        rows = await tgt_conn.fetch(
            """
            SELECT srrelid::regclass AS table_name, srsubstate::text AS state
            FROM pg_subscription_rel sr
            JOIN pg_subscription s ON s.oid = sr.srsubid
            WHERE s.subname = $1;
            """,
            sub_name,
        )
        if rows and all(r["state"] == "r" for r in rows):
            print(f"  [OK] Усі таблиці ({len(rows)}) синхронізовані (state = 'r').")
            return
        await asyncio.sleep(0.5)
    raise TimeoutError("Синхронізація реплікації не завершилася вчасно. Перевірте логи цільового контейнера.")

async def sync_sequences(src_conn: asyncpg.Connection, tgt_conn: asyncpg.Connection):
    """Синхронізація sequences, оскільки PostgreSQL logical replication не реплікує їх автоматично."""
    seqs = await src_conn.fetch("SELECT sequencename FROM pg_sequences WHERE schemaname = 'public';")
    for row in seqs:
        seq = row["sequencename"]
        val = await src_conn.fetchval(f'SELECT last_value FROM "{seq}";')
        await tgt_conn.execute(f"SELECT setval('{seq}', {val}, true);")


async def migrate_shard(
    db_name: str,
    target_service: str,
    mapping_path: str,
    user: str,
    password: str,
    app_role: str,
):
    mapping = load_mapping(mapping_path)
    if db_name not in mapping:
        raise ValueError(f"Базу даних '{db_name}' не знайдено у {mapping_path}.")
    if target_service not in INTERNAL_HOSTS:
        raise ValueError(f"Невідомий цільовий сервіс '{target_service}'. Доступні: {list(INTERNAL_HOSTS.keys())}")

    source_service = mapping[db_name]["host"]
    if source_service == target_service:
        print(f"База {db_name} вже знаходиться на {target_service}. Перенесення не потрібне.")
        return

    print(f"=== Початок ребалансування {db_name}: {source_service} -> {target_service} ===\n")

    src_dsn = get_dsn(source_service, db_name, user, password, local=True)
    src_conn = await asyncpg.connect(dsn=src_dsn)

    try:
        await ensure_target_database_and_schema(target_service, db_name, user, password)

        tgt_dsn = get_dsn(target_service, db_name, user, password, local=True)
        tgt_conn = await asyncpg.connect(dsn=tgt_dsn)

        try:
            pub_name = f"pub_rebalance_{db_name}"
            sub_name = f"sub_rebalance_{db_name}"

            # --- КРОК 1: Створюємо логічну реплікацію на цільовому сервісі ---
            print("[Крок 1] Налаштування публікації та підписки (Logical Replication)...")
            await src_conn.execute(f"DROP PUBLICATION IF EXISTS {pub_name};")
            await src_conn.execute(f"CREATE PUBLICATION {pub_name} FOR ALL TABLES;")

            internal_src_dsn = get_dsn(source_service, db_name, user, password, local=False)
            await tgt_conn.execute(f"DROP SUBSCRIPTION IF EXISTS {sub_name};")
            await tgt_conn.execute(
                f"CREATE SUBSCRIPTION {sub_name} CONNECTION '{internal_src_dsn}' PUBLICATION {pub_name};"
            )
            print(f"  [OK] Створено PUBLICATION '{pub_name}' на {source_service} та SUBSCRIPTION '{sub_name}' на {target_service}.")

            # --- КРОК 2: Чекаємо поки завершиться синхронізація ---
            print("\n[Крок 2] Перевірка стану синхронізації даних...")
            await wait_for_sync(tgt_conn, sub_name)

            # --- КРОК 3: Вішаємо ексклюзивні блокування на таблиці ---
            print("\n[Крок 3] Встановлення EXCLUSIVE MODE блокувань на таблиці джерела...")
            await src_conn.execute("BEGIN;")
            await src_conn.execute("LOCK TABLE travel_plans, locations IN EXCLUSIVE MODE;")
            print("  [OK] Таблиці travel_plans та locations заблоковано (EXCLUSIVE MODE).")

            await asyncio.sleep(1.0)
            await sync_sequences(src_conn, tgt_conn)

            # --- КРОК 4: Перемикаємо репліку з replica на master ---
            print("\n[Крок 4] Промоутинг цільової БД (вимкнення та видалення SUBSCRIPTION)...")
            await tgt_conn.execute(f"ALTER SUBSCRIPTION {sub_name} DISABLE;")
            await tgt_conn.execute(f"ALTER SUBSCRIPTION {sub_name} SET (slot_name = NONE);")
            await tgt_conn.execute(f"DROP SUBSCRIPTION {sub_name};")
            print(f"  [OK] База {db_name} на {target_service} переведена в режим повноцінного MASTER.")

            # --- КРОК 5: Оновлюємо mapping-файл ---
            print("\n[Крок 5] Оновлення конфігурації маршрутизації у mapping.json...")
            mapping[db_name]["host"] = target_service
            mapping[db_name]["port"] = 5432
            save_mapping(mapping_path, mapping)
            print(f"  [OK] {db_name} переприв'язано до {target_service} у {mapping_path}.")

            # --- КРОК 6: Відкликаємо права на читання/запис у старої БД ---
            print(f"\n[Крок 6] Відкликання прав у старої БД ({source_service}/{db_name}) для сигналу додатку...")
            role_exists = await src_conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", app_role)
            if role_exists:
                await src_conn.execute(f"REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM {app_role};")

            await src_conn.execute("COMMIT;")
            await src_conn.execute(f"DROP PUBLICATION IF EXISTS {pub_name};")

            admin_src_conn = await asyncpg.connect(
                dsn=get_dsn(source_service, "postgres", user, password, local=True)
            )
            try:
                await admin_src_conn.execute(f'ALTER DATABASE "{db_name}" WITH ALLOW_CONNECTIONS false;')
                await admin_src_conn.execute(
                    """
                    SELECT pg_terminate_backend(pid)
                    FROM pg_stat_activity
                    WHERE datname = $1 AND pid <> pg_backend_pid();
                    """,
                    db_name,
                )
            finally:
                await admin_src_conn.close()

            print(f"  [OK] Доступ до старої БД {db_name} на {source_service} закрито (сигнал для перечитування mapping.json надіслано).")
            print("\n[Крок 7] При наступному зверненні FastAPI зловить помилку доступу, перечитає mapping.json і перемкнеться на новий вузол.")
            print(f"\n=== Ребалансування {db_name} успішно завершено! ===")

        finally:
            await tgt_conn.close()
    finally:
        await src_conn.close()


def main():
    parser = argparse.ArgumentParser(
        description="CLI-інструмент автоматичного ребалансування шардів PostgreSQL між сервісами."
    )
    parser.add_argument("db_name", help="Назва бази даних для перенесення (наприклад, db_0)")
    parser.add_argument("target_service", help="Цільовий сервіс PostgreSQL (postgres_00..postgres_03)")
    parser.add_argument("--mapping", default="mapping.json", help="Шлях до mapping.json")
    parser.add_argument("--app-role", default="travel_app", help="Роль користувача додатка для REVOKE")
    args = parser.parse_args()

    user = os.getenv("DB_USER", "postgres")
    password = os.getenv("DB_PASSWORD", "postgres")

    asyncio.run(
        migrate_shard(
            db_name=args.db_name,
            target_service=args.target_service,
            mapping_path=args.mapping,
            user=user,
            password=password,
            app_role=args.app_role,
        )
    )


if __name__ == "__main__":
    main()