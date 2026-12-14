"""Database operations for crump."""

from __future__ import annotations

import datetime
import logging
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterator, Mapping
from copy import copy
from itertools import islice
from pathlib import Path
from typing import Any, Protocol

import psycopg
from psycopg import sql

from crump.config import (
    ColumnMapping,
    CrumpJob,
    FailureMode,
    FilenameColumnMapping,
    apply_row_transformations,
)
from crump.tabular_file import create_reader
from crump.temporal import (
    CANONICAL_PATTERNS,
    TemporalInference,
    is_temporal,
    parse_automatic,
    parse_temporal,
)


def _detect_file_format(file_path: Path) -> Any:
    """Detect file format from extension for tabular files.

    Args:
        file_path: Path to the file

    Returns:
        InputFileType enum value (CSV or PARQUET only, defaults to CSV for unknown extensions)

    Note:
        This function only detects CSV and Parquet formats since those are the
        formats supported by the tabular file reader. CDF files are not directly
        syncable and must be extracted first.
    """
    from crump.file_types import InputFileType

    try:
        file_type = InputFileType.from_path(str(file_path))
        # Only return CSV or PARQUET; treat everything else (including CDF) as CSV
        if file_type == InputFileType.PARQUET:
            return InputFileType.PARQUET
        else:
            return InputFileType.CSV
    except ValueError:
        # Unknown extension, default to CSV
        return InputFileType.CSV


logger = logging.getLogger(__name__)


class DryRunSummary:
    """Summary of changes that would be made during a dry-run sync."""

    def __init__(self) -> None:
        """Initialize dry-run summary."""
        self.table_name: str = ""
        self.table_exists: bool = False
        self.new_columns: list[tuple[str, str]] = []
        self.new_indexes: list[str] = []
        self.rows_to_sync: int = 0
        self.rows_to_delete: int = 0


_POSTGRES_TEMPORAL_TYPES = frozenset(
    {
        "date",
        "time without time zone",
        "time with time zone",
        "timestamp without time zone",
        "timestamp with time zone",
    }
)


def _filter_values(value: Any) -> list[Any]:
    """A tuple filter value means any of its values may match."""
    return list(value) if isinstance(value, tuple) else [value]


def _postgres_filter(filter_columns: dict[str, Any]) -> tuple[list[sql.Composable], list[Any]]:
    conditions: list[sql.Composable] = []
    params: list[Any] = []
    for col, value in filter_columns.items():
        values = _filter_values(value)
        conditions.append(
            sql.SQL("{} IN ({})").format(
                sql.Identifier(col), sql.SQL(", ").join(sql.Placeholder() * len(values))
            )
        )
        params.extend(values)
    return conditions, params


def _sqlite_filter(filter_columns: dict[str, Any]) -> tuple[list[str], list[Any]]:
    conditions: list[str] = []
    params: list[Any] = []
    for col, value in filter_columns.items():
        values = _filter_values(value)
        conditions.append(f'"{col}" IN ({", ".join("?" * len(values))})')
        params.extend(values)
    return conditions, params


class DatabaseBackend(Protocol):
    """Protocol for database backend operations."""

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        """Execute a query."""
        ...

    def fetchall(self, query: str, params: tuple[Any, ...] | None = None) -> list[tuple[Any, ...]]:
        """Fetch all results from a query."""
        ...

    def commit(self) -> None:
        """Commit the current transaction."""
        ...

    def rollback(self) -> None:
        """Roll back the current transaction."""
        ...

    def close(self) -> None:
        """Close the connection."""
        ...

    def map_data_type(self, data_type: str | None) -> str:
        """Map config data type to SQL database type."""
        ...

    def create_table_if_not_exists(
        self, table_name: str, columns: dict[str, str], primary_keys: list[str] | None = None
    ) -> None:
        """Create table if it doesn't exist."""
        ...

    def get_existing_columns(self, table_name: str) -> set[str]:
        """Get set of existing column names in a table."""
        ...

    def get_existing_columns_with_types(self, table_name: str) -> dict[str, str]:
        """Get existing column names and their data types.

        Returns:
            Dictionary mapping lowercase column names to their SQL type strings.
        """
        ...

    def get_primary_key(self, table_name: str) -> set[str] | None:
        """Return primary key columns, or None if the table does not exist."""
        ...

    def add_column(self, table_name: str, column_name: str, column_type: str) -> None:
        """Add a new column to an existing table."""
        ...

    def alter_column_type(self, table_name: str, column_name: str, new_type: str) -> None:
        """Alter an existing column's data type (widen).

        Used for safe schema evolution like integer→bigint or varchar(4)→varchar(10).
        """
        ...

    def upsert_row(
        self, table_name: str, conflict_columns: list[str], row_data: dict[str, Any]
    ) -> None:
        """Upsert a row into the database."""
        ...

    def delete_stale_records_compound(
        self,
        table_name: str,
        id_columns: list[str],
        filter_columns: dict[str, Any],
        current_ids: set[tuple],
    ) -> int:
        """Delete records from database that aren't in current CSV using compound filter key."""
        ...

    def count_stale_records_compound(
        self,
        table_name: str,
        id_columns: list[str],
        filter_columns: dict[str, Any],
        current_ids: set[tuple],
    ) -> int:
        """Count records that would be deleted using compound filter key."""
        ...

    def get_existing_indexes(self, table_name: str) -> set[str]:
        """Get set of existing index names for a table."""
        ...

    def create_index(
        self, table_name: str, index_name: str, columns: list[tuple[str, str]]
    ) -> None:
        """Create an index on the specified columns.

        Args:
            table_name: Name of the table
            index_name: Name of the index to create
            columns: List of (column_name, order) tuples, e.g. [('email', 'ASC'), ('date', 'DESC')]
        """
        ...

    def table_exists(self, table_name: str) -> bool:
        """Check if a table exists in the database.

        Args:
            table_name: Name of the table to check

        Returns:
            True if table exists, False otherwise
        """
        ...


