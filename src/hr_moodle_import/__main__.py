"""Enable `python -m hr_moodle_import` execution."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
