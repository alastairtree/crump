# Changelog

## 0.10.1

- Treat empty and whitespace-only numeric and boolean fields as missing values:
  insert NULL for nullable fields, skip non-nullable fields in strict mode, or
  use their type's default in permissive mode. This prevents PostgreSQL errors
  such as `invalid input syntax for type double precision: ""`.
- Roll back failed sync transactions before recording history, so PostgreSQL can
  save the original error in `_crump_history` rather than failing with
  `current transaction is aborted`.

## 0.10.0

### Added

- Automatic date and time detection. See [Dates and Times](date-and-time.md).
- `time`, `timetz` and `timestamptz` column types.
- Optional `datetime_format` (Python `strptime` format) on columns, primary keys and
  filename mappings.
- Filename values can be part of a compound primary key: reference a filename
  placeholder from `id_mapping` with `{source: filename}`; the placeholder needs no
  `columns` entry. Upserts use the full key; stale-row cleanup still uses only the
  columns marked `use_to_delete_old_rows`. See
  [Compound Key with Filename Values](configuration.md#compound-key-with-filename-values).
- `zero_row_files_used_to_delete_old_rows` on `filename_to_column` (default `false`):
  when `true`, a file with no data rows deletes every row matching its
  `use_to_delete_old_rows` values. See [Automatic Cleanup](configuration.md#automatic-cleanup).

### Upgrading

- Columns without a `type` may now be detected as dates or times. Existing non-temporal
  columns (e.g. PostgreSQL `TEXT` or `BIGINT`) are left as they are and keep raw values.
- `03/04/2024` always means 3 April; US month-first dates need an explicit
  `datetime_format` such as `%m/%d/%Y`.
- Crump refuses to change an existing PostgreSQL temporal column's type or timezone
  handling; migrate it explicitly.
- Date/time primary keys are stored in one canonical form. If an existing text key
  column (e.g. SQLite) holds another spelling such as `20240229`, sync stops before
  writing so rows are not duplicated; migrate the keys first.
- An invalid or missing filename key value stops the sync before anything is written.
- Crump never changes an existing table's primary key; a sync whose key does not match
  stops with an error.

## 0.9.0

- Accept common PostgreSQL connection string formats: `postgres://`, driver-qualified
  URLs such as `postgresql+psycopg://`, and libpq keyword/value and `service=` strings.
  Crump still uses psycopg 3 whatever driver suffix is given.

## 0.8.0

- Bounded CDF reads: `read_cdf_variables(..., max_records=N)` reads at most `N` records
  per variable, and reports unreadable variables through `skipped`.
- New public `read_cdf_global_attributes` and `group_variables_by_record_count`;
  `CDFVariable` and the CDF reading functions are exported from `crump`.
- Dependency updates (pygments, urllib3, certifi).

## Earlier versions

See the [GitHub releases](https://github.com/alastairtree/crump/releases).
