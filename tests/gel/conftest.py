import pytest


@pytest.fixture
def work(tmp_path):
    return str(tmp_path)
