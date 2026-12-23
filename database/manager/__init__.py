"""The database container's main process: runs QLever and owns all files in DATA_PATH.

    main.py      the HTTP API (FastAPI), used by the backend
    qlever.py    builds the index; starts, watches, replaces and stops qlever-server
    patches.py   single imports from the admin panel, stored as files
    jobs.py      long tasks in the background, one at a time

Start it with `python3 -m manager` from the database/ directory. Exactly one manager may
run per DATA_PATH, because it holds the QLever process and the job state in memory.
"""
