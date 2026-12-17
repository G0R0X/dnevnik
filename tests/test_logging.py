import logging

from logging_setup import DispatcherNoiseFilter


def make_record(message: str) -> logging.LogRecord:
    return logging.LogRecord(
        "aiogram.dispatcher", logging.ERROR, __file__, 1, message, None, None)


def test_retry_lines_are_dropped():
    noise = DispatcherNoiseFilter()

    assert noise.filter(
        make_record("Sleep for 5.0 seconds and try again...")) is False


def test_fetch_errors_are_grouped_until_recovery():
    noise = DispatcherNoiseFilter()
    failure = make_record("Failed to fetch updates - ProxyTimeoutError: timeout")
    assert noise.filter(failure)
    retry = make_record("Failed to fetch updates - ProxyTimeoutError: timeout")
    assert not noise.filter(retry)
    retry.created += 61
    assert noise.filter(retry)
    recovery = make_record("Connection established")
    recovery.created = failure.created + 63
    assert noise.filter(recovery)
    assert "63.0 с" in recovery.getMessage()
    assert "попыток 3" in recovery.getMessage()
    assert noise.filter(make_record("Failed to fetch updates - error"))


def test_other_messages_pass():
    noise = DispatcherNoiseFilter()

    assert noise.filter(make_record("Connection established")) is True