class PostgreSQLBackend:
    """PostgreSQL database backend."""

    def __init__(self, connection_string: str) -> None:
        """Initialize PostgreSQL connection."""
        # SQLAlchemy driver names are URL hints; crump always uses psycopg.
        connection_string = re.sub(r"^(postgres(?:ql)?)\+[^:/]+://", r"\1://", connection_string)
        self.conn = psycopg.connect(connection_string)

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        """Execute a query."""
        with self.conn.cursor() as cur:
            if params:
                cur.execute(query, params)
            else:
                cur.execute(query)

    def fetchall(self, query: str, params: tuple[Any, ...] | None = None) -> list[tuple[Any, ...]]:
        """Fetch all results from a query."""
        with self.conn.cursor() as cur:
            if params:
                cur.execute(query, params)
            else:
                cur.execute(query)
            return cur.fetchall()

    def commit(self) -> None:
        """Commit the current transaction."""
        self.conn.commit()

    def rollback(self) -> None:
        """Roll back the current transaction."""
        self.conn.rollback()

    def close(self) -> None:
        """Close the connection."""
        self.conn.close()

    def map_data_type(self, data_type: str | None) -> str:
        """Map config data type to PostgreSQL type."""
        if data_type is None:
            return "TEXT"

        data_type_lower = data_type.lower().strip()

        # Check for varchar(N) pattern
        if data_type_lower.startswith("varchar"):
            return data_type.upper()  # VARCHAR(N)

        # Map other types
        type_mapping = {
            "integer": "INTEGER",
            "int": "INTEGER",
            "bigint": "BIGINT",
            "float": "DOUBLE PRECISION",
            "double": "DOUBLE PRECISION",
            "date": "DATE",
            "datetime": "TIMESTAMP",
            "timestamp": "TIMESTAMP",
            "time": "TIME",
            "timetz": "TIME WITH TIME ZONE",
            "timestamptz": "TIMESTAMP WITH TIME ZONE",
            "boolean": "BOOLEAN",
            "bool": "BOOLEAN",
            "text": "TEXT",
            "string": "TEXT",
        }

        return type_mapping.get(data_type_lower, "TEXT")

    def create_table_if_not_exists(
        self, table_name: str, columns: dict[str, str], primary_keys: list[str] | None = None
    ) -> None:
        """Create table if it doesn't exist."""
        column_defs = []
        for col_name, col_type in columns.items():
            column_defs.append(sql.SQL("{} {}").format(sql.Identifier(col_name), sql.SQL(col_type)))

        # Add primary key constraint if specified
        if primary_keys:
            pk_constraint = sql.SQL("PRIMARY KEY ({})").format(
                sql.SQL(", ").join(sql.Identifier(pk) for pk in primary_keys)
            )
            column_defs.append(pk_constraint)

        query = sql.SQL("CREATE TABLE IF NOT EXISTS {} ({})").format(
            sql.Identifier(table_name), sql.SQL(", ").join(column_defs)
        )
        self.execute(query.as_string(self.conn))
        self.commit()

    def get_existing_columns(self, table_name: str) -> set[str]:
        """Get set of existing column names in a table.

        Uses case-insensitive comparison to handle quoted identifiers that preserve case.
        """
        query = """
            SELECT column_name
            FROM information_schema.columns
            WHERE LOWER(table_name) = LOWER(%s)
        """
        results = self.fetchall(query, (table_name,))
        return {row[0].lower() for row in results}

    def get_existing_columns_with_types(self, table_name: str) -> dict[str, str]:
        """Get existing column names and their data types."""
        query = """
            SELECT column_name, data_type, character_maximum_length
            FROM information_schema.columns
            WHERE LOWER(table_name) = LOWER(%s)
        """
        results = self.fetchall(query, (table_name,))
        col_types: dict[str, str] = {}
        for row in results:
            col_name = row[0].lower()
            data_type = row[1].lower()
            char_max_len = row[2]
            if data_type == "character varying" and char_max_len is not None:
                col_types[col_name] = f"varchar({char_max_len})"
            elif data_type == "integer":
                col_types[col_name] = "integer"
            elif data_type == "bigint":
                col_types[col_name] = "bigint"
            else:
                col_types[col_name] = data_type
        return col_types

    def get_primary_key(self, table_name: str) -> set[str] | None:
        """Read the primary key of the relation resolved by the sync search path."""
        rows = self.fetchall(
            """
            SELECT a.attname
            FROM pg_catalog.pg_class AS t
            LEFT JOIN pg_catalog.pg_constraint AS c ON c.conrelid = t.oid AND c.contype = 'p'
            LEFT JOIN pg_catalog.pg_attribute AS a
                ON a.attrelid = t.oid AND a.attnum = ANY(c.conkey)
            WHERE t.oid = pg_catalog.to_regclass(%s)
            """,
            (sql.Identifier(table_name).as_string(self.conn),),
        )
        return {row[0] for row in rows if row[0] is not None} if rows else None

    def add_column(self, table_name: str, column_name: str, column_type: str) -> None:
        """Add a new column to an existing table."""
        query = sql.SQL("ALTER TABLE {} ADD COLUMN {} {}").format(
            sql.Identifier(table_name),
            sql.Identifier(column_name),
            sql.SQL(column_type),
        )
        self.execute(query.as_string(self.conn))
        self.commit()

    def alter_column_type(self, table_name: str, column_name: str, new_type: str) -> None:
        """Alter an existing column's data type."""
        # Strip nullable constraints for the ALTER TYPE statement
        type_only = new_type.split(" NULL")[0].split(" NOT")[0].strip()
        query = sql.SQL("ALTER TABLE {} ALTER COLUMN {} TYPE {}").format(
            sql.Identifier(table_name),
            sql.Identifier(column_name),
            sql.SQL(type_only),
        )
        self.execute(query.as_string(self.conn))
        self.commit()

    def upsert_row(
        self, table_name: str, conflict_columns: list[str], row_data: dict[str, Any]
    ) -> None:
        """Upsert a row into the database."""
        columns = list(row_data.keys())
        values = tuple(row_data.values())

        updates = [
            sql.SQL("{} = EXCLUDED.{}").format(sql.Identifier(col), sql.Identifier(col))
            for col in columns
            if col not in conflict_columns
        ]
        conflict_action = (
            sql.SQL("DO UPDATE SET {}").format(sql.SQL(", ").join(updates))
            if updates
            else sql.SQL("DO NOTHING")
        )
        insert_query = sql.SQL("INSERT INTO {} ({}) VALUES ({}) ON CONFLICT ({}) {}").format(
            sql.Identifier(table_name),
            sql.SQL(", ").join(sql.Identifier(col) for col in columns),
            sql.SQL(", ").join(sql.Placeholder() * len(values)),
            sql.SQL(", ").join(sql.Identifier(col) for col in conflict_columns),
            conflict_action,
        )
        self.execute(insert_query.as_string(self.conn), values)
        self.commit()

    def count_stale_records_compound(
        self,
        table_name: str,
        id_columns: list[str],
        filter_columns: dict[str, Any],
        current_ids: set[tuple],
    ) -> int:
        """Count records that would be deleted using compound filter key.

        Args:
            table_name: Name of the table
            id_columns: List of ID column names (for compound keys)
            filter_columns: Dictionary of column_name -> value to filter by (compound key)
            current_ids: Set of ID tuples from the current CSV

        Returns:
            Count of records that would be deleted
        """
        if not current_ids or not filter_columns:
            return 0

        # Build WHERE clause: WHERE col1 = ? AND col2 = ? AND (id1, id2) NOT IN (...)
        filter_conditions, filter_params = _postgres_filter(filter_columns)

        if len(id_columns) == 1:
            # Single key - simpler query
            current_ids_list = [
                id_val[0] if isinstance(id_val, tuple) else id_val for id_val in current_ids
            ]
            count_query = sql.SQL("SELECT COUNT(*) FROM {} WHERE {} AND {} NOT IN ({})").format(
                sql.Identifier(table_name),
                sql.SQL(" AND ").join(filter_conditions),
                sql.Identifier(id_columns[0]),
                sql.SQL(", ").join(sql.Placeholder() * len(current_ids_list)),
            )
            params = tuple(filter_params + current_ids_list)
        else:
            # Compound key - use row value constructor
            id_cols_sql = sql.SQL("({})").format(
                sql.SQL(", ").join(sql.Identifier(col) for col in id_columns)
            )
            placeholders = sql.SQL(", ").join(
                sql.SQL("({})").format(sql.SQL(", ").join(sql.Placeholder() * len(id_columns)))
                for _ in current_ids
            )
            count_query = sql.SQL("SELECT COUNT(*) FROM {} WHERE {} AND {} NOT IN ({})").format(
                sql.Identifier(table_name),
                sql.SQL(" AND ").join(filter_conditions),
                id_cols_sql,
                placeholders,
            )
            # Flatten the list of tuples for params
            id_params = [val for id_tuple in current_ids for val in id_tuple]
            params = tuple(filter_params + id_params)

        count_result = self.fetchall(count_query.as_string(self.conn), params)
        return count_result[0][0] if count_result else 0

    def delete_stale_records_compound(
        self,
        table_name: str,
        id_columns: list[str],
        filter_columns: dict[str, Any],
        current_ids: set[tuple],
    ) -> int:
        """Delete records from database that aren't in current CSV using compound filter key.

        Args:
            table_name: Name of the table
            id_columns: List of ID column names (for compound keys)
            filter_columns: Dictionary of column_name -> value to filter by (compound key)
            current_ids: Set of ID tuples from the current CSV

        Returns:
            Count of records deleted
        """
        if not current_ids or not filter_columns:
            return 0

        # Build WHERE clause: WHERE col1 = ? AND col2 = ? AND (id1, id2) NOT IN (...)
        filter_conditions, filter_params = _postgres_filter(filter_columns)

        if len(id_columns) == 1:
            # Single key - simpler query
            current_ids_list = [
                id_val[0] if isinstance(id_val, tuple) else id_val for id_val in current_ids
            ]
            count_query = sql.SQL("SELECT COUNT(*) FROM {} WHERE {} AND {} NOT IN ({})").format(
                sql.Identifier(table_name),
                sql.SQL(" AND ").join(filter_conditions),
                sql.Identifier(id_columns[0]),
                sql.SQL(", ").join(sql.Placeholder() * len(current_ids_list)),
            )
            delete_query = sql.SQL("DELETE FROM {} WHERE {} AND {} NOT IN ({})").format(
                sql.Identifier(table_name),
                sql.SQL(" AND ").join(filter_conditions),
                sql.Identifier(id_columns[0]),
                sql.SQL(", ").join(sql.Placeholder() * len(current_ids_list)),
            )
            params = tuple(filter_params + current_ids_list)
        else:
            # Compound key - use row value constructor
            id_cols_sql = sql.SQL("({})").format(
                sql.SQL(", ").join(sql.Identifier(col) for col in id_columns)
            )
            placeholders = sql.SQL(", ").join(
                sql.SQL("({})").format(sql.SQL(", ").join(sql.Placeholder() * len(id_columns)))
                for _ in current_ids
            )
            count_query = sql.SQL("SELECT COUNT(*) FROM {} WHERE {} AND {} NOT IN ({})").format(
                sql.Identifier(table_name),
                sql.SQL(" AND ").join(filter_conditions),
                id_cols_sql,
                placeholders,
            )
            delete_query = sql.SQL("DELETE FROM {} WHERE {} AND {} NOT IN ({})").format(
                sql.Identifier(table_name),
                sql.SQL(" AND ").join(filter_conditions),
                id_cols_sql,
                placeholders,
            )
            # Flatten the list of tuples for params
            id_params = [val for id_tuple in current_ids for val in id_tuple]
            params = tuple(filter_params + id_params)

        # Count first
        count_sql = count_query.as_string(self.conn)
        logger.debug(f"PostgreSQL count query: {count_sql}")
        logger.debug(f"PostgreSQL count params: {params}")
        count_result = self.fetchall(count_sql, params)
        deleted_count = count_result[0][0] if count_result else 0

        # Then delete
        delete_sql = delete_query.as_string(self.conn)
        logger.debug(f"PostgreSQL delete query: {delete_sql}")
        logger.debug(f"PostgreSQL delete params: {params}")
        logger.debug(f"PostgreSQL deleted count: {deleted_count}")
        self.execute(delete_sql, params)
        self.commit()

        return deleted_count

    def get_existing_indexes(self, table_name: str) -> set[str]:
        """Get set of existing index names for a table.

        Uses case-insensitive comparison to handle quoted identifiers that preserve case.
        """
        query = """
            SELECT indexname
            FROM pg_indexes
            WHERE LOWER(tablename) = LOWER(%s)
        """
        results = self.fetchall(query, (table_name,))
        return {row[0].lower() for row in results}

    def create_index(
        self, table_name: str, index_name: str, columns: list[tuple[str, str]]
    ) -> None:
        """Create an index on the specified columns."""
        # Build column list with order
        column_parts = []
        for col_name, order in columns:
            column_parts.append(sql.SQL("{} {}").format(sql.Identifier(col_name), sql.SQL(order)))

        query = sql.SQL("CREATE INDEX IF NOT EXISTS {} ON {} ({})").format(
            sql.Identifier(index_name),
            sql.Identifier(table_name),
            sql.SQL(", ").join(column_parts),
        )

        self.execute(query.as_string(self.conn))
        self.commit()

    def table_exists(self, table_name: str) -> bool:
        """Check if a table exists in the database.

        Uses case-insensitive comparison to handle quoted identifiers that preserve case.

        Args:
            table_name: Name of the table to check

        Returns:
            True if table exists, False otherwise
        """
        query = """
            SELECT EXISTS (
                SELECT FROM information_schema.tables
                WHERE LOWER(table_name) = LOWER(%s)
            )
        """
        result = self.fetchall(query, (table_name,))
        return result[0][0] if result else False


