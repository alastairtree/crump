"""Tests for CLI commands."""

from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from crump import __version__
from crump.cli import main
from tests.db_test_utils import execute_query


class TestCLIBasics:
    """Test suite for basic CLI functionality."""

    def test_main_group_help(self, cli_runner: CliRunner) -> None:
        """Test main command group shows help."""
        result = cli_runner.invoke(main, ["--help"])
        assert result.exit_code == 0
        assert "Sync CSV and CDF" in result.output

    def test_version_option(self, cli_runner: CliRunner) -> None:
        """Test --version flag displays version."""
        result = cli_runner.invoke(main, ["--version"])
        assert result.exit_code == 0
        assert __version__ in result.output


class TestSyncCommand:
    """Test suite for sync command."""

    @pytest.mark.parametrize(
        ("mode", "nullable", "expected"),
        [
            ("strict", "true", [("1", None), ("2", None), ("3", 1.5)]),
            ("strict", "false", [("3", 1.5)]),
            ("permissive", "false", [("1", 0.0), ("2", 0.0), ("3", 1.5)]),
        ],
    )
    def test_sync_blank_numeric_fields(
        self,
        cli_runner: CliRunner,
        tmp_path: Path,
        db_url: str,
        mode: str,
        nullable: str,
        expected: list[tuple[str, float | None]],
    ) -> None:
        config = tmp_path / "crump.yml"
        config.write_text(f"""
jobs:
  measurements:
    target_table: measurements
    id_mapping:
      id: id
    failure_mode: {mode}
    columns:
      value: {{db_column: value, type: double, nullable: {nullable}}}
""")
        csv_file = tmp_path / "data.csv"
        csv_file.write_text("id,value\n1,\n2,   \n3,1.5\n")
        args = ["sync", str(csv_file), "--config", str(config), "--db-url", db_url, "--history"]
        preview = cli_runner.invoke(main, [*args, "--dry-run"])
        assert preview.exit_code == 0, preview.output
        result = cli_runner.invoke(main, args)
        assert result.exit_code == 0, result.output
        assert execute_query(db_url, "SELECT id, value FROM measurements ORDER BY id") == expected
        assert execute_query(db_url, "SELECT success FROM _crump_history") == [(True,)]

    @pytest.mark.parametrize("zero_row_deletes", [False, True])
    def test_sync_zero_row_file_cleanup(
        self, cli_runner: CliRunner, tmp_path: Path, db_url: str, zero_row_deletes: bool
    ) -> None:
        """A header-only file deletes its date's rows only when the option is enabled."""
        config = tmp_path / "crump.yml"
        config.write_text(f"""
jobs:
  sales:
    target_table: sales
    id_mapping:
      sale_id: {{db_column: id, type: integer}}
      day: {{source: filename}}
    filename_to_column:
      template: "sales_[day].csv"
      zero_row_files_used_to_delete_old_rows: {str(zero_row_deletes).lower()}
      columns:
        day: {{type: date, use_to_delete_old_rows: true}}
""")
        for day in ("2024-01-15", "2024-01-16"):
            (tmp_path / f"sales_{day}.csv").write_text("sale_id,value\n1,a\n2,b\n")
        empty = tmp_path / "sales_2024-01-15.csv"

        def sync(path: Path, *extra: str):
            args = ["sync", str(path), "--config", str(config), "--db-url", db_url, *extra]
            result = cli_runner.invoke(main, args, terminal_width=240)
            assert result.exit_code == 0, result.output
            return result

        sync(empty)
        sync(tmp_path / "sales_2024-01-16.csv")
        empty.write_text("sale_id,value\n")
        preview = sync(empty, "--dry-run")
        assert ("2 stale row(s) would be deleted" in preview.output) is zero_row_deletes
        sync(empty)
        rows = execute_query(db_url, "SELECT CAST(day AS TEXT), id FROM sales ORDER BY day, id")
        expected = [("2024-01-16", 1), ("2024-01-16", 2)]
        if not zero_row_deletes:
            expected = [("2024-01-15", 1), ("2024-01-15", 2), *expected]
        assert [tuple(row) for row in rows] == expected

    @pytest.mark.parametrize("file_type", ["csv", "cdf"])
    def test_sync_and_dry_run_with_filename_key(
        self, cli_runner: CliRunner, tmp_path: Path, sqlite_db: str, file_type: str
    ) -> None:
        if file_type == "cdf":
            path = Path("tests/data/imap_mag_l1c_norm-magi_20251010_v001.cdf")
            pattern = r"^imap_mag_l1c_norm-magi_(?P<day>\d+)_v\d+\.cdf$"
            row_id = "epoch"
            day = "20251010"
        else:
            path = tmp_path / "sales_20240115.csv"
            path.write_text("sale_id,value\n1,one\n2,two\n")
            pattern = r"^sales_(?P<day>\d+)\.csv$"
            row_id = "sale_id"
            day = "20240115"
        config = tmp_path / "crump.yml"
        config.write_text(f"""
jobs:
  sales:
    target_table: sales
    id_mapping:
      {row_id}: id
      day: {{source: filename}}
    filename_to_column:
      regex: '{pattern}'
""")
        args = [
            "sync",
            str(path),
            "--config",
            str(config),
            "--db-url",
            sqlite_db,
            "--max-records",
            "2",
        ]
        preview = cli_runner.invoke(main, [*args, "--dry-run"])
        assert preview.exit_code == 0, preview.output
        assert "would be CREATED" in preview.output
        result = cli_runner.invoke(main, args)
        assert result.exit_code == 0, result.output
        # The untyped filename key is detected as a date and stored canonically.
        canonical = f"{day[:4]}-{day[4:6]}-{day[6:]}"
        assert execute_query(sqlite_db, "SELECT day FROM sales") == [(canonical,), (canonical,)]

    @pytest.mark.parametrize(
        ("connection_string", "expected"),
        [
            ("postgresql://localhost/mydb", "postgresql://localhost/mydb"),
            ("postgresql+psycopg://localhost/mydb", "postgresql://localhost/mydb"),
            ("postgres://localhost/mydb", "postgres://localhost/mydb"),
            ("host=localhost dbname=mydb", "host=localhost dbname=mydb"),
            ("service=crump", "service=crump"),
        ],
    )
    @pytest.mark.parametrize("url_source", ["option", "environment"])
    def test_sync_connection_strings_reach_driver(
        self,
        cli_runner: CliRunner,
        tmp_path: Path,
        connection_string: str,
        expected: str,
        url_source: str,
    ) -> None:
        """Exercise CLI dry-run through the real backend, mocking only the connection."""
        from tests.test_helpers import create_config_file, create_csv_file

        csv_file = create_csv_file(
            tmp_path / "data.csv", ["id", "name"], [{"id": "1", "name": "Alice"}]
        )
        config_file = create_config_file(
            tmp_path / "config.yml", "test_job", "connection_test", {"id": "id"}
        )
        args = ["sync", str(csv_file), "--config", str(config_file), "--dry-run"]
        env: dict[str, str | None] = {"DATABASE_URL": None}
        if url_source == "option":
            args.extend(["--db-url", connection_string])
        else:
            env["DATABASE_URL"] = connection_string

        with patch("crump.database.psycopg.connect") as connect:
            connect.return_value.cursor.return_value.__enter__.return_value.fetchall.return_value = []
            result = cli_runner.invoke(main, args, env=env)

        assert result.exit_code == 0, result.output
        assert "Dry-run Summary" in result.output
        assert "would be inserted/updated" in result.output
        connect.assert_called_once_with(expected)
        assert conninfo_to_dict(expected)

    @pytest.mark.parametrize(
        "connection_format", ["postgresql", "postgresql+psycopg", "postgres", "conninfo", "service"]
    )
    @pytest.mark.parametrize("url_source", ["option", "environment"])
    def test_sync_postgres_connection_formats(
        self,
        cli_runner: CliRunner,
        tmp_path: Path,
        postgres_db: str,
        connection_format: str,
        url_source: str,
    ) -> None:
        """Sync and dry-run accept common PostgreSQL connection formats from either source."""
        from tests.db_test_utils import execute_query
        from tests.test_helpers import create_config_file, create_csv_file

        csv_file = create_csv_file(
            tmp_path / "data.csv", ["id", "name"], [{"id": "1", "name": "Alice"}]
        )
        config_file = create_config_file(
            tmp_path / "config.yml", "test_job", "connection_test", {"id": "id"}
        )
        env: dict[str, str | None] = {"DATABASE_URL": None}
        if connection_format == "conninfo":
            connection_string = make_conninfo(**conninfo_to_dict(postgres_db))
        elif connection_format == "service":
            service_file = tmp_path / "pg_service.conf"
            service_file.write_text(
                "[crump_test]\n"
                + "\n".join(
                    f"{key}={value}" for key, value in conninfo_to_dict(postgres_db).items()
                )
                + "\n"
            )
            env["PGSERVICEFILE"] = str(service_file)
            connection_string = "service=crump_test"
        else:
            connection_string = f"{connection_format}://{postgres_db.split('://', 1)[1]}"

        args = ["sync", str(csv_file), "--config", str(config_file)]
        if url_source == "option":
            args.extend(["--db-url", connection_string])
        else:
            env["DATABASE_URL"] = connection_string

        result = cli_runner.invoke(main, [*args, "--dry-run"], env=env)
        assert result.exit_code == 0, result.output
        assert "Dry-run Summary" in result.output
        assert execute_query(postgres_db, "SELECT to_regclass('connection_test')") == [(None,)]

        result = cli_runner.invoke(main, args, env=env)
        assert result.exit_code == 0, result.output
        assert "Successfully synced" in result.output
        assert execute_query(postgres_db, "SELECT id, name FROM connection_test") == [
            ("1", "Alice")
        ]

    def test_sync_help(self, cli_runner: CliRunner) -> None:
        """Test sync command help."""
        result = cli_runner.invoke(main, ["sync", "--help"])
        assert result.exit_code == 0
        assert "Sync a CSV" in result.output
        assert "FILE_PATH" in result.output
        assert "--config" in result.output
        assert "--job" in result.output

    def test_sync_missing_arguments(self, cli_runner: CliRunner) -> None:
        """Test sync without required arguments fails."""
        result = cli_runner.invoke(main, ["sync"])
        assert result.exit_code != 0
        assert "Missing argument" in result.output

    def test_sync_nonexistent_file(self, cli_runner: CliRunner, tmp_path: Path) -> None:
        """Test sync with nonexistent CSV file fails."""
        from tests.test_helpers import create_config_file

        config_file = tmp_path / "crump_config.yml"
        create_config_file(config_file, "test", "test", {"id": "id"})

        nonexistent = tmp_path / "doesnotexist.csv"

        result = cli_runner.invoke(
            main,
            [
                "sync",
                str(nonexistent),
                "--config",
                str(config_file),
                "--job",
                "test",
                "--db-url",
                "postgresql://localhost/test",
            ],
        )
        assert result.exit_code != 0

    def test_sync_nonexistent_config(self, cli_runner: CliRunner, tmp_path: Path) -> None:
        """Test sync with nonexistent config file fails."""
        csv_file = tmp_path / "test.csv"
        csv_file.touch()

        nonexistent_config = tmp_path / "nonexistent.yml"

        result = cli_runner.invoke(
            main,
            [
                "sync",
                str(csv_file),
                "--config",
                str(nonexistent_config),
                "--job",
                "test",
                "--db-url",
                "postgresql://localhost/test",
            ],
        )
        assert result.exit_code != 0

    def test_sync_invalid_job_name(self, cli_runner: CliRunner, tmp_path: Path) -> None:
        """Test sync with invalid job name fails gracefully."""
        from tests.test_helpers import create_config_file, create_csv_file

        csv_file = tmp_path / "test.csv"
        create_csv_file(csv_file, ["id", "value"], [{"id": "1", "value": "test"}])

        config_file = tmp_path / "crump_config.yml"
        create_config_file(config_file, "real_job", "test", {"id": "id"})

        result = cli_runner.invoke(
            main,
            [
                "sync",
                str(csv_file),
                "--config",
                str(config_file),
                "--job",
                "nonexistent_job",
                "--db-url",
                "postgresql://localhost/test",
            ],
        )
        assert result.exit_code != 0
        assert "Job 'nonexistent_job' not found" in result.output
        assert "Available jobs: real_job" in result.output

    def test_sync_missing_database_url(self, cli_runner: CliRunner, tmp_path: Path) -> None:
        """Test sync without database URL fails."""
        from tests.test_helpers import create_config_file

        csv_file = tmp_path / "test.csv"
        csv_file.touch()

        config_file = tmp_path / "crump_config.yml"
        create_config_file(config_file, "test", "test", {"id": "id"})

        result = cli_runner.invoke(
            main, ["sync", str(csv_file), "--config", str(config_file), "--job", "test"]
        )
        assert result.exit_code != 0
        assert "Missing option" in result.output or "required" in result.output.lower()


