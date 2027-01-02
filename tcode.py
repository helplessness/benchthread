"""Allow python -m tcode without relying on the shell's choice of executable."""

if __name__ == "__main__":
    from tcode_agent.cli import main

    raise SystemExit(main())