class SQLiteBackend:
    """SQLite database backend."""

    def __init__(self, connection_string: str) -> None:
        """Initialize SQLite connection."""
        # Extract database path from connection string
        # Supports: sqlite:///path/to/db.db or sqlite:///:memory:
        if connection_string.startswith("sqlite:///"):
            db_path = connection_string[10:]  # Remove 'sqlite:///'
        elif connection_string.startswith("sqlite://"):
            db_path = connection_string[9:]  # Remove 'sqlite://'
        else:
            db_path = connection_string

        self.conn = sqlite3.connect(db_path)
        self.conn.create_function(
            "REGEXP",
            2,
            lambda pattern, value: value is not None and re.search(pattern, str(value)) is not None,
            deterministic=True,
        )
        self.cursor = self.conn.cursor()

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        """Execute a query."""
        if params:
            self.cursor.execute(query, params)
        else:
            self.cursor.execute(query)

    def fetchall(self, query: str, params: tuple[Any, ...] | None = None) -> list[tuple[Any, ...]]:
        """Fetch all results from a query."""
        if params:
            self.cursor.execute(query, params)
        else:
            self.cursor.execute(query)
        return self.cursor.fetchall()

    def commit(self) -> None:
        """Commit the current transaction."""
        self.conn.commit()

    def rollback(self) -> None:
        """Roll back the current transaction."""
        self.conn.rollback()

    def close(self) -> None:
        """Close the connection."""
        self.cursor.close()
        self.conn.close()

    def map_data_type(self, data_type: str | None) -> str:
        """Map config data type to SQLite type."""
        if data_type is None:
            return "TEXT"

        data_type_lower = data_type.lower().strip()

        # SQLite doesn't have VARCHAR, use TEXT
        if data_type_lower.startswith("varchar"):
            return "TEXT"

        # Map other types
        type_mapping = {
            "integer": "INTEGER",
            "int": "INTEGER",
            "bigint": "INTEGER",  # SQLite INTEGER is 8-byte signed, equivalent to BIGINT
            "float": "REAL",
            "double": "REAL",
            "date": "TEXT",
            "datetime": "TEXT",
            "timestamp": "TEXT",
            "time": "TEXT",
            "timetz": "TEXT",
            "timestamptz": "TEXT",
            "boolean": "INTEGER",  # SQLite uses INTEGER for boolean (0/1)
            "bool": "INTEGER",
            "text": "TEXT",
            "string": "TEXT",
        }

        return type_mapping.get(data_type_lower, "TEXT")

    def create_table_if_not_exists(
        self, table_name: str, columns: dict[str, str], primary_keys: list[str] | None = None
    ) -> None:
        """Create table if it doesn't exist."""
        column_defs_str = ", ".join(
            f'"{col_name}" {col_type}' for col_name, col_type in columns.items()
        )

        # Add primary key constraint if specified
        if primary_keys:
            pk_columns = ", ".join(f'"{pk}"' for pk in primary_keys)
            column_defs_str += f", PRIMARY KEY ({pk_columns})"

        query = f'CREATE TABLE IF NOT EXISTS "{table_name}" ({column_defs_str})'
        self.execute(query)
        self.commit()

    def get_existing_columns(self, table_name: str) -> set[str]:
        """Get set of existing column names in a table."""
        query = f'PRAGMA table_info("{table_name}")'
        results = self.fetchall(query)
        # PRAGMA table_info returns: (cid, name, type, notnull, dflt_value, pk)
        return {row[1].lower() for row in results}

    def get_existing_columns_with_types(self, table_name: str) -> dict[str, str]:
        """Get existing column names and their data types."""
        query = f'PRAGMA table_info("{table_name}")'
        results = self.fetchall(query)
        # PRAGMA table_info returns: (cid, name, type, notnull, dflt_value, pk)
        col_types: dict[str, str] = {}
        for row in results:
            col_name = row[1].lower()
            col_type = row[2].lower() if row[2] else "text"
            col_types[col_name] = col_type
        return col_types

    def get_primary_key(self, table_name: str) -> set[str] | None:
        """Read the primary key of the SQLite table, if present."""
        rows = self.fetchall("SELECT name, pk FROM pragma_table_info(?)", (table_name,))
        return {row[0].lower() for row in rows if row[1]} if rows else None

    def add_column(self, table_name: str, column_name: str, column_type: str) -> None:
        """Add a new column to an existing table."""
        query = f'ALTER TABLE "{table_name}" ADD COLUMN "{column_name}" {column_type}'
        self.execute(query)
        self.commit()

    def alter_column_type(self, table_name: str, column_name: str, new_type: str) -> None:
        """Alter an existing column's data type.

        SQLite doesn't support ALTER COLUMN TYPE directly. Since SQLite uses
        dynamic typing, the existing data is already compatible. We log the
        change but no SQL migration is needed — SQLite type affinity handles it.
        """
        logger.info(
            f"SQLite: Column '{column_name}' in '{table_name}' type change noted "
            f"(new type: {new_type}). SQLite uses dynamic typing, no migration needed."
        )

    def upsert_row(
        self, table_name: str, conflict_columns: list[str], row_data: dict[str, Any]
    ) -> None:
        """Upsert a row into the database."""
        columns = list(row_data.keys())
        values = tuple(row_data.values())

        columns_str = ", ".join(f'"{col}"' for col in columns)
        placeholders = ", ".join("?" * len(values))
        update_str = ", ".join(
            f'"{col}" = excluded."{col}"' for col in columns if col not in conflict_columns
        )

        # SQLite ON CONFLICT clause with multiple columns
        conflict_cols_str = ", ".join(f'"{col}"' for col in conflict_columns)

        query = f'INSERT INTO "{table_name}" ({columns_str}) VALUES ({placeholders}) '
        query += f"ON CONFLICT ({conflict_cols_str}) "
        query += f"DO UPDATE SET {update_str}" if update_str else "DO NOTHING"

        self.execute(query, values)
        self.commit()

    def get_existing_indexes(self, table_name: str) -> set[str]:
        """Get set of existing index names for a table."""
        query = "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=?"
        results = self.fetchall(query, (table_name,))
        return {row[0].lower() for row in results}

    def create_index(
        self, table_name: str, index_name: str, columns: list[tuple[str, str]]
    ) -> None:
        """Create an index on the specified columns."""
        # Build column list with order
        column_parts = []
        for col_name, order in columns:
            column_parts.append(f'"{col_name}" {order}')

        columns_str = ", ".join(column_parts)
        query = f'CREATE INDEX IF NOT EXISTS "{index_name}" ON "{table_name}" ({columns_str})'

        self.execute(query)
        self.commit()

    def table_exists(self, table_name: str) -> bool:
        """Check if a table exists in the database.

        Args:
            table_name: Name of the table to check

        Returns:
            True if table exists, False otherwise
        """
        query = "SELECT name FROM sqlite_master WHERE type='table' AND name=?"
        result = self.fetchall(query, (table_name,))
        return len(result) > 0

    def delete_stale_records_compound(
        self,
        table_name: str,
        id_columns: list[str],
        filter_columns: dict[str, Any],
        current_ids: set[tuple],
    ) -> int:
        """Delete records from database that aren't in current CSV using compound filter key.

        Args:
            table_name: Name of the table
            id_columns: List of ID column names (for compound keys)
            filter_columns: Dictionary of column_name -> value to filter by (compound key)
            current_ids: Set of ID tuples from the current CSV

        Returns:
            Count of records deleted
        """
        if not current_ids or not filter_columns:
            return 0

        # Build WHERE clause: WHERE col1 = ? AND col2 = ? AND (id1, id2) NOT IN (...)
        filter_conditions, filter_params = _sqlite_filter(filter_columns)

        if len(id_columns) == 1:
            # Single key - simpler query
            current_ids_list = [
                id_val[0] if isinstance(id_val, tuple) else id_val for id_val in current_ids
            ]
            placeholders = ", ".join("?" * len(current_ids_list))
            count_query = f"""
                SELECT COUNT(*) FROM "{table_name}"
                WHERE {" AND ".join(filter_conditions)}
                AND "{id_columns[0]}" NOT IN ({placeholders})
            """
            delete_query = f"""
                DELETE FROM "{table_name}"
                WHERE {" AND ".join(filter_conditions)}
                AND "{id_columns[0]}" NOT IN ({placeholders})
            """
            params = tuple(filter_params + current_ids_list)
        else:
            # Compound key - use row value constructor
            quoted_cols = [f'"{col}"' for col in id_columns]
            id_cols = f"({', '.join(quoted_cols)})"
            placeholders = ", ".join(f"({', '.join('?' * len(id_columns))})" for _ in current_ids)
            count_query = f"""
                SELECT COUNT(*) FROM "{table_name}"
                WHERE {" AND ".join(filter_conditions)}
                AND {id_cols} NOT IN ({placeholders})
            """
            delete_query = f"""
                DELETE FROM "{table_name}"
                WHERE {" AND ".join(filter_conditions)}
                AND {id_cols} NOT IN ({placeholders})
            """
            # Flatten the list of tuples for params
            id_params = [val for id_tuple in current_ids for val in id_tuple]
            params = tuple(filter_params + id_params)

        # Count first
        logger.debug(f"SQLite count query: {count_query}")
        logger.debug(f"SQLite count params: {params}")
        count_result = self.fetchall(count_query, params)
        deleted_count = count_result[0][0] if count_result else 0

        # Delete stale records
        logger.debug(f"SQLite delete query: {delete_query}")
        logger.debug(f"SQLite delete params: {params}")
        logger.debug(f"SQLite deleted count: {deleted_count}")
        self.execute(delete_query, params)
        self.commit()

        return deleted_count

    def count_stale_records_compound(
        self,
        table_name: str,
        id_columns: list[str],
        filter_columns: dict[str, Any],
        current_ids: set[tuple],
    ) -> int:
        """Count records that would be deleted using compound filter key.

        Args:
            table_name: Name of the table
            id_columns: List of ID column names (for compound keys)
            filter_columns: Dictionary of column_name -> value to filter by (compound key)
            current_ids: Set of ID tuples from the current CSV

        Returns:
            Count of records that would be deleted
        """
        if not current_ids or not filter_columns:
            return 0

        # Build WHERE clause: WHERE col1 = ? AND col2 = ? AND (id1, id2) NOT IN (...)
        filter_conditions, filter_params = _sqlite_filter(filter_columns)

        if len(id_columns) == 1:
            # Single key - simpler query
            current_ids_list = [
                id_val[0] if isinstance(id_val, tuple) else id_val for id_val in current_ids
            ]
            placeholders = ", ".join("?" * len(current_ids_list))
            count_query = f"""
                SELECT COUNT(*) FROM "{table_name}"
                WHERE {" AND ".join(filter_conditions)}
                AND "{id_columns[0]}" NOT IN ({placeholders})
            """
            params = tuple(filter_params + current_ids_list)
        else:
            # Compound key - use row value constructor
            quoted_cols = [f'"{col}"' for col in id_columns]
            id_cols = f"({', '.join(quoted_cols)})"
            placeholders = ", ".join(f"({', '.join('?' * len(id_columns))})" for _ in current_ids)
            count_query = f"""
                SELECT COUNT(*) FROM "{table_name}"
                WHERE {" AND ".join(filter_conditions)}
                AND {id_cols} NOT IN ({placeholders})
            """
            # Flatten the list of tuples for params
            id_params = [val for id_tuple in current_ids for val in id_tuple]
            params = tuple(filter_params + id_params)

        count_result = self.fetchall(count_query, params)
        return count_result[0][0] if count_result else 0


