"""
Transcription Service - Unified transcription logic for all sources.

This module provides a centralized transcription service that can be used by:
- Batch processing from the Web UI
- Bazarr ASR endpoint
- Direct API calls

All transcription jobs are tracked in a unified session system for visibility.
"""

import asyncio
import logging
import os
import shutil
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import aiofiles

from app.config import format_duration, get_settings
from app.utils.audio_extractor import extract_audio, is_video_file, make_temp_dir
from app.utils.azure_batch_transcriber import (
    AzureBatchTranscriber,
    AzureSpeechRetrievalError,
    TranscriptionResult,
)
from app.utils.language_code import LanguageCode
from app.utils.media_server_client import MediaRefreshContext, MediaServerRefresher

logger = logging.getLogger(__name__)


class TranscriptionCancelledError(Exception):
    """Raised when a transcription job is cancelled."""

    pass


class PrioritySemaphore:
    """Semaphore that serves waiters in priority order (lower int = higher priority).

    Tie-breaks within the same priority level using a monotonic sequence counter
    so that requests at equal priority are served in FIFO order.

    Priority conventions used by TranscriptionService:
    - 0: high priority (Bazarr ASR requests — next in line ahead of batch)
    - 1: normal priority (UI batch jobs)
    """

    def __init__(self, value: int) -> None:
        self._value = value
        self._queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self._seq = 0  # monotonic counter for FIFO within the same priority level

    async def acquire(self, priority: int = 1) -> None:
        """Acquire a slot.  Lower *priority* value = served sooner when waiting."""
        if self._value > 0:
            # Slot available — grab it immediately without suspending.
            self._value -= 1
            return

        # No slot available.  Enqueue a Future and await it.
        # put_nowait ensures no suspension between the capacity check above and
        # the enqueue below, keeping the operation atomic under asyncio's
        # cooperative scheduler.
        loop = asyncio.get_event_loop()
        fut: asyncio.Future = loop.create_future()
        self._seq += 1
        self._queue.put_nowait((priority, self._seq, fut))
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                self.release()
            else:
                fut.cancel()
            raise

    def release(self) -> None:
        """Release a slot and unblock the highest-priority waiter (if any)."""
        while True:
            try:
                _, _, fut = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                self._value += 1
                return
            # Hand the slot directly to the first live waiter.
            if not fut.done():
                fut.set_result(None)
                return


class JobStatus(str, Enum):
    """Transcription job status."""

    PENDING = "pending"
    EXTRACTING = "extracting"
    UPLOADING = "uploading"
    TRANSCRIBING = "transcribing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class JobSource(str, Enum):
    """Source of the transcription job."""

    UI = "ui"
    BAZARR = "bazarr"
    API = "api"
    WEBHOOK = "webhook"


@dataclass
class TranscriptionJob:
    """Represents a single transcription job."""

    id: str
    file_path: str  # For UI jobs: video path, for Bazarr: video_file param or "unknown"
    language: str
    source: JobSource
    status: JobStatus = JobStatus.PENDING
    progress: int = 0
    error: Optional[str] = None
    srt_path: Optional[str] = None
    azure_job_id: Optional[str] = None
    blob_name: Optional[str] = None
    _preserve_azure_resources: bool = field(default=False, repr=False)
    created_at: datetime = field(default_factory=datetime.now)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    segments_count: int = 0
    duration_seconds: float = 0.0
    # Media server refresh tracking
    media_refresh_status: Optional[Dict[str, bool]] = (
        None  # e.g., {"plex": True, "jellyfin": False}
    )
    media_refresh_results: dict[str, dict[str, str | None]] | None = None
    media_refresh_context: MediaRefreshContext = field(default_factory=MediaRefreshContext)

    def get_status_text(self) -> str:
        """Get human-readable status text."""
        status_map = {
            JobStatus.PENDING: "Waiting...",
            JobStatus.EXTRACTING: "Extracting audio",
            JobStatus.UPLOADING: "Uploading to Azure",
            JobStatus.TRANSCRIBING: "Transcribing",
            JobStatus.COMPLETED: "Completed",
            JobStatus.FAILED: "Failed",
            JobStatus.CANCELLED: "Cancelled",
        }
        return status_map.get(self.status, "")

    def to_dict(self) -> dict:
        """Convert job to dictionary for API responses."""
        return {
            "id": self.id,
            "file_path": self.file_path,
            "language": self.language,
            "source": self.source.value,
            "status": self.status.value,
            "status_text": self.get_status_text(),
            "progress": self.progress,
            "error": self.error,
            "srt_path": self.srt_path,
            "azure_job_id": self.azure_job_id,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": self.completed_at.isoformat()
            if self.completed_at
            else None,
            "segments_count": self.segments_count,
            "duration_seconds": self.duration_seconds,
            "media_refresh_status": self.media_refresh_status,
            "media_refresh_results": self.media_refresh_results,
        }


