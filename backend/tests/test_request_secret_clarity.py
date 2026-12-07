"""The secret request schema promises only what the server accepts."""

import importlib.util
from pathlib import Path

import pytest

from app import secure_inputs

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(filename: str, name: str):
  spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def test_secret_request_schema_limits_match_the_servers_validator():
  control = _load("mobius_control_mcp.py", "mobius_control_clarity")
  properties = control._TOOL_DEFINITIONS["owner_input"]["inputSchema"]["properties"]
  label = properties["fields"]["items"]["properties"]["label"]
  field = {"name": "k", "type": "password", "label": "x" * label["maxLength"]}
  title_max = properties["title"]["maxLength"]
  description_max = properties["description"]["maxLength"]

  secure_inputs.validate_request_spec(
    title="t" * title_max, description="d" * description_max, mode="sealed", fields=[field],
  )
  with pytest.raises(ValueError):
    secure_inputs.validate_request_spec(
      title="t" * (title_max + 1), description="", mode="sealed", fields=[field],
    )
  with pytest.raises(ValueError):
    secure_inputs.validate_request_spec(
      title="t", description="d" * (description_max + 1), mode="sealed", fields=[field],
    )
  with pytest.raises(ValueError):
    secure_inputs.validate_request_spec(
      title="t", description="", mode="sealed",
      fields=[{**field, "label": "x" * (label["maxLength"] + 1)}],
    )