class DatabaseConnection:
    """Database connection handler supporting PostgreSQL and SQLite."""

    def __init__(self, connection_string: str) -> None:
        """Initialize database connection.

        Args:
            connection_string: Database connection string
                - PostgreSQL: postgresql://user:pass@host:port/db
                  (also postgres:// and driver-qualified URLs such as postgresql+psycopg://)
                - PostgreSQL libpq: host=localhost dbname=mydb or service=myservice
                - SQLite: sqlite:///path/to/db.db or sqlite:///:memory:
        """
        self.connection_string = connection_string
        self.backend: DatabaseBackend | None = None

    def __enter__(self) -> DatabaseConnection:
        """Enter context manager."""
        if self.connection_string.startswith("sqlite"):
            self.backend = SQLiteBackend(self.connection_string)
        elif self.connection_string.startswith("postgres") or re.match(
            r"\s*\w+\s*=", self.connection_string
        ):
            self.backend = PostgreSQLBackend(self.connection_string)
        else:
            raise ValueError(
                f"Unsupported database type in connection string: {self.connection_string}"
            )
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Exit context manager."""
        if self.backend:
            self.backend.close()

    def create_table_if_not_exists(
        self, table_name: str, columns: dict[str, str], primary_keys: list[str] | None = None
    ) -> None:
        """Create table if it doesn't exist."""
        if not self.backend:
            raise RuntimeError("Database connection not established")
        self.backend.create_table_if_not_exists(table_name, columns, primary_keys)

    def get_existing_columns(self, table_name: str) -> set[str]:
        """Get set of existing column names in a table."""
        if not self.backend:
            raise RuntimeError("Database connection not established")
        return self.backend.get_existing_columns(table_name)

    def get_existing_columns_with_types(self, table_name: str) -> dict[str, str]:
        """Get existing column names and their data types."""
        if not self.backend:
            raise RuntimeError("Database connection not established")
        return self.backend.get_existing_columns_with_types(table_name)

    def add_column(self, table_name: str, column_name: str, column_type: str) -> None:
        """Add a new column to an existing table."""
        if not self.backend:
            raise RuntimeError("Database connection not established")
        self.backend.add_column(table_name, column_name, column_type)

    def alter_column_type(self, table_name: str, column_name: str, new_type: str) -> None:
        """Alter an existing column's data type (widen)."""
        if not self.backend:
            raise RuntimeError("Database connection not established")
        self.backend.alter_column_type(table_name, column_name, new_type)

    def upsert_row(
        self, table_name: str, conflict_columns: list[str], row_data: dict[str, Any]
    ) -> None:
        """Upsert a row into the database."""
        if not self.backend:
            raise RuntimeError("Database connection not established")
        self.backend.upsert_row(table_name, conflict_columns, row_data)

    def delete_stale_records_compound(
        self,
        table_name: str,
        id_columns: list[str],
        filter_columns: dict[str, Any],
        current_ids: set[tuple],
    ) -> int:
        """Delete records from database that aren't in current CSV using compound filter key."""
        if not self.backend:
            raise RuntimeError("Database connection not established")
        return self.backend.delete_stale_records_compound(
            table_name, id_columns, filter_columns, current_ids
        )

    def count_stale_records_compound(
        self,
        table_name: str,
        id_columns: list[str],
        filter_columns: dict[str, Any],
        current_ids: set[tuple],
    ) -> int:
        """Count records that would be deleted using compound filter key."""
        if not self.backend:
            raise RuntimeError("Database connection not established")
        return self.backend.count_stale_records_compound(
            table_name, id_columns, filter_columns, current_ids
        )

    def _matching_records(
        self, table_name: str, filter_columns: dict[str, Any]
    ) -> tuple[str, str, tuple]:
        """WHERE clause, its params and the table identifier for rows matching every filter."""
        if not self.backend:
            raise RuntimeError("Database connection not established")
        if isinstance(self.backend, PostgreSQLBackend):
            conditions, params = _postgres_filter(filter_columns)
            where = sql.SQL(" AND ").join(conditions).as_string(self.backend.conn)
            table = sql.Identifier(table_name).as_string(self.backend.conn)
        else:
            sqlite_conditions, params = _sqlite_filter(filter_columns)
            where = " AND ".join(sqlite_conditions)
            table = f'"{table_name}"'
        return table, where, tuple(params)

    def count_matching_records(self, table_name: str, filter_columns: dict[str, Any]) -> int:
        """Count rows matching every filter column (used for zero-row cleanup)."""
        if not filter_columns:
            return 0
        table, where, params = self._matching_records(table_name, filter_columns)
        assert self.backend is not None
        rows = self.backend.fetchall(f"SELECT COUNT(*) FROM {table} WHERE {where}", params)
        return rows[0][0] if rows else 0

    def delete_matching_records(self, table_name: str, filter_columns: dict[str, Any]) -> int:
        """Delete every row matching all filter columns (used for zero-row cleanup)."""
        count = self.count_matching_records(table_name, filter_columns)
        if count:
            table, where, params = self._matching_records(table_name, filter_columns)
            assert self.backend is not None
            self.backend.execute(f"DELETE FROM {table} WHERE {where}", params)
            self.backend.commit()
        return count

    @staticmethod
    def _deletes_on_zero_rows(job: CrumpJob, file_path: Path, synced_ids: set[tuple]) -> bool:
        """Whether a file with no data rows should delete every row matching its filters."""
        if synced_ids or not job.filename_to_column:
            return False
        if not job.filename_to_column.zero_row_files_used_to_delete_old_rows:
            return False
        # Only a genuinely empty file counts: rows rejected by validation never delete.
        with create_reader(file_path, file_format=_detect_file_format(file_path)) as reader:
            return next(iter(reader), None) is None

    def get_existing_indexes(self, table_name: str) -> set[str]:
        """Get set of existing index names for a table."""
        if not self.backend:
            raise RuntimeError("Database connection not established")
        return self.backend.get_existing_indexes(table_name)

    def create_index(
        self, table_name: str, index_name: str, columns: list[tuple[str, str]]
    ) -> None:
        """Create an index on the specified columns."""
        if not self.backend:
            raise RuntimeError("Database connection not established")
        self.backend.create_index(table_name, index_name, columns)

    def table_exists(self, table_name: str) -> bool:
        """Check if a table exists in the database.

        Args:
            table_name: Name of the table to check

        Returns:
            True if table exists, False otherwise
        """
        if not self.backend:
            raise RuntimeError("Database connection not established")
        return self.backend.table_exists(table_name)

    def _validate_id_columns(self, job: CrumpJob, csv_columns: set[str]) -> set[str]:
        """Validate that required ID columns exist in CSV.

        Args:
            job: CrumpJob configuration
            csv_columns: Set of column names from CSV

        Returns:
            Set of ID column names from CSV

        Raises:
            ValueError: If any ID column is missing from CSV
        """
        id_csv_columns = set()
        for id_col in job.id_mapping:
            if isinstance(id_col, FilenameColumnMapping):
                continue
            # Skip validation for custom functions (no csv_column)
            if id_col.csv_column is None:
                # Custom function - validate input columns instead
                if id_col.input_columns:
                    for input_col in id_col.input_columns:
                        if input_col not in csv_columns:
                            raise ValueError(
                                f"Input column '{input_col}' for custom function "
                                f"'{id_col.db_column}' not found in CSV"
                            )
                continue

            if id_col.csv_column not in csv_columns:
                raise ValueError(f"ID column '{id_col.csv_column}' not found in CSV")
            id_csv_columns.add(id_col.csv_column)
        return id_csv_columns

    def _determine_sync_columns(
        self, job: CrumpJob, csv_columns: set[str], id_csv_columns: set[str]
    ) -> list[ColumnMapping]:
        """Determine which columns to sync based on job configuration.

        When failure_mode is set, missing CSV columns for configured mappings are
        tolerated (the column is kept so rows can receive default/null values).
        Custom function input columns that are missing always raise ValueError.

        Args:
            job: CrumpJob configuration
            csv_columns: Set of column names from CSV
            id_csv_columns: Set of ID column names

        Returns:
            List of ColumnMapping objects for columns to sync

        Raises:
            ValueError: If a custom function input column is missing from CSV
        """
        sync_columns = [col for col in job.id_mapping if not isinstance(col, FilenameColumnMapping)]
        if job.columns:
            # Specific columns defined
            sync_columns.extend(job.columns)
            for col_mapping in job.columns:
                # Skip validation for custom functions (no csv_column)
                if col_mapping.csv_column is None:
                    # Custom function - validate input columns instead
                    if col_mapping.input_columns:
                        for input_col in col_mapping.input_columns:
                            if input_col not in csv_columns:
                                raise ValueError(
                                    f"Input column '{input_col}' for custom function "
                                    f"'{col_mapping.db_column}' not found in CSV"
                                )
                    continue

                if col_mapping.csv_column not in csv_columns:
                    # Column is missing from CSV - log warning but keep it
                    # Row validation will handle this per-row based on failure_mode
                    logger.warning(
                        f"Column '{col_mapping.csv_column}' defined in config "
                        f"but not found in CSV file"
                    )
        else:
            # Sync all columns
            for csv_col in csv_columns:
                if csv_col not in id_csv_columns:
                    sync_columns.append(ColumnMapping(csv_col, csv_col))

        job.validate_filename_key_destinations(sync_columns)
        return sync_columns

    def _build_column_definitions(self, sync_columns: list[Any], job: CrumpJob) -> dict[str, str]:
        """Build column definitions with SQL types and nullable constraints.

        Args:
            sync_columns: List of ColumnMapping objects
            job: CrumpJob configuration

        Returns:
            Dictionary mapping column names to SQL type definitions (including NULL/NOT NULL)
        """
        if not self.backend:
            raise RuntimeError("Database connection not established")
        columns_def = {}
        for col_mapping in sync_columns:
            sql_type = self.backend.map_data_type(col_mapping.data_type)

            # Add nullable constraint if specified
            if col_mapping.nullable is not None:
                if col_mapping.nullable:
                    sql_type += " NULL"
                else:
                    sql_type += " NOT NULL"

            columns_def[col_mapping.db_column] = sql_type

        # Add filename_to_column columns if configured
        if job.filename_to_column:
            filename_keys = job.filename_key_columns
            for col_mapping in job.filename_to_column.columns.values():
                sql_type = self.backend.map_data_type(col_mapping.data_type)
                if col_mapping in filename_keys:
                    sql_type += " NOT NULL"
                columns_def[col_mapping.db_column] = sql_type

        return columns_def

    @staticmethod
    def _is_safe_type_widening(old_type: str, new_type: str) -> bool:
        """Check if changing from old_type to new_type is a safe widening operation.

        Safe widenings include:
        - integer → bigint
        - varchar(N) → varchar(M) where M > N

        Args:
            old_type: Current SQL type (lowercase)
            new_type: Desired SQL type (may contain NULL/NOT NULL constraints)

        Returns:
            True if the type change is a safe widening
        """
        import re as _re

        # Strip nullable constraints from new_type for comparison
        new_type_clean = new_type.lower().split(" null")[0].split(" not")[0].strip()
        old_type_clean = old_type.lower().strip()

        # integer → bigint
        if old_type_clean == "integer" and new_type_clean == "bigint":
            return True

        # varchar(N) → varchar(M) where M > N
        old_match = _re.match(r"varchar\((\d+)\)", old_type_clean)
        new_match = _re.match(r"varchar\((\d+)\)", new_type_clean)
        if old_match and new_match:
            old_len = int(old_match.group(1))
            new_len = int(new_match.group(1))
            if new_len > old_len:
                return True

        return False

    def _setup_table_schema(
        self, job: CrumpJob, columns_def: dict[str, str], primary_keys: list[str]
    ) -> bool:
        """Create table and add missing columns/indexes.

        Also detects safe type widenings (e.g. integer→bigint, varchar(4)→varchar(10))
        and issues ALTER COLUMN statements to update the schema.

        Args:
            job: CrumpJob configuration
            columns_def: Dictionary mapping column names to SQL types
            primary_keys: List of primary key column names

        Returns:
            True if schema changes were made (table created, columns added, or indexes created)
        """
        schema_changed = False

        # Check if table exists before creating
        table_existed = self.table_exists(job.target_table)

        # Create table if it doesn't exist
        self.create_table_if_not_exists(job.target_table, columns_def, primary_keys)

        if not table_existed:
            schema_changed = True

        # Check for schema evolution: add missing columns or widen existing ones
        existing_columns = self.get_existing_columns(job.target_table)
        existing_types = self.get_existing_columns_with_types(job.target_table)
        for col_name, col_type in columns_def.items():
            col_lower = col_name.lower()
            if col_lower not in existing_columns:
                self.add_column(job.target_table, col_name, col_type)
                schema_changed = True
            elif col_lower in existing_types:
                # Column exists — check if the type needs widening
                old_type = existing_types[col_lower]
                if self._is_safe_type_widening(old_type, col_type):
                    logger.info(
                        f"Widening column '{col_name}' in '{job.target_table}' "
                        f"from {old_type} to {col_type}"
                    )
                    self.alter_column_type(job.target_table, col_name, col_type)
                    schema_changed = True

        # Create indexes that don't already exist
        if job.indexes:
            existing_indexes = self.get_existing_indexes(job.target_table)
            for index in job.indexes:
                if index.name.lower() not in existing_indexes:
                    index_columns = [(col.column, col.order) for col in index.columns]
                    self.create_index(job.target_table, index.name, index_columns)
                    schema_changed = True

        return schema_changed

    def _should_include_row(
        self, row_index: int, total_rows: int, sample_percentage: float | None
    ) -> bool:
        """Determine if a row should be included based on sampling percentage.

        Args:
            row_index: Zero-based index of the current row
            total_rows: Total number of rows in the dataset
            sample_percentage: Optional percentage of rows to sample (0-100)

        Returns:
            True if row should be included, False otherwise
        """
        # If no sampling or 100%, include all rows
        if sample_percentage is None or sample_percentage >= 100:
            return True

        # If 0%, exclude all rows (edge case)
        if sample_percentage <= 0:
            return False

        # Always include first row
        if row_index == 0:
            return True

        # Always include last row
        if row_index == total_rows - 1:
            return True

        # Sample other rows based on percentage
        # For 10%, interval = 10, so include rows 0, 10, 20, 30...
        # For 25%, interval = 4, so include rows 0, 4, 8, 12...
        interval = int(100 / sample_percentage)
        return row_index % interval == 0

    @staticmethod
    def _get_varchar_limit(data_type: str | None) -> int | None:
        """Extract the character limit from a varchar(N) type string.

        Args:
            data_type: Data type string, e.g. 'varchar(50)'

        Returns:
            The limit N, or None if not a varchar type
        """
        if data_type is None:
            return None
        import re as _re

        match = _re.match(r"varchar\((\d+)\)", data_type.lower().strip())
        if match:
            return int(match.group(1))
        return None

    # PostgreSQL integer range limits
    _INTEGER_MIN = -2147483648
    _INTEGER_MAX = 2147483647
    _BIGINT_MIN = -9223372036854775808
    _BIGINT_MAX = 9223372036854775807

    # Minimum datetime used as a permissive default for non-nullable datetime columns
    _MIN_DATETIME = datetime.datetime(1, 1, 1, 0, 0, 0)
    _MIN_DATE = datetime.date(1, 1, 1)

    @staticmethod
    def _get_integer_range(data_type: str | None) -> tuple[int, int] | None:
        """Get the valid integer range for the given data type.

        Args:
            data_type: Data type string, e.g. 'integer', 'bigint'

        Returns:
            (min, max) tuple, or None if not an integer type
        """
        if data_type is None:
            return None
        dt_lower = data_type.lower().strip()
        if dt_lower in ("integer", "int"):
            return (DatabaseConnection._INTEGER_MIN, DatabaseConnection._INTEGER_MAX)
        if dt_lower == "bigint":
            return (DatabaseConnection._BIGINT_MIN, DatabaseConnection._BIGINT_MAX)
        return None

    @staticmethod
    def _is_datetime_type(data_type: str | None) -> bool:
        """Check if the data type is a date or datetime type.

        Args:
            data_type: Data type string

        Returns:
            True if data_type is date, datetime, or timestamp
        """
        if data_type is None:
            return False
        return is_temporal(data_type)

    @staticmethod
    def _is_boolean_type(data_type: str | None) -> bool:
        """Check if the data type is a boolean type.

        Args:
            data_type: Data type string

        Returns:
            True if data_type is boolean or bool
        """
        if data_type is None:
            return False
        return data_type.lower().strip() in ("boolean", "bool")

    @staticmethod
    def _convert_to_boolean(value: Any) -> bool | None:
        """Convert a value to a boolean.

        Recognizes common boolean patterns:
        - true/false, TRUE/FALSE, True/False → True/False
        - yes/no, YES/NO, Yes/No, y/n, Y/N → True/False
        - 1/0 → True/False
        - active/inactive, ACTIVE/INACTIVE → True/False
        - enabled/disabled, ENABLED/DISABLED → True/False

        Args:
            value: The value to convert

        Returns:
            True, False, or None if value is empty/null
        """
        if value is None or value == "":
            return None

        value_str = str(value).strip().lower()

        true_values = {
            "true",
            "yes",
            "y",
            "1",
            "active",
            "enabled",
        }
        false_values = {
            "false",
            "no",
            "n",
            "0",
            "inactive",
            "disabled",
        }

        if value_str in true_values:
            return True
        if value_str in false_values:
            return False

        # If we reach here, it's not a recognized boolean value
        return None

    @staticmethod
    def _is_empty_datetime_value(value: Any) -> bool:
        """Check if a value represents an empty/null datetime.

        Args:
            value: The value to check

        Returns:
            True if the value is None, empty string, or whitespace-only string
        """
        if value is None:
            return True
        return isinstance(value, str) and value.strip() == ""

    @staticmethod
    def _get_default_value(data_type: str | None) -> Any:
        """Get the permissive default value for a non-nullable column.

        Args:
            data_type: The configured data type

        Returns:
            0 for integer/numeric types, False for boolean, min datetime for date/datetime types,
            empty string for text/string types
        """
        if data_type is None:
            return ""
        dt_lower = data_type.lower().strip()
        if dt_lower in ("integer", "int", "bigint"):
            return 0
        if dt_lower in ("float", "double"):
            return 0.0
        if dt_lower in ("boolean", "bool"):
            return False
        if dt_lower == "date":
            return DatabaseConnection._MIN_DATE
        if dt_lower in ("datetime", "timestamp"):
            return DatabaseConnection._MIN_DATETIME
        if dt_lower == "timestamptz":
            return DatabaseConnection._MIN_DATETIME.replace(tzinfo=datetime.timezone.utc)
        if dt_lower == "time":
            return datetime.time()
        if dt_lower == "timetz":
            return datetime.time(tzinfo=datetime.timezone.utc)
        return ""

    def _validate_and_fix_row(
        self,
        row_data: dict[str, Any],
        sync_columns: list[Any],
        job: CrumpJob,
        csv_row: dict[str, Any],
        warning_counts: dict[str, int] | None = None,
        row_number: int | None = None,
    ) -> dict[str, Any] | None:
        """Validate a transformed row and apply failure_mode rules.

        Handles:
        - Missing nullable fields → NULL (both modes)
        - Missing non-nullable fields → skip row (STRICT), default value (PERMISSIVE)
        - Blank numeric/boolean fields → handled as missing fields
        - String exceeding varchar limit → skip row (STRICT), truncate (PERMISSIVE)
        - Integer out of range → skip row (STRICT), NULL if nullable else skip (PERMISSIVE)
        - Empty/null datetime → NULL if nullable, min datetime (PERMISSIVE), skip (STRICT)

        Instead of logging per-row warnings, increments counts in warning_counts
        so that a grouped summary can be emitted once after all rows are processed.

        Args:
            row_data: The transformed row data (db_column → value)
            sync_columns: List of ColumnMapping objects
            job: CrumpJob configuration
            csv_row: The original CSV row (for context in logging)
            warning_counts: Optional dict to accumulate warning counts by category.
                If None, warnings are logged individually (backwards compatible).

        Returns:
            The validated/fixed row_data dict, or None if the row should be skipped
        """
        failure_mode = job.failure_mode

        def _warn(key: str, msg: str) -> None:
            """Record a warning: group into counts if available, else log directly."""
            if warning_counts is not None:
                warning_counts[key] = warning_counts.get(key, 0) + 1
            else:
                logger.warning(msg)

        validation_columns = list(sync_columns)
        if job.filename_to_column:
            validation_columns.extend(
                ColumnMapping(
                    None, col.db_column, col.data_type, datetime_format=col.datetime_format
                )
                for col in job.filename_to_column.columns.values()
            )
        for col_mapping in validation_columns:
            db_col = col_mapping.db_column

            # Determine if this column's value is missing from the CSV
            # A value is "missing" if:
            #   - The db_col key is absent from row_data, OR
            #   - The value is None (set by apply_row_transformations for missing CSV cols), OR
            #   - The CSV column was not present in the original row (empty string artifact)
            value = row_data.get(db_col)
            is_missing = (
                db_col not in row_data
                or value is None
                or (
                    isinstance(value, str)
                    and not value.strip()
                    and col_mapping.data_type is not None
                    and col_mapping.data_type.lower().strip()
                    in ("integer", "int", "bigint", "float", "double", "boolean", "bool")
                )
                or (
                    value == ""
                    and col_mapping.csv_column is not None
                    and col_mapping.csv_column not in csv_row
                )
            )

            if is_missing:
                if col_mapping.nullable is False:
                    # Non-nullable field missing
                    if failure_mode == FailureMode.STRICT:
                        _warn(
                            f"skip:missing_non_nullable:{db_col}",
                            f"STRICT mode: Skipping row - missing non-nullable field '{db_col}'",
                        )
                        return None
                    else:
                        # PERMISSIVE: use default value
                        default = self._get_default_value(col_mapping.data_type)
                        _warn(
                            f"fix:default_for_missing:{db_col}:{default!r}",
                            f"PERMISSIVE mode: Using default value {default!r} "
                            f"for missing non-nullable field '{db_col}'",
                        )
                        row_data[db_col] = default
                else:
                    # Nullable or unspecified → NULL
                    row_data[db_col] = None

            # Check varchar limit
            varchar_limit = self._get_varchar_limit(col_mapping.data_type)
            if varchar_limit is not None and db_col in row_data and row_data[db_col] is not None:
                str_value = str(row_data[db_col])
                if len(str_value) > varchar_limit:
                    if failure_mode == FailureMode.STRICT:
                        _warn(
                            f"skip:varchar_exceeded:{db_col}:{varchar_limit}",
                            f"STRICT mode: Skipping row - value for '{db_col}' "
                            f"exceeds varchar({varchar_limit}) limit "
                            f"(length {len(str_value)})",
                        )
                        return None
                    else:
                        # PERMISSIVE: truncate
                        _warn(
                            f"fix:varchar_truncated:{db_col}:{varchar_limit}",
                            f"PERMISSIVE mode: Truncating value for '{db_col}' "
                            f"from {len(str_value)} to {varchar_limit} characters",
                        )
                        row_data[db_col] = str_value[:varchar_limit]

            # Convert boolean values
            if (
                self._is_boolean_type(col_mapping.data_type)
                and db_col in row_data
                and row_data[db_col] is not None
                and row_data[db_col] != ""
            ):
                bool_value = self._convert_to_boolean(row_data[db_col])
                if bool_value is None:
                    # Invalid boolean value
                    if failure_mode == FailureMode.STRICT:
                        _warn(
                            f"skip:invalid_boolean:{db_col}",
                            f"STRICT mode: Skipping row - invalid boolean value "
                            f"'{row_data[db_col]}' for '{db_col}'",
                        )
                        return None
                    else:
                        # PERMISSIVE: use NULL if nullable, otherwise False as default
                        if col_mapping.nullable is not False:
                            _warn(
                                f"fix:invalid_boolean_null:{db_col}",
                                f"PERMISSIVE mode: Setting '{db_col}' to NULL - "
                                f"invalid boolean value '{row_data[db_col]}'",
                            )
                            row_data[db_col] = None
                        else:
                            _warn(
                                f"fix:invalid_boolean_false:{db_col}",
                                f"PERMISSIVE mode: Setting '{db_col}' to False - "
                                f"invalid boolean value '{row_data[db_col]}'",
                            )
                            row_data[db_col] = False
                else:
                    row_data[db_col] = bool_value

            # Check integer range
            int_range = self._get_integer_range(col_mapping.data_type)
            if int_range is not None and db_col in row_data and row_data[db_col] is not None:
                try:
                    int_value = int(row_data[db_col])
                except (ValueError, TypeError):
                    int_value = None

                if int_value is not None and (int_value < int_range[0] or int_value > int_range[1]):
                    type_name = col_mapping.data_type or "integer"
                    if failure_mode == FailureMode.STRICT:
                        _warn(
                            f"skip:int_out_of_range:{db_col}:{type_name}",
                            f"STRICT mode: Skipping row - value {int_value} for "
                            f"'{db_col}' is out of {type_name} range "
                            f"[{int_range[0]}, {int_range[1]}]",
                        )
                        return None
                    else:
                        # PERMISSIVE: use NULL if nullable, otherwise skip
                        if col_mapping.nullable is not False:
                            _warn(
                                f"fix:int_range_null:{db_col}:{type_name}",
                                f"PERMISSIVE mode: Setting '{db_col}' to NULL - "
                                f"value {int_value} is out of {type_name} range",
                            )
                            row_data[db_col] = None
                        else:
                            _warn(
                                f"skip:int_range_non_nullable:{db_col}:{type_name}",
                                f"PERMISSIVE mode: Skipping row - value {int_value} "
                                f"for non-nullable '{db_col}' is out of {type_name} "
                                f"range and cannot be set to NULL",
                            )
                            return None

            # Check datetime empty/null values
            if (
                self._is_datetime_type(col_mapping.data_type)
                and db_col in row_data
                and self._is_empty_datetime_value(row_data[db_col])
            ):
                if col_mapping.nullable is not False:
                    row_data[db_col] = None
                elif failure_mode == FailureMode.STRICT:
                    _warn(
                        f"skip:empty_datetime:{db_col}",
                        f"STRICT mode: Skipping row - empty datetime value "
                        f"for non-nullable field '{db_col}'",
                    )
                    return None
                else:
                    # PERMISSIVE: use minimum datetime
                    default = self._get_default_value(col_mapping.data_type)
                    _warn(
                        f"fix:min_datetime:{db_col}:{default!r}",
                        f"PERMISSIVE mode: Using minimum datetime {default!r} "
                        f"for empty non-nullable field '{db_col}'",
                    )
                    row_data[db_col] = default

            if (
                is_temporal(col_mapping.data_type)
                and db_col in row_data
                and row_data[db_col] is not None
            ):
                try:
                    row_data[db_col] = parse_temporal(
                        row_data[db_col], col_mapping.data_type, col_mapping.datetime_format
                    )
                except (ValueError, OverflowError) as exc:
                    location = f" at selected row {row_number}" if row_number is not None else ""
                    message = f"Invalid temporal value for column '{db_col}'{location}: {exc}"
                    # Keep counts grouped but emit one actionable diagnostic per category.
                    action = (
                        "fix"
                        if failure_mode == FailureMode.PERMISSIVE
                        and col_mapping.nullable is not False
                        else "skip"
                    )
                    key = f"{action}:invalid_temporal:{db_col}"
                    if warning_counts is not None and key not in warning_counts:
                        logger.warning(message)
                    _warn(key, message)
                    if action == "fix":
                        row_data[db_col] = None
                    else:
                        return None

        return row_data

    @staticmethod
    def _log_validation_summary(warning_counts: dict[str, int]) -> None:
        """Emit grouped summary log messages for validation warnings.

        Each unique warning category is logged once with a count of how many
        rows were affected, instead of one message per row.

        Args:
            warning_counts: Dict mapping warning category keys to counts.
                Keys use the format "action:reason:column[:extra]".
        """
        if not warning_counts:
            return

        for key, count in sorted(warning_counts.items()):
            parts = key.split(":")
            action = parts[0]  # "skip" or "fix"
            reason = parts[1] if len(parts) > 1 else ""
            col = parts[2] if len(parts) > 2 else ""
            extra = ":".join(parts[3:]) if len(parts) > 3 else ""
            rows_word = "row" if count == 1 else "rows"

            if reason == "invalid_temporal":
                operation = "Set to NULL" if action == "fix" else "Skipped"
                msg = f"{operation} {count} {rows_word} - invalid temporal value for '{col}'"
            elif action == "skip" and reason == "missing_non_nullable":
                msg = (
                    f"STRICT mode: Skipped {count} {rows_word} — missing non-nullable field '{col}'"
                )
            elif action == "fix" and reason == "default_for_missing":
                msg = (
                    f"PERMISSIVE mode: Used default value {extra} for {count} "
                    f"{rows_word} — missing non-nullable field '{col}'"
                )
            elif action == "skip" and reason == "varchar_exceeded":
                msg = (
                    f"STRICT mode: Skipped {count} {rows_word} — "
                    f"value for '{col}' exceeds varchar({extra}) limit"
                )
            elif action == "fix" and reason == "varchar_truncated":
                msg = (
                    f"PERMISSIVE mode: Truncated {count} {rows_word} — "
                    f"value for '{col}' exceeded varchar({extra}) limit"
                )
            elif action == "skip" and reason == "int_out_of_range":
                msg = (
                    f"STRICT mode: Skipped {count} {rows_word} — "
                    f"value for '{col}' out of {extra} range"
                )
            elif action == "fix" and reason == "int_range_null":
                msg = (
                    f"PERMISSIVE mode: Set '{col}' to NULL for {count} "
                    f"{rows_word} — value out of {extra} range"
                )
            elif action == "skip" and reason == "int_range_non_nullable":
                msg = (
                    f"PERMISSIVE mode: Skipped {count} {rows_word} — "
                    f"value for non-nullable '{col}' out of {extra} range"
                )
            elif action == "skip" and reason == "empty_datetime":
                msg = (
                    f"STRICT mode: Skipped {count} {rows_word} — "
                    f"empty datetime value for non-nullable field '{col}'"
                )
            elif action == "fix" and reason == "min_datetime":
                msg = (
                    f"PERMISSIVE mode: Used minimum datetime for {count} "
                    f"{rows_word} — empty non-nullable field '{col}'"
                )
            elif action == "skip" and reason == "invalid_boolean":
                msg = (
                    f"STRICT mode: Skipped {count} {rows_word} — "
                    f"invalid boolean value for field '{col}'"
                )
            elif action == "fix" and reason == "invalid_boolean_null":
                msg = (
                    f"PERMISSIVE mode: Set '{col}' to NULL for {count} "
                    f"{rows_word} — invalid boolean value"
                )
            elif action == "fix" and reason == "invalid_boolean_false":
                msg = (
                    f"PERMISSIVE mode: Set '{col}' to False for {count} "
                    f"{rows_word} — invalid boolean value"
                )
            else:
                msg = f"Validation: {key} ({count} {rows_word})"

            logger.warning(msg)

    def _iter_validated_rows(
        self,
        reader: Any,
        job: CrumpJob,
        sync_columns: list[Any],
        filename_values: Mapping[str, str | None] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Use identical selection, transformation and validation in preview and sync."""
        rows_synced = 0
        rows_skipped = 0
        warning_counts: dict[str, int] = defaultdict(int)
        computed_temporals = [
            col
            for col in sync_columns
            if (col.function or col.expression)
            and is_temporal(col.data_type)
            and col.datetime_format is None
        ]
        computed_formats: dict[str, set[str]] = {col.db_column: set() for col in computed_temporals}
        if job.sample_percentage is not None and job.sample_percentage < 100:
            all_rows = list(reader)
            rows = (
                row
                for index, row in enumerate(all_rows)
                if self._should_include_row(index, len(all_rows), job.sample_percentage)
            )
        else:
            rows = iter(reader)
        for row_number, row in enumerate(rows, 1):
            row_data = apply_row_transformations(
                row, sync_columns, job.filename_to_column, filename_values, parse_temporals=False
            )
            for col in computed_temporals:
                value = row_data.get(col.db_column)
                if value is not None and str(value).strip():
                    try:
                        computed_formats[col.db_column].add(parse_automatic(str(value)).format)
                    except ValueError:
                        continue
            validated = self._validate_and_fix_row(
                row_data, sync_columns, job, row, warning_counts, row_number
            )
            if validated is None:
                rows_skipped += 1
                continue
            rows_synced += 1
            yield validated
        for col in computed_temporals:
            self._log_parser_formats(
                reader.file_path,
                col,
                computed_formats[col.db_column],
                col.csv_column or col.db_column,
            )
        self._log_validation_summary(warning_counts)
        if rows_skipped:
            logger.warning(f"Skipped {rows_skipped} rows due to validation failures")
        if job.failure_mode == FailureMode.STRICT and rows_skipped and not rows_synced:
            raise ValueError(
                f"STRICT mode: All {rows_skipped} row(s) were rejected due to "
                f"validation failures. No data was imported into '{job.target_table}'."
            )

    def _process_tabular_rows(
        self,
        reader: Any,
        job: CrumpJob,
        sync_columns: list[Any],
        primary_keys: list[str],
        filename_values: Mapping[str, str | None] | None = None,
    ) -> tuple[int, set[tuple]]:
        """Validate tabular rows and upsert them into the database.

        Args:
            reader: Tabular file reader (DictReader interface)
            job: CrumpJob configuration
            sync_columns: List of ColumnMapping objects
            primary_keys: List of primary key column names
            filename_values: Optional dict of values extracted from filename

        Returns:
            Tuple of (rows_synced, synced_ids) where synced_ids are tuples of ID values
        """
        rows_synced = 0
        synced_ids: set[tuple] = set()
        for validated in self._iter_validated_rows(reader, job, sync_columns, filename_values):
            self.upsert_row(job.target_table, primary_keys, validated)
            synced_ids.add(tuple(validated[key] for key in primary_keys))
            rows_synced += 1

        return rows_synced, synced_ids

    def _count_and_track_tabular_rows(
        self,
        file_path: Path,
        job: CrumpJob,
        sync_columns: list[Any],
        filename_values: Mapping[str, str | None] | None = None,
    ) -> tuple[int, set[tuple]]:
        """Count CSV rows and track synced IDs without database operations.

        This helper method processes the CSV to count rows and collect IDs that would be synced,
        which is shared logic between dry-run and actual sync operations.

        Args:
            file_path: Path to tabular file (CSV or Parquet)
            job: CrumpJob configuration
            sync_columns: List of ColumnMapping objects
            filename_values: Optional dict of values extracted from filename

        Returns:
            Tuple of (row_count, synced_ids) where synced_ids are tuples of ID values
        """
        row_count = 0
        synced_ids: set[tuple] = set()
        primary_keys = job.primary_keys

        file_format = _detect_file_format(file_path)

        with create_reader(file_path, file_format=file_format) as reader:
            for row_data in self._iter_validated_rows(reader, job, sync_columns, filename_values):
                synced_ids.add(tuple(row_data[key] for key in primary_keys))
                row_count += 1

        return row_count, synced_ids

    @classmethod
    def _resolve_temporal_mapping(
        cls,
        file_path: Path,
        mapping: ColumnMapping | FilenameColumnMapping,
        inference: TemporalInference,
        source: str,
    ) -> None:
        if mapping.data_type is None:
            inferred, _ = inference.result()
            if inferred is None:
                if inference.has_submicrosecond_value:
                    logger.warning(
                        f"{file_path.name}: '{source}' retained as text: "
                        "sub-microsecond precision requires explicit text or "
                        "epoch-nanosecond storage"
                    )
                return
            mapping.data_type = inferred
        if not is_temporal(mapping.data_type) or mapping.datetime_format is not None:
            return
        cls._log_parser_formats(file_path, mapping, inference.formats, source)

    @staticmethod
    def _log_parser_formats(
        file_path: Path,
        mapping: ColumnMapping | FilenameColumnMapping,
        formats: set[str],
        source: str,
    ) -> None:
        logger.info(
            "%s: automatically parsing %s -> %s as %s using %s "
            "(numeric dates are year-first or day-first, never month-first).",
            file_path.name,
            source,
            mapping.db_column,
            mapping.data_type,
            ", ".join(sorted(formats))
            if formats
            else "common ISO/day-first formats (no valid values)",
        )

    def _existing_non_temporal_columns(self, table: str) -> set[str]:
        """Existing columns whose stored type is known not to be temporal.

        Untyped mappings onto these columns keep their raw values, so automatic
        inference never changes how data in an existing table is stored. SQLite
        stores temporal values as TEXT, so only its non-TEXT columns are known.
        """
        if not self.table_exists(table):
            return set()
        existing = self.get_existing_columns_with_types(table)
        if isinstance(self.backend, PostgreSQLBackend):
            return {
                name
                for name, sql_type in existing.items()
                if sql_type not in _POSTGRES_TEMPORAL_TYPES
            }
        return {name for name, sql_type in existing.items() if sql_type.lower() != "text"}

    def _resolve_temporal_columns(
        self, file_path: Path, table: str, columns: list[ColumnMapping]
    ) -> None:
        existing_non_temporal = self._existing_non_temporal_columns(table)
        candidates = [
            col
            for col in columns
            if col.datetime_format is None
            and (col.data_type is None or is_temporal(col.data_type))
            and not (col.data_type is None and col.db_column.lower() in existing_non_temporal)
            and not (col.function or col.expression)
        ]
        if not candidates:
            return
        inferences = {col.db_column: TemporalInference() for col in candidates}
        with create_reader(file_path, file_format=_detect_file_format(file_path)) as reader:
            for row in islice(reader, 1000):
                transformed = apply_row_transformations(row, candidates, parse_temporals=False)
                for col in candidates:
                    value = transformed.get(col.db_column)
                    if value is not None and str(value).strip():
                        inferences[col.db_column].add(str(value))
        for col in candidates:
            self._resolve_temporal_mapping(
                file_path, col, inferences[col.db_column], col.csv_column or col.db_column
            )

    def _resolve_filename_columns(
        self, file_path: Path, job: CrumpJob, filename_values: Mapping[str, str | None] | None
    ) -> CrumpJob:
        resolved = copy(job)
        if job.filename_to_column and filename_values:
            resolved.filename_to_column = copy(job.filename_to_column)
            copies = {name: copy(col) for name, col in job.filename_to_column.columns.items()}
            resolved.filename_to_column.columns = copies
            # Filename ID mappings are the same objects as the filename columns; keep them so.
            by_identity = {
                id(col): copies[name] for name, col in job.filename_to_column.columns.items()
            }
            resolved.id_mapping = [by_identity.get(id(col), col) for col in job.id_mapping]
            existing_non_temporal = self._existing_non_temporal_columns(job.target_table)
            for name, col in copies.items():
                if col.data_type is None and col.db_column.lower() in existing_non_temporal:
                    continue
                value = filename_values.get(name)
                if value is not None:
                    inference = TemporalInference()
                    inference.add(value)
                    self._resolve_temporal_mapping(file_path, col, inference, f"filename[{name}]")
        return resolved

    def _filename_delete_values(
        self, job: CrumpJob, filename_values: Mapping[str, str | None]
    ) -> dict[str, Any]:
        """Cleanup filter values, validated and normalised exactly as inserted values are.

        Filename ID values and cleanup values are checked with the strict row validation,
        so a value that would be truncated, nulled or rejected on insert fails before any
        writes instead of producing a key or filter that can never match. Only columns
        marked ``use_to_delete_old_rows`` become filters; filename ID values are checked
        but do not narrow cleanup.

        Older versions stored filename values as extracted (e.g. ``20240229``), so where
        a column can still hold that spelling (any SQLite column, or a PostgreSQL text
        column) the raw value is matched as well, as a ``(normalised, raw)`` tuple.
        """
        if not job.filename_to_column:
            return {}
        keys = {col.name: col for col in job.filename_key_columns}
        cleanup = {
            name: col
            for name, col in job.filename_to_column.columns.items()
            if col.use_to_delete_old_rows and (keys or name in filename_values)
        }
        checked = {**cleanup, **keys}
        if not checked:
            return {}
        strict_job = copy(job)
        strict_job.failure_mode = FailureMode.STRICT
        strict_job.filename_to_column = copy(job.filename_to_column)
        strict_job.filename_to_column.columns = checked
        raw = {col.db_column: filename_values.get(name) for name, col in checked.items()}
        problems: dict[str, int] = {}
        validated = self._validate_and_fix_row(dict(raw), [], strict_job, {}, problems)
        if validated is not None:
            # Row validation leaves malformed numbers for the database to reject, which
            # would only happen after schema changes (or never, in SQLite).
            for col in checked.values():
                numeric = (
                    int
                    if self._get_integer_range(col.data_type)
                    else float
                    if (col.data_type or "").lower().strip() in ("float", "double")
                    else None
                )
                value = validated.get(col.db_column)
                if numeric is None or value is None:
                    continue
                try:
                    numeric(str(value).strip())
                except ValueError:
                    problems[f"skip:invalid_{numeric.__name__}:{col.db_column}"] = 1
                    validated = None
                    break
        if validated is None or any(validated.get(col) is None for col in raw):
            details = ", ".join(key.removeprefix("skip:") for key in problems) or "empty value"
            kind = "cleanup" if cleanup else "ID"
            raise ValueError(
                f"Filename {kind} values {raw} are not valid for their configured types "
                f"({details}); refusing to sync or delete records"
            )
        if not cleanup:
            return {}

        existing = (
            self.get_existing_columns_with_types(job.target_table)
            if self.table_exists(job.target_table)
            else {}
        )
        is_sqlite = not isinstance(self.backend, PostgreSQLBackend)
        values: dict[str, Any] = {}
        for col in cleanup.values():
            column = col.db_column
            raw_value = raw[column]
            value = validated[column]
            assert raw_value is not None
            stored_type = existing.get(column.lower(), "").lower()
            can_hold_raw = stored_type and (
                is_sqlite or stored_type == "text" or stored_type.startswith("varchar")
            )
            if can_hold_raw and str(value) != raw_value:
                values[column] = (value, raw_value)
            else:
                values[column] = value
        return values

    def _check_legacy_temporal_keys(
        self, table: str, columns: list[ColumnMapping], primary_keys: set[str]
    ) -> None:
        """Refuse to sync when existing text-stored temporal keys are not canonical.

        Upserts match keys by value, so rewriting ``20240229`` as ``2024-02-29`` would
        insert duplicates instead of updating the existing rows.
        """
        if not self.table_exists(table):
            return
        existing = self.get_existing_columns_with_types(table)
        backend = self.backend
        assert backend is not None
        for col in columns:
            if col.db_column not in primary_keys or not is_temporal(col.data_type):
                continue
            assert col.data_type is not None
            stored_type = existing.get(col.db_column.lower(), "").lower()
            if not (stored_type == "text" or stored_type.startswith("varchar")):
                continue
            pattern = CANONICAL_PATTERNS[col.data_type.lower().strip()]
            if isinstance(backend, PostgreSQLBackend):
                query = sql.SQL(
                    "SELECT {col} FROM {table} WHERE {col} IS NOT NULL AND {col} !~ %s LIMIT 1"
                ).format(col=sql.Identifier(col.db_column), table=sql.Identifier(table))
                rows = backend.fetchall(query.as_string(backend.conn), (pattern,))
            else:
                rows = backend.fetchall(
                    f'SELECT "{col.db_column}" FROM "{table}" '
                    f'WHERE "{col.db_column}" IS NOT NULL '
                    f'AND NOT "{col.db_column}" REGEXP ? LIMIT 1',
                    (pattern,),
                )
            if rows:
                raise ValueError(
                    f"Primary key column '{col.db_column}' in '{table}' holds {rows[0][0]!r}, "
                    f"which is not in canonical {col.data_type} form; syncing would duplicate "
                    "rows. Migrate the existing keys explicitly before syncing."
                )

    def _check_temporal_schema(self, table: str, definitions: dict[str, str]) -> None:
        """Do not let PostgreSQL silently discard offsets on an existing naive column."""
        if not isinstance(self.backend, PostgreSQLBackend) or not self.table_exists(table):
            return
        existing = self.get_existing_columns_with_types(table)
        for column, definition in definitions.items():
            old_type = existing.get(column.lower(), "")
            new_type = definition.lower().split(" not null")[0].split(" null")[0]
            new_type = {
                "timestamp": "timestamp without time zone",
                "time": "time without time zone",
            }.get(new_type, new_type)
            temporal_sql_types = _POSTGRES_TEMPORAL_TYPES
            if old_type in temporal_sql_types and new_type not in temporal_sql_types:
                raise ValueError(
                    f"Column '{column}' in '{table}' is temporal but the incoming mapping "
                    "is non-temporal; migrate it explicitly before syncing"
                )
            if (
                old_type in temporal_sql_types
                and new_type in temporal_sql_types
                and old_type != new_type
            ):
                raise ValueError(
                    f"Column '{column}' in '{table}' has incompatible temporal/timezone semantics; "
                    "migrate it explicitly before syncing"
                )

    def _prepare_sync(
        self, file_path: Path, job: CrumpJob
    ) -> tuple[list[ColumnMapping], dict[str, str]]:
        """Prepare for sync by validating CSV and building schema definitions.

        Args:
            file_path: Path to tabular file (CSV or Parquet)
            job: CrumpJob configuration

        Returns:
            Tuple of (sync_columns, columns_def)

        Raises:
            FileNotFoundError: If CSV file doesn't exist
            ValueError: If CSV is invalid or columns don't match
        """
        if not file_path.exists():
            raise FileNotFoundError(f"File not found: {file_path}")

        file_format = _detect_file_format(file_path)

        with create_reader(file_path, file_format=file_format) as reader:
            if not reader.fieldnames:
                raise ValueError("File has no columns")
            csv_columns = set(reader.fieldnames)

        # Validate and determine columns to sync
        id_csv_columns = self._validate_id_columns(job, csv_columns)
        sync_columns = [
            copy(col) for col in self._determine_sync_columns(job, csv_columns, id_csv_columns)
        ]
        primary_keys = set(job.primary_keys)
        for col in sync_columns:
            if col.db_column in primary_keys:
                col.nullable = False
        self._resolve_temporal_columns(file_path, job.target_table, sync_columns)
        self._check_legacy_temporal_keys(
            job.target_table, [*sync_columns, *job.filename_key_columns], primary_keys
        )

        # Build schema definitions
        columns_def = self._build_column_definitions(sync_columns, job)
        self._check_temporal_schema(job.target_table, columns_def)

        return sync_columns, columns_def

    @staticmethod
    def _resolve_filename_keys(
        file_path: Path, job: CrumpJob, filename_values: Mapping[str, str | None] | None
    ) -> Mapping[str, str | None] | None:
        if job.filename_key_columns and job.filename_to_column:
            if filename_values is None:
                filename_values = job.filename_to_column.extract_values_from_filename(file_path)
            job.validate_filename_keys(file_path, filename_values)
        return filename_values

    def _check_target_key(self, job: CrumpJob) -> bool:
        """Check target existence and reject incompatible keys before schema changes."""
        if not job.filename_key_columns:
            return self.table_exists(job.target_table)
        if not self.backend:
            raise RuntimeError("Database connection not established")
        existing_key = self.backend.get_primary_key(job.target_table)
        expected_key = set(job.primary_keys)
        if isinstance(self.backend, SQLiteBackend):
            expected_key = {col.lower() for col in expected_key}
        if existing_key is not None and existing_key != expected_key:
            raise ValueError(
                f"Table '{job.target_table}' has an incompatible primary key. "
                f"Migrate it to ({', '.join(job.primary_keys)}) or choose a new target table."
            )
        return existing_key is not None

    def sync_tabular_file_dry_run(
        self,
        file_path: Path,
        job: CrumpJob,
        filename_values: Mapping[str, str | None] | None = None,
    ) -> DryRunSummary:
        """Simulate syncing a CSV file without making database changes.

        Args:
            file_path: Path to tabular file (CSV or Parquet)
            job: CrumpJob configuration
            filename_values: Optional dict of values extracted from filename

        Returns:
            DryRunSummary with details of what would be changed

        Raises:
            FileNotFoundError: If CSV file doesn't exist
            ValueError: If CSV is invalid or columns don't match
        """
        filename_values = self._resolve_filename_keys(file_path, job, filename_values)
        job = self._resolve_filename_columns(file_path, job, filename_values)
        summary = DryRunSummary()
        summary.table_name = job.target_table

        # Check the key and what schema changes would be made
        summary.table_exists = self._check_target_key(job)
        delete_key_values = self._filename_delete_values(job, filename_values or {})

        # Prepare sync (validates CSV and builds schema)
        sync_columns, columns_def = self._prepare_sync(file_path, job)

        if summary.table_exists:
            # Check for new columns
            existing_columns = self.get_existing_columns(job.target_table)
            for col_name, col_type in columns_def.items():
                if col_name.lower() not in existing_columns:
                    summary.new_columns.append((col_name, col_type))

            # Check for new indexes
            if job.indexes:
                existing_indexes = self.get_existing_indexes(job.target_table)
                for index in job.indexes:
                    if index.name.lower() not in existing_indexes:
                        summary.new_indexes.append(index.name)

        # Count rows and track IDs that would be synced
        # NOTE: This counts all CSV rows, even if they match existing data.
        # A more accurate implementation would query existing data and compare,
        # but that would be expensive for large datasets. For now, we report
        # the upper bound of rows that could be updated.
        # If there are new columns, all rows will need updating regardless.
        summary.rows_to_sync, synced_ids = self._count_and_track_tabular_rows(
            file_path, job, sync_columns, filename_values
        )

        # Count stale records that would be deleted
        if delete_key_values and summary.table_exists:
            if self._deletes_on_zero_rows(job, file_path, synced_ids):
                summary.rows_to_delete = self.count_matching_records(
                    job.target_table, delete_key_values
                )
            else:
                summary.rows_to_delete = self.count_stale_records_compound(
                    job.target_table, job.primary_keys, delete_key_values, synced_ids
                )

        return summary

    def sync_tabular_file(
        self,
        file_path: Path,
        job: CrumpJob,
        filename_values: Mapping[str, str | None] | None = None,
        enable_history: bool = False,
    ) -> int:
        """Sync a CSV file to the database using job configuration.

        Args:
            file_path: Path to tabular file (CSV or Parquet)
            job: CrumpJob configuration
            filename_values: Optional dict of values extracted from filename
            enable_history: Whether to record sync history

        Returns:
            Number of rows synced

        Raises:
            FileNotFoundError: If CSV file doesn't exist
            ValueError: If CSV is invalid or columns don't match
        """
        from crump.history import get_utc_now, record_sync_history

        # Track timing if history is enabled
        start_time = get_utc_now() if enable_history else None
        rows_deleted = 0
        schema_changed = False
        error_message: str | None = None
        success = False

        try:
            filename_values = self._resolve_filename_keys(file_path, job, filename_values)
            job = self._resolve_filename_columns(file_path, job, filename_values)
            # Reject an incompatible existing key before validating or changing anything
            self._check_target_key(job)
            delete_key_values = self._filename_delete_values(job, filename_values or {})
            # Prepare sync (validates CSV and builds schema)
            sync_columns, columns_def = self._prepare_sync(file_path, job)

            # Build schema and setup table
            primary_keys = job.primary_keys
            logger.debug(f"Primary keys for table {job.target_table}: {primary_keys}")
            schema_changed = self._setup_table_schema(job, columns_def, primary_keys)

            # Process rows
            file_format = _detect_file_format(file_path)
            with create_reader(file_path, file_format=file_format) as reader:
                rows_synced, synced_ids = self._process_tabular_rows(
                    reader, job, sync_columns, primary_keys, filename_values
                )

            # Clean up stale records
            if delete_key_values:
                if self._deletes_on_zero_rows(job, file_path, synced_ids):
                    rows_deleted = self.delete_matching_records(job.target_table, delete_key_values)
                else:
                    rows_deleted = self.delete_stale_records_compound(
                        job.target_table, primary_keys, delete_key_values, synced_ids
                    )

            success = True
            return rows_synced

        except Exception as e:
            error_message = str(e)
            if self.backend:
                self.backend.rollback()
            raise

        finally:
            # Record history if enabled and we have a backend
            if enable_history and self.backend and start_time:
                end_time = get_utc_now()
                # If sync failed, rows_synced might not be set
                final_rows_synced = rows_synced if success else 0
                try:
                    record_sync_history(
                        backend=self.backend,
                        file_path=file_path,
                        table_name=job.target_table,
                        rows_upserted=final_rows_synced,
                        rows_deleted=rows_deleted,
                        schema_changed=schema_changed,
                        start_time=start_time,
                        end_time=end_time,
                        success=success,
                        error=error_message,
                    )
                except Exception as hist_error:
                    # Don't fail the sync if history recording fails
                    logger.warning(f"Failed to record sync history: {hist_error}")


def sync_file_to_db(
    file_path: Path,
    job: CrumpJob,
    db_connection_string: str,
    filename_values: Mapping[str, str | None] | None = None,
    enable_history: bool = False,
) -> int:
    """Sync a tabular file (CSV or Parquet) to database.

    Args:
        file_path: Path to the tabular file (CSV or Parquet)
        job: CrumpJob configuration
        db_connection_string: Database connection string (PostgreSQL or SQLite)
        filename_values: Optional dict of values extracted from filename
        enable_history: Whether to record sync history

    Returns:
        Number of rows synced
    """
    with DatabaseConnection(db_connection_string) as db:
        return db.sync_tabular_file(file_path, job, filename_values, enable_history)


def sync_file_to_db_dry_run(
    file_path: Path,
    job: CrumpJob,
    db_connection_string: str,
    filename_values: Mapping[str, str | None] | None = None,
) -> DryRunSummary:
    """Simulate syncing a tabular file without making database changes.

    Args:
        file_path: Path to the tabular file (CSV or Parquet)
        job: CrumpJob configuration
        db_connection_string: Database connection string
        filename_values: Optional dict of values extracted from filename

    Returns:
        DryRunSummary with details of what would be changed
    """
    with DatabaseConnection(db_connection_string) as db:
        return db.sync_tabular_file_dry_run(file_path, job, filename_values)


# Backward compatibility aliases
