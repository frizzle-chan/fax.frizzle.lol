"""Without an image to test (e2e/run names one), only the unit tests exist."""
import os
from typing import Callable, List

import pytest

if 'E2E_IMAGE' not in os.environ:
    collect_ignore = ['fax_test.py']

_notes: List[str] = []


@pytest.fixture(scope='session')
def note() -> Callable[[str], None]:
    """Say something in the summary, whether or not the test passes."""
    return _notes.append


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    if _notes:
        terminalreporter.section('notes')
        for line in _notes:
            terminalreporter.line(line)
