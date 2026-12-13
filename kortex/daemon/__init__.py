import os
import warnings

# Pydantic AI prints a banner on first run and checks for updates online once a
# day unless these are set. A background daemon wants neither. Set here, before
# any module imports pydantic_ai.
os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
os.environ.setdefault("PYDANTIC_AI_NO_VERSION_CHECK", "1")

# trafilatura imports urllib3's SOCKS proxy support, which warns that PySocks is
# missing. Kortex fetches pages with httpx and never uses a SOCKS proxy.
warnings.filterwarnings("ignore", message="SOCKS support in urllib3")
