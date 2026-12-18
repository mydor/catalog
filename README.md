# catalog

## Backup a database

Run `./db-backup.py [-d BACKUP_DIR] [-c] [-v]` to dump the database into numbered
SQL files in `./backup`.  Connection settings crom from `DB_USER`, `DB_PASS`, 
`DB_HOST`, and `DB_PORT`; the target database defaults to `DB_NAME`.  Use `-c`
to create a "clean" backup with no user data saved.  Use `-v` for verbose output
about the backup

## Restore a database

Run `./db-restore.py [-d BACKUP_DIR] [-n DATABASE] [-f]` to replay the numbered
SQL files in `./database`. Connection settings come from `DB_USER`, `DB_PASS`,
`DB_HOST`, and `DB_PORT`; the target database defaults to `DB_NAME`. Use `-f`
to terminate existing connections before dropping the target database.
