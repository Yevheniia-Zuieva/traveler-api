ALTER TABLE travel_plans ADD COLUMN temp_col TEXT;

DO $$
BEGIN
    IF current_database() = 'db_f' THEN
        RAISE EXCEPTION 'Simulated failure on shard db_f to test 2PC rollback!';
    END IF;
END $$;