import json
from decimal import Decimal, InvalidOperation
from pathlib import Path


def load_undercut(config_path):
    try:
        config = json.loads(
            Path(config_path).read_text(encoding="utf-8-sig"),
            parse_float=Decimal,
        )
        if not isinstance(config, dict):
            raise ValueError("Pricing configuration must be an object.")

        amount = Decimal(str(config["undercut_cad"]))

        if not amount.is_finite():
            raise ValueError("Undercut must be a finite number.")

        if amount < 0 or amount > Decimal("50.00"):
            raise ValueError("Undercut must be between $0 and $50 CAD.")

        if amount != amount.quantize(Decimal("0.01")):
            raise ValueError("Undercut cannot have more than two decimal places.")

        return amount.quantize(Decimal("0.01"))

    except (OSError, KeyError, InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid pricing configuration: {exc}") from exc