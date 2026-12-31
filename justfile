set shell := ["sh", "-c"]
set windows-shell := ["powershell.exe", "-c"]

[doc('Type-check the package and the tests')]
check:
    uv run ty check src tests

[doc('Run the continuous integration pipeline')]
ci:
    uv run ruff format --check .
    uv run ruff check .
    uv run ty check src tests
    uv run pytest

[doc('Format every Python file')]
fmt:
    uv run ruff format .

[doc('Lint the package and the tests with tigerstyle-lsp and ruff, and check the format')]
lint:
    tigerstyle-lsp check src tests --format concise
    uv run ruff check .
    uv run ruff format --check .

[default]
[doc('List every recipe')]
list:
    @just --list

[doc('Build the runtime disk; needs the celeste-base and celeste-ext4 images from celeste `zig build images`')]
runtime:
    docker build -o images runtime

[doc('Run the test suite: just test [pytest arguments]')]
test *arguments:
    uv run pytest {{ arguments }}
