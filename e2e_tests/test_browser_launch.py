import pytest

@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args):
    return {
        **browser_type_launch_args,
        "args": ["--no-sandbox", "--single-process"]
    }

def test_simple(page):
    page.goto("data:text/html,<h1>Hello</h1>")
    assert page.title() == ""
