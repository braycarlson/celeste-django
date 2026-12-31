from __future__ import annotations

from pathlib import Path


BUNDLED = Path(__file__).resolve().parent / '_artifacts' / 'runtime.ext4'
CHECKOUT = Path(__file__).resolve().parents[2] / 'images' / 'runtime.ext4'


class RuntimeImageError(RuntimeError):
    pass


def runtime_image() -> Path:
    for candidate in (BUNDLED, CHECKOUT):
        if candidate.is_file():
            return candidate

    message = (
        f'celeste-django found no runtime disk at {BUNDLED} or {CHECKOUT}; '
        f'in a checkout, `just runtime` builds it'
    )

    raise RuntimeImageError(message)
