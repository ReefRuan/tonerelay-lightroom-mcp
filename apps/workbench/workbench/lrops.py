"""Client for the lr-ops bridge service."""

from __future__ import annotations

import http.client
import json
import math
import os
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from lr_ops.configuration import active_store

DEFAULT_BASE = "http://127.0.0.1:17777"
DEFAULT_PROBE_TIMEOUT = 3.0
FAST_THUMBNAIL_UNAVAILABLE_MARKER = "TRLR_FAST_THUMBNAIL_UNAVAILABLE:"
_ENV_TOKEN = object()


class LrOpsError(RuntimeError):
    pass


class JobPending(LrOpsError):
    """An accepted job whose result still needs to be retrieved."""

    message = 'Job'

    def __init__(self, command, job_id, status):
        self.command, self.job_id, self.status = command, job_id, status
        super().__init__(f'{self.message} {job_id} ({command}) remains {status}; query this job, do not resubmit')


class JobWaitExpired(JobPending):
    message = 'Job wait timed out:'


class JobNotFound(LrOpsError):
    """The Bridge said it has no record of the requested job."""


class OutputTransferUnavailable(LrOpsError):
    """A temporary failure while reading an already generated Bridge file."""


class JobSubmissionUnknown(LrOpsError):
    """The POST response was lost; the Bridge may have accepted the job."""


class QueueBackpressure(LrOpsError):
    """The service explicitly refused admission; no SDK job was created."""


class ProbeUnavailable(LrOpsError):
    """A prerequisite failed before the requested export was submitted."""


class ThumbnailCallbackTimeout(LrOpsError):
    """The SDK request ended without a callback. Other photos can still succeed."""


class FastThumbnailUnavailable(LrOpsError):
    """Lightroom's thumbnail callback returned no JPEG for one photo."""


