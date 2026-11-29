# alerts.py

import requests
import json
import re
import os
from datetime import datetime, timezone
from dotenv import load_dotenv
import warnings
warnings.filterwarnings("ignore")

load_dotenv()

SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL", "")


SLACK_WEBHOOK_RE = re.compile(r"^https://hooks\.slack\.com/services/[A-Za-z0-9]+/[A-Za-z0-9]+/[A-Za-z0-9]+$")


def send_slack_text(text, webhook=None):
    """Post one mrkdwn message (used for investigation notes). Incoming webhooks
    cannot reply in a thread (they return no message id), so the note is a
    separate message after the alert. `webhook`: a bot's own URL (M14), else the
    owner's SLACK_WEBHOOK_URL. True if Slack accepted it. Never logs the URL."""
    url = webhook or SLACK_WEBHOOK_URL
    if not url:
        print("Warning: SLACK_WEBHOOK_URL not set")
        return False
    body = {"text": text[:3000],
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}}]}
    try:
        resp = requests.post(url, data=json.dumps(body),
                             headers={"Content-Type": "application/json"}, timeout=10)
    except requests.exceptions.SSLError:
        print("Slack note failed: TLS certificate verification failed (SSLError)")
        return False
    except requests.exceptions.RequestException as e:
        print(f"Slack note failed: {type(e).__name__}")   # never the URL: it is the secret
        return False
    if resp.status_code != 200:
        print(f"Slack note error {resp.status_code}: {resp.text[:100]}")
        return False
    print("Slack message sent")
    return True
