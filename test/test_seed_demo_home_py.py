"""The demo home behind the README images still tells its story: studio is stopped, client takes over."""

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def test_rescue_moves_the_stopped_demo_conversation(tmp_path):
    subprocess.run([sys.executable, str(REPO / "scripts" / "seed_demo_home.py"), str(tmp_path)], check=True)
    env = {**os.environ, "CDX_HOME": str(tmp_path / ".cdx"), "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    result = subprocess.run([sys.executable, str(REPO / "bin" / "cdx"), "rescue", "--json"],
                            env=env, capture_output=True, text=True, check=True)
    plan = json.loads(result.stdout)["plan"]
    assert (plan["session"], plan["target"]) == ("studio", "client")
