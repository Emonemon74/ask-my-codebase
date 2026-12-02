-- Local development only (docker-compose.yml): a throwaway database for the Postgres test run.
--   AMC_TEST_DATABASE_URL=postgresql+psycopg://amc:amc@127.0.0.1:5434/amc_test uv run pytest
CREATE DATABASE amc_test OWNER amc;
