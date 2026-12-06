"""Allow ``python -m rdx_data_mcp`` as an alternative to the ``rdx-data-mcp`` script."""

from .server import main

if __name__ == "__main__":
    main()
