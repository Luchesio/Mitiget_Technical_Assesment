# Running the project on Windows

Gunicorn does not run on Windows (it depends on Unix process APIs), so locally we use
**Uvicorn**, which serves Django through its ASGI entry point (`config/asgi.py`). The Docker
image still uses Gunicorn on Linux. Both serve the same application.

## 1. Install the tools (once)

1. **Python 3.12 or 3.13** from python.org. On the first installer screen tick **"Add python.exe to PATH"**.
2. **PostgreSQL 16** with the EDB Windows installer (postgresql.org → Download → Windows).
   * Keep the components *PostgreSQL Server*, *pgAdmin 4* and *Command Line Tools*.
   * Choose a password for the `postgres` superuser and **write it down**.
   * Keep port **5432**. You can skip Stack Builder at the end.
3. **Git** from git-scm.com.

Optional: add `C:\Program Files\PostgreSQL\16\bin` to your PATH so `psql` works in any terminal
(Start → "Edit the system environment variables" → Environment Variables → Path → New).

## 2. Create the database and user (once)

Open **SQL Shell (psql)** from the Start menu. Press Enter to accept the defaults, then type the
`postgres` password. Run:

```sql
CREATE USER grc WITH PASSWORD 'grc' CREATEDB;
CREATE DATABASE grc OWNER grc;
\q
```

`CREATEDB` lets the test runner create its throw-away `test_grc` database.

*Prefer a GUI?* In pgAdmin: Servers → PostgreSQL 16 → right-click **Databases** → Query Tool, and
run the same two statements.

## 3. Get the code and install dependencies

In **PowerShell**:

```powershell
cd $HOME\Projects            # anywhere you like
git clone <your-repo-url> mitiget-audit-workflow
cd mitiget-audit-workflow

py -m venv .venv
.venv\Scripts\Activate.ps1   # if blocked: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
python -m pip install --upgrade pip
pip install -r requirements-dev.txt   # gunicorn is skipped automatically on Windows

Copy-Item .env.example .env
```

`.env` already points to `postgres://grc:grc@localhost:5432/grc`. Change it if you used other
credentials.

## 4. Create tables and demo data

```powershell
python manage.py migrate       # creates tables, PostgreSQL triggers and the Auditor/Audit Admin roles
python manage.py seed_demo     # Apex Holdings + Beta Bank, users, findings in every state
```

To start again from scratch: `python manage.py seed_demo --reset`.

## 5. Run the API

```powershell
uvicorn config.asgi:application --reload --port 8000
```

* Swagger UI: http://127.0.0.1:8000/api/docs/
* ReDoc: http://127.0.0.1:8000/api/redoc/
* Django admin (read-only for audit data): http://127.0.0.1:8000/admin/ (`admin` / `Admin@12345`)

`python manage.py runserver` also works for development.

To serve with several worker processes, like Gunicorn would, drop `--reload`:
`uvicorn config.asgi:application --workers 4 --port 8000`.

## 6. Run the tests and the race demo

```powershell
pytest                                  # 70 tests against PostgreSQL
python scripts/race_demo.py --rounds 3  # in a second terminal while the server runs
```

## 7. Look inside PostgreSQL (useful during the demo)

```powershell
psql -U grc -d grc
```

```sql
\dt                                   -- list tables
\d audit_finding                      -- columns, indexes, constraints, triggers
SELECT title, state, version FROM audit_finding;
SELECT sequence, event_type, from_state, to_state, left(hash, 12)
  FROM audit_findinghistory ORDER BY finding_id, sequence;

-- Show the database refusing an illegal jump (draft -> closed):
UPDATE audit_finding SET state = 'closed', version = version + 1 WHERE state = 'draft';
-- ERROR:  audit_finding: illegal state transition draft -> closed

-- Show the history refusing edits:
DELETE FROM audit_findinghistory;
-- ERROR:  audit_findinghistory is append-only: DELETE is not allowed
\q
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| `psql` is not recognized | Use "SQL Shell (psql)" from the Start menu, or add the PostgreSQL `bin` folder to PATH |
| `password authentication failed for user "grc"` | Check `DATABASE_URL` in `.env`; re-run step 2 |
| `permission denied to create database` when running pytest | In psql as `postgres`: `ALTER USER grc CREATEDB;` |
| `Activate.ps1 cannot be loaded` | `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, then reopen PowerShell |
| Port 5432 already in use | Another PostgreSQL is running; use its port in `DATABASE_URL` |
| Port 8000 already in use | `uvicorn config.asgi:application --port 8010` |

## Alternative: Docker Desktop

If you have Docker Desktop (with WSL 2), you can skip installing PostgreSQL:

```powershell
docker compose up --build
docker compose exec api python manage.py seed_demo
```

This runs PostgreSQL and the API under **Gunicorn** in Linux containers.
