import os
import sys
from pathlib import Path

os.environ["CONCIERGE_LLM"] = "off"          # tests never call the network
os.environ.pop("TWILIO_AUTH_TOKEN", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
