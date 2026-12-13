import os

# Pydantic AI prints a banner on first run and checks for updates online once a
# day unless these are set. A background daemon wants neither. Set here, before
# any module imports pydantic_ai.
os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
os.environ.setdefault("PYDANTIC_AI_NO_VERSION_CHECK", "1")
