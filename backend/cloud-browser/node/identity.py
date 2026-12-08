"""Keep the node's identity with its persistent browser state."""

import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID, uuid4


def load_node_id(state: Path) -> UUID:
    path = state / "node-id"
    try:
        return UUID(path.read_text(encoding="ascii").strip())
    except FileNotFoundError:
        pass

    with NamedTemporaryFile(dir=state, prefix=".node-id-", delete=False) as file:
        staged = Path(file.name)
        try:
            file.write(str(uuid4()).encode("ascii"))
            file.flush()
            os.fsync(file.fileno())
            # Publish only a complete ID and keep whichever startup published first.
            os.link(staged, path)
        except FileExistsError:
            pass
        finally:
            staged.unlink(missing_ok=True)
    return UUID(path.read_text(encoding="ascii").strip())
