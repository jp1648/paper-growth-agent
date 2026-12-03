"""Activity-local reuse of static semantics, bound to every byte reread from disk."""

import hashlib
import json
from threading import RLock

from .models import now
from .paper_dispatch import fingerprint


class BundleValidator:
    def __init__(self):
        self._proof = None
        self._last_current = None
        self._lock = RLock()

    def clear(self):
        with self._lock:
            self._proof = None
            self._last_current = None

    def validate(self, raw, context, expected, *, root, experiment_id, cfg, current_snapshot, current=None):
        from .research_continuation import validate_bundle, validate_current_bundle
        from .research_refresh import SCHEMA, validate_current_refresh

        with self._lock:
            try:
                current = current or now()
                # Parse afresh: no caller can mutate a retained validated tree.
                bundle = json.loads(raw)
                binding = (
                    hashlib.sha256(raw).hexdigest(),
                    fingerprint(context),
                    expected,
                    str(root.resolve()),
                    experiment_id,
                    fingerprint(cfg),
                )
                reusable = bundle.get("schema") == SCHEMA or (
                    bundle.get("schema") == "research-continuation-v1" and "refresh_prerequisites" in bundle
                )
                if self._proof == binding and reusable:
                    if current < self._last_current:
                        raise ValueError("Continuation validation clock moved backward")
                    if bundle.get("schema") == SCHEMA:
                        validate_current_refresh(bundle, context, cfg, current, current_snapshot)
                    else:
                        validate_current_bundle(bundle, context, cfg, current, current_snapshot)
                        validate_current_refresh(
                            bundle["ancestor_bundle"],
                            bundle["manifest"]["context"],
                            cfg,
                            current,
                            current_snapshot,
                        )
                else:
                    self.clear()
                    validate_bundle(
                        bundle,
                        context,
                        expected,
                        experiment_id=experiment_id,
                        cfg=cfg,
                        current=current,
                        current_snapshot=current_snapshot,
                    )
                if fingerprint(context) != binding[1] or fingerprint(cfg) != binding[5]:
                    raise ValueError("Continuation validation inputs changed during validation")
                self._proof = binding if reusable else None
                self._last_current = current if reusable else None
                return bundle
            except BaseException:
                self.clear()
                raise
