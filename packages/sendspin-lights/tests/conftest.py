import os
import sys
from pathlib import Path

# bridge.py reads its configuration at import time
os.environ.update(
    MA_URL="http://ma.test:8095",
    HA_URL="http://ha.test:8123",
    LAMP_ENTITIES="light.a,light.b",
    FOLLOW_PLAYERS="Speaker",
    HA_TOKEN="x",
    MA_TOKEN="y",
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