@dataclass
class TranscriptionSession:
    """A session containing one or more transcription jobs."""

    id: str
    jobs: Dict[str, TranscriptionJob] = field(default_factory=dict)
    skipped: List[dict] = field(default_factory=list)
    created_at: datetime = field(default_factory=datetime.now)
    source: JobSource = JobSource.UI
    notify_bazarr: bool = True
    media_refresher: MediaServerRefresher | None = field(default=None, repr=False)

    def to_dict(self) -> dict:
        """Convert session to dictionary for API responses."""
        completed = sum(
            1 for j in self.jobs.values() if j.status == JobStatus.COMPLETED
        )
        failed = sum(1 for j in self.jobs.values() if j.status == JobStatus.FAILED)
        in_progress = sum(
            1
            for j in self.jobs.values()
            if j.status
            in (JobStatus.EXTRACTING, JobStatus.UPLOADING, JobStatus.TRANSCRIBING)
        )
        pending = sum(1 for j in self.jobs.values() if j.status == JobStatus.PENDING)

        return {
            "session_id": self.id,
            "source": self.source.value,
            "total_jobs": len(self.jobs),
            "pending": pending,
            "in_progress": in_progress,
            "completed": completed,
            "failed": failed,
            "jobs": [j.to_dict() for j in self.jobs.values()],
            "skipped": self.skipped,
            "created_at": self.created_at.isoformat(),
        }