class TestSuggestIndexes:
    """Test suite for index suggestion functionality."""

    def test_suggest_indexes_for_date_columns(self) -> None:
        """Test that date columns get descending indexes."""
        from crump.cli_prepare import suggest_indexes

        columns = {
            "id": ("integer", False),
            "created_date": ("date", False),
            "updated_at": ("datetime", True),
            "name": ("text", True),
        }

        indexes = suggest_indexes(columns, "id")

        # Should have 2 indexes (for date and datetime columns)
        assert len(indexes) == 2

        # Find the indexes by name
        created_idx = next(idx for idx in indexes if idx.name == "idx_created_date")
        updated_idx = next(idx for idx in indexes if idx.name == "idx_updated_at")

        # Both should be descending
        assert created_idx.columns[0].column == "created_date"
        assert created_idx.columns[0].order == "DESC"
        assert updated_idx.columns[0].column == "updated_at"
        assert updated_idx.columns[0].order == "DESC"

    def test_suggest_indexes_for_id_key_columns(self) -> None:
        """Test that columns ending in _id or _key get ascending indexes."""
        from crump.cli_prepare import suggest_indexes

        columns = {
            "id": ("integer", False),
            "user_id": ("integer", False),
            "account_key": ("text", True),
            "name": ("text", False),
        }

        indexes = suggest_indexes(columns, "id")

        # Should have 2 indexes (for user_id and account_key)
        assert len(indexes) == 2

        # Find the indexes by name
        user_idx = next(idx for idx in indexes if idx.name == "idx_user_id")
        account_idx = next(idx for idx in indexes if idx.name == "idx_account_key")

        # Both should be ascending
        assert user_idx.columns[0].column == "user_id"
        assert user_idx.columns[0].order == "ASC"
        assert account_idx.columns[0].column == "account_key"
        assert account_idx.columns[0].order == "ASC"

    def test_suggest_indexes_excludes_id_column(self) -> None:
        """Test that the ID column doesn't get an index."""
        from crump.cli_prepare import suggest_indexes

        columns = {
            "user_id": ("integer", False),
            "created_at": ("datetime", False),
        }

        indexes = suggest_indexes(columns, "user_id")

        # Should only have index for created_at, not user_id
        assert len(indexes) == 1
        assert indexes[0].name == "idx_created_at"

    def test_suggest_indexes_mixed_columns(self) -> None:
        """Test index suggestion with mixed column types."""
        from crump.cli_prepare import suggest_indexes

        columns = {
            "order_id": ("integer", False),
            "customer_id": ("integer", False),
            "product_key": ("text", True),
            "order_date": ("date", False),
            "delivery_date": ("datetime", True),
            "total_amount": ("float", False),
            "notes": ("text", True),
        }

        indexes = suggest_indexes(columns, "order_id")

        # Should have 4 indexes: customer_id, product_key, order_date, delivery_date
        assert len(indexes) == 4

        index_names = {idx.name for idx in indexes}
        assert "idx_customer_id" in index_names
        assert "idx_product_key" in index_names
        assert "idx_order_date" in index_names
        assert "idx_delivery_date" in index_names

        # Check orders
        for idx in indexes:
            if idx.name in ["idx_order_date", "idx_delivery_date"]:
                assert idx.columns[0].order == "DESC"
            else:
                assert idx.columns[0].order == "ASC"

    def test_suggest_indexes_no_indexable_columns(self) -> None:
        """Test with no columns that should be indexed."""
        from crump.cli_prepare import suggest_indexes

        columns = {
            "id": ("integer", False),
            "name": ("text", True),
            "description": ("text", True),
        }

        indexes = suggest_indexes(columns, "id")

        assert len(indexes) == 0


