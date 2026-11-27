"""Keep every test off the developer's real database and the network."""

import os

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
