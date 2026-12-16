import json
import logging
from importlib.resources import files
from pathlib import Path
from typing import Any, Dict

logger = logging.getLogger(__name__)

__all__ = ["load_contract"]


def load_contract(name: str) -> Dict[str, Any]:
    try:
        import fusion_contracts

        if not isinstance(name, str) or not name:
            raise ValueError("contract name must be a non-empty string")
        contracts_dir = Path(fusion_contracts.CONTRACTS_DIR)
        resources = files("fusion_contracts").joinpath(
            contracts_dir.relative_to(Path(fusion_contracts.__file__).parent).as_posix()
        )
        manifest = json.loads(resources.joinpath("manifest.json").read_text(encoding="utf-8"))
        if name not in manifest:
            raise ValueError("unknown contract %r; see the fusion-contracts manifest" % name)
        schema = json.loads(resources.joinpath(name + ".json").read_text(encoding="utf-8"))
        if not isinstance(schema, dict):
            raise ValueError("contract %r must contain a JSON object" % name)
        return schema
    except Exception:
        logger.exception("failed to load contract %s", name)
        raise