class TestDryRunCommand:
    """Test suite for dry-run functionality."""

    def test_sync_help_includes_dry_run(self, cli_runner: CliRunner) -> None:
        """Test that sync command help includes --dry-run option."""
        result = cli_runner.invoke(main, ["sync", "--help"])
        assert result.exit_code == 0
        assert "--dry-run" in result.output
        assert "Simulate the sync without making" in result.output

    def test_sync_dry_run_flag_with_sqlite(self, cli_runner: CliRunner, tmp_path: Path) -> None:
        """Test sync with --dry-run flag using SQLite."""
        from tests.test_helpers import create_config_file, create_csv_file

        # Create a simple CSV file
        csv_file = tmp_path / "test.csv"
        create_csv_file(
            csv_file,
            ["id", "name", "value"],
            [
                {"id": "1", "name": "Alice", "value": "100"},
                {"id": "2", "name": "Bob", "value": "200"},
            ],
        )

        # Create a config file
        config_file = tmp_path / "crump_config.yml"
        create_config_file(config_file, "test_job", "test_table", {"id": "id"})

        # Create an SQLite database URL
        db_file = tmp_path / "test.db"
        db_url = f"sqlite:///{db_file}"

        # Run sync with dry-run flag
        result = cli_runner.invoke(
            main,
            [
                "sync",
                str(csv_file),
                "--config",
                str(config_file),
                "--job",
                "test_job",
                "--db-url",
                db_url,
                "--dry-run",
            ],
        )

        # Check that dry-run executed successfully
        assert result.exit_code == 0
        assert "DRY RUN" in result.output
        assert "Dry-run Summary" in result.output
        assert "would be inserted/updated" in result.output
        assert "no changes made to database" in result.output

        # Verify no tables were created (connection may exist for SQLite)
        if db_file.exists():
            from tests.db_test_utils import execute_query

            tables = execute_query(db_url, "SELECT name FROM sqlite_master WHERE type='table'")
            assert len(tables) == 0, "No tables should have been created during dry-run"

    def test_sync_without_dry_run_creates_data(self, cli_runner: CliRunner, tmp_path: Path) -> None:
        """Test that regular sync (without --dry-run) creates data."""
        from tests.test_helpers import create_config_file, create_csv_file

        # Create a simple CSV file
        csv_file = tmp_path / "test.csv"
        create_csv_file(csv_file, ["id", "name"], [{"id": "1", "name": "Alice"}])

        # Create a config file
        config_file = tmp_path / "crump_config.yml"
        create_config_file(config_file, "test_job", "test_table", {"id": "id"})

        # Create an SQLite database URL
        db_file = tmp_path / "test.db"
        db_url = f"sqlite:///{db_file}"

        # Run sync WITHOUT dry-run flag
        result = cli_runner.invoke(
            main,
            [
                "sync",
                str(csv_file),
                "--config",
                str(config_file),
                "--job",
                "test_job",
                "--db-url",
                db_url,
            ],
        )

        # Check that sync executed successfully
        assert result.exit_code == 0
        assert "Successfully synced" in result.output

        # Verify database was created and contains data
        assert db_file.exists()

        from tests.db_test_utils import execute_query

        count = execute_query(db_url, "SELECT COUNT(*) FROM test_table")
        assert count[0][0] == 1


