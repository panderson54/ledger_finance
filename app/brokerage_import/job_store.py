"""
File-backed store for brokerage-import preview jobs, shared by every server worker.

The upload is parsed in a background thread of whichever worker received it, but
the browser's status polls and the later commit can land on a different worker
process (uvicorn/gunicorn run with --workers 2), so job state can't live in
process memory: an in-memory dict made roughly every other poll come back
"not found". Files live under the app's data/ directory, next to the database
that holds the same figures, and are deleted on commit or after JOB_TTL_SECONDS.
"""
import json
import logging
import os
import re
import time
import uuid

logger = logging.getLogger(__name__)

JOB_TTL_SECONDS = 3600
_JOB_ID_RE = re.compile(r'^[0-9a-f]{32}$')


class ImportJobStore:
    def __init__(self, directory: str):
        self.directory = directory

    def _path(self, job_id: str) -> str | None:
        # The id comes from the URL: refuse anything that isn't one of ours.
        if not isinstance(job_id, str) or not _JOB_ID_RE.match(job_id):
            return None
        return os.path.join(self.directory, f'{job_id}.json')

    def _write(self, path: str, data: dict) -> None:
        tmp = f'{path}.{os.getpid()}.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f)
        os.replace(tmp, path)  # atomic: a reader never sees a half-written file

    def create(self) -> str:
        os.makedirs(self.directory, mode=0o700, exist_ok=True)
        self.prune()
        job_id = uuid.uuid4().hex
        self._write(self._path(job_id), {'status': 'pending', 'created_at': time.time()})
        return job_id

    def get(self, job_id: str) -> dict | None:
        path = self._path(job_id)
        if path is None:
            return None
        try:
            with open(path, encoding='utf-8') as f:
                job = json.load(f)
        except FileNotFoundError:
            return None
        if time.time() - job.get('created_at', 0) > JOB_TTL_SECONDS:
            self.delete(job_id)
            return None
        return job

    def update(self, job_id: str, **fields) -> None:
        job = self.get(job_id)
        if job is None:
            raise KeyError(f'Import job {job_id} no longer exists')
        job.update(fields)
        self._write(self._path(job_id), job)

    def delete(self, job_id: str) -> None:
        path = self._path(job_id)
        if path is None:
            return
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

    def prune(self) -> None:
        cutoff = time.time() - JOB_TTL_SECONDS
        try:
            names = os.listdir(self.directory)
        except FileNotFoundError:
            return
        for name in names:
            path = os.path.join(self.directory, name)
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except OSError as e:
                logger.warning('Could not prune import job file %s: %s', name, e)
