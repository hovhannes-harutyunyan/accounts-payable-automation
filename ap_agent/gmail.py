"""Read-only Gmail intake scoped to an exact recipient or the controlled test label."""
import base64
import json
import re
from email.utils import getaddresses
from pathlib import Path

from .database import WorkflowError

LABEL = "AP-Agent-Test"
RECIPIENT_HEADERS = ("To", "Cc", "Bcc", "Delivered-To")


def connect():
    raise WorkflowError("Live Gmail is unavailable in the offline edition.")


class Gmail:
    def __init__(self, users):
        self.users = users
        self.alias = None

    def use_alias(self, tag):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", tag):
            raise ValueError("invalid Gmail plus-address tag")
        email = self.users.getProfile(userId="me", fields="emailAddress").execute()["emailAddress"].lower()
        if not re.fullmatch(r"[a-z0-9.]+@gmail\.com", email):
            raise ValueError("expected a personal Gmail account")
        self.alias = email.replace("@", "+" + tag + "@")

    def addressed_to_alias(self, mid):
        result = self.users.messages().get(userId="me", id=mid, format="metadata",
                  metadataHeaders=list(RECIPIENT_HEADERS), fields="payload/headers").execute()
        headers = [h["value"] for h in result.get("payload", {}).get("headers", [])
                   if h["name"].lower() in {"to", "cc", "bcc", "delivered-to"}]
        return any(addr.casefold() == self.alias for _, addr in getaddresses(headers))

    def messages(self, already_archived):
        query = "has:attachment filename:pdf"
        filters = {}
        if self.alias:
            query += f" {{to:{self.alias} cc:{self.alias} bcc:{self.alias} deliveredto:{self.alias}}}"
        else:
            labels = self.users.labels().list(userId="me", fields="labels(id,name)").execute()["labels"]
            label = next((item["id"] for item in labels if item["name"] == LABEL), None)
            if not label:
                raise ValueError("test label missing")
            filters["labelIds"] = [label]
        messages = self.users.messages()
        page = None
        while True:
            result = messages.list(userId="me", q=query, pageToken=page, **filters).execute()
            for entry in result.get("messages", []):
                mid = entry["id"]
                if already_archived(mid):
                    continue
                if self.alias:
                    if not self.addressed_to_alias(mid):
                        continue
                else:
                    metadata = messages.get(userId="me", id=mid, format="minimal", fields="labelIds").execute()
                    if label not in metadata.get("labelIds", []):
                        continue
                message = messages.get(userId="me", id=mid, format="raw").execute()
                if self.alias or label in message.get("labelIds", []):
                    yield mid, message["threadId"], message["internalDate"], base64.urlsafe_b64decode(message["raw"] + "===")
            page = result.get("nextPageToken")
            if not page:
                break
