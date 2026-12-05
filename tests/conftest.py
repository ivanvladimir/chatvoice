import os
import tempfile

# Must run before chatvoice imports settings: tests never touch the dev DB.
os.environ["SQLITE_URI"] = os.path.join(tempfile.mkdtemp(), "test.db")

import chatvoice.core.db.token_blacklist  # noqa: E402,F401  (registers the table)
from chatvoice.core.db.database_sync import init_db  # noqa: E402

init_db()