class TestHistoryCommand:
    """Test suite for sync history tracking functionality."""

    def test_sync_with_history_flag_records_entry(
        self, cli_runner: CliRunner, tmp_path: Path, db_url: str
    ) -> None:
        """Test that sync with --history flag records history entry."""
        from tests.db_test_utils import execute_query
        from tests.test_helpers import create_config_file, create_csv_file

        # Create CSV and config files
        csv_file = tmp_path / "data.csv"
        create_csv_file(
            csv_file,
            ["id", "name", "value"],
            [
                {"id": "1", "name": "Alice", "value": "100"},
                {"id": "2", "name": "Bob", "value": "200"},
            ],
        )

        config_file = tmp_path / "config.yml"
        create_config_file(config_file, "test_job", "test_table", {"id": "id"})

        # Run sync with --history flag
        result = cli_runner.invoke(
            main,
            [
                "sync",
                str(csv_file),
                "--config",
                str(config_file),
                "--job",
                "test_job",
                "--db-url",
                db_url,
                "--history",
            ],
        )

        # Verify command succeeded
        assert result.exit_code == 0, f"Command failed: {result.output}"
        assert "Successfully synced" in result.output
        assert "History recorded in _crump_history table" in result.output

        # Verify data was synced
        count = execute_query(db_url, "SELECT COUNT(*) FROM test_table")
        assert count[0][0] == 2

        # Verify history was recorded
        history_rows = execute_query(
            db_url,
            "SELECT filename, table_name, rows_upserted, rows_deleted, success, error "
            "FROM _crump_history ORDER BY timestamp DESC LIMIT 1",
        )
        assert len(history_rows) == 1
        row = history_rows[0]
        assert row[0] == "data.csv"  # filename
        assert row[1] == "test_table"  # table_name
        assert row[2] == 2  # rows_upserted
        assert row[3] == 0  # rows_deleted
        assert row[4] in (True, 1)  # success
        assert row[5] is None  # no error

    def test_sync_without_history_flag_no_recording(
        self, cli_runner: CliRunner, tmp_path: Path, db_url: str
    ) -> None:
        """Test that sync without --history flag does not record history."""
        from tests.db_test_utils import execute_query
        from tests.test_helpers import create_config_file, create_csv_file

        # Create CSV and config files
        csv_file = tmp_path / "data.csv"
        create_csv_file(csv_file, ["id", "name"], [{"id": "1", "name": "Alice"}])

        config_file = tmp_path / "config.yml"
        create_config_file(config_file, "test_job", "test_table", {"id": "id"})

        # Run sync WITHOUT --history flag
        result = cli_runner.invoke(
            main,
            [
                "sync",
                str(csv_file),
                "--config",
                str(config_file),
                "--job",
                "test_job",
                "--db-url",
                db_url,
            ],
        )

        # Verify command succeeded
        assert result.exit_code == 0
        assert "Successfully synced" in result.output
        assert "History recorded" not in result.output

        # Verify data was synced
        count = execute_query(db_url, "SELECT COUNT(*) FROM test_table")
        assert count[0][0] == 1

        # Verify history table was NOT created
        try:
            execute_query(db_url, "SELECT COUNT(*) FROM _crump_history")
            # If we get here, table exists but shouldn't
            raise AssertionError("History table should not exist when --history flag not used")
        except AssertionError:
            raise
        except Exception:
            # Table doesn't exist - this is expected
            pass

    def test_sync_with_history_captures_errors(
        self, cli_runner: CliRunner, tmp_path: Path, db_url: str
    ) -> None:
        """Test that history captures error details when sync fails."""
        from tests.db_test_utils import execute_query

        # Create CSV file
        csv_file = tmp_path / "data.csv"
        csv_file.write_text("id,name\n1,Alice\n")

        # Create config with invalid column mapping
        config_file = tmp_path / "config.yml"
        config_file.write_text(
            """
jobs:
  test_job:
    target_table: test_table
    id_mapping:
      missing_column: id
"""
        )

        # Run sync with --history (should fail)
        result = cli_runner.invoke(
            main,
            [
                "sync",
                str(csv_file),
                "--config",
                str(config_file),
                "--job",
                "test_job",
                "--db-url",
                db_url,
                "--history",
            ],
        )

        # Verify command failed
        assert result.exit_code != 0

        # Verify history was still recorded despite error
        history_rows = execute_query(
            db_url,
            "SELECT filename, table_name, rows_upserted, success, error "
            "FROM _crump_history ORDER BY timestamp DESC LIMIT 1",
        )
        assert len(history_rows) == 1
        row = history_rows[0]
        assert row[0] == "data.csv"
        assert row[1] == "test_table"
        assert row[2] == 0  # rows_upserted (failed)
        assert row[3] in (False, 0)  # success = False
        assert row[4] is not None  # error message exists
        assert "missing_column" in row[4]  # error mentions missing column

    def test_sync_dry_run_with_history_no_recording(
        self, cli_runner: CliRunner, tmp_path: Path, db_url: str
    ) -> None:
        """Test that dry-run does not record history even with --history flag."""
        from tests.db_test_utils import execute_query
        from tests.test_helpers import create_config_file, create_csv_file

        # Create CSV and config files
        csv_file = tmp_path / "data.csv"
        create_csv_file(csv_file, ["id", "name"], [{"id": "1", "name": "Alice"}])

        config_file = tmp_path / "config.yml"
        create_config_file(config_file, "test_job", "test_table", {"id": "id"})

        # Run sync with --dry-run AND --history
        result = cli_runner.invoke(
            main,
            [
                "sync",
                str(csv_file),
                "--config",
                str(config_file),
                "--job",
                "test_job",
                "--db-url",
                db_url,
                "--dry-run",
                "--history",
            ],
        )

        # Verify command succeeded
        assert result.exit_code == 0
        assert "DRY RUN" in result.output

        # Verify no history table was created during dry-run
        try:
            execute_query(db_url, "SELECT COUNT(*) FROM _crump_history")
            # If we get here, table exists but shouldn't
            raise AssertionError("History table should not exist during dry-run")
        except AssertionError:
            raise
        except Exception:
            # Table doesn't exist - this is expected
            pass

    def test_sync_history_tracks_schema_changes(
        self, cli_runner: CliRunner, tmp_path: Path, db_url: str
    ) -> None:
        """Test that history correctly tracks schema changes."""
        from tests.db_test_utils import execute_query
        from tests.test_helpers import create_config_file, create_csv_file

        csv_file = tmp_path / "data.csv"
        config_file = tmp_path / "config.yml"
        create_config_file(config_file, "test_job", "test_table", {"id": "id"})

        # First sync - creates table (schema change)
        create_csv_file(csv_file, ["id", "name"], [{"id": "1", "name": "Alice"}])

        result = cli_runner.invoke(
            main,
            [
                "sync",
                str(csv_file),
                "--config",
                str(config_file),
                "--job",
                "test_job",
                "--db-url",
                db_url,
                "--history",
            ],
        )
        assert result.exit_code == 0

        # Check first sync marked schema_changed = true
        history = execute_query(
            db_url,
            "SELECT schema_changed FROM _crump_history ORDER BY timestamp DESC LIMIT 1",
        )
        assert history[0][0] in (True, 1)  # Schema changed (table created)

        # Second sync - no schema changes
        create_csv_file(csv_file, ["id", "name"], [{"id": "2", "name": "Bob"}])

        result = cli_runner.invoke(
            main,
            [
                "sync",
                str(csv_file),
                "--config",
                str(config_file),
                "--job",
                "test_job",
                "--db-url",
                db_url,
                "--history",
            ],
        )
        assert result.exit_code == 0

        # Check second sync marked schema_changed = false
        history = execute_query(
            db_url,
            "SELECT schema_changed FROM _crump_history ORDER BY timestamp DESC LIMIT 1",
        )
        assert history[0][0] in (False, 0)  # No schema change

    def test_sync_history_multiple_operations(
        self, cli_runner: CliRunner, tmp_path: Path, db_url: str
    ) -> None:
        """Test that multiple syncs create multiple history entries."""
        from tests.db_test_utils import execute_query
        from tests.test_helpers import create_config_file, create_csv_file

        config_file = tmp_path / "config.yml"
        create_config_file(config_file, "test_job", "test_table", {"id": "id"})

        # Perform 3 syncs with different files
        for i in range(3):
            csv_file = tmp_path / f"data_{i}.csv"
            create_csv_file(csv_file, ["id", "name"], [{"id": str(i), "name": f"User{i}"}])

            result = cli_runner.invoke(
                main,
                [
                    "sync",
                    str(csv_file),
                    "--config",
                    str(config_file),
                    "--job",
                    "test_job",
                    "--db-url",
                    db_url,
                    "--history",
                ],
            )
            assert result.exit_code == 0

        # Verify 3 history entries were created
        count = execute_query(db_url, "SELECT COUNT(*) FROM _crump_history")
        assert count[0][0] == 3

        # Verify all entries have correct table name
        entries = execute_query(
            db_url, "SELECT table_name, filename FROM _crump_history ORDER BY timestamp"
        )
        assert len(entries) == 3
        for entry in entries:
            assert entry[0] == "test_table"  # table_name
            assert entry[1].startswith("data_")  # filename
