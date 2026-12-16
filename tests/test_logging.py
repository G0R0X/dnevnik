import logging

from logging_setup import DispatcherNoiseFilter


def make_record(message: str) -> logging.LogRecord:
    return logging.LogRecord(
        "aiogram.dispatcher", logging.ERROR, __file__, 1, message, None, None)


def test_retry_lines_are_dropped():
    noise = DispatcherNoiseFilter()

    assert noise.filter(
        make_record("Sleep for 5.0 seconds and try again...")) is False


def test_first_and_every_thousandth_fetch_failure_is_kept():
    noise = DispatcherNoiseFilter()
    results = [
        noise.filter(make_record("Failed to fetch updates - error"))
        for _ in range(1000)
    ]

    assert results[0] is True
    assert not any(results[1:999])
    assert results[999] is True


def test_other_messages_pass():
    noise = DispatcherNoiseFilter()

    assert noise.filter(make_record("Connection established")) is True
