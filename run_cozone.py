"""PyInstaller entry script (the package itself uses relative imports)."""
import sys

from cozone.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
