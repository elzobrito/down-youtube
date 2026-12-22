"""Concurrency and failure-recovery tests for Config singleton initialization."""

import threading
import time

import pytest

from config import Config


def test_config_concurrent_initialization_returns_same_complete_instance(tmp_path):
    """Multiple threads opening Config simultaneously must all receive the same fully loaded instance."""
    load_entered = threading.Event()
    load_calls = []

    class IsolatedConfig(Config):
        _instance = None
        _lock = threading.RLock()

        def _load_config(self):
            load_calls.append(threading.get_ident())
            load_entered.set()
            # Deterministic window so waiting threads race while _load_config is in progress
            time.sleep(0.08)
            self.portable_mode = False
            self.data_dir = tmp_path / ".youtube_transcriber"
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self.db_path = self.data_dir / "youtube_transcriber.db"

    results = []
    errors = []
    n_threads = 8

    def worker(is_first: bool):
        try:
            if not is_first:
                assert load_entered.wait(timeout=2.0)
            cfg = IsolatedConfig()
            # Access attributes immediately — must never raise AttributeError on half-built instance
            _ = cfg.db_path
            _ = cfg.data_dir
            results.append(cfg)
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(i == 0,))
        for i in range(n_threads)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
        assert not t.is_alive()

    assert errors == [], f"Concurrent Config() raised: {errors!r}"
    assert len(results) == n_threads
    assert len({id(c) for c in results}) == 1
    assert len(load_calls) == 1
    assert results[0] is IsolatedConfig._instance
    assert results[0].db_path == tmp_path / ".youtube_transcriber" / "youtube_transcriber.db"


def test_config_load_failure_does_not_publish_partial_instance(tmp_path):
    """If _load_config raises, _instance stays None and the next attempt succeeds."""
    attempts = {"n": 0}

    class IsolatedConfig(Config):
        _instance = None
        _lock = threading.RLock()

        def _load_config(self):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("transient config failure")
            self.portable_mode = False
            self.data_dir = tmp_path / ".youtube_transcriber"
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self.db_path = self.data_dir / "youtube_transcriber.db"

    with pytest.raises(RuntimeError, match="transient config failure"):
        IsolatedConfig()

    assert IsolatedConfig._instance is None

    cfg = IsolatedConfig()
    assert cfg is IsolatedConfig._instance
    assert cfg.db_path == tmp_path / ".youtube_transcriber" / "youtube_transcriber.db"
    assert attempts["n"] == 2
