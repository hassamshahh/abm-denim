"""Keep tests offline: blank the Instantly key before config reads .env (load_dotenv never
overrides a variable that is already set). Tests that need it set it themselves."""
import os

os.environ["INSTANTLY_API_KEY"] = ""

os.environ["POSTMASTER_REFRESH_TOKEN"] = ""
