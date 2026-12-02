# Runtime data

The application creates `batch.sqlite3` and `session.secret` in this directory
on first startup. Both files are local runtime state and are intentionally
excluded from Git.

To start a clean simulation, stop the server and choose a new database filename
in `config.json`. Deleting runtime files while the server is running is not
supported.
