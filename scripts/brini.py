"""Canonical Brini CLI entry point; scripts.bach remains a compatibility alias."""

from scripts.bach import main


if __name__ == "__main__":
    raise SystemExit(main())
