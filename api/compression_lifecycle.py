"""Per-attempt WebUI observer; never mutates or persists conversation history."""
import logging
import time
import uuid

logger = logging.getLogger(__name__)


class CompressionLifecycleObserver:
    def __init__(self, agent, emit, session_id):
        self.agent = agent
        self.emit = emit
        self.session_id = session_id
        self.active = False
        self.original = None
        self.wrapper = None
        self.had_instance_method = '_compress_context' in vars(agent)

    def _emit(self, event, payload):
        try:
            self.emit(event, payload)
        except Exception:
            # Presentation observers must never alter compaction or its errors.
            logger.debug('Compression lifecycle observer failed', exc_info=True)

    def note_status(self, kind, message):
        """Remember only known non-commit outcomes; never close on status text."""
        if not self.active or kind != 'warn':
            return
        if message.startswith('⚠ Skipping concurrent compression —'):
            self.status_outcome = 'deferred'
        elif message.startswith(('⚠ Compression aborted:',
                                 '⚠ Codex app-server compaction failed:')):
            self.status_outcome = 'failed'
        # Recovered/fallback summary warnings deliberately do not classify.

    def install(self):
        original = getattr(self.agent, '_compress_context', None)
        if not callable(original):
            return  # Providers without this optional capability remain usable.
        self.original = original
        def observed(*args, **kwargs):
            # Do not double-wrap recursive/re-entrant calls on the same turn.
            if self.active:
                return original(*args, **kwargs)
            self.active = True
            self.status_outcome = None
            attempt_id = uuid.uuid4().hex
            started = time.monotonic()
            compressor = getattr(self.agent, 'context_compressor', None)
            before = getattr(compressor, 'compression_count', 0) or 0
            payload = {'session_id': self.session_id, 'attempt_id': attempt_id,
                       'message': 'Compressing context', 'status': 'running'}
            self._emit('compressing', payload)
            raised = False
            try:
                return original(*args, **kwargs)
            except BaseException:
                raised = True
                raise
            finally:
                after = getattr(compressor, 'compression_count', 0) or 0
                timed_out = getattr(self.agent, '_last_compression_timed_out', False)
                deferred = (getattr(self.agent, '_last_compression_lock_deferred', False)
                            or getattr(self.agent, '_last_compression_admission_deferred', False))
                if raised:
                    outcome, message = 'failed', 'Context compression failed — history not certified as compressed'
                elif after > before:
                    outcome, message = 'completed', 'Context auto-compressed'
                elif timed_out:
                    outcome, message = 'failed', 'Context compression timed out — history unchanged'
                elif self.status_outcome == 'failed':
                    outcome, message = 'failed', 'Context compression failed — no committed compaction'
                elif deferred or self.status_outcome == 'deferred':
                    outcome, message = 'deferred', 'Context compression deferred — history unchanged'
                else:
                    outcome, message = 'skipped', 'Context compression skipped — no committed compaction'
                self.active = False
                self._emit('compressed', dict(
                    payload, lifecycle_only=True, outcome=outcome,
                    message=message, status='failed' if outcome=='failed' else 'completed',
                    duration_seconds=round(time.monotonic()-started, 3),
                    compression_count=after,
                ))
        self.wrapper = observed
        self.agent._compress_context = observed

    def restore(self):
        if self.wrapper is not None and self.agent._compress_context is self.wrapper:
            if self.had_instance_method:
                self.agent._compress_context = self.original
            else:
                del self.agent._compress_context
        self.active = False