class LrOpsClient:
    """Talks to one bridge over HTTP.

    Two kinds of traffic: commands (JSON, the ``run`` path) and files (bytes).
    Files are addressed by *handle* -- a ``stage_id`` going up, an
    ``output_ref`` coming back -- rather than by path, because the bridge may
    well be on another machine with a different disk. See
    ``lr_ops.staging`` for the bridge side of that contract.
    """

    def __init__(self, base: str | None = None, token=_ENV_TOKEN, timeout: float = 120.0):
        config = active_store() if base is None or token is _ENV_TOKEN else None
        target = None
        if config is not None:
            targets = config.read()["targets"]
            target = next(t for t in targets["targets"] if t["id"] == targets["active"])
        self.base = (base or (target["base"] if target else os.environ.get("LROPS_BASE")) or DEFAULT_BASE).rstrip("/")
        # Explicit None means this target has no credential. It must never
        # inherit another Bridge's token from its parent process.
        if token is _ENV_TOKEN:
            if target is not None:
                self.token = target["token"] if self.base == target["base"].rstrip("/") else None
            else:
                self.token = os.environ.get("LR_XMP_MIMIC_LOCAL_TOKEN")
        else:
            self.token = token
        self.timeout = timeout
        self.group = 'runtime:' + uuid.uuid4().hex

    # ---- plumbing ----------------------------------------------------------

    def _urlopen(self, req: urllib.request.Request):
        try:
            return urllib.request.urlopen(req, timeout=15)
        except urllib.error.HTTPError as exc:
            raw = exc.read(4096).decode("utf-8", "replace")
            detail = raw[:200]
            payload = None
            if exc.code in (400, 429):
                try:
                    payload = json.loads(raw)
                except (ValueError, RecursionError):
                    pass
            if isinstance(payload, dict):
                if exc.code == 429 and payload.get('submitted') is False:
                    raise QueueBackpressure('Shared queue admission refused; no job submitted') from exc
                code, message = payload.get('code'), payload.get('message', payload.get('error'))
                if exc.code == 400 and isinstance(code, str) and isinstance(message, str):
                    detail = f'[{code[:80]}] {message[:480]}'
            raise LrOpsError(f"lr-ops at {self.base} returned {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise LrOpsError(f"lr-ops unreachable at {self.base}: {exc}") from exc

    def _request(self, method: str, path: str, body: dict | None = None, *, wait_ms=0) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if wait_ms:
            req.add_header("X-ToneRelay-Wait-Ms", str(wait_ms))
        if self.token:
            req.add_header("X-LR-XMP-Token", self.token)
        with self._urlopen(req) as resp:
            raw = resp.read()
            return json.loads(raw.decode("utf-8")) if raw else {}

    def reachable(self) -> bool:
        try:
            self._request("GET", "/health")
            return True
        except LrOpsError:
            return False

    def run(self, command: str, params: dict | None = None, timeout: float | None = None,
            on_submitted=None, group=None, queue_timeout: float | None = None) -> dict:
        """Queue once; polling expiry never cancels or replays the SDK action.

        The queue wait has a separate bounded budget. Only observed dispatch
        starts the execution budget, including for the short identity probe.
        """
        queue_budget = max(self.timeout, 120.0) if queue_timeout is None else queue_timeout
        if (type(queue_budget) not in (int, float) or not math.isfinite(queue_budget)
                or queue_budget < 0):
            raise ValueError('queue_timeout must be a finite non-negative number')
        admission_deadline = time.monotonic() + queue_budget
        while True:
            try:
                response = self._request('POST', '/jobs', {'command': command, 'params': params or {},
                                                          'group': group or self.group})
                break
            except QueueBackpressure:
                remaining = admission_deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(2, remaining))
            except LrOpsError as exc:
                # An HTTP status line is a received receipt: the service answered
                # and did not accept a job. A transport error wrapped by _urlopen
                # means the POST may have reached the service with its reply lost.
                if isinstance(exc.__cause__, urllib.error.HTTPError):
                    raise
                raise JobSubmissionUnknown(f'{command} submission reply was lost: {exc}') from exc
            except (OSError, ValueError, http.client.HTTPException) as exc:
                raise JobSubmissionUnknown(f'{command} submission reply was lost: {exc}') from exc
        job_id = response.get('job_id') if isinstance(response, dict) else None
        if not isinstance(job_id, str) or not job_id:
            raise JobSubmissionUnknown(
                f'{command} submission reply was unreadable; the Bridge may have accepted a job'
            )
        if on_submitted is not None:
            on_submitted(job_id)
        execute_budget = timeout if timeout is not None else self.timeout
        if command == 'probe_client' and timeout is None:
            execute_budget = min(execute_budget, DEFAULT_PROBE_TIMEOUT)
        return self.wait_for_job(command, job_id, max(0, admission_deadline - time.monotonic()), execute_budget)

    def wait_for_job(self, command, job_id, queue_budget, execute_budget):
        queue_deadline = time.monotonic() + queue_budget
        execute_deadline = None
        while True:
            try:
                started = time.monotonic()
                remaining = (execute_deadline if execute_deadline is not None else queue_deadline) - started
                wait_ms = int(1000 * max(0, min(0.25, remaining, execute_budget)))
                job = self.get_job(job_id, wait_ms=wait_ms)
            except JobNotFound:
                raise
            except (LrOpsError, OSError, ValueError) as exc:
                raise JobPending(command, job_id, 'status_unavailable') from exc
            status = job['status']
            if status == 'interrupted':
                raise JobWaitExpired(command, job_id, status)
            if status in ('done', 'failed'):
                result = job.get('result') or {}
                if not result.get('ok'):
                    detail = str(result.get('error'))
                    if command == 'request_jpeg_thumbnail' and 'TRLR_THUMBNAIL_CALLBACK_TIMEOUT:' in detail:
                        raise ThumbnailCallbackTimeout(detail)
                    if command == 'request_jpeg_thumbnail' and FAST_THUMBNAIL_UNAVAILABLE_MARKER in detail:
                        raise FastThumbnailUnavailable('Lightroom fast thumbnail is unavailable; build Standard previews')
                    raise LrOpsError(detail)
                return result.get('data') or {}
            now = time.monotonic()
            if status == 'queued':
                if now >= queue_deadline:
                    raise JobWaitExpired(command, job_id, status)
            else:
                if execute_deadline is None:
                    execute_deadline = now + execute_budget
                if now >= execute_deadline:
                    raise JobWaitExpired(command, job_id, status)
            deadline = queue_deadline if status == 'queued' else execute_deadline
            # New bridges held the request until completion or the polling
            # boundary. Older bridges still return pending immediately.
            pause = min(0.25 - (now - started), deadline - now)
            if pause > 0:
                time.sleep(pause)

    def cancel_request(self, request_id, photo_uuid, catalog_identity):
        uuid.UUID(request_id)
        return self._request('POST', '/requests/' + request_id + '/cancel',
                             {'photo_uuid': photo_uuid, 'catalog_identity': catalog_identity})

    def queue_status(self):
        return self._request('GET', '/jobs/status')

    def find_jobs(self, request_id):
        query = urllib.parse.urlencode({'request_id': request_id})
        return self._request('GET', '/jobs/lookup?' + query)['jobs']

    def get_job(self, job_id: str, *, wait_ms=0) -> dict:
        if not isinstance(job_id, str) or not 1 <= len(job_id) <= 128 or any(c not in "0123456789abcdef-" for c in job_id):
            raise ValueError("invalid job_id")
        try:
            return self._request("GET", f"/jobs/{job_id}", wait_ms=wait_ms)
        except LrOpsError as exc:
            cause = exc.__cause__
            if isinstance(cause, urllib.error.HTTPError) and cause.code == 404:
                raise JobNotFound(f"Job {job_id} was not found on the current Bridge") from exc
            raise

    # ---- files -------------------------------------------------------------

    def upload(self, filename: str, content: bytes) -> str:
        """Stage bytes on the bridge's disk; returns the ``stage_id``.

        The name travels in the query string rather than in multipart, because
        the bridge needs only "these bytes, called this" and Lightroom derives
        the photo name from the filename.
        """
        query = urllib.parse.urlencode({"name": filename or "upload"})
        req = urllib.request.Request(self.base + "/files?" + query, data=content, method="POST")
        req.add_header("Content-Type", "application/octet-stream")
        if self.token:
            req.add_header("X-LR-XMP-Token", self.token)
        with self._urlopen(req) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        stage_id = payload.get("stage_id")
        if not stage_id:
            raise LrOpsError("bridge accepted the upload but returned no stage id")
        return stage_id

    def fetch_output(self, output_ref: str, destination: Path) -> Path:
        """Download a job's artifact to ``destination``; returns that path.

        The bridge names exports after the photo, so the caller cannot predict
        the filename -- it asks for "the output of this job" and writes whatever
        comes back under the name it chose.
        """
        req = urllib.request.Request(self.base + f"/files/{output_ref}/output", method="GET")
        if self.token:
            req.add_header("X-LR-XMP-Token", self.token)
        try:
            with self._urlopen(req) as resp:
                content = resp.read()
        except LrOpsError as exc:
            cause = exc.__cause__
            if isinstance(cause, urllib.error.HTTPError):
                if cause.code == 404:
                    raise LrOpsError(f'Bridge output {output_ref} was not found: {exc}') from exc
                if cause.code not in (408, 429) and not 500 <= cause.code < 600:
                    raise
            elif not isinstance(cause, urllib.error.URLError):
                raise
            raise OutputTransferUnavailable(str(exc)) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise OutputTransferUnavailable(str(exc)) from exc
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)
        return destination

    def discard_stage(self, stage_id: str) -> None:
        """Release a staged upload that will not be imported after all."""
        req = urllib.request.Request(self.base + f"/files/{stage_id}", method="DELETE")
        if self.token:
            req.add_header("X-LR-XMP-Token", self.token)
        with self._urlopen(req):
            pass