class TranscriptionService:
    """
    Centralized service for all transcription operations.

    Provides unified job tracking, audio processing, and Azure integration
    for all sources (UI, Bazarr, API).
    """

    # Class-level storage for sessions (would use Redis/DB in production)
    _sessions: Dict[str, TranscriptionSession] = {}
    _lock = asyncio.Lock()

    # Limit concurrent blob uploads to prevent too many simultaneous connections.
    # When many jobs run in parallel they can all reach the upload phase at the
    # same time.  The actual limit is read from settings at first use so it
    # respects MAX_CONCURRENT_UPLOADS without requiring a restart.
    _upload_semaphore: Optional[asyncio.Semaphore] = None
    _MAX_CONCURRENT_UPLOADS = 2  # fallback used only before settings are loaded

    # Priority-aware semaphore governing the full pipeline:
    # audio extraction → blob upload → Azure transcription → cleanup.
    # A single slot covers all phases so that CONCURRENT_TRANSCRIPTIONS controls
    # end-to-end concurrency (including FFmpeg extraction).
    _pipeline_semaphore: Optional[PrioritySemaphore] = None

    # Internal guard against exceeding Azure's per-subscription concurrent batch
    # job quota (default 200 for S0 tier).  Acquired just before
    # create_transcription() and released after delete_transcription().
    # Not user-configurable and not documented externally.
    _azure_semaphore: Optional[asyncio.Semaphore] = None
    _AZURE_MAX_CONCURRENT_JOBS: int = 200
    _azure_reconciliation_tasks: set[asyncio.Task[None]] = set()

    @classmethod
    def _get_pipeline_semaphore(cls) -> PrioritySemaphore:
        """Get or create the priority-aware pipeline semaphore (lazily initialized)."""
        if cls._pipeline_semaphore is None:
            limit = get_settings().concurrent_transcriptions
            cls._pipeline_semaphore = PrioritySemaphore(limit)
            logger.info(f"Initialized pipeline semaphore with limit {limit}")
        return cls._pipeline_semaphore

    @classmethod
    def _get_azure_semaphore(cls) -> asyncio.Semaphore:
        """Get or create the internal Azure concurrency guard (lazily initialized)."""
        if cls._azure_semaphore is None:
            cls._azure_semaphore = asyncio.Semaphore(cls._AZURE_MAX_CONCURRENT_JOBS)
        return cls._azure_semaphore

    @classmethod
    def _schedule_azure_job_reconciliation(
        cls,
        azure_job_id: str,
        blob_name: str | None,
        azure_semaphore: asyncio.Semaphore,
        retry_not_before: float | None = None,
    ) -> None:
        """Keep an unknown Azure job reserved until it is terminal or absent."""
        task = asyncio.create_task(
            cls._reconcile_azure_job(
                azure_job_id, blob_name, azure_semaphore, retry_not_before
            ),
            name=f"azure-quota-reconcile-{azure_job_id}",
        )
        cls._azure_reconciliation_tasks.add(task)
        task.add_done_callback(cls._azure_reconciliation_tasks.discard)

    @classmethod
    async def _reconcile_azure_job(
        cls,
        azure_job_id: str,
        blob_name: str | None,
        azure_semaphore: asyncio.Semaphore,
        retry_not_before: float | None,
    ) -> None:
        """Poll an Azure job until its quota reservation can safely be released."""
        transcriber = AzureBatchTranscriber()
        try:
            poll_interval = max(1, get_settings().job_poll_interval)
            if retry_not_before is not None:
                delay = retry_not_before - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
            while True:
                missing = False
                try:
                    azure_job = await transcriber.get_transcription_status(azure_job_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - any unknown status retains quota
                    if (
                        isinstance(exc, AzureSpeechRetrievalError)
                        and exc.operation == "status"
                        and exc.status_code == 404
                    ):
                        missing = True
                        status = None
                    else:
                        logger.warning(
                            "Unable to reconcile Azure job %s status; keeping its quota "
                            "reservation and retrying: %s",
                            azure_job_id,
                            type(exc).__name__,
                        )
                        retry_not_before = (
                            exc.retry_not_before
                            if isinstance(exc, AzureSpeechRetrievalError)
                            else None
                        )
                        delay = (
                            max(poll_interval, retry_not_before - time.monotonic())
                            if retry_not_before is not None
                            else poll_interval
                        )
                        await asyncio.sleep(delay)
                        continue
                else:
                    status = getattr(azure_job.status, "value", azure_job.status)
                if missing or status in ("Succeeded", "Failed"):
                    if missing:
                        logger.info(
                            "Azure job %s no longer exists; releasing its quota reservation",
                            azure_job_id,
                        )
                    else:
                        logger.info(
                            "Azure job %s reached terminal status %s; releasing its "
                            "quota reservation",
                            azure_job_id,
                            status,
                        )
                    azure_semaphore.release()
                    if not missing:
                        try:
                            await transcriber.delete_transcription(azure_job_id)
                        except Exception as exc:  # noqa: BLE001 - keep reconciling cleanup
                            logger.warning(
                                "Failed to delete reconciled Azure job %s: %s",
                                azure_job_id,
                                type(exc).__name__,
                            )
                    if blob_name:
                        try:
                            await transcriber.delete_blob(blob_name)
                        except Exception as exc:  # noqa: BLE001 - keep reconciling cleanup
                            logger.warning(
                                "Failed to delete blob for reconciled Azure job %s: %s",
                                azure_job_id,
                                type(exc).__name__,
                            )
                    return

                await asyncio.sleep(poll_interval)
        finally:
            try:
                await transcriber.close()
            except Exception as exc:  # noqa: BLE001 - cleanup must not hide reconciliation
                logger.warning(
                    "Failed to close Azure reconciliation client for job %s: %s",
                    azure_job_id,
                    type(exc).__name__,
                )

    @classmethod
    def _get_upload_semaphore(cls) -> asyncio.Semaphore:
        """Get or create the upload semaphore (lazily initialized for event loop)."""
        if cls._upload_semaphore is None:
            limit = get_settings().max_concurrent_uploads
            cls._upload_semaphore = asyncio.Semaphore(limit)
        return cls._upload_semaphore

    @staticmethod
    def _ensure_transcription_deadline(deadline: float, stage: str) -> None:
        """Stop a transcription before starting another stage after its time budget."""
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Transcription timed out {stage}")

    @classmethod
    def get_all_sessions(cls) -> Dict[str, TranscriptionSession]:
        """Get all active sessions."""
        return cls._sessions

    @classmethod
    def get_session(cls, session_id: str) -> Optional[TranscriptionSession]:
        """Get a specific session by ID."""
        return cls._sessions.get(session_id)

    @classmethod
    def get_job(cls, session_id: str, job_id: str) -> Optional[TranscriptionJob]:
        """Get a specific job by session and job ID."""
        session = cls._sessions.get(session_id)
        if session:
            return session.jobs.get(job_id)
        return None

    @classmethod
    async def create_session(
        cls, source: JobSource = JobSource.UI, notify_bazarr: bool = True
    ) -> TranscriptionSession:
        """Create a new transcription session."""
        async with cls._lock:
            session_id = str(uuid.uuid4())[:8]
            session = TranscriptionSession(
                id=session_id,
                source=source,
                notify_bazarr=notify_bazarr,
            )
            cls._sessions[session_id] = session
            logger.info(
                f"Created transcription session: {session_id} (source: {source.value})"
            )
            return session

    @classmethod
    async def add_job(
        cls,
        session_id: str,
        file_path: str,
        language: str,
        source: JobSource,
    ) -> TranscriptionJob:
        """Add a job to a session."""
        async with cls._lock:
            session = cls._sessions.get(session_id)
            if not session:
                raise ValueError(f"Session not found: {session_id}")

            job_id = str(uuid.uuid4())[:8]
            job = TranscriptionJob(
                id=job_id,
                file_path=file_path,
                language=language,
                source=source,
            )
            session.jobs[job_id] = job
            logger.debug(f"Added job {job_id} to session {session_id}")
            return job

    @classmethod
    async def update_job_status(
        cls, session_id: str, job_id: str, status: JobStatus, **kwargs
    ):
        """Update job status and optional fields."""
        job = cls.get_job(session_id, job_id)
        if job:
            if job.status == JobStatus.CANCELLED and status != JobStatus.CANCELLED:
                logger.debug(
                    f"[{job_id}] Ignoring {status.value} update for cancelled job"
                )
                return

            job.status = status
            for key, value in kwargs.items():
                if hasattr(job, key):
                    setattr(job, key, value)

            # Log status changes
            if status == JobStatus.TRANSCRIBING:
                job.started_at = datetime.now()
                logger.info(f"[{job_id}] Transcribing: {job.file_path}")
            elif status == JobStatus.COMPLETED:
                job.completed_at = datetime.now()
                duration = (job.completed_at - job.created_at).total_seconds()
                duration_str = format_duration(duration)
                logger.info(
                    f"[{job_id}] Completed '{Path(job.file_path).name}' in {duration_str}, "
                    f"{job.segments_count} segments"
                )
            elif status == JobStatus.FAILED:
                job.completed_at = datetime.now()
                logger.error(f"[{job_id}] Failed: {job.file_path} - {job.error}")

                # Send failure notification (fire-and-forget, non-blocking)
                from app.utils.notification_service import notify_failure

                asyncio.create_task(
                    notify_failure(
                        file_path=job.file_path,
                        error=job.error or "Unknown error",
                        job_id=job_id,
                        source=job.source.value if job.source else None,
                    )
                )

    @classmethod
    def get_active_jobs(cls) -> List[TranscriptionJob]:
        """Get all currently active (in-progress) jobs across all sessions."""
        active = []
        for session in cls._sessions.values():
            for job in session.jobs.values():
                if job.status in (
                    JobStatus.EXTRACTING,
                    JobStatus.UPLOADING,
                    JobStatus.TRANSCRIBING,
                ):
                    active.append(job)
        return active

    @classmethod
    async def transcribe_audio_data(
        cls,
        audio_data: bytes,
        language: str,
        source: JobSource,
        file_name: str = "unknown",
        is_raw_pcm: bool = False,
        on_status_change: Optional[Callable] = None,
        candidate_locales: list[str] | None = None,
    ) -> Tuple[TranscriptionResult, TranscriptionJob]:
        """
        Transcribe audio data (bytes) - used by Bazarr ASR endpoint.

        This method:
        1. Creates a session and job for tracking
        2. Converts raw PCM to WAV if needed
        3. Converts to OGG/Opus for efficient upload
        4. Uploads to Azure and transcribes
        5. Cleans up resources

        Args:
            audio_data: Raw audio bytes (WAV or raw PCM).
            language: Language code (e.g., 'en', 'de').
            source: Source of the request.
            file_name: Original file name for logging.
            is_raw_pcm: If True, audio_data is raw PCM (16-bit, 16kHz, mono).
            on_status_change: Optional callback for status updates.
            candidate_locales: Azure language-identification candidates, if requested.

        Returns:
            Tuple of (TranscriptionResult, TranscriptionJob).
        """
        deadline = time.monotonic() + get_settings().transcription_timeout
        temp_dir = await asyncio.to_thread(make_temp_dir, prefix="subgen_transcribe_")

        # Create session and job for tracking
        session = await cls.create_session(source=source, notify_bazarr=False)
        job = await cls.add_job(session.id, file_name, language, source)

        # Bazarr requests get priority in the global transcription queue.
        # priority=0 means "serve me before batch jobs (priority=1) when waiting".
        is_priority = source == JobSource.BAZARR
        priority = 0 if is_priority else 1
        if is_priority:
            logger.debug(
                f"[{job.id}] Bazarr request — acquiring priority pipeline slot"
            )

        pipeline_acquired = False

        try:
            await cls._get_pipeline_semaphore().acquire(priority=priority)
            pipeline_acquired = True
            cls._ensure_transcription_deadline(deadline, "before audio extraction")
            # Update status
            await cls.update_job_status(session.id, job.id, JobStatus.EXTRACTING)

            # Save audio data to temp file
            if is_raw_pcm:
                # Wrap raw PCM in WAV container
                import wave

                temp_audio = str(Path(temp_dir) / "audio.wav")

                def write_pcm() -> None:
                    with wave.open(temp_audio, "wb") as wav_file:
                        wav_file.setnchannels(1)
                        wav_file.setsampwidth(2)
                        wav_file.setframerate(16000)
                        wav_file.writeframes(audio_data)

                await asyncio.to_thread(write_pcm)
                logger.debug(
                    f"[{job.id}] Created WAV from raw PCM: {len(audio_data)} bytes"
                )
            else:
                # Save as-is (already in a container format)
                temp_audio = str(Path(temp_dir) / "audio.wav")
                async with aiofiles.open(temp_audio, "wb") as audio_file:
                    await audio_file.write(audio_data)

            # Convert to OGG/Opus for smaller upload size
            ogg_path = str(Path(temp_dir) / "audio.ogg")
            await cls._convert_to_ogg(temp_audio, ogg_path)

            original_size = len(audio_data)
            compressed_size = (await asyncio.to_thread(Path(ogg_path).stat)).st_size
            logger.info(
                f"[{job.id}] Audio compressed: {original_size:,} → {compressed_size:,} bytes ({100 * compressed_size / original_size:.1f}%)"
            )

            # Convert language to Azure locale
            azure_locale = cls._get_azure_locale(language)

            # Upload and transcribe
            await cls.update_job_status(session.id, job.id, JobStatus.UPLOADING)

            transcriber = AzureBatchTranscriber()
            preserve_remote = False
            retry_not_before = None
            try:
                # Upload to Azure
                async with cls._get_upload_semaphore():
                    cls._ensure_transcription_deadline(deadline, "before audio upload")
                    audio_url, blob_name = await transcriber.upload_audio(ogg_path)
                job.blob_name = blob_name
                logger.info(
                    f"[Session {session.id}] [{job.id}] Uploaded to Azure: {blob_name}"
                )

                # Create transcription job, guarded by the internal Azure quota semaphore
                await cls.update_job_status(session.id, job.id, JobStatus.TRANSCRIBING)
                azure_sem = cls._get_azure_semaphore()
                try:
                    await asyncio.wait_for(
                        azure_sem.acquire(), timeout=max(0, deadline - time.monotonic())
                    )
                except asyncio.TimeoutError:  # noqa: UP041
                    raise TimeoutError(
                        "Transcription timed out before Azure transcription creation"
                    ) from None
                try:
                    cls._ensure_transcription_deadline(
                        deadline, "before Azure transcription creation"
                    )
                    azure_job = await transcriber.create_transcription(
                        audio_url=audio_url,
                        locale=azure_locale,
                        display_name=f"{source.value}-{Path(file_name).stem if file_name != 'unknown' else job.id}",
                        candidate_locales=candidate_locales,
                    )
                    job.azure_job_id = azure_job.id
                    logger.info(
                        f"[Session {session.id}] [{job.id}] Created Azure transcription: "
                        f"{azure_job.id} (locale={azure_job.locale})"
                    )

                    # Wait for completion with periodic logging
                    try:
                        result = await cls._wait_for_transcription_with_logging(
                            transcriber, azure_job.id, job, deadline
                        )
                    except asyncio.CancelledError:
                        preserve_remote = transcriber._status_retry_in_progress is True
                        if preserve_remote:
                            retry_not_before = transcriber._status_retry_not_before
                        raise
                    except Exception as exc:
                        preserve_remote = job._preserve_azure_resources
                        if isinstance(exc, AzureSpeechRetrievalError):
                            retry_not_before = exc.retry_not_before
                        raise

                    # Update job with results
                    await cls.update_job_status(
                        session.id,
                        job.id,
                        JobStatus.COMPLETED,
                        segments_count=len(result.segments),
                        duration_seconds=result.duration,
                    )

                    return result, job

                finally:
                    try:
                        if job.azure_job_id and not preserve_remote:
                            try:
                                await transcriber.delete_transcription(job.azure_job_id)
                                logger.info(
                                    f"[Session {session.id}] [{job.id}] Deleted Azure transcription: {job.azure_job_id}"
                                )
                            except Exception as e:
                                logger.warning(
                                    f"[{job.id}] Failed to delete Azure job: {e}"
                                )
                    finally:
                        if preserve_remote and job.azure_job_id:
                            cls._schedule_azure_job_reconciliation(
                                job.azure_job_id,
                                job.blob_name,
                                azure_sem,
                                retry_not_before,
                            )
                        else:
                            azure_sem.release()

            finally:
                try:
                    if job.blob_name and not preserve_remote:
                        try:
                            await transcriber.delete_blob(job.blob_name)
                            logger.info(
                                f"[Session {session.id}] [{job.id}] Deleted Azure blob: {job.blob_name}"
                            )
                        except Exception as e:
                            logger.warning(
                                f"[Session {session.id}] [{job.id}] Failed to delete blob: {e}"
                            )
                finally:
                    if preserve_remote:
                        logger.warning(
                            "[%s] Preserving Azure job %s and source blob after status retrieval failure; "
                            "retaining its quota reservation and retrying status in the background",
                            job.id, job.azure_job_id,
                        )
                    try:
                        await transcriber.close()
                    except Exception as exc:
                        logger.warning("[%s] Failed to close Azure client: %s", job.id, type(exc).__name__)

        except asyncio.CancelledError:
            if job.status not in (JobStatus.COMPLETED, JobStatus.FAILED):
                await cls.update_job_status(session.id, job.id, JobStatus.CANCELLED)
            logger.info(f"[{job.id}] ASR request cancelled")
            raise
        except Exception as e:
            await cls.update_job_status(
                session.id, job.id, JobStatus.FAILED, error=str(e)
            )
            raise

        finally:
            # Release pipeline slot
            if pipeline_acquired:
                cls._get_pipeline_semaphore().release()

            # Cleanup temp files
            try:
                await asyncio.to_thread(shutil.rmtree, temp_dir)
            except OSError as e:
                logger.warning(f"[{job.id}] Failed to clean up temp directory: {e}")

    @classmethod
    async def transcribe_file(
        cls,
        file_path: str,
        language: str,
        source: JobSource = JobSource.UI,
        session_id: Optional[str] = None,
        job_id: Optional[str] = None,
        save_srt: bool = True,
        media_refresh_context: MediaRefreshContext | None = None,
        audio_track: int = 0,
    ) -> Tuple[Optional[TranscriptionResult], TranscriptionJob]:
        """
        Transcribe a video/audio file - used by batch UI.

        Args:
            file_path: Path to video/audio file.
            language: Language code.
            source: Source of the request.
            session_id: Optional existing session ID.
            job_id: Optional existing job ID (if already added to session).
            save_srt: Whether to save SRT file next to video.
            media_refresh_context: Optional webhook IDs and original server paths.
            audio_track: Audio track index selected by the webhook's preferences.

        Returns:
            Tuple of (TranscriptionResult, TranscriptionJob).

        Media servers are refreshed only after a video subtitle is saved.
        """
        settings = get_settings()
        deadline = time.monotonic() + settings.transcription_timeout

        # Create or get session
        if session_id:
            session = cls.get_session(session_id)
            if not session:
                session = await cls.create_session(source=source)
        else:
            session = await cls.create_session(source=source)

        # Use existing job or create new one
        if job_id and session_id:
            job = session.jobs.get(job_id)
            if not job:
                # Job not found, create new one
                job = await cls.add_job(session.id, file_path, language, source)
        else:
            # Add new job
            job = await cls.add_job(session.id, file_path, language, source)

        if media_refresh_context is not None:
            job.media_refresh_context = media_refresh_context

        # Acquire pipeline slot before starting work (batch jobs use normal priority=1).
        # Bazarr uses priority=0 (see transcribe_audio_data) so it always goes first.
        await cls._get_pipeline_semaphore().acquire(priority=1)
        try:
            cls._ensure_transcription_deadline(deadline, "before audio extraction")
            # Extract audio
            await cls.update_job_status(session.id, job.id, JobStatus.EXTRACTING)
            audio_path = await extract_audio(
                file_path, output_format="ogg", audio_track=audio_track
            )
            logger.info(f"[{job.id}] Extracted audio: {audio_path}")

            # Convert language
            azure_locale = cls._get_azure_locale(language)

            # Check if cancelled before upload
            if job.status == JobStatus.CANCELLED:
                logger.info(f"[{job.id}] Job cancelled before upload")
                raise TranscriptionCancelledError("Cancelled before upload")

            # Upload and transcribe
            # Use upload semaphore to limit concurrent blob uploads and prevent network saturation
            await cls.update_job_status(session.id, job.id, JobStatus.UPLOADING)

            transcriber = AzureBatchTranscriber()
            preserve_remote = False
            retry_not_before = None
            try:
                upload_semaphore = cls._get_upload_semaphore()
                if upload_semaphore.locked():
                    logger.debug(
                        f"[{job.id}] Waiting for upload slot (max {cls._MAX_CONCURRENT_UPLOADS} concurrent)"
                    )

                async with upload_semaphore:
                    cls._ensure_transcription_deadline(deadline, "before audio upload")
                    audio_url, blob_name = await transcriber.upload_audio(audio_path)
                job.blob_name = blob_name
                logger.info(
                    f"[Session {session.id}] [{job.id}] Uploaded to Azure: {blob_name}"
                )

                # Check if cancelled before starting transcription
                if job.status == JobStatus.CANCELLED:
                    logger.info(f"[{job.id}] Job cancelled before transcription")
                    raise TranscriptionCancelledError("Cancelled before transcription")

                await cls.update_job_status(session.id, job.id, JobStatus.TRANSCRIBING)

                # Guard against exceeding the Azure per-subscription concurrent job quota
                azure_sem = cls._get_azure_semaphore()
                try:
                    await asyncio.wait_for(
                        azure_sem.acquire(), timeout=max(0, deadline - time.monotonic())
                    )
                except asyncio.TimeoutError:  # noqa: UP041
                    raise TimeoutError(
                        "Transcription timed out before Azure transcription creation"
                    ) from None
                try:
                    cls._ensure_transcription_deadline(
                        deadline, "before Azure transcription creation"
                    )
                    azure_job = await transcriber.create_transcription(
                        audio_url=audio_url,
                        locale=azure_locale,
                        display_name=f"batch-{Path(file_path).stem}",
                    )
                    job.azure_job_id = azure_job.id
                    logger.info(
                        f"[{job.id}] Created Azure job: {azure_job.id} (locale={azure_job.locale})"
                    )

                    try:
                        result = await cls._wait_for_transcription_with_logging(
                            transcriber, azure_job.id, job, deadline
                        )
                    except asyncio.CancelledError:
                        preserve_remote = transcriber._status_retry_in_progress is True
                        if preserve_remote:
                            retry_not_before = transcriber._status_retry_not_before
                        raise
                    except Exception as exc:
                        preserve_remote = job._preserve_azure_resources
                        if isinstance(exc, AzureSpeechRetrievalError):
                            retry_not_before = exc.retry_not_before
                        raise

                    # Generate SRT content
                    srt_content = result.to_srt()

                    # Append credit line if configured (APPEND)
                    if settings.transcription.append_credit_line:
                        from app.utils.subtitle_utils import append_credit_line

                        srt_content = append_credit_line(srt_content)
                        logger.debug(f"[{job.id}] Appended credit line")

                    # Save subtitle file if requested
                    output_path = None
                    if job.status == JobStatus.CANCELLED:
                        raise TranscriptionCancelledError("Cancelled before subtitle save")
                    if save_srt:
                        from app.utils.audio_extractor import is_audio_file
                        from app.utils.subtitle_utils import save_lrc
                        from app.utils.subtitle_utils import save_srt as save_srt_file

                        if (
                            is_audio_file(file_path)
                            and settings.transcription.lrc_for_audio_files
                        ):
                            output_path = await asyncio.to_thread(
                                save_lrc, srt_content, file_path, language
                            )
                            logger.info(
                                f"[Session {session.id}] [{job.id}] Saved LRC: {output_path}"
                            )
                        else:
                            output_path = await asyncio.to_thread(
                                save_srt_file, srt_content, file_path, language
                            )
                            logger.info(
                                f"[Session {session.id}] [{job.id}] Saved SRT: {output_path}"
                            )

                        job.srt_path = output_path

                    if job.status == JobStatus.CANCELLED:
                        raise TranscriptionCancelledError("Cancelled during subtitle save")
                    await cls.update_job_status(
                        session.id,
                        job.id,
                        JobStatus.COMPLETED,
                        segments_count=len(result.segments),
                        srt_path=output_path,
                    )

                finally:
                    try:
                        if job.azure_job_id and not preserve_remote:
                            try:
                                await transcriber.delete_transcription(job.azure_job_id)
                            except Exception as e:
                                logger.warning(f"[{job.id}] Failed to delete Azure job: {e}")
                    finally:
                        if preserve_remote and job.azure_job_id:
                            cls._schedule_azure_job_reconciliation(
                                job.azure_job_id,
                                job.blob_name,
                                azure_sem,
                                retry_not_before,
                            )
                        else:
                            azure_sem.release()

            finally:
                if job.blob_name and not preserve_remote:
                    try:
                        await transcriber.delete_blob(job.blob_name)
                    except Exception as e:
                        logger.warning(f"[{job.id}] Failed to delete blob: {e}")

                if preserve_remote:
                    logger.warning(
                        "[%s] Preserving Azure job %s and source blob after status retrieval failure; "
                        "retaining its quota reservation and retrying status in the background",
                        job.id, job.azure_job_id,
                    )
                try:
                    await transcriber.close()
                except Exception as exc:
                    logger.warning("[%s] Failed to close Azure client: %s", job.id, type(exc).__name__)

                # Cleanup audio file
                try:
                    await asyncio.to_thread(Path(audio_path).unlink, missing_ok=True)
                except OSError as exc:
                    logger.warning(
                        f"[{job.id}] Failed to delete temporary audio: {exc}"
                    )

        except TranscriptionCancelledError:
            # Job was cancelled - don't mark as failed, just exit silently
            logger.info(f"[{job.id}] Transcription cancelled, cleanup complete")
            return None, job

        except Exception as e:
            await cls.update_job_status(
                session.id, job.id, JobStatus.FAILED, error=str(e)
            )
            raise

        finally:
            # Release pipeline slot regardless of outcome
            cls._get_pipeline_semaphore().release()

        if output_path:
            await cls.refresh_saved_job(session, job)
        return result, job

    @classmethod
    async def refresh_saved_job(
        cls, session: TranscriptionSession, job: TranscriptionJob
    ) -> None:
        """Record one refresh outcome for a completed, saved video subtitle."""
        if (
            job.status != JobStatus.COMPLETED
            or not job.srt_path
            or not is_video_file(job.file_path)
            or job.media_refresh_results is not None
        ):
            logger.debug(f"[{job.id}] No pending post-save video refresh")
            return
        if session.media_refresher is None:
            session.media_refresher = MediaServerRefresher()
        results = await session.media_refresher.refresh(
            job.file_path, job.media_refresh_context
        )
        job.media_refresh_results = {
            name: result.to_dict() for name, result in results.items()
        }
        job.media_refresh_status = {
            name: result.status == "queued" for name, result in results.items()
        }

    @classmethod
    async def _wait_for_transcription_with_logging(
        cls,
        transcriber: AzureBatchTranscriber,
        azure_job_id: str,
        job: TranscriptionJob,
        deadline: float,
    ) -> TranscriptionResult:
        """Wait for transcription with periodic logging."""
        settings = get_settings()
        poll_interval = settings.job_poll_interval
        poll_count = 0
        last_status = None
        last_log_time = time.time()

        while True:
            # Check if job was cancelled
            if job.status == JobStatus.CANCELLED:
                logger.info(f"[{job.id}] Job was cancelled, stopping poll loop")
                raise TranscriptionCancelledError("Transcription was cancelled")

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                job._preserve_azure_resources = True
                raise AzureSpeechRetrievalError(
                    "status", "Unable to retrieve Azure transcription status: deadline exceeded"
                )
            try:
                azure_job = await transcriber.get_transcription_status(
                    azure_job_id, deadline=deadline
                )
            except Exception:
                job._preserve_azure_resources = True
                raise

            # Log status changes
            if azure_job.status.value != last_status:
                logger.info(f"[{job.id}] Azure status: {azure_job.status.value}")
                last_status = azure_job.status.value

            if azure_job.status.value == "Succeeded":
                break
            elif azure_job.status.value == "Failed":
                raise RuntimeError(azure_job.error_message or "Transcription failed")

            # Log progress periodically
            current_time = time.time()
            if current_time - last_log_time >= 30:
                logger.info(
                    f"[{job.id}] Transcribing... (poll {poll_count})"
                )
                last_log_time = current_time

            await asyncio.sleep(min(poll_interval, max(0, deadline - time.monotonic())))
            poll_count += 1

        return await transcriber.get_transcription_result(
            azure_job_id, fallback_locale=azure_job.locale, deadline=deadline
        )

    @classmethod
    async def _convert_to_ogg(cls, input_path: str, output_path: str) -> None:
        """Convert audio to OGG/Opus format for efficient upload."""

        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            input_path,
            "-vn",  # No video
            "-acodec",
            "libopus",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-b:a",
            "64k",
            output_path,
        ]

        process = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        try:
            stdout, stderr = await process.communicate()
        except asyncio.CancelledError:
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise

        if process.returncode != 0:
            raise RuntimeError(f"FFmpeg conversion failed: {stderr.decode()}")

    @classmethod
    def _get_azure_locale(cls, language: str) -> str:
        """Convert language code to Azure locale."""
        # If already in locale form (e.g., en-AU), preserve it as-is.
        if "-" in language:
            return language

        # First try LanguageCode enum
        lang_code = LanguageCode.from_string(language)
        if lang_code != LanguageCode.NONE:
            return lang_code.to_azure_locale()

        # Map simple codes to locales
        default_regions = {
            "en": "en-US",
            "de": "de-DE",
            "fr": "fr-FR",
            "es": "es-ES",
            "it": "it-IT",
            "pt": "pt-BR",
            "nl": "nl-NL",
            "ja": "ja-JP",
            "ko": "ko-KR",
            "zh": "zh-CN",
            "ru": "ru-RU",
            "ar": "ar-SA",
            "hi": "hi-IN",
            "tr": "tr-TR",
            "pl": "pl-PL",
            "cs": "cs-CZ",
            "da": "da-DK",
            "fi": "fi-FI",
            "el": "el-GR",
            "he": "he-IL",
            "hu": "hu-HU",
            "id": "id-ID",
            "no": "nb-NO",
            "ro": "ro-RO",
            "sk": "sk-SK",
            "sv": "sv-SE",
            "th": "th-TH",
            "uk": "uk-UA",
            "vi": "vi-VN",
        }

        lang_lower = language.lower()
        return default_regions.get(lang_lower, f"{lang_lower}-{lang_lower.upper()}")

    @classmethod
    async def cancel_session(cls, session_id: str) -> dict:
        """
        Cancel a session: mark pending/in-progress jobs as cancelled and cleanup Azure resources.

        Args:
            session_id: Session ID to cancel.

        Returns:
            Dict with cancellation results: {cancelled: int, cleaned_blobs: int, errors: list}
        """
        session = cls._sessions.get(session_id)
        if not session:
            raise ValueError(f"Session not found: {session_id}")

        cancelled_count = 0
        cleaned_blobs = 0
        errors = []

        transcriber = None
        try:
            for job in session.jobs.values():
                # Only cancel jobs that aren't already completed or failed
                if job.status in (
                    JobStatus.PENDING,
                    JobStatus.EXTRACTING,
                    JobStatus.UPLOADING,
                    JobStatus.TRANSCRIBING,
                ):
                    job.status = JobStatus.CANCELLED
                    job.completed_at = datetime.now()
                    cancelled_count += 1
                    logger.info(f"[Session {session_id}] [{job.id}] Cancelled job")

                    if (job.blob_name or job.azure_job_id) and transcriber is None:
                        transcriber = AzureBatchTranscriber()

                    # Try to cleanup Azure blob if uploaded
                    if job.blob_name:
                        try:
                            await transcriber.delete_blob(job.blob_name)
                            cleaned_blobs += 1
                            logger.info(
                                f"[Session {session_id}] [{job.id}] Deleted blob: {job.blob_name}"
                            )
                        except Exception as e:
                            errors.append(f"Failed to delete blob {job.blob_name}: {e}")
                            logger.warning(
                                f"[Session {session_id}] [{job.id}] Failed to delete blob: {e}"
                            )

                    # Try to cleanup Azure transcription job if created
                    if job.azure_job_id:
                        try:
                            await transcriber.delete_transcription(job.azure_job_id)
                            logger.info(
                                f"[Session {session_id}] [{job.id}] Deleted transcription: {job.azure_job_id}"
                            )
                        except Exception as e:
                            errors.append(
                                f"Failed to delete transcription {job.azure_job_id}: {e}"
                            )
                            logger.warning(
                                f"[Session {session_id}] [{job.id}] Failed to delete transcription: {e}"
                            )
        finally:
            if transcriber:
                await transcriber.close()

        logger.info(
            f"[Session {session_id}] Cancelled {cancelled_count} jobs, cleaned {cleaned_blobs} blobs"
        )

        return {
            "cancelled": cancelled_count,
            "cleaned_blobs": cleaned_blobs,
            "errors": errors,
        }

    @classmethod
    async def delete_session(cls, session_id: str) -> bool:
        """
        Delete a session and all its jobs.

        Args:
            session_id: Session ID to delete.

        Returns:
            True if deleted, False if not found.
        """
        if session_id in cls._sessions:
            del cls._sessions[session_id]
            logger.debug(f"Deleted session: {session_id}")
            return True
        return False

    @classmethod
    def list_all_sessions(cls) -> List[TranscriptionSession]:
        """
        List all sessions (both UI and Bazarr).

        Returns:
            List of all TranscriptionSession objects.
        """
        return list(cls._sessions.values())
